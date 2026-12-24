"""tests/test_extra_sites.py — Kiểm thử 100% offline cho 4 SiteAdapters mở rộng."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gogetnovel.models import RunConfig
from gogetnovel.sites.registry import get_adapter, list_adapters
from gogetnovel.storage import ProgressStore, resolve_story_output_dir
from gogetnovel.web.session import ScrapeSession
from gogetnovel.web.start import ClassificationStore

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


class _FakeFetcher:
    """Fake Fetcher giả lập tải HTML theo URL (100% offline) cho unit test fetch_toc."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = {u.rstrip("/"): html for u, html in pages.items()}
        self.calls: list[str] = []

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        self.calls.append(url)
        key = url.split("#", 1)[0].rstrip("/")
        html = self.pages.get(key)
        if html is None:
            return 404, ""
        return 200, html

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        return 404, {}

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        return 404, b"", None


# ── 1. Registry Discovery ─────────────────────────────────────────────────────

def test_extra_adapters_discovered_in_registry() -> None:
    """SiteRegistry phải tự phát hiện đủ 4 adapter mới với thuộc tính đúng."""
    by_domain: dict[str, dict[str, Any]] = {}
    for item in list_adapters():
        for dom in item["domains"]:
            by_domain[dom] = item

    expected = {
        "novelfull.net": True,
        "fanfiction.net": True,
        "novelfire.net": True,
        "wuxiaworld.com": False,
    }
    for domain, expect_toc in expected.items():
        assert domain in by_domain
        assert by_domain[domain]["language"] == "en"
        assert by_domain[domain]["requires_playwright"] is False
        assert by_domain[domain]["supports_toc"] is expect_toc


# ── 2. Inline Pure-Sync & Fetcher Unit Tests ──────────────────────────────────

def test_novelfull_adapter_pure_sync() -> None:
    adapter = get_adapter("novelfull.net")

    assert adapter.is_chapter_url("https://novelfull.net/supreme-magus/chapter-1-prologue.html") is True
    assert adapter.is_chapter_url("https://novelfull.net/supreme-magus.html") is False
    assert adapter.is_chapter_url("https://novelfull.net/author/Legion20") is False

    toc_html = """
    <html><body>
      <div class="m-info">
        <div class="m-imgtxt">
          <div class="pic"><img src="/uploads/cover.jpg" /></div>
          <div class="txt"><div class="item"><div class="right"><a href="/author/Legion20">Legion20</a></div></div></div>
        </div>
        <div class="m-desc"><h1 class="tit">Supreme Magus</h1></div>
      </div>
      <div id="latest-chapter"><ul class="ul-list5">
        <li><a href="/supreme-magus/chapter-999.html">Chapter 999</a></li>
      </ul></div>
      <div id="list-chapter"><ul class="ul-list5" id="idData">
        <li><a href="/supreme-magus/chapter-1-prologue.html"><span class="chapter-text">Chapter 1 Prologue</span></a></li>
        <li><a href="/supreme-magus/chapter-2-awakening.html"><span class="chapter-text">Chapter 2 Awakening</span></a></li>
      </ul></div>
    </body></html>
    """
    book = adapter.parse_toc(toc_html, "https://novelfull.net/supreme-magus.html")
    assert book is not None
    assert book.title == "Supreme Magus"
    assert book.author == "Legion20"
    assert [c.url for c in book.chapters] == [
        "https://novelfull.net/supreme-magus/chapter-1-prologue.html",
        "https://novelfull.net/supreme-magus/chapter-2-awakening.html",
    ]

    prose = " ".join(["Derek stared quietly across the dim laboratory bench."] * 10)
    ch_html = f"""
    <html><body>
      <div class="top"><h1 class="chapter"><span class="chapter-heading-text">Chapter 1 Prologue</span></h1></div>
      <div class="ul-list7 ul-list7-top"><ul>
        <li class="reader-next-item"><a href="/supreme-magus/chapter-2-awakening.html">Next Chapter</a></li>
      </ul></div>
      <div id="chapter-content">
        <div class="fwn-slot-host">Ad Banner Here</div>
        <p>{prose}</p>
      </div>
    </body></html>
    """
    ch = adapter.parse_chapter(ch_html, "https://novelfull.net/supreme-magus/chapter-1-prologue.html")
    assert ch.title == "Chapter 1 Prologue"
    assert ch.next_url == "https://novelfull.net/supreme-magus/chapter-2-awakening.html"
    assert "Derek stared quietly" in ch.body_markdown
    assert "Ad Banner Here" not in ch.body_markdown

    last_html = ch_html.replace(
        '<li class="reader-next-item"><a href="/supreme-magus/chapter-2-awakening.html">Next Chapter</a></li>',
        '<li class="reader-next-item is-disabled"><a class="is-disabled" href="javascript:;">Next Chapter</a></li>',
    )
    last_ch = adapter.parse_chapter(last_html, "https://novelfull.net/supreme-magus/chapter-2-awakening.html")
    assert last_ch.next_url is None


