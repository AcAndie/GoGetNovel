"""Lọc DOM, định dạng Markdown, làm sạch nội dung và lọc quảng cáo."""
from __future__ import annotations

from gogetnovel.html.cleaner import (
    clean_extracted_content,
    strip_duplicate_title_header,
    strip_nav_edges,
)
from gogetnovel.html.filter import (
    KNOWN_NOISE_SELECTORS,
    prepare_soup,
)
from gogetnovel.html.formatter import (
    MarkdownFormatter,
    extract_plain_text,
    resolve_image_url,
)

__all__ = [
    "KNOWN_NOISE_SELECTORS",
    "MarkdownFormatter",
    "clean_extracted_content",
    "extract_plain_text",
    "prepare_soup",
    "resolve_image_url",
    "strip_duplicate_title_header",
    "strip_nav_edges",
]
