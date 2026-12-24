"""novelfire.net.py — SiteAdapter cho NovelFire (novelfire.net)."""
from __future__ import annotations

import asyncio
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup

from gogetnovel.extract.title import normalize_title
from gogetnovel.models import BookInfo, ChapterRef
from gogetnovel.net.http import HttpError
from gogetnovel.sites.base import DeclarativeAdapter, Fetcher


def _norm_compare_url(url: str) -> str:
    """Chuẩn hóa URL bỏ fragment và dấu gạch chéo cuối để so sánh."""
    return urldefrag(url.strip()).url.rstrip("/")


class NovelFireAdapter(DeclarativeAdapter):
    """Adapter cho trang NovelFire (hỗ trợ cả /book/<slug> và /book/<slug>/chapters)."""

    domains = ("novelfire.net",)
    language = "en"
    requires_playwright = False
    chapter_url_pattern = r"/book/[^/]+/chapter-"
    allow_slug_increment = False

    toc_title_selector = "h1.novel-title, #chapter-list-page h1"
    toc_author_selector = ".author a.property-item"
    toc_cover_selector = "figure.cover img, figure.novel-cover img"
    toc_chapter_selector = "ul.chapter-list li a"

    content_selector = "div#content"
    title_selector = ".titles h1 .chapter-title"
    next_selector = "a.nextchap[href]:not(.isDisabled):not([href^='javascript'])"
    nav_type = "rel_next"
    remove_selectors = (
        ".chapternav",
        ".box-notice",
        ".report-container",
        ".control-action",
        "#chapter-login-reminder",
        "#chapter-login-backdrop",
        "#restore-scroll-btn",
        ".cmt",
    )

    def _extract_overview_meta(
        self,
        html: str,
        toc_url: str,
    ) -> tuple[str | None, str | None, str | None, str]:
        """Trích xuất metadata và URL /chapters từ trang giới thiệu /book/<slug>."""
        soup = BeautifulSoup(html, "html.parser")
        title = self._extract_toc_title(soup)
        author = self._extract_toc_author(soup)
        cover_url = self._extract_toc_cover(soup, toc_url)

        chapters_link = soup.select_one("a.chapter-latest-container[href]")
        if chapters_link is not None and chapters_link.get("href"):
            chapters_url = urldefrag(urljoin(toc_url, str(chapters_link["href"]).strip())).url
        else:
            chapters_url = toc_url.rstrip("/") + "/chapters"

        return (None if title == "Unknown Novel" else title), author, cover_url, chapters_url

    def parse_toc(self, html: str, url: str) -> BookInfo | None:
        """Phân tích HTML trang /chapters thành BookInfo; trả None nếu là trang overview chưa có list."""
        if not html or not html.strip():
            return None

        soup = BeautifulSoup(html, "html.parser")
        chapters: list[ChapterRef] = []
        seen_urls: set[str] = set()

        for a_tag in soup.select("ul.chapter-list li a[href]"):
            raw_href = str(a_tag.get("href") or "").strip()
            if not raw_href or raw_href.startswith("#") or raw_href.lower().startswith("javascript:"):
                continue
            abs_url = urldefrag(urljoin(url, raw_href)).url
            if not abs_url or abs_url in seen_urls or not self.is_chapter_url(abs_url):
                continue
            seen_urls.add(abs_url)

            title_el = a_tag.select_one("strong.chapter-title")
            raw_title = (
                title_el.get_text(" ", strip=True)
                if title_el is not None
                else (a_tag.get_text(" ", strip=True) or str(a_tag.get("title") or ""))
            )
            ch_title = normalize_title(raw_title)
            chapters.append(ChapterRef(url=abs_url, title=ch_title, index=len(chapters) + 1))

        if not chapters:
            return None

        return BookInfo(
            title=self._extract_toc_title(soup),
            chapters=chapters,
            author=self._extract_toc_author(soup),
            language=self.language,
            source_url=url,
            cover_url=self._extract_toc_cover(soup, url),
        )

    async def fetch_toc(
        self,
        url: str,
        fetcher: Fetcher,
        *,
        referer: str | None = None,
    ) -> BookInfo | None:
        """Tải TOC NovelFire; nếu /book/<slug> chưa có ul.chapter-list thì lấy tiếp từ /chapters."""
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

        try:
            book = await asyncio.to_thread(self.parse_toc, html, toc_url)
            if book is not None and book.chapters:
                return book

            title, author, cover_url, chapters_url = await asyncio.to_thread(
                self._extract_overview_meta,
                html,
                toc_url,
            )
            if _norm_compare_url(chapters_url) == _norm_compare_url(toc_url):
                return None

            ch_status, ch_html = await fetcher.get_html(
                chapters_url,
                referer=toc_url,
                use_playwright=self.requires_playwright,
            )
            if ch_status >= 400:
                raise HttpError(f"HTTP {ch_status} fetching TOC chapters: {chapters_url}")

            chapters_book = await asyncio.to_thread(self.parse_toc, ch_html, chapters_url)
            if chapters_book is None:
                return None

            if title:
                chapters_book.title = title
            if author:
                chapters_book.author = author
            if cover_url:
                chapters_book.cover_url = cover_url
            chapters_book.source_url = toc_url
            return chapters_book
        except asyncio.CancelledError:
            raise
