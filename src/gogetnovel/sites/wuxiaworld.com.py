"""wuxiaworld.com.py — SiteAdapter cho Wuxiaworld (wuxiaworld.com)."""
from __future__ import annotations

import re

from gogetnovel.models import ChapterData
from gogetnovel.sites.base import DeclarativeAdapter

_EDGE_NAV_LINE_RE = re.compile(
    r"^(?:previous|next)\s+chapter$|^(?:-{3,}|\*{3,})$",
    re.IGNORECASE,
)


class WuxiaworldAdapter(DeclarativeAdapter):
    """Adapter cho trang Wuxiaworld (theo nút START READING -> NEXT CHAPTER)."""

    domains = ("wuxiaworld.com",)
    language = "en"
    requires_playwright = False
    supports_toc = False
    chapter_url_pattern = r"/novel/[^/]+/[^/]+$"
    allow_slug_increment = False

    content_selector = "div.fr-view.prose"
    title_selector = "main#app h4"
    next_selector = "main#app section a[href^='/novel/']:-soup-contains('NEXT CHAPTER')"
    remove_selectors = ("#header", "footer", ".swiper")

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        """Gọt sạch 'Previous/Next Chapter' và đường kẻ --- thừa ở mép đầu/cuối prose."""
        data = super().parse_chapter(html, url)
        if not data.body_markdown:
            return data

        blocks = [b for b in data.body_markdown.split("\n\n") if b.strip()]
        while blocks and _EDGE_NAV_LINE_RE.match(blocks[0].strip()):
            blocks.pop(0)
        while blocks and _EDGE_NAV_LINE_RE.match(blocks[-1].strip()):
            blocks.pop()

        data.body_markdown = "\n\n".join(blocks)
        return data