def test_fanfiction_adapter_pure_sync() -> None:
    adapter = get_adapter("fanfiction.net")

    assert adapter.is_chapter_url("https://www.fanfiction.net/s/14427661/1/Monster-No-I-m-a-Cultivator") is True
    assert adapter.to_toc_url("https://www.fanfiction.net/s/14427661/1/Monster-No-I-m-a-Cultivator") == (
        "https://www.fanfiction.net/s/14427661/1/Monster-No-I-m-a-Cultivator"
    )
    assert adapter.to_toc_url("https://www.fanfiction.net/s/14427661/50/Monster-No-I-m-a-Cultivator") is None

    prose = " ".join(["Ocean Song breathed deeply as the waves kissed the shore."] * 10)
    # Cố tình dùng thẻ <option> không đóng và 2 #chap_select giống HTML thật của FFN
    ffn_html = f"""
    <html><body>
      <div id="profile_top">
        <img class="cimage" src="/image/7392339/75/" />
        <b class="xcontrast_txt">Monster? No, I'm a Cultivator!</b>
        By: <a href="/u/15264908/AStoryForOne">AStoryForOne</a>
      </div>
      <select id="chap_select">
        <option selected value="1">1. Chapter 1
        <option value="2">2. Chapter 2
        <option value="3">3. Interlude 1
      </select>
      <div id="storytextp">
        <div id="storytext"><p>{prose}</p></div>
      </div>
      <select id="chap_select">
        <option selected value="1">1. Chapter 1
        <option value="2">2. Chapter 2
        <option value="3">3. Interlude 1
      </select>
      <div id="review">Leave a review</div>
    </body></html>
    """
    book = adapter.parse_toc(
        ffn_html,
        "https://www.fanfiction.net/s/14427661/1/Monster-No-I-m-a-Cultivator",
    )
    assert book is not None
    assert book.title == "Monster? No, I'm a Cultivator!"
    assert book.author == "AStoryForOne"
    assert [c.title for c in book.chapters] == ["Chapter 1", "Chapter 2", "Interlude 1"]
    assert book.chapters[1].url == "https://www.fanfiction.net/s/14427661/2/Monster-No-I-m-a-Cultivator"

    ch1 = adapter.parse_chapter(
        ffn_html,
        "https://www.fanfiction.net/s/14427661/1/Monster-No-I-m-a-Cultivator",
    )
    assert ch1.title == "Chapter 1"
    assert ch1.next_url == "https://www.fanfiction.net/s/14427661/2/Monster-No-I-m-a-Cultivator"
    assert "Ocean Song breathed" in ch1.body_markdown
    assert "Leave a review" not in ch1.body_markdown

    last_html = ffn_html.replace('<option selected value="1">', '<option value="1">').replace(
        '<option value="3">',
        '<option selected value="3">',
    )
    ch_last = adapter.parse_chapter(
        last_html,
        "https://www.fanfiction.net/s/14427661/3/Monster-No-I-m-a-Cultivator",
    )
    assert ch_last.title == "Interlude 1"
    assert ch_last.next_url is None


