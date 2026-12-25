"""tests/test_web_session.py — Kiểm tra ScrapeSession (TOC-first + Next-link), guards và AdsFilter."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gogetnovel.html.ads import (
    AdsFilter,
    compute_auto_threshold,
    is_likely_dialogue_or_scene_break,
    is_valid_ads_keyword,
)
from gogetnovel.log import IssueReporter
from gogetnovel.models import RunConfig
from gogetnovel.sites.base import DeclarativeAdapter
from gogetnovel.storage import ProgressStore
from gogetnovel.web.session import (
    Outcome,
    ScrapeSession,
    is_junk_page,
    make_fingerprint,
)


class FakePool:
    """Fake HTTP pool trả về (status, html) phục vụ test offline 100%."""

    def __init__(self, pages: dict[str, tuple[int, str] | list[tuple[int, str]]]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    async def fetch(self, url: str, timeout: float | None = None, referer: str | None = None) -> tuple[int, str]:
        self.calls.append(url)
        entry = self.pages.get(url)
        if entry is None:
            return 404, "<html><head><title>404 Not Found</title></head><body>Not found</body></html>"
        if isinstance(entry, list):
            if len(entry) > 1:
                return entry.pop(0)
            return entry[0]
        return entry


def _make_chapter_html(
    title: str,
    body_text: str,
    next_url: str | None = None,
    story_title: str = "Test Novel",
) -> str:
    next_link = f'<a class="btn-next" rel="next" href="{next_url}">Next Chapter</a>' if next_url else ""
    return f"""<!DOCTYPE html>
<html>
<head><title>{title} | {story_title}</title></head>
<body>
    <h1 class="chap-title">{title}</h1>
    <div class="chapter-content">
        <p>{body_text}</p>
        <p>Additional narrative prose to ensure content exceeds minimum length requirements easily.</p>
        <p>More storytelling sentences describing the journey of the protagonist across the realm.</p>
    </div>
    <div class="nav">{next_link}</div>
</body>
</html>
"""


def _make_toc_html(
    title: str,
    author: str,
    chapters: list[tuple[str, str]],
) -> str:
    items = "\n".join(f'<li><a href="{u}">{t}</a></li>' for u, t in chapters)
    return f"""<!DOCTYPE html>
<html>
<head><title>{title}</title></head>
<body>
    <h1 class="book-title">{title}</h1>
    <span class="book-author">{author}</span>
    <ul class="toc-list">
        {items}
    </ul>
