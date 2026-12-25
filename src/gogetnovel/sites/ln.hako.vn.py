"""ln.hako.vn.py — SiteAdapter cho Cổng Light Novel (ln.hako.vn / docln.net)."""
from __future__ import annotations

from gogetnovel.sites.base import DeclarativeAdapter


class LnHakoAdapter(DeclarativeAdapter):
    """Adapter cho hệ thống Cổng Light Novel (ln.hako.vn, docln.net)."""

    domains = ("ln.hako.vn", "docln.net", "docln.sbs")
    language = "vi"
    requires_playwright = True
    chapter_url_pattern = r"/truyen/[^/]+/c\d+"
    allow_slug_increment = False

    toc_title_selector = ".series-name a"
    toc_author_selector = ".info-item a[href*='/tac-gia/']"
    toc_cover_selector = ".series-cover .img-in-ratio"
    toc_volume_selector = "section.volume-list"
    toc_volume_title_selector = ".sect-title"
    toc_chapter_selector = "ul.list-chapters.at-series div.chapter-name a"

    content_selector = "div#chapter-content"
    title_selector = ".title-top h4.title-item"
    next_selector = "section.rd-basic_icon a:has(i.fa-forward)"
    remove_selectors = (
        "#chapter-c-protected",
        "a:has(img[src*='chapter-banners'])",
    )