async def test_novelfire_adapter_pure_sync_and_fetch_toc() -> None:
    adapter = get_adapter("novelfire.net")

    assert adapter.is_chapter_url("https://novelfire.net/book/shadow-slave/chapter-1") is True
    assert adapter.is_chapter_url("https://novelfire.net/book/shadow-slave") is False

    overview_html = """
    <html><body>
      <header class="novel-header">
        <figure class="cover"><img src="/covers/ss.jpg" /></figure>
        <h1 class="novel-title">Shadow Slave</h1>
        <div class="author"><a class="property-item" href="/author/guiltythree">Guiltythree</a></div>
      </header>
      <nav class="content-nav">
        <a class="grdbtn chapter-latest-container" href="https://novelfire.net/book/shadow-slave/chapters">Chapters</a>
      </nav>
    </body></html>
    """
    chapters_html = """
    <html><body>
      <article id="chapter-list-page">
        <h1>Shadow Slave</h1>
        <ul class="chapter-list">
          <li><a href="/book/shadow-slave/chapter-1"><span class="chapter-no">1</span><strong class="chapter-title">Chapter 1 - 1: Nightmare Begins</strong><time class="chapter-update">4 years ago</time></a></li>
          <li><a href="/book/shadow-slave/chapter-2"><span class="chapter-no">2</span><strong class="chapter-title">Chapter 2 - 2: Slave Caravan</strong><time class="chapter-update">4 years ago</time></a></li>
        </ul>
      </article>
    </body></html>
    """
    assert adapter.parse_toc(overview_html, "https://novelfire.net/book/shadow-slave") is None

    parsed_ch_list = adapter.parse_toc(chapters_html, "https://novelfire.net/book/shadow-slave/chapters")
    assert parsed_ch_list is not None
    assert parsed_ch_list.chapters[0].title == "Chapter 1 - 1: Nightmare Begins"
    assert "4 years ago" not in parsed_ch_list.chapters[0].title

    fetcher = _FakeFetcher({
        "https://novelfire.net/book/shadow-slave": overview_html,
        "https://novelfire.net/book/shadow-slave/chapters": chapters_html,
    })
    fetched_book = await adapter.fetch_toc("https://novelfire.net/book/shadow-slave", fetcher)
    assert fetched_book is not None
    assert fetched_book.title == "Shadow Slave"
    assert fetched_book.author == "Guiltythree"
    assert len(fetched_book.chapters) == 2

    prose = " ".join(["Sunny stepped onto the dark stone platform under the pale moon."] * 10)
    ch_html = f"""
    <html><body>
      <div class="titles"><h1><a class="booktitle" href="/book/shadow-slave">Shadow Slave</a><span class="chapter-title">Chapter 1 - 1: Nightmare Begins</span></h1></div>
      <div class="chapternav"><a class="button nextchap" href="/book/shadow-slave/chapter-2" rel="next">Next</a></div>
      <div id="content"><p>{prose}</p></div>
      <div class="report-container"><p>Report errors</p></div>
    </body></html>
    """
    ch = adapter.parse_chapter(ch_html, "https://novelfire.net/book/shadow-slave/chapter-1")
    assert ch.title == "Chapter 1 - 1: Nightmare Begins"
    assert ch.next_url == "https://novelfire.net/book/shadow-slave/chapter-2"
    assert "Sunny stepped onto" in ch.body_markdown
    assert "Report errors" not in ch.body_markdown


