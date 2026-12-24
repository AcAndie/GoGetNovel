"""base.py — Hợp đồng SiteAdapter, DeclarativeAdapter và Fetcher cho tầng sites/.

Tách biệt rõ hai pha để kiểm thử 100% offline:
  - Pha đồng bộ thuần (parse_toc, parse_chapter): không gọi mạng, không I/O file.
  - Pha bất đồng bộ (fetch_toc, fetch_chapter): gọi Fetcher và chạy parse qua asyncio.to_thread.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from typing import Any, ClassVar, Protocol, runtime_checkable
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup

from gogetnovel.extract.content import extract_content
from gogetnovel.extract.nav import RE_CHAP_URL, detect_page_type, find_next_url
from gogetnovel.extract.title import extract_title, normalize_title, strip_site_suffix
from gogetnovel.html.cleaner import (
    clean_extracted_content,
    strip_duplicate_title_header,
    strip_nav_edges,
)
from gogetnovel.html.filter import prepare_soup
from gogetnovel.html.formatter import MarkdownFormatter, resolve_image_url
from gogetnovel.models import BookInfo, ChapterData, ChapterRef, FormattingRules, ImageRef
from gogetnovel.net.http import (
    CloudflareBlockedError,
    DomainSessionPool,
    HttpError,
    RateLimitedError,
    fetch_page,
    is_cloudflare_challenge,
)

logger = logging.getLogger(__name__)


# ── Fetcher Protocol & PoolFetcher ────────────────────────────────────────────

@runtime_checkable
class Fetcher(Protocol):
    """Giao diện tải tài nguyên mạng cho SiteAdapter."""

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        """Tải nội dung HTML/text tại url, trả về (status_code, text)."""
        ...

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        """Tải và giải mã JSON tại url, trả về (status_code, parsed_json)."""
        ...

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        """Tải dữ liệu nhị phân tại url, trả về (status_code, bytes, content_type)."""
        ...


class PoolFetcher:
    """Triển khai Fetcher bọc DomainSessionPool và PlaywrightPool."""

    def __init__(
        self,
        pool: DomainSessionPool,
        pw_pool: Any = None,
        *,
        timeout: float = 60.0,
    ) -> None:
        self.pool = pool
        self.pw_pool = pw_pool
        self.timeout = timeout

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        """Tải HTML qua fetch_page, kiểm tra 429/403/Cloudflare trước khi trả về."""
        status, html = await fetch_page(
            url,
            self.pool,
            pw_pool=self.pw_pool,
            profile={"requires_playwright": use_playwright},
            timeout=self.timeout,
            referer=referer,
        )

        if status == 429:
            raise RateLimitedError(url, status_code=429, detail="HTTP 429 rate limited")

        if status == 403 or is_cloudflare_challenge(html):
            detail = "Anti-bot reject (403)" if status == 403 else "Cloudflare challenge detected"
            raise CloudflareBlockedError(url, status_code=status, detail=detail)

        return status, html

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        """Tải và giải mã JSON (hỗ trợ cả JSON bọc trong <pre> từ Playwright)."""
        status, text = await self.get_html(
            url,
            referer=referer,
            use_playwright=use_playwright,
        )
        if not text or not text.strip():
            raise HttpError(f"Empty JSON response from {url} (status={status})")

        stripped = text.strip()
        try:
            return status, json.loads(stripped)
        except json.JSONDecodeError as orig_err:
            if stripped.startswith("<"):
                soup = await asyncio.to_thread(BeautifulSoup, stripped, "html.parser")
                pre = soup.find("pre")
                if pre is not None:
                    pre_text = pre.get_text(strip=True)
                    try:
                        return status, json.loads(pre_text)
                    except json.JSONDecodeError:
                        pass
            raise HttpError(f"Invalid JSON from {url}: {orig_err}") from None

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        """Tải dữ liệu nhị phân qua DomainSessionPool.fetch_bytes."""
        return await self.pool.fetch_bytes(url, timeout=self.timeout, referer=referer)


# ── SiteAdapter Base Class ────────────────────────────────────────────────────

class SiteAdapter:
    """Lớp cơ sở cho toàn bộ adapter theo từng domain."""

    domains: ClassVar[Sequence[str]] = ()
    requires_playwright: ClassVar[bool] = False
    supports_toc: ClassVar[bool | None] = None
    language: ClassVar[str | None] = None
    ads_keywords: ClassVar[Sequence[str]] = ()
    chapter_url_pattern: ClassVar[str | None] = None

    @classmethod
    def has_toc_support(cls) -> bool:
        """Xác định adapter có hỗ trợ lấy mục lục (TOC) hay không."""
        if cls.supports_toc is not None:
            return bool(cls.supports_toc)
        return (
            cls.parse_toc is not SiteAdapter.parse_toc
            or cls.fetch_toc is not SiteAdapter.fetch_toc
        )

    def is_chapter_url(self, url: str) -> bool:
        """Kiểm tra URL có khớp định dạng URL chương của site hay không."""
        if self.chapter_url_pattern:
            try:
                if re.search(self.chapter_url_pattern, url, re.IGNORECASE):
                    return True
            except re.error as e:
                logger.debug("[SiteAdapter] Invalid chapter_url_pattern %r: %s", self.chapter_url_pattern, e)
        return bool(RE_CHAP_URL.search(url))

    def to_toc_url(self, url: str) -> str | None:
        """Suy ra URL mục lục từ URL đầu vào; trả None nếu không suy được (vd đang ở URL chương)."""
        if self.is_chapter_url(url):
            return None
        return url

    def parse_toc(self, html: str, url: str) -> BookInfo | None:
        """Hook đồng bộ thuần: phân tích HTML trang mục lục thành BookInfo."""
        return None

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        """Hook đồng bộ thuần: phân tích HTML trang chương thành ChapterData."""
        raise NotImplementedError(f"{type(self).__name__} must implement parse_chapter() or fetch_chapter()")

    async def fetch_toc(
        self,
        url: str,
        fetcher: Fetcher,
        *,
        referer: str | None = None,
    ) -> BookInfo | None:
        """Tải và phân tích mục lục (0 request nếu không hỗ trợ TOC hoặc to_toc_url trả None)."""
        if not self.has_toc_support():
            return None

        toc_url = self.to_toc_url(url)
        if toc_url is None:
            return None

        status, html = await fetcher.get_html(
            toc_url,
            referer=referer,
            use_playwright=self.requires_playwright,
        )
        if status >= 400:
            raise HttpError(f"HTTP {status} fetching TOC: {toc_url}")

        return await asyncio.to_thread(self.parse_toc, html, toc_url)

    async def fetch_chapter(
        self,
        url: str,
        fetcher: Fetcher,
        *,
        referer: str | None = None,
    ) -> ChapterData:
        """Tải và phân tích nội dung một chương qua fetcher."""
        status, html = await fetcher.get_html(
            url,
            referer=referer,
            use_playwright=self.requires_playwright,
        )
        if status >= 400:
            return ChapterData(
                title="",
                body_markdown="",
                url=url,
                extra={"status_code": status},
            )

        chapter = await asyncio.to_thread(self.parse_chapter, html, url)
        chapter.extra.setdefault("status_code", status)
        if not chapter.url:
            chapter.url = url
        return chapter


# ── DeclarativeAdapter ────────────────────────────────────────────────────────

class DeclarativeAdapter(SiteAdapter):
    """Adapter khai báo selector gọn (~20 dòng/site) tái sử dụng pipeline làm sạch của Core."""

    # Khai báo mục lục (TOC)
    toc_title_selector: ClassVar[str | None] = "h1"
    toc_author_selector: ClassVar[str | None] = None
    toc_cover_selector: ClassVar[str | None] = None
    toc_chapter_selector: ClassVar[str | None] = None
    toc_reverse: ClassVar[bool] = False

    # Khai báo trang chương
    content_selector: ClassVar[str | None] = None
    title_selector: ClassVar[str | None] = None
    next_selector: ClassVar[str | None] = None
    remove_selectors: ClassVar[Sequence[str]] = ()
    nav_type: ClassVar[str | None] = "selector"
    allow_slug_increment: ClassVar[bool] = True
    formatting_rules: ClassVar[FormattingRules | dict[str, Any] | None] = None

    @classmethod
    def has_toc_support(cls) -> bool:
        """Hỗ trợ TOC khi khai báo toc_chapter_selector hoặc override parse_toc/fetch_toc."""
        if cls.supports_toc is not None:
            return bool(cls.supports_toc)
        return (
            bool(cls.toc_chapter_selector)
            or cls.parse_toc is not DeclarativeAdapter.parse_toc
            or cls.fetch_toc is not SiteAdapter.fetch_toc
        )

    def parse_toc(self, html: str, url: str) -> BookInfo | None:
        """Phân tích HTML mục lục theo các CSS selector đã khai báo."""
        if not self.toc_chapter_selector or not html or not html.strip():
            return None

        soup = BeautifulSoup(html, "html.parser")
        chapters: list[ChapterRef] = []
        seen_urls: set[str] = set()

        for el in soup.select(self.toc_chapter_selector):
            a_tag = el if (el.name == "a" and el.get("href")) else el.find("a", href=True)
            if a_tag is None:
                continue
            raw_href = str(a_tag.get("href") or "").strip()
            if not raw_href or raw_href.startswith("#") or raw_href.lower().startswith("javascript:"):
                continue

            abs_url = urldefrag(urljoin(url, raw_href)).url
            if not abs_url or abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)

            raw_title = a_tag.get_text(" ", strip=True) or str(a_tag.get("title") or "")
            ch_title = normalize_title(raw_title)
            chapters.append(ChapterRef(url=abs_url, title=ch_title))

        if not chapters:
            return None

        if self.toc_reverse:
            chapters.reverse()

        for idx, ch in enumerate(chapters, start=1):
            if ch.index is None:
                ch.index = idx

        book_title = self._extract_toc_title(soup)
        author = self._extract_toc_author(soup)
        cover_url = self._extract_toc_cover(soup, url)

        return BookInfo(
            title=book_title,
            chapters=chapters,
            author=author,
            language=self.language,
            source_url=url,
            cover_url=cover_url,
        )

    def _extract_toc_title(self, soup: BeautifulSoup) -> str:
        """Lấy tên truyện trên trang TOC theo thứ tự ưu tiên."""
        if self.toc_title_selector:
            el = soup.select_one(self.toc_title_selector)
            if el is not None:
                text = normalize_title(strip_site_suffix(el.get_text(" ", strip=True)))
                if text:
                    return text

        og = soup.find("meta", property="og:title")
        if og and og.get("content"):
            text = normalize_title(strip_site_suffix(str(og["content"]).strip()))
            if text:
                return text

        title_tag = soup.find("title")
        if title_tag:
            from gogetnovel.web.start import extract_story_title

            extracted = extract_story_title(title_tag.get_text(" ", strip=True))
            if extracted:
                return normalize_title(extracted)

        return "Unknown Novel"

    def _extract_toc_author(self, soup: BeautifulSoup) -> str | None:
        """Lấy tên tác giả trên trang TOC."""
        if self.toc_author_selector:
            el = soup.select_one(self.toc_author_selector)
            if el is not None:
                text = normalize_title(el.get_text(" ", strip=True))
                if text:
                    return text

        meta_author = soup.find("meta", attrs={"name": "author"})
        if meta_author and meta_author.get("content"):
            text = normalize_title(str(meta_author["content"]).strip())
            if text:
                return text

        return None

    def _extract_toc_cover(self, soup: BeautifulSoup, base_url: str) -> str | None:
        """Lấy URL ảnh bìa trên trang TOC."""
        if not self.toc_cover_selector:
            return None

        el = soup.select_one(self.toc_cover_selector)
        if el is None:
            return None

        if el.name == "img":
            return resolve_image_url(el, base_url)
        if el.get("content"):
            return urljoin(base_url, str(el["content"]).strip())
        if el.get("href"):
            return urljoin(base_url, str(el["href"]).strip())
        img_child = el.find("img")
        if img_child is not None:
            return resolve_image_url(img_child, base_url)
        return None

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        """Phân tích HTML trang chương bằng prepare_soup + MarkdownFormatter + cleaner của Core."""
        if not html or not html.strip():
            return ChapterData(
                title="",
                body_markdown="",
                url=url,
                extra={"empty_html": True},
            )

        soup = prepare_soup(
            html,
            remove_selectors=list(self.remove_selectors),
            content_selector=self.content_selector,
            title_selector=self.title_selector,
            next_selector=self.next_selector,
        )

        is_index = (not self.is_chapter_url(url)) and (detect_page_type(soup, url) == "index")

        raw_md: str = ""
        images: list[ImageRef] = []
        content_method: str = "none"

        if self.content_selector:
            el = soup.select_one(self.content_selector)
            if el is not None:
                raw_md, images = MarkdownFormatter(self.formatting_rules).format(el, base_url=url)
                content_method = f"selector:{self.content_selector}"
        else:
            extracted_md, method, extracted_imgs, _ = extract_content(
                soup,
                url,
                profile={"formatting_rules": self.formatting_rules} if self.formatting_rules is not None else None,
                source="web",
            )
            raw_md = extracted_md or ""
            images = extracted_imgs
            content_method = method or "none"

        title, title_method = extract_title(soup, url, {"title_selector": self.title_selector})

        body_md = ""
        cleaned_before_strip: str | None = None
        if raw_md and raw_md.strip():
            cleaned = clean_extracted_content(raw_md)
            cleaned_before_strip = cleaned
            stripped = strip_nav_edges(cleaned)
            body_md = stripped if (stripped and len(stripped.strip()) >= 100) else cleaned
            if title:
                body_md = strip_duplicate_title_header(body_md, title)

        next_url, nav_method = find_next_url(
            soup,
            url,
            {"next_selector": self.next_selector, "nav_type": self.nav_type},
            allow_slug_increment=self.allow_slug_increment,
        )

        return ChapterData(
            title=title or "",
            body_markdown=body_md,
            url=url,
            next_url=next_url,
            images=images,
            is_index_page=is_index,
            extra={
                "title_method": title_method,
                "nav_method": nav_method,
                "content_method": content_method,
                "cleaned_before_strip": cleaned_before_strip,
            },
        )


__all__ = [
    "DeclarativeAdapter",
    "Fetcher",
    "PoolFetcher",
    "SiteAdapter",
]
