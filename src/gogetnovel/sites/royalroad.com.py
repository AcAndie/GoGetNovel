"""royalroad.com.py — SiteAdapter cho RoyalRoad (royalroad.com)."""
from __future__ import annotations

from gogetnovel.sites.base import DeclarativeAdapter


class RoyalRoadAdapter(DeclarativeAdapter):
    """Adapter cho trang tiểu thuyết tiếng Anh RoyalRoad."""

    domains = ("royalroad.com",)
    language = "en"
    chapter_url_pattern = r"/fiction/\d+/[^/]+/chapter/\d+"
    allow_slug_increment = False

    toc_title_selector = ".fic-title h1"
    toc_author_selector = ".fic-title h4 a"
    toc_cover_selector = ".cover-art-container img"
    toc_chapter_selector = "table#chapters tbody tr.chapter-row td:first-child a"

    content_selector = "div.chapter-inner.chapter-content"
    title_selector = ".fic-header h1"
    next_selector = "div.nav-buttons a.btn-primary:-soup-contains('Next')"
    remove_selectors = (
        ".author-note-portlet",
        ".portlet.blog-post",
        ".nav-buttons",
    )
    ads_keywords = (
        "royal road as an amazon associate earns from qualifying purchases",
        "reading the author's version there supports their work",
        "this is a copy of the author's chapter from royalroad",
    )