def test_wuxiaworld_adapter_pure_sync() -> None:
    adapter = get_adapter("wuxiaworld.com")

    assert adapter.is_chapter_url("https://www.wuxiaworld.com/novel/perfect-world/pw-chapter-0") is True
    assert adapter.is_chapter_url("https://www.wuxiaworld.com/novel/perfect-world") is False

    prose = " ".join(["A gentle light glowed beside the ancient willow tree in Stone Village."] * 10)
    ch_html = f"""
    <html><body>
      <main id="app">
        <h4><span>PW Prologue</span></h4>
        <div class="chapter-content">
          <div class="fr-view prose">
            <p><span>Previous Chapter</span></p>
            <p>{prose}</p>
            <hr />
            <p><span>Previous Chapter</span></p>
          </div>
        </div>
        <section><a href="/novel/perfect-world/pw-chapter-1"><button>NEXT CHAPTER</button></a></section>
        <article><h1>Related Novels</h1></article>
      </main>
    </body></html>
    """
    ch = adapter.parse_chapter(ch_html, "https://www.wuxiaworld.com/novel/perfect-world/pw-chapter-0")
    assert ch.title == "PW Prologue"
    assert ch.next_url == "https://www.wuxiaworld.com/novel/perfect-world/pw-chapter-1"
    assert "Stone Village" in ch.body_markdown
    assert "Previous Chapter" not in ch.body_markdown
    assert not ch.body_markdown.rstrip().endswith("---")


# ── 3. Frozen-Fixture Offline End-to-End ScrapeSession Tests ──────────────────

@pytest.mark.parametrize(
    "domain",
    ["novelfull.net", "novelfire.net", "fanfiction.net", "wuxiaworld.com"],
)
async def test_extra_frozen_fixtures_end_to_end(
    domain: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kiểm chứng parser + ScrapeSession offline đầy đủ trên fixture đã freeze."""
    fixture_dir = FIXTURES_SITES_ROOT / domain
    meta_path = fixture_dir / "meta.json"
    if not meta_path.is_file():
        pytest.skip(f"Thiếu frozen fixture cho {domain}: {meta_path}")

    monkeypatch.setattr(
        "gogetnovel.web.start.ClassificationStore",
        lambda: ClassificationStore(tmp_path / "url_classifications.json"),
    )

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    adapter = get_adapter(domain)
    pages: dict[str, str] = {}

    toc_url = meta.get("toc_url")
    toc_file = meta.get("toc_file")
    if toc_url and toc_file:
        toc_html = (fixture_dir / toc_file).read_text(encoding="utf-8")
        book = adapter.parse_toc(toc_html, toc_url)
        assert book is not None
        assert book.title.strip()
        assert len(book.chapters) >= 2
        pages[toc_url] = toc_html
        start_url = toc_url
    else:
        start_url = meta["chapters"][0]["url"]

    for ch_meta in meta["chapters"]:
        ch_url = ch_meta["url"]
        ch_html = (fixture_dir / ch_meta["file"]).read_text(encoding="utf-8")
        parsed = adapter.parse_chapter(ch_html, ch_url)
        assert len(parsed.title.strip()) >= 3
        assert len(parsed.body_markdown.strip()) >= 300
        pages[ch_url] = ch_html

    pool = _OfflineHtmlPool(pages)
    prog_store = ProgressStore(tmp_path / "progress")
    run_cfg = RunConfig.create_for_mode(
        "obsidian",
        output_dir=str(tmp_path / "vault"),
        download_images=False,
    )

    session = ScrapeSession(
        start_url=start_url,
        adapter=adapter,
        pool=pool,
        progress_store=prog_store,
        run_config=run_cfg,
        from_chapter=1 if (toc_url and toc_file) else None,
        to_chapter=2 if (toc_url and toc_file) else None,
        max_chapters=2,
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
        assert "language: 'en'" in text

    index_path = out_dir / "0000_Index.md"
    assert index_path.is_file()
    index_text = index_path.read_text(encoding="utf-8")
    for md_path in md_files:
        assert md_path.name in index_text
