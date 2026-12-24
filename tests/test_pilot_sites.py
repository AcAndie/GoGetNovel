"""tests/test_pilot_sites.py — Kiểm thử 100% offline cho 3 pilot SiteAdapters."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gogetnovel.models import RunConfig
from gogetnovel.sites.registry import get_adapter, list_adapters
from gogetnovel.storage import ProgressStore, resolve_story_output_dir
from gogetnovel.web.session import ScrapeSession

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_SITES_ROOT = PROJECT_ROOT / "tests" / "fixtures_local" / "sites"


async def _noop_sleep(_: float) -> None:
    return None


class _OfflineHtmlPool:
    """Fake pool phục vụ HTML từ map URL -> HTML (100% offline, không dùng mạng)."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = {u.rstrip("/"): html for u, html in pages.items()}
        self.requested_urls: list[str] = []

    async def fetch(
        self,
        url: str,
        timeout: float | None = None,
        referer: str | None = None,
    ) -> tuple[int, str]:
        self.requested_urls.append(url)
        key = url.split("#", 1)[0].rstrip("/")
        html = self.pages.get(key)
        if html is None:
            return 404, ""
        return 200, html

    async def close_all(self) -> None:
        return None


# ── 1. Registry Discovery ─────────────────────────────────────────────────────

def test_pilot_adapters_discovered_in_registry() -> None:
    """SiteRegistry phải tự phát hiện đủ 3 pilot adapters với supports_toc và language đúng."""
    by_domain: dict[str, dict[str, Any]] = {}
    for item in list_adapters():
        for dom in item["domains"]:
            by_domain[dom] = item

    assert "ln.hako.vn" in by_domain
    assert by_domain["ln.hako.vn"]["supports_toc"] is True
    assert by_domain["ln.hako.vn"]["language"] == "vi"
    assert by_domain["ln.hako.vn"]["requires_playwright"] is True

    assert "royalroad.com" in by_domain
    assert by_domain["royalroad.com"]["supports_toc"] is True
    assert by_domain["royalroad.com"]["language"] == "en"
    assert by_domain["royalroad.com"]["requires_playwright"] is False

    assert "webnovel.com" in by_domain
    assert by_domain["webnovel.com"]["supports_toc"] is True
    assert by_domain["webnovel.com"]["language"] == "en"
    assert by_domain["webnovel.com"]["requires_playwright"] is False


# ── 2. Inline Pure-Sync Unit Tests ────────────────────────────────────────────

def test_ln_hako_adapter_pure_sync() -> None:
    adapter = get_adapter("ln.hako.vn")

    assert adapter.is_chapter_url("https://ln.hako.vn/truyen/139-abc/c6767-chuong-1") is True
    assert adapter.is_chapter_url("https://ln.hako.vn/truyen/139-abc") is False
    assert adapter.to_toc_url("https://ln.hako.vn/truyen/139-abc") == "https://ln.hako.vn/truyen/139-abc"
    assert adapter.to_toc_url("https://ln.hako.vn/truyen/139-abc/c6767-chuong-1") is None

    toc_html = """
    <html><body>
      <span class="series-name"><a href="/truyen/139-abc">Truyện Thử Nghiệm</a></span>
      <ul class="list-chapters at-series">
        <li><div class="chapter-name"><a href="/truyen/139-abc/c100-mo-dau">Mở đầu</a></div></li>
        <li><div class="chapter-name"><a href="/truyen/139-abc/c101-chuong-1">Chương 1: Khởi đầu</a></div></li>
      </ul>
      <a href="https://ln.hako.vn/nhom-dich/2-chaika">Chaika</a>
    </body></html>
    """
    book = adapter.parse_toc(toc_html, "https://ln.hako.vn/truyen/139-abc")
    assert book is not None
    assert book.title == "Truyện Thử Nghiệm"
    assert book.language == "vi"
    assert [c.url for c in book.chapters] == [
        "https://ln.hako.vn/truyen/139-abc/c100-mo-dau",
        "https://ln.hako.vn/truyen/139-abc/c101-chuong-1",
    ]

    prose = " ".join(["Đây là nội dung chương truyện tiếng Việt được giải mã sạch sẽ."] * 10)
    ch_html = f"""
    <html><body>
      <div class="title-top"><h4 class="title-item">Mở đầu</h4></div>
      <div id="chapter-content">
        <p style="display: none">Mở đầu</p>
        <div id="chapter-c-protected">encrypted</div>
        <p>{prose}</p>
        <a href="/truyen/999" target="__blank">
          <img src="https://i2.hako.vip/ln/series/chapter-banners/999/ad.jpg" />
        </a>
      </div>
      <section class="rd-basic_icon">
        <a href="/truyen/139-abc/c101-chuong-1"><i class="fas fa-forward"></i></a>
      </section>
    </body></html>
    """
    ch = adapter.parse_chapter(ch_html, "https://ln.hako.vn/truyen/139-abc/c100-mo-dau")
    assert ch.title == "Mở đầu"
    assert ch.next_url == "https://ln.hako.vn/truyen/139-abc/c101-chuong-1"
    assert "nội dung chương truyện tiếng Việt" in ch.body_markdown
    assert "encrypted" not in ch.body_markdown
    assert "chapter-banners" not in ch.body_markdown
    assert ch.images == []


