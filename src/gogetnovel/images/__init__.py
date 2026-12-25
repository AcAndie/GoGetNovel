"""gogetnovel.images — Quản lý và xử lý tải hình ảnh minh họa cho tiểu thuyết web."""
from __future__ import annotations

from gogetnovel.images.stage import apply_image_stage
from gogetnovel.images.web import (
    WebImageFetcher,
    detect_image_extension,
    download_cover_image,
    find_existing_cover,
)

__all__ = [
    "WebImageFetcher",
    "apply_image_stage",
    "detect_image_extension",
    "download_cover_image",
    "find_existing_cover",
]
