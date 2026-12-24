"""fanfiction.net.py — SiteAdapter cho FanFiction.net (fanfiction.net / m.fanfiction.net)."""
from __future__ import annotations

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from gogetnovel.extract.title import normalize_title
from gogetnovel.html.formatter import resolve_image_url
from gogetnovel.models import BookInfo, ChapterData, ChapterRef
from gogetnovel.sites.base import DeclarativeAdapter

_FFN_CHAP_URL_RE = re.compile(r"^(https?://[^/]+/s/\d+/)(\d+)(/.*)?$", re.IGNORECASE)
_FFN_STORY_ONLY_RE = re.compile(r"^https?://[^/]+/s/(\d+)/?$", re.IGNORECASE)
_FFN_OPT_PREFIX_RE = re.compile(r"^\d+\.\s+")


def _replace_ffn_chapter_num(base_url: str, chap_num: str) -> str:
    """Thay số chương trong URL FanFiction.net giữ nguyên story_id và slug."""
    m = _FFN_CHAP_URL_RE.match(base_url.strip())
    if m:
        return f"{m.group(1)}{chap_num}{m.group(3) or ''}"
    if _FFN_STORY_ONLY_RE.match(base_url.strip()):
        return f"{base_url.rstrip('/')}/{chap_num}"
    return urljoin(base_url, str(chap_num))


def _clean_ffn_option_title(raw_text: str) -> str:
    """Loại bỏ tiền tố '12. ' khỏi option trên select#chap_select nếu phần sau đủ dài."""
    cleaned = normalize_title(raw_text)
    if not cleaned:
        return ""
    stripped = _FFN_OPT_PREFIX_RE.sub("", cleaned).strip()
    return stripped if len(stripped) >= 3 else cleaned


class FanFictionAdapter(DeclarativeAdapter):
    """Adapter cho trang FanFiction.net (dùng lxml cho thẻ <option> không đóng)."""

    domains = ("fanfiction.net", "m.fanfiction.net")
    language = "en"
    requires_playwright = False
    chapter_url_pattern = r"/s/\d+/\d+"
    allow_slug_increment = False

    content_selector = "div#storytext"
    nav_type = "fanfic"
    remove_selectors = (
        "#review",
        "#review_success",
        "#story_actions",
        "#follow_area",
        "#p_footer",
        ".zmenu",
        "#top",
    )

    def to_toc_url(self, url: str) -> str | None:
        """Lấy TOC từ URL chương 1 hoặc URL gốc /s/<id>; bỏ qua TOC nếu bắt đầu từ chương > 1."""
        m = _FFN_CHAP_URL_RE.match(url.strip())
        if m:
            return url if m.group(2) == "1" else None
        if _FFN_STORY_ONLY_RE.match(url.strip()):
            return url
        return None

    def parse_toc(self, html: str, url: str) -> BookInfo | None:
        """Phân tích TOC từ dropdown #chap_select và metadata #profile_top bằng lxml."""
        if not html or not html.strip():
            return None

        soup = BeautifulSoup(html, "lxml")

        title_el = soup.select_one("#profile_top b.xcontrast_txt")
        book_title = (
            normalize_title(title_el.get_text(" ", strip=True))
            if title_el is not None
            else ""
        ) or self._extract_toc_title(soup)

        author_el = soup.select_one("#profile_top a[href^='/u/']")
        author = (
            normalize_title(author_el.get_text(" ", strip=True))
            if author_el is not None
            else self._extract_toc_author(soup)
        )

        cover_el = soup.select_one("#profile_top img.cimage")
        cover_url = resolve_image_url(cover_el, url) if cover_el is not None else None

        chapters: list[ChapterRef] = []
        seen_urls: set[str] = set()
        select = soup.select_one("select#chap_select")
        if select is not None:
            for opt in select.find_all("option"):
                val = str(opt.get("value") or "").strip()
                if not val.isdigit():
                    continue
                abs_url = _replace_ffn_chapter_num(url, val)
                if abs_url in seen_urls:
                    continue
                seen_urls.add(abs_url)
                ch_title = _clean_ffn_option_title(opt.get_text(" ", strip=True)) or f"Chapter {val}"
                chapters.append(ChapterRef(url=abs_url, title=ch_title, index=len(chapters) + 1))

        if not chapters:
            if soup.select_one("div#storytext") is not None:
                chapters.append(ChapterRef(url=url, title=book_title, index=1))
            else:
                return None

        return BookInfo(
            title=book_title,
            chapters=chapters,
            author=author or None,
            language=self.language,
            source_url=url,
            cover_url=cover_url,
        )

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        """Bóc tách nội dung từ #storytext và chuẩn hóa title + next_url từ #chap_select."""
        data = super().parse_chapter(html, url)
        if not html or not html.strip():
            return data

        soup = BeautifulSoup(html, "lxml")
        select = soup.select_one("select#chap_select")
        if select is None:
            return data

        options = [opt for opt in select.find_all("option") if str(opt.get("value") or "").strip().isdigit()]
        if not options:
            return data

        m = _FFN_CHAP_URL_RE.match(url.strip())
        cur_num = m.group(2) if m else None
        current_idx: int | None = None
        for idx, opt in enumerate(options):
            if opt.has_attr("selected"):
                current_idx = idx
                break
        if current_idx is None and cur_num is not None:
            for idx, opt in enumerate(options):
                if str(opt.get("value") or "").strip() == cur_num:
                    current_idx = idx
                    break

        if current_idx is not None:
            clean_title = _clean_ffn_option_title(options[current_idx].get_text(" ", strip=True))
            if clean_title:
                data.title = clean_title
            if current_idx + 1 < len(options):
                next_val = str(options[current_idx + 1].get("value") or "").strip()
                data.next_url = _replace_ffn_chapter_num(url, next_val)
            else:
                data.next_url = None

        return data
