"""tests/test_learn_test_save.py — Kiểm thử offline test_draft_profile, run_live_test và save_verified_profile."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gogetnovel.learn.collect import collect_site_bundle
from gogetnovel.learn.test_runner import (
    load_draft_profile,
    run_live_test,
    save_verified_profile,
    test_draft_profile,
)
from gogetnovel.storage import ProfileStore


class FakePool:
    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages = pages

    async def fetch(self, url: str, timeout: float | None = None, referer: str | None = None) -> tuple[int, str]:
        return self.pages.get(url, (404, "<html><body>404</body></html>"))


async def _noop_sleep(_: float) -> None:
    return None


def _build_site_pages(count: int = 4) -> dict[str, tuple[int, str]]:
    pages: dict[str, tuple[int, str]] = {}
    for i in range(1, count + 1):
        u = f"https://www.novelsite.test/book/10/chapter-{i}"
        nxt = f"https://www.novelsite.test/book/10/chapter-{i + 1}" if i < count else None
        nxt_html = f'<a class="next-btn" href="{nxt}">Next Chapter</a>' if nxt else ""
        prose = (
            f"Paragraph one of chapter {i}: Elena stepped into the clockwork spire as bronze gears groaned overhead. "
            * 4
        )
        pages[u] = (
            200,
            f"""<!DOCTYPE html>
<html>
<head><title>Chapter {i}: Gearwork {i} | Clockwork Novel</title></head>
<body>
  <div class="outer-shell">
    <header><nav><a href="/">Home</a></nav></header>
    <h1 class="chap-heading">Chapter {i}: Gearwork {i}</h1>
    <div class="prose-box">
      <p>{prose}</p>
      <p>Second paragraph of chapter {i} describing the glowing arcane dial in detail.</p>
      <p class="promo-line">Follow our social media for bonus chapters!</p>
    </div>
    <div class="j_bottom_comment_area"><p>User comment {i}</p></div>
    {nxt_html}
    <footer>Footer links</footer>
  </div>
</body>
</html>""",
        )
    return pages


@pytest.mark.asyncio
async def test_draft_refine_preview_and_save_flow(tmp_path: Path) -> None:
    """Chu trình chuẩn: collect -> draft xấu trượt V2 -> sửa draft đạt V1–V6 + preview sạch -> save."""
    cache_root = tmp_path / "learn_cache"
    pages = _build_site_pages(4)
    pool = FakePool(pages)

    bundle = await collect_site_bundle(
        "https://www.novelsite.test/book/10/chapter-1",
        pool=pool,
        samples=4,
        cache_root=cache_root,
        sleep_fn=_noop_sleep,
    )
    assert bundle["status"] == "ready"
    domain = bundle["domain"]
    draft_path = Path(bundle["draft_path"])

    # 1. Draft xấu dùng outer wrapper chứa .j_bottom_comment_area -> phải TRƯỢT V2 và không được save
    bad_draft = {
        "domain": domain,
        "content_selector": "div.outer-shell",
        "title_selector": "h1.chap-heading",
        "next_selector": "a.next-btn",
        "nav_type": "selector",
    }
    draft_path.write_text(json.dumps(bad_draft), encoding="utf-8")

    bad_report = test_draft_profile(domain, draft_path, cache_root=cache_root, preview_count=1)
    assert bad_report["passed"] is False
    assert bad_report["rules"]["V2"]["passed"] is False

    profile_store = ProfileStore(tmp_path / "site_profiles.json")
    blocked_save = await save_verified_profile(
        domain,
        draft_path,
        profile_store=profile_store,
        cache_root=cache_root,
    )
    assert blocked_save["saved"] is False
    assert await profile_store.get(domain) is None

    # 2. Draft chuẩn dùng div.prose-box + remove .promo-line -> ĐẠT V1–V6, preview sạch, save thành công
    good_draft = {
        "domain": domain,
        "content_selector": "div.prose-box",
        "title_selector": "h1.chap-heading",
        "next_selector": "a.next-btn",
        "nav_type": "selector",
        "remove_selectors": [".promo-line"],
        "confidence": 0.95,
    }
    draft_path.write_text(json.dumps(good_draft), encoding="utf-8")

    good_report = test_draft_profile(domain, draft_path, cache_root=cache_root, preview_count=2)
    assert good_report["passed"] is True
    for rid in ("V1", "V2", "V3", "V4", "V5", "V6"):
        assert good_report["rules"][rid]["passed"] is True
    assert len(good_report["previews"]) == 2

    p1 = Path(good_report["previews"][0]["preview_file"])
    assert p1.exists()
    p1_text = p1.read_text(encoding="utf-8")
    assert "Elena stepped into the clockwork spire" in p1_text
    assert "Follow our social media" not in p1_text
    assert "User comment" not in p1_text

    saved_res = await save_verified_profile(
        domain,
        draft_path,
        profile_store=profile_store,
        cache_root=cache_root,
        clean_cache=True,
    )
    assert saved_res["saved"] is True
    stored = await profile_store.get(domain)
    assert stored is not None
    assert stored.content_selector == "div.prose-box"
    assert stored.profile_version == 3
    assert not Path(bundle["cache_dir"]).exists()


@pytest.mark.asyncio
async def test_run_live_test_isolated_from_vault_and_progress(tmp_path: Path) -> None:
    """run_live_test chỉ ghi vào cache_dir/live_test và tôn trọng giới hạn chapters."""
    pages = _build_site_pages(4)
    pool = FakePool(pages)
    cache_dir = tmp_path / "learn_cache" / "novelsite.test"
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(
        json.dumps({
            "domain": "novelsite.test",
            "content_selector": "div.prose-box",
            "title_selector": "h1.chap-heading",
            "next_selector": "a.next-btn",
            "nav_type": "selector",
            "remove_selectors": [".promo-line"],
        }),
        encoding="utf-8",
    )
    profile = load_draft_profile("novelsite.test", draft_path)

    live_res = await run_live_test(
        "https://www.novelsite.test/book/10/chapter-1",
        profile,
        chapters=2,
        pool=pool,
        cache_dir=cache_dir,
        sleep_fn=_noop_sleep,
    )

    assert live_res["chapters_written"] == 2
    assert len(live_res["files"]) == 2
    assert str(cache_dir / "live_test") in live_res["output_dir"]
    assert (cache_dir / "live_test" / "progress").exists()
