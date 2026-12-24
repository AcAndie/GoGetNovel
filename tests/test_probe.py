"""Unit tests 100% offline cho net/browser.py (fetch_with_xhr) và tầng gogetnovel.probe."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from gogetnovel.models import ChapterData
from gogetnovel.net.browser import PlaywrightPool
from gogetnovel.net.http import RateLimitedError
from gogetnovel.probe import (
    compress_dom_to_skeleton,
    detect_block_reason,
    probe_site,
    verify_adapter,
)
from gogetnovel.sites.base import DeclarativeAdapter, SiteAdapter
from gogetnovel.sites.registry import _default_registry, register_adapter

# ── Helpers & Fake Pools ──────────────────────────────────────────────────────

def _prose(prefix: str, repeat: int = 8) -> str:
    return " ".join(
        f"<p>{prefix} sentence {i} with enough rich storytelling words and natural prose flow.</p>"
        for i in range(1, repeat + 1)
    )


def _toc_html(base: str = "https://safe.example") -> str:
    synopsis = (
        "An epic fantasy adventure across ancient kingdoms, forgotten ruins, "
        "and perilous seas where a young traveler uncovers lost magic and allies."
    )
    return f"""
    <html>
      <head><title>Safe Novel | Royal Road</title></head>
      <body>
        <h1 class="book-title">Safe Novel</h1>
        <span class="book-author">Author X</span>
        <div class="synopsis">{synopsis} {synopsis} {synopsis} {synopsis}</div>
        <ul class="toc-list">
          <li><a href="{base}/novel/1/chapter-1">Chapter 1: Dawn</a></li>
          <li><a href="{base}/novel/1/chapter-2">Chapter 2: Dusk</a></li>
        </ul>
      </body>
    </html>
    """


def _chap_html(title: str, body_prefix: str, next_href: str | None = None, *, extra_html: str = "") -> str:
    next_link = f'<a class="next-btn" href="{next_href}">Next</a>' if next_href else ""
    return f"""
    <html>
      <head>
        <title>{title} | Royal Road</title>
        <style>.wm-hidden {{ display: none; }}</style>
      </head>
      <body>
        <h1 class="ch-title">{title}</h1>
        <div class="ch-body">
          <span class="wm-hidden">Hidden watermark</span>
          {_prose(body_prefix, repeat=10)}
          {extra_html}
        </div>
        {next_link}
      </body>
    </html>
    """


class _MockCurlPool:
    def __init__(self, responses: dict[str, tuple[int, str] | Exception]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str | None]] = []

    async def fetch(self, url: str, referer: str | None = None) -> tuple[int, str]:
        self.calls.append((url, referer))
        item = self.responses[url]
        if isinstance(item, Exception):
            raise item
        return item


class _MockPwPool:
    def __init__(self, responses: dict[str, tuple[int, str, list[dict[str, Any]]]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str | None]] = []

    async def fetch_with_xhr(
        self,
        url: str,
        timeout: float = 60.0,
        referer: str | None = None,
        *,
        max_snippet_chars: int = 2048,
        max_entries: int = 30,
    ) -> tuple[int, str, list[dict[str, Any]]]:
        self.calls.append((url, referer))
        status, html, xhrs = self.responses[url]
        trimmed = [
            {
                **x,
                "body_snippet": str(x.get("body_snippet") or "")[:max_snippet_chars],
                "truncated": len(str(x.get("body_snippet") or "")) > max_snippet_chars,
            }
            for x in xhrs[:max_entries]
        ]
        return status, html, trimmed


# ── Tests: PlaywrightPool.fetch_with_xhr ──────────────────────────────────────

async def test_playwright_fetch_with_xhr_captures_and_truncates_json() -> None:
    pool = PlaywrightPool(max_concurrency=1)
    handlers: dict[str, Any] = {}

    def _on(event: str, cb: Any) -> None:
        handlers[event] = cb

    long_json = json.dumps({"chapters": ["x" * 3000]})
    xhr_resp = MagicMock()
    xhr_resp.url = "https://spa.example/api/chapters"
    xhr_resp.status = 200
    xhr_resp.headers = {"content-type": "application/json"}
    xhr_resp.request = MagicMock(resource_type="fetch", method="GET")
    xhr_resp.text = AsyncMock(return_value=long_json)

    img_resp = MagicMock()
    img_resp.url = "https://spa.example/cover.png"
    img_resp.status = 200
    img_resp.headers = {"content-type": "image/png"}
    img_resp.request = MagicMock(resource_type="image", method="GET")
    img_resp.text = AsyncMock(return_value="binary")

    fake_page = MagicMock()
    fake_page.on = _on
    fake_page.set_extra_http_headers = AsyncMock()
    fake_page.wait_for_timeout = AsyncMock()
    fake_page.content = AsyncMock(return_value="<html><body>SPA loaded</body></html>")
    fake_page.close = AsyncMock()

    async def _goto(url: str, **kwargs: Any) -> Any:
        handlers["response"](img_resp)
        handlers["response"](xhr_resp)
        return MagicMock(status=200)

    fake_page.goto = AsyncMock(side_effect=_goto)
    fake_browser = MagicMock()
    fake_browser.new_page = AsyncMock(return_value=fake_page)
    fake_browser.close = AsyncMock()
    pool._browser = fake_browser

    status, html, xhrs = await pool.fetch_with_xhr("https://spa.example/book/1")
    assert status == 200
    assert "SPA loaded" in html
    assert len(xhrs) == 1
    assert xhrs[0]["url"] == "https://spa.example/api/chapters"
    assert len(xhrs[0]["body_snippet"]) == 2048
    assert xhrs[0]["truncated"] is True
    fake_page.close.assert_awaited_once()
    await pool.close()


# ── Tests: Skeleton & Block Detection ─────────────────────────────────────────

def test_compress_dom_to_skeleton_collapses_and_caps() -> None:
    items = "".join(f"<li><a href='/ch/{i}'>Chapter {i}</a></li>" for i in range(1, 25))
    html = f"<html><head><script>bad()</script></head><body><ul class='toc'>{items}</ul></body></html>"
    skel = compress_dom_to_skeleton(html, max_chars=2500)
    assert "<script" not in skel
    assert "skeleton-collapsed" in skel
    assert len(skel) <= 2500


def test_detect_block_reason_avoids_false_positive_on_normal_chapter() -> None:
    # Trang truyện dài hợp lệ có chuỗi g-recaptcha ở form bình luận -> KHÔNG coi là bị chặn
    normal = _chap_html(
        "Chapter 1",
        "Normal prose",
        extra_html='<div class="g-recaptcha">comment captcha</div>',
    )
    assert detect_block_reason(200, normal) is None
    assert detect_block_reason(429, "") == "rate_limited"
    assert detect_block_reason(200, '<div class="cf-turnstile">Verify</div>') == "captcha_or_turnstile"
    assert detect_block_reason(403, "Forbidden") == "http_403"


# ── Tests: probe_site (Cache-First, Curl-Before-PW, Delay, Referer, Fail-Fast) ─

async def test_probe_site_cache_first_and_curl_before_playwright(tmp_path: Path) -> None:
    toc_url = "https://safe.example/novel/1"
    ch1_url = "https://safe.example/novel/1/chapter-1"
    ch2_url = "https://safe.example/novel/1/chapter-2"

    curl_pool = _MockCurlPool({
        toc_url: (200, _toc_html()),
        ch1_url: (200, _chap_html("Chapter 1: Dawn", "First chapter", ch2_url)),
        ch2_url: (200, _chap_html("Chapter 2: Dusk", "Second chapter", None)),
    })
    pw_pool = _MockPwPool({})
    delays: list[float] = []

    async def fake_sleep(sec: float) -> None:
        delays.append(sec)

    res1 = await probe_site(
        toc_url,
        pool=curl_pool,
        pw_pool=pw_pool,
        probe_root=tmp_path,
        sleep_fn=fake_sleep,
    )
    assert res1["status"] == "ok"
    assert res1["cache_hit"] is False
    assert res1["fetch_mode"] == "curl"
    assert res1["network_requests"] == 3
    assert pw_pool.calls == []  # Curl thành công -> 0 gọi Playwright
    assert len(delays) == 2
    assert all(d >= 3.0 for d in delays)
    assert curl_pool.calls == [
        (toc_url, None),
        (ch1_url, toc_url),
        (ch2_url, ch1_url),
    ]

    probe_dir = Path(res1["probe_dir"])
    assert (probe_dir / "toc_raw.html").exists()
    assert (probe_dir / "toc_skeleton.html").exists()
    assert (probe_dir / "ch01_raw.html").exists()
    assert (probe_dir / "ch02_raw.html").exists()
    assert (probe_dir / "summary.json").exists()

    # Lần 2 gọi lại -> Cache-First: 0 request mạng
    res2 = await probe_site(
        toc_url,
        pool=curl_pool,
        pw_pool=pw_pool,
        probe_root=tmp_path,
        sleep_fn=fake_sleep,
    )
    assert res2["cache_hit"] is True
    assert res2["network_requests"] == 0
    assert len(curl_pool.calls) == 3

    # Truyền refresh=True -> mới tải lại
    res3 = await probe_site(
        toc_url,
        pool=curl_pool,
        pw_pool=pw_pool,
        refresh=True,
        probe_root=tmp_path,
        sleep_fn=fake_sleep,
    )
    assert res3["cache_hit"] is False
    assert len(curl_pool.calls) == 6


async def test_probe_site_falls_back_to_playwright_on_short_spa_and_saves_xhr(tmp_path: Path) -> None:
    url = "https://spa.example/novel/9/chapter-1"
    curl_pool = _MockCurlPool({
        url: (200, "<html><body><div id='app'>Loading...</div></body></html>"),
    })
    pw_pool = _MockPwPool({
        url: (
            200,
            _chap_html("Chapter 1: SPA", "Loaded via javascript"),
            [
                {
                    "url": "https://spa.example/api/ch/1",
                    "method": "GET",
                    "status": 200,
                    "content_type": "application/json",
                    "body_snippet": '{"text": "' + ("a" * 2500) + '"}',
                }
            ],
        )
    })

    async def fake_sleep(sec: float) -> None:
        return None

    res = await probe_site(
        url,
        pool=curl_pool,
        pw_pool=pw_pool,
        max_sample_chapters=1,
        probe_root=tmp_path,
        sleep_fn=fake_sleep,
    )
    assert res["status"] == "ok"
    assert res["fetch_mode"] == "playwright"
    assert res["requires_playwright"] is True
    assert len(pw_pool.calls) == 1

    xhr_file = Path(res["probe_dir"]) / "network_xhr.json"
    assert xhr_file.exists()
    xhrs = json.loads(xhr_file.read_text(encoding="utf-8"))
    assert len(xhrs[0]["body_snippet"]) == 2048
    assert xhrs[0]["truncated"] is True


async def test_probe_site_fail_fast_on_429_and_403_without_pw(tmp_path: Path) -> None:
    url_429 = "https://limit.example/book/1"
    pool_429 = _MockCurlPool({url_429: RateLimitedError(url_429)})
    pw_pool = _MockPwPool({})

    res_429 = await probe_site(url_429, pool=pool_429, pw_pool=pw_pool, probe_root=tmp_path)
    assert res_429["status"] == "blocked"
    assert res_429["reason"] == "rate_limited"
    assert res_429["network_requests"] == 1
    assert pw_pool.calls == []  # Tuyệt đối không fallback sang PW khi bị 429

    url_403 = "https://cf.example/book/1"
    pool_403 = _MockCurlPool({url_403: (403, "Forbidden")})
    res_403 = await probe_site(url_403, pool=pool_403, pw_pool=None, probe_root=tmp_path)
    assert res_403["status"] == "blocked"
    assert res_403["reason"] == "http_403"


# ── Tests: verify_adapter (Offline-First, C1-C5, Preview, Freeze, Live) ───────

@pytest.fixture
def _isolated_registry():
    snapshot = dict(_default_registry._adapters)
    yield
    _default_registry._adapters.clear()
    _default_registry._adapters.update(snapshot)


async def test_verify_adapter_offline_pass_preview_and_freeze(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    class _SafeSiteAdapter(DeclarativeAdapter):
        domains = ("safe-verify.example",)
        language = "en"
        toc_title_selector = "h1.book-title"
        toc_author_selector = ".book-author"
        toc_chapter_selector = "ul.toc-list li a"
        content_selector = "div.ch-body"
        title_selector = "h1.ch-title"
        next_selector = "a.next-btn"

    register_adapter(_SafeSiteAdapter)

    base = "https://safe-verify.example"
    toc_url = f"{base}/novel/1"
    ch1_url = f"{base}/novel/1/chapter-1"
    ch2_url = f"{base}/novel/1/chapter-2"

    curl_pool = _MockCurlPool({
        toc_url: (200, _toc_html(base)),
        ch1_url: (
            200,
            _chap_html(
                "Chapter 1: Dawn",
                "Dawn breaks softly",
                ch2_url,
                extra_html='<img src="/img/1.png" alt="Map" />',
            ),
        ),
        ch2_url: (200, _chap_html("Chapter 2: Dusk", "Dusk settles slowly", None)),
    })

    async def no_sleep(_: float) -> None:
        return None

    probe_root = tmp_path / "probe"
    fixtures_root = tmp_path / "fixtures"

    await probe_site(toc_url, pool=curl_pool, probe_root=probe_root, sleep_fn=no_sleep)
    call_count_after_probe = len(curl_pool.calls)

    # Mặc định verify offline = 0 request mạng
    v_res = await verify_adapter(
        "safe-verify.example",
        chapters=3,
        freeze=True,
        probe_root=probe_root,
        fixtures_root=fixtures_root,
    )
    assert v_res["mode"] == "offline"
    assert v_res["status"] == "ok"
    assert v_res["passed"] is True
    assert v_res["network_requests"] == 0
    assert len(curl_pool.calls) == call_count_after_probe
    assert all(v_res["checks"][cid]["passed"] for cid in ("C1", "C2", "C3", "C4", "C5"))

    assert len(v_res["preview_files"]) == 2
    p1_text = Path(v_res["preview_files"][0]).read_text(encoding="utf-8")
    assert "story_name: 'Safe Novel'" in p1_text
    assert "author: 'Author X'" in p1_text
    assert "Hidden watermark" not in p1_text
    assert "https://safe-verify.example/img/1.png" in p1_text

    frozen_dir = Path(v_res["frozen_dir"])
    assert (frozen_dir / "toc.html").exists()
    assert (frozen_dir / "ch01.html").exists()
    assert (frozen_dir / "ch02.html").exists()
    assert (frozen_dir / "meta.json").exists()


async def test_verify_adapter_catches_contract_failures_c1_c3_c4_c5(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    probe_root = tmp_path / "probe"

    # Thiếu adapter -> fail C1
    missing_res = await verify_adapter("missing-adapter.example", probe_root=probe_root)
    assert missing_res["passed"] is False
    assert missing_res["checks"]["C1"]["passed"] is False

    # Chuẩn bị cache có tiêu đề giống nhau, nội dung giống nhau & rò thẻ <script>
    class _BrokenAdapter(SiteAdapter):
        domains = ("broken-verify.example",)

        def parse_chapter(self, html: str, url: str) -> ChapterData:
            return ChapterData(
                title="Same Site Title",
                body_markdown="Short <script>alert(1)</script> body text." * 10,
                url=url,
                next_url="https://broken-verify.example/ch/2",
            )

    register_adapter(_BrokenAdapter)

    u1 = "https://broken-verify.example/chapter-1"
    u2 = "https://broken-verify.example/chapter-2"
    pool = _MockCurlPool({
        u1: (200, _chap_html("Same", "Same body", u2)),
        u2: (200, _chap_html("Same", "Same body", None)),
    })

    async def no_sleep(_: float) -> None:
        return None

    await probe_site(u1, pool=pool, probe_root=probe_root, sleep_fn=no_sleep)
    res = await verify_adapter("broken-verify.example", probe_root=probe_root)

    assert res["passed"] is False
    assert res["checks"]["C3"]["passed"] is False  # Rò <script>
    assert res["checks"]["C4"]["passed"] is False  # Tiêu đề lặp
    assert res["checks"]["C5"]["passed"] is False  # Trùng fingerprint


async def test_verify_adapter_live_mode_respects_delay_and_fail_fast(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    class _LiveAdapter(DeclarativeAdapter):
        domains = ("live-check.example",)
        content_selector = "div.ch-body"
        title_selector = "h1.ch-title"
        next_selector = "a.next-btn"

    register_adapter(_LiveAdapter)

    u1 = "https://live-check.example/chapter-1"
    u2 = "https://live-check.example/chapter-2"
    pool = _MockCurlPool({
        u1: (200, _chap_html("Chapter 1: One", "First live prose", u2)),
        u2: (200, _chap_html("Chapter 2: Two", "Second live prose", None)),
    })
    delays: list[float] = []

    async def fake_sleep(sec: float) -> None:
        delays.append(sec)

    res = await verify_adapter(
        u1,
        chapters=2,
        live=True,
        pool=pool,
        probe_root=tmp_path,
        sleep_fn=fake_sleep,
    )
    assert res["mode"] == "live"
    assert res["status"] == "ok"
    assert res["passed"] is True
    assert res["network_requests"] == 2
    assert len(delays) == 1 and delays[0] >= 3.0

    # Gặp 429 trong chế độ live -> Fail-Fast blocked ngay
    pool_429 = _MockCurlPool({u1: (429, "")})
    blocked_res = await verify_adapter(
        u1,
        chapters=2,
        live=True,
        pool=pool_429,
        probe_root=tmp_path,
        sleep_fn=fake_sleep,
    )
    assert blocked_res["status"] == "blocked"
    assert blocked_res["passed"] is False
    assert blocked_res["reason"] == "rate_limited"
