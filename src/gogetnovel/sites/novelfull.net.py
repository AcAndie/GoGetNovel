"""novelfull.net.py — SiteAdapter cho NovelFull (novelfull.net)."""
from __future__ import annotations

from gogetnovel.sites.base import DeclarativeAdapter


class NovelFullAdapter(DeclarativeAdapter):
    """Adapter cho trang tiểu thuyết tiếng Anh NovelFull."""

    domains = ("novelfull.net",)
    language = "en"
    requires_playwright = False
    chapter_url_pattern = r"^https?://[^/]+/(?!genre/|author/|latest-release|hot-novel|completed-novel)[^/]+/[^/]+\.html$"
    allow_slug_increment = False

    toc_title_selector = ".m-desc h1.tit"
    toc_author_selector = ".m-imgtxt .txt a[href*='/author/']"
    toc_cover_selector = ".m-imgtxt .pic img"
    toc_chapter_selector = "ul#idData li a"

    content_selector = "div#chapter-content"
    title_selector = ".top h1.chapter .chapter-heading-text, .top h1.chapter"
    next_selector = "li.reader-next-item:not(.is-disabled) a[href]:not([href^='javascript'])"
    remove_selectors = (
        ".fwn-slot-host",
        ".pubadx-slot",
        ".fwn-restore-position",
        ".reader-settings-panel",
        ".ul-list7-top",
        ".ul-list7-bottom",
        ".comments-widget",
    )
