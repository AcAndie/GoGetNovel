"""tests/test_images.py — Unit test cho package gogetnovel.images."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gogetnovel.images import (
    WebImageFetcher,
    apply_image_stage,
    detect_image_extension,
)
from gogetnovel.models import ImageRef, RunConfig


class MockSessionPool:
    """Mock DomainSessionPool cho WebImageFetcher."""

    def __init__(self, responses: dict[str, tuple[int, bytes, str | None]]) -> None:
        self.responses = responses

    async def fetch_bytes(
        self, url: str, timeout: int = 30
    ) -> tuple[int, bytes, str | None]:
        if url in self.responses:
            return self.responses[url]
        return 404, b"", None


def test_detect_image_extension() -> None:
    assert detect_image_extension("image/png", b"") == ".png"
    assert detect_image_extension("image/jpeg; charset=utf-8", b"") == ".jpg"
    assert detect_image_extension("image/webp", b"") == ".webp"
    assert detect_image_extension("image/gif", b"") == ".gif"

    assert detect_image_extension(None, b"\xff\xd8\xff\xe0") == ".jpg"
    assert detect_image_extension(None, b"\x89PNG\r\n\x1a\n") == ".png"
    assert detect_image_extension(None, b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ".webp"
    assert detect_image_extension(None, b"GIF89a\x01\x00") == ".gif"

    assert detect_image_extension(None, b"unknown binary data") == ".jpg"


@pytest.mark.asyncio
async def test_web_image_fetcher(tmp_path: Path) -> None:
    png_data = b"\x89PNG\r\n\x1a\n" + b"fake png data"
    oversize_data = b"x" * (6 * 1024 * 1024)

    pool = MockSessionPool({
        "https://site.org/ok.png": (200, png_data, "image/png"),
        "https://site.org/fail_404.jpg": (404, b"", None),
        "https://site.org/oversize.jpg": (200, oversize_data, "image/jpeg"),
    })

    fetcher = WebImageFetcher(pool, chapter_index=1)
    refs = [
        ImageRef(original_url="https://site.org/ok.png", position_marker="IMG_PLACEHOLDER_0"),
        ImageRef(original_url="https://site.org/fail_404.jpg", position_marker="IMG_PLACEHOLDER_1"),
        ImageRef(original_url="https://site.org/oversize.jpg", position_marker="IMG_PLACEHOLDER_2"),
    ]

    res = await fetcher.fetch_batch(refs, tmp_path)
    assert res[0].local_path == "images/ch_0001_0.png"
    saved_file = tmp_path / "images" / "ch_0001_0.png"
    assert saved_file.exists()
    assert saved_file.read_bytes() == png_data
    assert res[1].local_path is None
    assert res[2].local_path is None


@pytest.mark.asyncio
async def test_apply_image_stage_obsidian_mode(tmp_path: Path) -> None:
    content = (
        "Paragraph 1\n\n"
        "![Image 1](IMG_PLACEHOLDER_0)\n\n"
        "Paragraph 2\n\n"
        "![Image 2](IMG_PLACEHOLDER_1)"
    )

    refs = [
        ImageRef(
            original_url="https://site.org/img1.png",
            alt_text="Image 1",
            position_marker="IMG_PLACEHOLDER_0",
        ),
        ImageRef(
            original_url="https://site.org/img2_failed.png",
            alt_text="Image 2",
            position_marker="IMG_PLACEHOLDER_1",
        ),
    ]

    class FakeStrategy:
        async def fetch_batch(self, batch_refs: list[ImageRef], out: Any) -> list[ImageRef]:
            batch_refs[0].local_path = "images/ch_0001_0.png"
            batch_refs[1].local_path = None
            return batch_refs

    cfg = RunConfig(output_mode="obsidian", download_images=True)
    res = await apply_image_stage(
        content,
        refs,
        strategy=FakeStrategy(),  # type: ignore[arg-type]
        run_config=cfg,
        out_dir=tmp_path,
        chapter_num=1,
    )

    assert "![Image 1](images/ch_0001_0.png)" in res
    assert "![Image 2](https://site.org/img2_failed.png)" in res


@pytest.mark.asyncio
async def test_apply_image_stage_translate_mode(tmp_path: Path) -> None:
    content = (
        "Paragraph 1\n\n"
        "![Illustration](IMG_PLACEHOLDER_0)\n\n"
        "Paragraph 2"
    )
    refs = [
        ImageRef(
            original_url="https://site.org/img.png",
            alt_text="Illustration",
            position_marker="IMG_PLACEHOLDER_0",
        )
    ]

    cfg = RunConfig(output_mode="translate", download_images=False, image_placeholder=True)
    res = await apply_image_stage(content, refs, strategy=None, run_config=cfg, out_dir=tmp_path, chapter_num=1)

    assert "[IMAGE: Illustration]" in res
    assert "IMG_PLACEHOLDER_0" not in res


@pytest.mark.asyncio
async def test_apply_image_stage_raw_mode(tmp_path: Path) -> None:
    content = (
        "Paragraph 1\n\n"
        "![Illustration](IMG_PLACEHOLDER_0)\n\n"
        "Paragraph 2"
    )
    refs = [
        ImageRef(
            original_url="https://site.org/img.png",
            alt_text="Illustration",
            position_marker="IMG_PLACEHOLDER_0",
        )
    ]

    cfg = RunConfig(output_mode="raw", download_images=False, image_placeholder=False)
    res = await apply_image_stage(content, refs, strategy=None, run_config=cfg, out_dir=tmp_path, chapter_num=1)

    assert "[IMAGE:" not in res
    assert "Illustration" not in res
    assert "IMG_PLACEHOLDER_0" not in res
    assert "Paragraph 1\n\n\n\nParagraph 2" in res or "Paragraph 1\n\n" in res
