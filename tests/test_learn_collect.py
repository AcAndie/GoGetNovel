"""tests/test_learn_collect.py — Kiểm thử offline luồng thu thập mẫu collect_site_bundle."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gogetnovel.learn.collect import collect_site_bundle


class FakePool:
    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    async def fetch(self, url: str, timeout: float | None = None, referer: str | None = None) -> tuple[int, str]:
        self.calls.append(url)
        return self.pages.get(url, (404, "<html><body>Not found</body></html>"))


async def _noop_sleep(_: float) -> None:
    return None


def _chapter_html(num: int, next_url: str | None = None, next_cls: str = "btn-next") -> str:
    prose = (
        f"Chapter {num} opens across the misty valley where ancient runes flicker beneath silver moonlight. "
        * 6
    )
    next_link = f'<a class="{next_cls}" href="{next_url}">Next</a>' if next_url else ""
    return f"""<!DOCTYPE html>
<html>
<head><title>Chapter {num}: Trial {num} | Test Novel</title></head>
<body>
  <header><nav><a href="/">Home</a></nav></header>
  <h1 class="ch-title">Chapter {num}: Trial {num}</h1>
  <div class="novel-body">
    <p>{prose}</p>
    <p>Second paragraph continuing the expedition through silent stone corridors in chapter {num}.</p>
    <p>Read more chapters free on TestSite daily.</p>
  </div>
  <div class="nav-wrap">{next_link}</div>
  <footer>Copyright TestSite</footer>