def test_royalroad_adapter_pure_sync() -> None:
    adapter = get_adapter("royalroad.com")

    assert adapter.is_chapter_url("https://www.royalroad.com/fiction/55418/story/chapter/1083016/ch-1") is True
    assert adapter.is_chapter_url("https://www.royalroad.com/fiction/55418/story") is False

    toc_html = """
    <html><body>
      <div class="fic-title">
        <h1>Stone Saga</h1>
        <h4><span>by</span> <a href="/profile/1">zechamp</a></h4>
      </div>
      <table id="chapters"><tbody>
        <tr class="chapter-row"><td><a href="/fiction/55418/story/chapter/101/ch-1">Chapter 1</a></td></tr>
        <tr class="chapter-row"><td><a href="/fiction/55418/story/chapter/205/ch-2">Chapter 2</a></td></tr>
      </tbody></table>
    </body></html>
    """
    book = adapter.parse_toc(toc_html, "https://www.royalroad.com/fiction/55418/story")
    assert book is not None
    assert book.title == "Stone Saga"
    assert book.author == "zechamp"
    assert len(book.chapters) == 2

    prose = " ".join(["The pebble rolled swiftly down the quiet mountainside."] * 10)
    ch_html = f"""
    <html>
      <head><style>.wmHidden {{ display: none; }}</style></head>
      <body>
        <div class="fic-header"><h1>Chapter 1</h1></div>
        <div class="nav-buttons"><a class="btn btn-primary" href="/fiction/55418/story/chapter/205/ch-2">Next Chapter</a></div>
        <div class="portlet solid author-note-portlet"><p>Support me on Patreon</p></div>
        <div class="chapter-inner chapter-content">
          <p>{prose}</p>
          <span class="wmHidden">Unapproved stolen copy</span>
        </div>
      </body>
    </html>
    """
    ch = adapter.parse_chapter(ch_html, "https://www.royalroad.com/fiction/55418/story/chapter/101/ch-1")
    assert ch.title == "Chapter 1"
    assert ch.next_url == "https://www.royalroad.com/fiction/55418/story/chapter/205/ch-2"
    assert "pebble rolled swiftly" in ch.body_markdown
    assert "Unapproved stolen copy" not in ch.body_markdown
    assert "Patreon" not in ch.body_markdown


def test_webnovel_adapter_pure_sync() -> None:
    adapter = get_adapter("webnovel.com")

    assert adapter.is_chapter_url("https://www.webnovel.com/book/30780541908206305/82625129275771249") is True
    assert adapter.is_chapter_url("https://www.webnovel.com/book/30780541908206305") is False

    toc_html = """
    <html><body>
      <div class="det-info">
        <h1>Zero Fate</h1>
        <address><a href="/profile/1">Abadom</a></address>
      </div>
      <div class="volume-item">
        <h4>Volume 1</h4>
        <ol class="content-list">
          <li><a href="/book/123/1001"><i class="_num">1</i><strong>Awakening</strong><small>2 years ago</small></a></li>
          <li><a href="/book/123/1002"><i class="_num">2</i><strong>Status</strong><small>1 year ago</small></a></li>
        </ol>
      </div>
    </body></html>
    """
    book = adapter.parse_toc(toc_html, "https://www.webnovel.com/book/123")
    assert book is not None
    assert book.title == "Zero Fate"
    assert book.author == "Abadom"
    assert book.chapters[0].title == "Chapter 1: Awakening"
    assert book.chapters[0].volume == "Volume 1"
    assert "years ago" not in book.chapters[0].title

    prose = " ".join(["Philip stepped carefully through the dimly lit corridor."] * 10)
    ch_html = f"""
    <html>
      <head><link rel="next" href="/book/123/1002" /></head>
      <body>
        <div class="cha-tit"><h1>Chapter 1: Awakening</h1></div>
        <div class="cha-content">
          <div class="cha-words">
            <p><anno><span>{prose}</span><sup>42</sup></anno></p>
            <div class="para-comment">Comment bubble</div>
          </div>
          <div class="j_power_rank_wrap">Vote Power Stone</div>
        </div>
      </body>
    </html>
    """
    ch = adapter.parse_chapter(ch_html, "https://www.webnovel.com/book/123/1001")
    assert ch.title == "Chapter 1: Awakening"
    assert ch.next_url == "https://www.webnovel.com/book/123/1002"
    assert "Philip stepped carefully" in ch.body_markdown
    assert "42" not in ch.body_markdown
    assert "Comment bubble" not in ch.body_markdown
    assert "Vote Power Stone" not in ch.body_markdown


