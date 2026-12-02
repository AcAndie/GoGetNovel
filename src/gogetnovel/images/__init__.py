"""gogetnovel.images — Quản lý và xử lý tải hình ảnh minh họa cho tiểu thuyết web."""
from __future__ import annotations

from gogetnovel.images.base import ImageFetchStrategy, detect_image_extension
from gogetnovel.images.stage import apply_image_stage
from gogetnovel.images.web import WebImageFetcher

__all__ = [
    "ImageFetchStrategy",
    "WebImageFetcher",
    "apply_image_stage",
    "detect_image_extension",
]