</body>
</html>"""


@pytest.mark.asyncio
async def test_collect_site_bundle_ready_five_samples(tmp_path: Path) -> None:
    """Thu thập đủ 5 chương mẫu -> status='ready', lưu HTML thô, meta.json và bundle.json."""
    pages = {}
    for i in range(1, 6):
        u = f"https://www.example.com/novel/story/chapter-{i}"
        nxt = f"https://www.example.com/novel/story/chapter-{i + 1}" if i < 5 else None
        pages[u] = (200, _chapter_html(i, nxt))

    pool = FakePool(pages)
    bundle = await collect_site_bundle(
        "https://www.example.com/novel/story/chapter-1",
        pool=pool,
        samples=5,
        cache_root=tmp_path,
        sleep_fn=_noop_sleep,
    )

    assert bundle["status"] == "ready"
    assert bundle["domain"] == "example.com"
    assert bundle["sample_count"] == 5
    assert bundle["requires_playwright"] is False
    assert len(bundle["skeletons"]) == 2
    assert bundle["candidates"]["best_guess"]["content_selector"] is not None
    assert "Read more chapters free on TestSite daily." in bundle["repeated_lines"]

    cache_dir = Path(bundle["cache_dir"])
    assert (cache_dir / "bundle.json").exists()
    assert (cache_dir / "meta.json").exists()
    for i in range(1, 6):
        assert (cache_dir / "samples" / f"{i:02d}.html").exists()


@pytest.mark.asyncio
async def test_collect_needs_chapter1_then_resume_with_chapter1_url(tmp_path: Path) -> None:
    """Trang mục lục mơ hồ -> trả về status='needs_chapter1' kèm index_links, sau đó chạy lại với --chapter1-url."""
    index_url = "https://novelhub.org/fiction/item-99"
    ch1_url = "https://novelhub.org/fiction/item-99/part-one"
    ch2_url = "https://novelhub.org/fiction/item-99/part-two"
    ch3_url = "https://novelhub.org/fiction/item-99/part-three"

    index_html = """<!DOCTYPE html>
    <html>
    <head><title>Mystery Tale</title></head>
    <body>
      <h1>Mystery Tale</h1>
      <div class="synopsis"><p>A short synopsis without standard chapter keywords.</p></div>
      <div class="toc">
        <a href="/fiction/item-99/part-one">Begin the Journey</a>
        <a href="/fiction/item-99/part-two">Second Part</a>
      </div>
    </body>
    </html>"""

    pages = {
        index_url: (200, index_html),
        ch1_url: (200, _chapter_html(1, ch2_url)),
        ch2_url: (200, _chapter_html(2, ch3_url)),
        ch3_url: (200, _chapter_html(3, None)),
    }
    pool = FakePool(pages)

    # Lần 1: chưa rõ chương 1
    first = await collect_site_bundle(
        index_url,
        pool=pool,
        samples=3,
        cache_root=tmp_path,
        sleep_fn=_noop_sleep,
    )
    assert first["status"] == "needs_chapter1"
    assert len(first["index_links"]) >= 2
    assert any(link["href"] == ch1_url for link in first["index_links"])
    assert Path(first["index_html_file"]).exists()

    # Lần 2: AI chọn ch1_url truyền vào chapter1_url
    second = await collect_site_bundle(
        index_url,
        pool=pool,
        samples=3,
        chapter1_url=ch1_url,
        cache_root=tmp_path,
        sleep_fn=_noop_sleep,
    )
    assert second["status"] == "ready"
    assert second["start_url"] == ch1_url
    assert second["sample_count"] == 3


@pytest.mark.asyncio
async def test_collect_partial_samples_and_retry_with_next_selector(tmp_path: Path) -> None:
    """Khi link Next dùng chữ lạ -> partial_samples, truyền next_selector -> đi tiếp đủ 3 mẫu."""
    pages = {}
    for i in range(1, 4):
        u = f"https://weirdsite.net/read/story/page-{i}"
        nxt = f"https://weirdsite.net/read/story/page-{i + 1}" if i < 3 else None
        nxt_tag = f'<a class="go-fwd" href="{nxt}">Proceed Onward</a>' if nxt else ""
        prose = f"Page {i} has rich narrative sentences filling out the scene cleanly. " * 6
        pages[u] = (
            200,
            f"<html><head><title>Part {i}</title></head><body><h1>Part {i}</h1>"
            f'<div class="story-text"><p>{prose}</p><p>More story text here.</p></div>'
            f"{nxt_tag}</body></html>",
        )

    pool = FakePool(pages)

    partial = await collect_site_bundle(
        "https://weirdsite.net/read/story/page-1",
        pool=pool,
        samples=3,
        cache_root=tmp_path,
        sleep_fn=_noop_sleep,
    )
    assert partial["status"] == "partial_samples"
    assert partial["sample_count"] == 1

    ready = await collect_site_bundle(
        "https://weirdsite.net/read/story/page-1",
        pool=pool,
        samples=3,
        next_selector="a.go-fwd",
        cache_root=tmp_path,
        sleep_fn=_noop_sleep,
    )
    assert ready["status"] == "ready"
    assert ready["sample_count"] == 3
    saved_bundle = json.loads((Path(ready["cache_dir"]) / "bundle.json").read_text(encoding="utf-8"))
    assert saved_bundle["suggested_profile"]["next_selector"] == "a.go-fwd"


@pytest.mark.asyncio
async def test_collect_detects_js_heavy_playwright(tmp_path: Path) -> None:
    """Phát hiện trang JS-heavy khi Playwright có text dài gấp >1.5x và chênh >500 ký tự so với curl."""
    urls = [f"https://jssite.io/book/ch-{i}" for i in range(1, 4)]

    curl_pages = {
        urls[0]: (200, "<html><body><div id='app'>Loading chapter...</div>" + " " * 250 + "</body></html>"),
    }
    pw_pages = {
        urls[i]: (200, _chapter_html(i + 1, urls[i + 1] if i < 2 else None))
        for i in range(3)
    }

    bundle = await collect_site_bundle(
        urls[0],
        pool=FakePool(curl_pages),
        pw_pool=FakePool(pw_pages),
        samples=3,
        cache_root=tmp_path,
        sleep_fn=_noop_sleep,
    )

    assert bundle["status"] == "ready"
    assert bundle["requires_playwright"] is True
    assert bundle["suggested_profile"]["requires_playwright"] is True