# ── 3. Frozen-Fixture Offline End-to-End ScrapeSession Tests ──────────────────

@pytest.mark.parametrize(
    ("domain", "expect_author"),
    [
        ("ln.hako.vn", False),
        ("royalroad.com", True),
        ("webnovel.com", True),
    ],
)
async def test_pilot_frozen_fixtures_end_to_end(
    domain: str,
    expect_author: bool,
    tmp_path: Path,
) -> None:
    """Kiểm chứng parser + ScrapeSession offline đầy đủ trên fixture đã freeze (tạo 0000_Index.md & frontmatter)."""
    fixture_dir = FIXTURES_SITES_ROOT / domain
    meta_path = fixture_dir / "meta.json"
    if not meta_path.is_file():
        pytest.skip(f"Thiếu frozen fixture cho {domain}: {meta_path}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    toc_url = meta["toc_url"]
    toc_html = (fixture_dir / meta["toc_file"]).read_text(encoding="utf-8")

    adapter = get_adapter(domain)
    book = adapter.parse_toc(toc_html, toc_url)
    assert book is not None
    assert book.title.strip()
    assert len(book.chapters) >= 2
    assert len({c.url for c in book.chapters}) == len(book.chapters)

    pages: dict[str, str] = {toc_url: toc_html}
    frozen_ch_urls: list[str] = []
    for ch_meta in meta["chapters"]:
        ch_url = ch_meta["url"]
        ch_html = (fixture_dir / ch_meta["file"]).read_text(encoding="utf-8")
        parsed = adapter.parse_chapter(ch_html, ch_url)
        assert len(parsed.title.strip()) >= 3
        assert len(parsed.body_markdown.strip()) >= 300
        pages[ch_url] = ch_html
        frozen_ch_urls.append(ch_url)

    # Với fixture có chapter không nằm ở vị trí 1..2 trong TOC (vd ln.hako.vn c6767 & c6769),
    # giữ trọn parse_toc ở trên và chọn dải index tương ứng hoặc lọc HTML TOC cho session test 2 chương.
    first_two_toc_urls = [c.url for c in book.chapters[:2]]
    if set(frozen_ch_urls) == set(first_two_toc_urls):
        from_ch, to_ch = 1, 2
    else:
        ch_items_html = "\n".join(
            f'<li><div class="chapter-name"><a href="{u}">{m["title"]}</a></div></li>'
            for u, m in zip(frozen_ch_urls, meta["chapters"], strict=True)
        )
        pages[toc_url] = (
            f'<html><body><span class="series-name"><a href="{toc_url}">{book.title}</a></span>'
            f'<ul class="list-chapters at-series">{ch_items_html}</ul></body></html>'
        )
        from_ch, to_ch = 1, 2

    pool = _OfflineHtmlPool(pages)
    prog_store = ProgressStore(tmp_path / "progress")
    run_cfg = RunConfig.create_for_mode(
        "obsidian",
        output_dir=str(tmp_path / "vault"),
        download_images=False,
    )

    session = ScrapeSession(
        start_url=toc_url,
        adapter=adapter,
        pool=pool,
        progress_store=prog_store,
        run_config=run_cfg,
        from_chapter=from_ch,
        to_chapter=to_ch,
        sleep_fn=_noop_sleep,
    )
    state = await session.run()

    assert state.chapter_count == 2
    out_dir = resolve_story_output_dir(state, run_cfg.output_dir)
    md_files = sorted(p for p in out_dir.glob("*.md") if p.name != "0000_Index.md")
    assert len(md_files) == 2

    for md_path in md_files:
        text = md_path.read_text(encoding="utf-8")
        assert text.startswith("---\n")
        assert "story_name:" in text
        assert f"language: '{adapter.language}'" in text
        if expect_author:
            assert "author:" in text

    index_path = out_dir / "0000_Index.md"
    assert index_path.is_file()
    index_text = index_path.read_text(encoding="utf-8")
    assert book.title in index_text
    for md_path in md_files:
        assert md_path.name in index_text