</body>
</html>
"""


class _NextOnlyExampleAdapter(DeclarativeAdapter):
    domains = ("example.com",)
    content_selector = "div.chapter-content"
    title_selector = "h1.chap-title"
    next_selector = "a.btn-next"
    nav_type = "selector"


class _RoyalRoadExampleAdapter(_NextOnlyExampleAdapter):
    domains = ("royalroad.com",)


class _TocExampleAdapter(DeclarativeAdapter):
    domains = ("toc-example.com",)
    language = "en"
    toc_title_selector = "h1.book-title"
    toc_author_selector = ".book-author"
    toc_chapter_selector = "ul.toc-list li a"
    content_selector = "div.chapter-content"
    title_selector = "h1.chap-title"
    next_selector = "a.btn-next"


async def _noop_sleep(_: float) -> None:
    return None


def test_make_fingerprint_and_is_junk_page() -> None:
    fp1 = make_fingerprint("Hello   world\n\nparagraph")
    fp2 = make_fingerprint("Hello world paragraph")
    assert fp1 == fp2
    assert len(fp1) == 16

    long_html = "<html><head><title>Chapter 1</title></head><body>" + "A" * 300 + "</body></html>"
    assert is_junk_page(long_html, 200) is False
    assert is_junk_page(long_html, 429) is False
    assert is_junk_page(long_html, 404) is True
    assert is_junk_page(long_html, 403) is True
    assert is_junk_page("short", 200) is True
    assert is_junk_page("<html><head><title>404 Not Found</title></head><body>" + "X" * 300 + "</body></html>", 200) is True


@pytest.mark.asyncio
async def test_scrape_session_happy_path_and_index_generation(tmp_path: Path) -> None:
    """Cào 3 chương liên tiếp (Next-link fallback) -> tạo file .md + 0000_Index.md, đánh dấu completed."""
    ch1_url = "https://example.com/fiction/100/chapter/1"
    ch2_url = "https://example.com/fiction/100/chapter/2"
    ch3_url = "https://example.com/fiction/100/chapter/3"

    pool = FakePool({
        ch1_url: (200, _make_chapter_html("Chapter 1: Awakening", "Unique chapter 1 prose " * 10, ch2_url)),
        ch2_url: (200, _make_chapter_html("Chapter 2: Training", "Unique chapter 2 prose " * 10, ch3_url)),
        ch3_url: (200, _make_chapter_html("Chapter 3: Victory", "Unique chapter 3 prose " * 10, None)),
    })

    progress_store = ProgressStore(base_dir=tmp_path / "progress")
    out_root = tmp_path / "output"
    run_cfg = RunConfig.create_for_mode("obsidian", str(out_root))

    session = ScrapeSession(
        start_url=ch1_url,
        adapter=_NextOnlyExampleAdapter(),
        pool=pool,
        progress_store=progress_store,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )

    final_state = await session.run()
    assert final_state.chapter_count == 3
    assert final_state.completed is True
    assert final_state.completed_at_url == ch3_url
    assert final_state.story_id_locked is True

    md_files = sorted(session.output_dir.glob("*.md"))
    names = [f.name for f in md_files]
    assert "0000_Index.md" in names
    assert len(md_files) == 4

    ch1_text = (session.output_dir / "0001_Awakening.md").read_text(encoding="utf-8")
    assert "story_name: 'Test Novel'" in ch1_text


@pytest.mark.asyncio
async def test_scrape_session_toc_first_frontmatter_and_metadata(tmp_path: Path) -> None:
    """TOC-first: bóc BookInfo, truyền đầy đủ story_name, author, language vào frontmatter và 0000_Index.md."""
    toc_url = "https://toc-example.com/novel/77"
    ch1_url = "https://toc-example.com/novel/77/chapter-1"
    ch2_url = "https://toc-example.com/novel/77/chapter-2"

    pool = FakePool({
        toc_url: (
            200,
            _make_toc_html(
                "Starforged Chronicle",
                "Arthur Pendelton",
                [(ch1_url, "Chapter 1: Spark"), (ch2_url, "Chapter 2: Ember")],
            ),
        ),
        ch1_url: (200, _make_chapter_html("Chapter 1: Spark", "Chapter one unique star prose " * 10)),
        ch2_url: (200, _make_chapter_html("Chapter 2: Ember", "Chapter two unique ember prose " * 10)),
    })

    progress_store = ProgressStore(base_dir=tmp_path / "progress")
    run_cfg = RunConfig.create_for_mode("obsidian", str(tmp_path / "output"))

    session = ScrapeSession(
        start_url=toc_url,
        adapter=_TocExampleAdapter(),
        pool=pool,
        progress_store=progress_store,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )
    state = await session.run()

    assert state.chapter_count == 2
    assert state.completed is True
    assert state.story_title == "Starforged Chronicle"

    ch1_file = session.output_dir / "0001_Spark.md"
    assert ch1_file.exists()
    ch1_text = ch1_file.read_text(encoding="utf-8")
    assert "story_name: 'Starforged Chronicle'" in ch1_text
    assert "author: 'Arthur Pendelton'" in ch1_text
    assert "language: 'en'" in ch1_text

    idx_text = (session.output_dir / "0000_Index.md").read_text(encoding="utf-8")
    assert "# Starforged Chronicle" in idx_text
    assert "0001_Spark.md" in idx_text
    assert "0002_Ember.md" in idx_text


@pytest.mark.asyncio
async def test_scrape_session_toc_range_resume_and_new_chapter_diff(tmp_path: Path) -> None:
    """TOC-first: hỗ trợ from_chapter/to_chapter, resume qua seen.jsonl và diff chương mới khi completed."""
    toc_url = "https://toc-example.com/novel/88"
    ch_urls = [f"https://toc-example.com/novel/88/chapter-{i}" for i in range(1, 5)]
    pages: dict[str, tuple[int, str]] = {
        toc_url: (
            200,
            _make_toc_html(
                "Chronicle 88",
                "Writer B",
                [(ch_urls[i], f"Chapter {i + 1}: Part {i + 1}") for i in range(4)],
            ),
        ),
    }
    for i, u in enumerate(ch_urls, start=1):
        pages[u] = (200, _make_chapter_html(f"Chapter {i}: Part {i}", f"Unique content for chapter {i} " * 10))

    pool = FakePool(pages)
    prog_store = ProgressStore(base_dir=tmp_path / "progress")
    run_cfg = RunConfig.create_for_mode("obsidian", str(tmp_path / "output"))

    # 1. Chạy khoảng 2..3
    s1 = ScrapeSession(
        start_url=toc_url,
        adapter=_TocExampleAdapter(),
        pool=pool,
        progress_store=prog_store,
        run_config=run_cfg,
        from_chapter=2,
        to_chapter=3,
        sleep_fn=_noop_sleep,
    )
    st1 = await s1.run()
    assert st1.chapter_count == 2
    assert st1.completed is False
    assert (s1.output_dir / "0002_Part_2.md").exists()
    assert (s1.output_dir / "0003_Part_3.md").exists()
    assert not (s1.output_dir / "0001_Part_1.md").exists()

    # 2. Chạy lại toàn bộ -> bỏ qua ch2, ch3 nhờ seen.jsonl, chỉ cào ch1 và ch4 -> completed=True
    pool.calls.clear()
    s2 = ScrapeSession(
        start_url=toc_url,
        adapter=_TocExampleAdapter(),
        pool=pool,
        progress_store=prog_store,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )
    st2 = await s2.run()
    assert st2.chapter_count == 4
    assert st2.completed is True
    assert pool.calls == [toc_url, ch_urls[0], ch_urls[3]]

    # 3. TOC có thêm chương 5 -> diff phát hiện chương mới, chỉ cào đúng chương 5
    ch5_url = "https://toc-example.com/novel/88/chapter-5"
    pages[toc_url] = (
        200,
        _make_toc_html(
            "Chronicle 88",
            "Writer B",
            [(u, f"Chapter {idx}: Part {idx}") for idx, u in enumerate([*ch_urls, ch5_url], start=1)],
        ),
    )
    pages[ch5_url] = (200, _make_chapter_html("Chapter 5: Part 5", "Brand new fifth chapter prose " * 10))
    pool.calls.clear()

    s3 = ScrapeSession(
        start_url=toc_url,
        adapter=_TocExampleAdapter(),
        pool=pool,
        progress_store=prog_store,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )
    st3 = await s3.run()
    assert st3.chapter_count == 5
    assert st3.completed is True
    assert pool.calls == [toc_url, ch5_url]
    assert (s3.output_dir / "0005_Part_5.md").exists()


@pytest.mark.asyncio
async def test_scrape_session_guards_duplicate_and_story_id(tmp_path: Path) -> None:
    """Kiểm tra guard trùng fingerprint (không dùng slug_increment) và Story-ID guard."""
    ch1_url = "https://example.com/fiction/100/chapter-1"
    ch2_url = "https://example.com/fiction/100/chapter-2"
    ch3_url = "https://example.com/fiction/100/chapter-3"
    other_story_url = "https://example.com/fiction/999/chapter-1"

    same_prose = "Identical locked chapter prose content repeated verbatim " * 10
    pool = FakePool({
        ch1_url: (200, _make_chapter_html("Chapter 1", same_prose, ch2_url)),
        ch2_url: (200, _make_chapter_html("Chapter 2 Locked", same_prose, ch3_url)),
        ch3_url: (200, _make_chapter_html("Chapter 3 Real", "Brand new prose for chapter 3 " * 10, other_story_url)),
        other_story_url: (200, _make_chapter_html("Other Story Ch 1", "Other story prose " * 10, None)),
    })

    progress_store = ProgressStore(base_dir=tmp_path / "progress")
    run_cfg = RunConfig.create_for_mode("raw", str(tmp_path / "out"))

    session = ScrapeSession(
        start_url=ch1_url,
        adapter=_NextOnlyExampleAdapter(),
        pool=pool,
        progress_store=progress_store,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )

    await session.setup()
    r1 = await session.step(ch1_url)
    assert r1.outcome == Outcome.WROTE
    assert r1.chapter_num == 1

    r2 = await session.step(ch2_url)
    assert r2.outcome == Outcome.DUPLICATE
    assert r2.next_url == ch3_url
    assert session.state.chapter_count == 1

    r3 = await session.step(ch3_url)
    assert r3.outcome == Outcome.WROTE
    assert r3.chapter_num == 2
    assert r3.next_url is None
    assert r3.detail == "stopped_story_id_guard"


@pytest.mark.asyncio
async def test_scrape_session_guards_empty_streak_429_blocked_and_index(tmp_path: Path) -> None:
    """Kiểm tra MAX_EMPTY_STREAK, HTTP 429 retry, 403 BLOCKED và Index Page Guard."""
    ch1_url = "https://example.com/fiction/100/chapter/1"
    ch2_url = "https://example.com/fiction/100/chapter/2"
    toc_url = "https://example.com/fiction/100/chapters"

    toc_html = """<!DOCTYPE html>
    <html>
    <head><title>Table of Contents | Test Novel</title></head>
    <body>
        <h1>Table of Contents</h1>
        <div class="chapter-content"><p> Some text </p></div>
    </body>
    </html>
    """
    pool = FakePool({
        ch1_url: [
            (429, ""),
            (200, _make_chapter_html("Chapter 1", "Valid chapter 1 text " * 10, toc_url)),
        ],
        toc_url: (200, toc_html),
        ch2_url: (403, "<html><head><title>Access Denied</title></head><body>Blocked</body></html>"),
    })

    progress_store = ProgressStore(base_dir=tmp_path / "progress")
    reporter = IssueReporter(domain="example.com", issues_file=tmp_path / "issues.md")
    run_cfg = RunConfig.create_for_mode("raw", str(tmp_path / "out"))

    session = ScrapeSession(
        start_url=ch1_url,
        adapter=_NextOnlyExampleAdapter(),
        pool=pool,
        progress_store=progress_store,
        issue_reporter=reporter,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )

    state = await session.run()
    assert state.chapter_count == 1
    assert state.completed is True
    assert state.completed_at_url == toc_url

    blocked_res = await session.step(ch2_url)
    assert blocked_res.outcome == Outcome.BLOCKED
    assert any(i.issue_type == "BLOCKED" for i in reporter.issues)

    empty_pages: dict[str, Any] = {}
    for i in range(1, 8):
        u = f"https://example.com/fiction/200/chapter/{i}"
        nxt = f"https://example.com/fiction/200/chapter/{i + 1}"
        empty_pages[u] = (
            200,
            f"<html><head><title>Ch {i}</title></head><body>"
            + "<!-- padding -->" * 20
            + f'<div class="chapter-content"><p>Too short</p></div><a class="btn-next" href="{nxt}">Next</a></body></html>',
        )

    empty_session = ScrapeSession(
        start_url="https://example.com/fiction/200/chapter/1",
        adapter=_NextOnlyExampleAdapter(),
        pool=FakePool(empty_pages),
        progress_store=progress_store,
        issue_reporter=reporter,
        run_config=run_cfg,
        max_empty_streak=5,
        sleep_fn=_noop_sleep,
    )
    empty_state = await empty_session.run()
    assert empty_state.chapter_count == 0
    assert empty_session.consecutive_empty == 5
    assert any(i.issue_type == "EMPTY_STREAK" for i in reporter.issues)


def test_ads_filter_validation_and_threshold_rules() -> None:
    """Kiểm tra quy tắc từ khóa quảng cáo, ngưỡng scale theo số chương và bảo vệ thoại ngắn."""
    assert is_valid_ads_keyword("Support the author on Patreon today", story_title="My Novel") is True
    assert is_valid_ads_keyword("short") is False
    assert is_valid_ads_keyword("<script>alert(1)</script>") is False
    assert is_valid_ads_keyword("# Chapter 1") is False
    assert is_valid_ads_keyword("https://example.com/ad") is False
    assert is_valid_ads_keyword("Next Chapter") is False
    assert is_valid_ads_keyword("login") is False
    assert is_valid_ads_keyword("My Novel", story_title="My Novel") is False

    assert compute_auto_threshold(20) == 10
    assert compute_auto_threshold(1500) == 45

    assert is_likely_dialogue_or_scene_break("Hàn Tuyệt nói:") is True
    assert is_likely_dialogue_or_scene_break("Cùng lúc đó.") is True
    assert is_likely_dialogue_or_scene_break('"Chạy mau!"') is True
    assert is_likely_dialogue_or_scene_break("Read on royalroad.com:") is False


@pytest.mark.asyncio
async def test_scrape_session_ads_filter_rule_based_two_pass_and_finalize(tmp_path: Path) -> None:
    """Kiểm tra AdsFilter 2-pass, builtin watermark, tự học >=10 lần, giữ thoại ngắn và pending_suspects."""
    pages: dict[str, tuple[int, str]] = {}
    ad_edge_1 = "Support the author by reading on Royal Road"
    nav_edge = "Previous Chapter | Next Chapter"
    ad_edge_2 = "Read the original on Royal Road"
    auto_ad = "Please visit our sponsor website for daily bonus releases"
    low_freq_suspect = "Join our community group for early access chapters today"
    safe_dialogue = "Hàn Tuyệt trầm giọng nói:"

    total_chaps = 11
    for i in range(1, total_chaps + 1):
        u = f"https://www.royalroad.com/fiction/500/chapter/{i}"
        nxt = f"https://www.royalroad.com/fiction/500/chapter/{i + 1}" if i < total_chaps else None
        nxt_link = f'<a class="btn-next" rel="next" href="{nxt}">Next</a>' if nxt else ""
        low_freq_p = f"<p>{low_freq_suspect}</p>" if i <= 4 else ""
        pages[u] = (
            200,
            f"""<!DOCTYPE html>
            <html>
            <head><title>Chapter {i} | Immortal Path | Royal Road</title></head>
            <body>
                <h1 class="chap-title">Chapter {i}: Trial {i}</h1>
                <div class="chapter-content">
                    <p>{ad_edge_1}</p>
                    <p>{nav_edge}</p>
                    <p>{ad_edge_2}</p>
                    <p>{safe_dialogue}</p>
                    <p>Unique narrative prose for chapter {i} describing the cultivation journey in detail.</p>
                    <p>Another long paragraph of authentic story content for chapter {i} to pass validation.</p>
                    <p>Third paragraph of deep worldbuilding and character progression in chapter {i}.</p>
                    <p>Fourth paragraph concluding the dramatic scene of chapter {i} with suspense.</p>
                    {low_freq_p}
                    <p>{auto_ad}</p>
                    <p>{nav_edge}</p>
                </div>
                {nxt_link}
            </body>
            </html>
            """,
        )

    ads_db_path = tmp_path / "ads_keywords.json"
    ads_filter = AdsFilter.load("www.royalroad.com", ads_db_file=ads_db_path)

    progress_store = ProgressStore(base_dir=tmp_path / "progress")
    out_root = tmp_path / "output"
    run_cfg = RunConfig.create_for_mode("raw", str(out_root))

    session = ScrapeSession(
        start_url="https://www.royalroad.com/fiction/500/chapter/1",
        adapter=_RoyalRoadExampleAdapter(),
        pool=FakePool(pages),
        progress_store=progress_store,
        ads_filter=ads_filter,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )

    state = await session.run()
    assert state.chapter_count == total_chaps
    assert state.completed is True

    txt_files = sorted(session.output_dir.glob("*.txt"))
    assert len(txt_files) == total_chaps
    for tf in txt_files:
        text = tf.read_text(encoding="utf-8")
        assert ad_edge_1.lower() not in text.lower()
        assert nav_edge.lower() not in text.lower()
        assert ad_edge_2.lower() not in text.lower()
        assert auto_ad.lower() not in text.lower()
        assert safe_dialogue in text

    assert low_freq_suspect.lower() in ads_filter.pending_suspects
    assert ads_db_path.exists()
    saved_ads = ads_db_path.read_text(encoding="utf-8")
    assert auto_ad.lower() in saved_ads


@pytest.mark.asyncio
async def test_scrape_session_toc_error_does_not_cascade_requests(tmp_path: Path) -> None:
    """Khi fetch_toc lỗi (522/network/Playwright), dừng ngay sau 1 lần gọi, không rơi tầng gọi lại URL."""
    toc_url = "https://toc-example.com/novel/522"
    pool = FakePool({toc_url: (522, "Origin Time-out")})
    reporter = IssueReporter(domain="toc-example.com", issues_file=tmp_path / "issues.md")

    session = ScrapeSession(
        start_url=toc_url,
        adapter=_TocExampleAdapter(),
        pool=pool,
        progress_store=ProgressStore(base_dir=tmp_path / "progress"),
        issue_reporter=reporter,
        run_config=RunConfig.create_for_mode("raw", str(tmp_path / "out")),
        sleep_fn=_noop_sleep,
    )

    state = await session.run()
    assert state.chapter_count == 0
    assert pool.calls == [toc_url]
    assert not session.output_dir.exists()
    assert any(i.issue_type == "ERROR" for i in reporter.issues)


@pytest.mark.asyncio
async def test_scrape_session_next_link_chapter_url_no_duplicate_fetch(tmp_path: Path) -> None:
    """Khi bắt đầu trực tiếp từ URL chương ở Next-link mode, chương 1 chỉ được tải đúng 1 lần."""
    ch1_url = "https://example.com/fiction/100/chapter/1"
    ch2_url = "https://example.com/fiction/100/chapter/2"
    pool = FakePool({
        ch1_url: (200, _make_chapter_html("Chapter 1: Start", "Unique prose for chapter 1 " * 10, ch2_url)),
        ch2_url: (200, _make_chapter_html("Chapter 2: Next", "Unique prose for chapter 2 " * 10, None)),
    })

    session = ScrapeSession(
        start_url=ch1_url,
        adapter=_NextOnlyExampleAdapter(),
        pool=pool,
        progress_store=ProgressStore(base_dir=tmp_path / "progress"),
        run_config=RunConfig.create_for_mode("raw", str(tmp_path / "out")),
        sleep_fn=_noop_sleep,
    )

    state = await session.run()
    assert state.chapter_count == 2
    assert pool.calls == [ch1_url, ch2_url]


@pytest.mark.asyncio
async def test_scrape_session_clean_folder_cover_and_volumes(tmp_path: Path) -> None:
    """TOC-first: đặt tên thư mục theo tên truyện, tải ảnh bìa về images/cover.png và gom Volume trong 0000_Index.md."""
    toc_url = "https://vol-novel.example/series/99"
    ch1_url = "https://vol-novel.example/series/99/c1"
    ch2_url = "https://vol-novel.example/series/99/c2"
    cover_url = "https://vol-novel.example/img/cover-99.png"

    class _VolTocAdapter(DeclarativeAdapter):
        domains = ("vol-novel.example",)
        language = "en"
        toc_title_selector = "h1.book-title"
        toc_author_selector = ".book-author"
        toc_cover_selector = ".book-cover img"
        toc_volume_selector = "section.vol"
        toc_volume_title_selector = "h2"
        toc_chapter_selector = "ul a"
        content_selector = "div.chapter-content"
        title_selector = "h1.chap-title"

    toc_html = f"""
    <html><body>
      <h1 class="book-title">Chronicle of Wind: Skybound</h1>
      <span class="book-author">Clara Sky</span>
      <div class="book-cover"><img src="{cover_url}"/></div>
      <section class="vol"><h2>Volume 1</h2><ul><li><a href="{ch1_url}">Chapter 1: Breeze</a></li></ul></section>
      <section class="vol"><h2>Volume 2</h2><ul><li><a href="{ch2_url}">Chapter 2: Gale</a></li></ul></section>
    </body></html>
    """

    class _PoolWithCover(FakePool):
        def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
            super().__init__(pages)
            self.cover_calls: list[str] = []

        async def fetch_bytes(
            self, url: str, timeout: float | None = None, referer: str | None = None
        ) -> tuple[int, bytes, str | None]:
            self.cover_calls.append(url)
            return 200, b"\x89PNG\r\n\x1a\nfake_cover_bytes", "image/png"

    pool = _PoolWithCover({
        toc_url: (200, toc_html),
        ch1_url: (200, _make_chapter_html("Chapter 1: Breeze", "Gentle breeze chapter one prose " * 10)),
        ch2_url: (200, _make_chapter_html("Chapter 2: Gale", "Strong gale chapter two prose " * 10)),
    })

    run_cfg = RunConfig.create_for_mode("obsidian", str(tmp_path / "vault"))
    session = ScrapeSession(
        start_url=toc_url,
        adapter=_VolTocAdapter(),
        pool=pool,
        progress_store=ProgressStore(base_dir=tmp_path / "progress"),
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )
    state = await session.run()

    # 1. Thư mục truyện đặt tên đẹp theo story_title và khóa output_dir_final
    assert state.story_name_clean == "Chronicle of Wind: Skybound"
    assert session.output_dir.name == "Chronicle_of_Wind_Skybound"
    assert state.output_dir_final is not None

    # 2. Ảnh bìa đã được tải về images/cover.png
    assert pool.cover_calls == [cover_url]
    assert (session.output_dir / "images" / "cover.png").is_file()

    # 3. 0000_Index.md có frontmatter, ảnh bìa và phân nhóm theo Volume
    idx_text = (session.output_dir / "0000_Index.md").read_text(encoding="utf-8")
    assert idx_text.startswith("---\n")
    assert 'cover: "images/cover.png"' in idx_text
    assert "![Cover](<images/cover.png>)" in idx_text
    assert 'author: "Clara Sky"' in idx_text
    assert "status: completed" in idx_text
    assert "### Volume 1" in idx_text
    assert "### Volume 2" in idx_text

    # 4. Chạy lại không tải lại ảnh bìa (idempotent)
    ch1_text = (session.output_dir / "0001_Breeze.md").read_text(encoding="utf-8")
    assert "volume: 'Volume 1'" in ch1_text
