"""web.py — Tải ảnh qua HTTP sử dụng DomainSessionPool và nhận diện phần mở rộng ảnh."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from gogetnovel.models import ImageRef

logger = logging.getLogger(__name__)

MAX_IMAGE_SIZE: int = 5 * 1024 * 1024  # 5MB trần an toàn
IMAGE_FETCH_CONCURRENCY: int = 5

# Bảng ánh xạ Content-Type sang đuôi mở rộng file
_CT_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
}


def detect_image_extension(content_type: str | None, magic_bytes: bytes) -> str:
    """Xác định đuôi file ảnh (.jpg, .png, .webp, .gif) từ Content-Type hoặc magic bytes."""
    if content_type:
        ct = content_type.lower().split(";")[0].strip()
        if ct in _CT_TO_EXT:
            return _CT_TO_EXT[ct]

    if magic_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if magic_bytes.startswith(b"\x89PNG"):
        return ".png"
    if magic_bytes.startswith(b"RIFF") and b"WEBP" in magic_bytes[:16]:
        return ".webp"
    if magic_bytes.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"

    return ".jpg"


class WebImageFetcher:
    """Tải ảnh trực tiếp từ Web qua DomainSessionPool."""

    def __init__(self, pool: Any, chapter_index: int) -> None:
        self.pool = pool
        self.chapter_index = chapter_index
        self._last_ct: dict[str, str | None] = {}

    async def fetch(self, ref: ImageRef) -> bytes | None:
        """Tải dữ liệu ảnh từ URL gốc."""
        try:
            status, data, ct = await self.pool.fetch_bytes(ref.original_url, timeout=30)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[WebImageFetcher] fetch failed %s: %s", ref.original_url, e)
            return None

        if status != 200:
            logger.debug("[WebImageFetcher] HTTP %d for %s", status, ref.original_url)
            return None

        if len(data) > MAX_IMAGE_SIZE:
            logger.warning(
                "[WebImageFetcher] oversize %d bytes (>%d) — skip %s",
                len(data),
                MAX_IMAGE_SIZE,
                ref.original_url,
            )
            return None

        self._last_ct[ref.original_url] = ct
        return data

    async def fetch_batch(
        self, refs: list[ImageRef], output_dir: str | Path
    ) -> list[ImageRef]:
        """Tải đồng thời danh sách ảnh với semaphore giới hạn kết nối."""
        out = Path(output_dir)
        images_dir = out / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        sem = asyncio.Semaphore(IMAGE_FETCH_CONCURRENCY)

        async def _one(idx: int, ref: ImageRef) -> None:
            async with sem:
                try:
                    data = await self.fetch(ref)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("[WebImageFetcher] _one failed: %s", e)
                    ref.local_path = None
                    return

                if data is None:
                    ref.local_path = None
                    return

                ref.local_path = self._save(idx, ref, data, out)

        await asyncio.gather(*(_one(i, r) for i, r in enumerate(refs)))
        return refs

    def _save(
        self, idx: int, ref: ImageRef, data: bytes, output_dir: Path
    ) -> str | None:
        """Ghi atomic dữ liệu ảnh vào output_dir/images/ch_NNNN_idx.ext."""
        ct = self._last_ct.get(ref.original_url)
        ext = detect_image_extension(ct, data[:16])
        filename = f"ch_{self.chapter_index:04d}_{idx}{ext}"
        rel_path = f"images/{filename}"
        abs_path = output_dir / "images" / filename
        tmp_path = abs_path.with_suffix(abs_path.suffix + ".tmp")

        try:
            tmp_path.write_bytes(data)
            os.replace(tmp_path, abs_path)
        except Exception as e:
            logger.warning("[WebImageFetcher] save failed %s: %s", abs_path, e)
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return None

        return rel_path


_COVER_EXTS: tuple[str, ...] = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def find_existing_cover(output_dir: str | Path) -> str | None:
    """Tìm ảnh bìa đã tải sẵn trong output_dir/images/cover.<ext> và trả đường dẫn tương đối."""
    images_dir = Path(output_dir) / "images"
    if not images_dir.is_dir():
        return None
    for ext in _COVER_EXTS:
        if (images_dir / f"cover{ext}").is_file():
            return f"images/cover{ext}"
    return None


async def download_cover_image(
    pool: Any,
    cover_url: str,
    output_dir: str | Path,
    *,
    referer: str | None = None,
) -> str | None:
    """Tải ảnh bìa từ cover_url về output_dir/images/cover.<ext> (idempotent nếu đã tồn tại)."""
    if not cover_url or not cover_url.strip():
        return None

    out = Path(output_dir)
    existing = find_existing_cover(out)
    if existing:
        return existing

    if pool is None or not hasattr(pool, "fetch_bytes"):
        return None

    try:
        try:
            status, data, ct = await pool.fetch_bytes(cover_url, timeout=30, referer=referer)
        except TypeError:
            status, data, ct = await pool.fetch_bytes(cover_url, timeout=30)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("[Cover] Tải ảnh bìa thất bại (%s): %s", cover_url, e)
        return None

    if status != 200 or not data or len(data) > MAX_IMAGE_SIZE:
        logger.debug("[Cover] Bỏ qua ảnh bìa %s (status=%s, size=%d)", cover_url, status, len(data or b""))
        return None

    ext = detect_image_extension(ct, data[:16])
    images_dir = out / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    filename = f"cover{ext}"
    abs_path = images_dir / filename
    tmp_path = abs_path.with_suffix(abs_path.suffix + ".tmp")

    def _write_cover() -> None:
        try:
            tmp_path.write_bytes(data)
            os.replace(tmp_path, abs_path)
        except BaseException:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    try:
        await asyncio.to_thread(_write_cover)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("[Cover] Lưu ảnh bìa thất bại (%s): %s", abs_path, e)
        return None

    return f"images/{filename}"
