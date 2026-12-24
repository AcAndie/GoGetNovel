"""webnovel.com.py — SiteAdapter cho WebNovel (webnovel.com / m.webnovel.com)."""
from __future__ import annotations

from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup

from gogetnovel.extract.title import normalize_title
from gogetnovel.models import BookInfo, ChapterRef
from gogetnovel.sites.base import DeclarativeAdapter


class WebnovelAdapter(DeclarativeAdapter):
    """Adapter cho trang tiểu thuyết WebNovel (TOC nhúng + lọc UI/comment/anno)."""

    domains = ("webnovel.com", "m.webnovel.com")
    language = "en"
    requires_playwright = False
    chapter_url_pattern = r"/book/[^/]+/\d+"
    allow_slug_increment = False

    toc_title_selector = ".det-info h1"
    toc_author_selector = ".det-info address a"
    toc_cover_selector = ".det-info .g_thumb img"
    toc_chapter_selector = "ol.content-list li a[href*='/book/']"

    content_selector = "div.cha-words"
    title_selector = ".cha-tit h1, .cha-tit h3"
    next_selector = "a.j_next_chapter, a.cha-next"
    nav_type = "rel_next"
    remove_selectors = (
        ".cha-hd",
        ".cha-header",
        ".cha-foot",
        ".cha-page-ft",
        ".cha-info",
        ".cha-bts",
        ".cha-loader",
        ".cha-modal",
        ".user-links-wrap",
        ".j_bottom_comment_area",
        ".j_bottom_comments",
        ".j_bottom",
        ".j_chapter_end",
        ".j_power_rank_wrap",
        ".j_trigger_power_modal",
        ".j_unlock_batch_modal",
        ".j_unlock_batch_gear_wrap",
        ".para-comment",
        ".para-comment_num",
        ".j_para_comment_count",
        ".j_open_para_comment",
        ".g_ad",
        "anno > sup",
        "div.j_quote",
    )

    def parse_toc(self, html: str, url: str) -> BookInfo | None:
        """Phân tích TOC WebNovel, giữ tiêu đề sạch từ <strong> và volume nếu có."""
        if not html or not html.strip():
            return None

        soup = BeautifulSoup(html, "html.parser")
        chapters: list[ChapterRef] = []
        seen_urls: set[str] = set()

        for a_tag in soup.select(self.toc_chapter_selector or "ol.content-list li a[href*='/book/']"):
            raw_href = str(a_tag.get("href") or "").strip()
            if not raw_href or raw_href.startswith("#") or raw_href.lower().startswith("javascript:"):
                continue
            abs_url = urldefrag(urljoin(url, raw_href)).url
            if not abs_url or abs_url in seen_urls or not self.is_chapter_url(abs_url):
                continue
            seen_urls.add(abs_url)

            strong_el = a_tag.select_one("strong")
            raw_title = (
                strong_el.get_text(" ", strip=True)
                if strong_el is not None
                else (a_tag.get_text(" ", strip=True) or str(a_tag.get("title") or ""))
            )
            num_el = a_tag.select_one("i._num")
            num_text = num_el.get_text(" ", strip=True) if num_el is not None else ""
            ch_title = normalize_title(raw_title)
            if num_text.isdigit() and ch_title and not ch_title.lower().startswith(("chapter", "prologue")):
                ch_title = f"Chapter {num_text}: {ch_title}"

            vol_parent = a_tag.find_parent(class_="volume-item")
            vol_heading = vol_parent.find(["h4", "h3"]) if vol_parent is not None else None
            volume = vol_heading.get_text(" ", strip=True) if vol_heading is not None else None

            chapters.append(
                ChapterRef(
                    url=abs_url,
                    title=ch_title,
                    index=len(chapters) + 1,
                    volume=volume or None,
                )
            )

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
