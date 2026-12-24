"""tests/test_web_runner.py — Unit test điều phối cào web song song, SiteAdapter, IssueReporter và Ctrl+C."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from gogetnovel.models import RunConfig, StoryState
from gogetnovel.sites.base import DeclarativeAdapter
from gogetnovel.sites.registry import _default_registry, register_adapter
from gogetnovel.storage import ProgressStore
from gogetnovel.web.runner import (
    AdapterMissingError,
    close_pools,
    is_valid_url,
    normalize_domain,
    parse_links,
    run_novel_task,
    run_web_tasks,
    silence_windows_transport_errors,
)
from gogetnovel.web.session import ScrapeSession
from gogetnovel.writers.nav_injector import heal_missing_indexes


@pytest.fixture
def _isolated_registry() -> Any:
    snapshot = dict(_default_registry._adapters)
    yield
    _default_registry._adapters.clear()
    _default_registry._adapters.update(snapshot)


def test_normalize_domain() -> None:
    assert normalize_domain("royalroad.com") == "royalroad.com"
    assert normalize_domain("www.royalroad.com") == "royalroad.com"
    assert normalize_domain("https://www.webnovel.com/book/123") == "webnovel.com"
    assert normalize_domain("http://novelfire.net:8080/story") == "novelfire.net"
    assert normalize_domain("   WWW.EXAMPLE.ORG/PATH  ") == "example.org"


def test_is_valid_url() -> None:
    assert is_valid_url("https://www.royalroad.com/fiction/123/chapter/1") is True
    assert is_valid_url("http://example.com") is True
    assert is_valid_url("ftp://example.com/file") is False
    assert is_valid_url("not a url") is False
    assert is_valid_url("") is False


def test_parse_links_text_and_file(tmp_path: Path) -> None:
    content = """
    # Danh sách truyện cào
    https://www.royalroad.com/fiction/1/chapter/1

    # Chỉ thị cũ !relearn bị bỏ qua an toàn
    !relearn webnovel.com
    !RELEARN https://www.novelfire.net/

    https://www.webnovel.com/book/2/chapter/1
    invalid_url_here
    ftp://invalid-scheme.com/novel
    https://example.org/ch1 # có inline comment phía sau vẫn hợp lệ
    """
    urls = parse_links(content)
    assert urls == [
        "https://www.royalroad.com/fiction/1/chapter/1",
        "https://www.webnovel.com/book/2/chapter/1",
        "https://example.org/ch1",
    ]

    links_file = tmp_path / "links.md"
    links_file.write_text(content, encoding="utf-8")
    urls_f = parse_links(links_file)
    assert urls_f == urls


@pytest.mark.asyncio
async def test_run_novel_task_raises_adapter_missing_with_zero_network(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    """Khi domain chưa có SiteAdapter -> raise AdapterMissingError ngay với 0 request mạng."""
    prog_store = ProgressStore(tmp_path / "progress")
    network_pool = AsyncMock()

    with pytest.raises(AdapterMissingError) as exc_info:
        await run_novel_task(
            "https://unlearned-site.com/novel/ch1",
            pool=network_pool,
            progress_store=prog_store,
        )

    assert exc_info.value.domain == "unlearned-site.com"
    assert "gogetnovel probe" in str(exc_info.value)
    network_pool.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_init_stagger_scheduling(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    class _ExampleAdapter(DeclarativeAdapter):
        domains = ("example.com",)
        content_selector = "div.chapter-content"
        title_selector = "h1.title"

    register_adapter(_ExampleAdapter)

    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)

    urls = [
        "https://example.com/story1/ch1",
        "https://example.com/story2/ch1",
        "https://example.com/story3/ch1",
    ]
    prog_store = ProgressStore(tmp_path / "progress")

    class FakeSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> StoryState:
            return StoryState(story_key="test", start_url="https://example.com/story1/ch1", completed=True)

    with patch("gogetnovel.web.runner.ScrapeSession", FakeSession):
        results = await run_web_tasks(
            urls,
            pool=object(),
            progress_store=prog_store,
            init_stagger=1.5,
            sleep_fn=fake_sleep,
        )

    assert len(results) == 3
    assert delays == [1.5, 3.0]


@pytest.mark.asyncio
async def test_run_novel_task_full_flow(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    class _RoyalRoadAdapter(DeclarativeAdapter):
        domains = ("royalroad.com",)
        content_selector = "div.chapter-inner"
        title_selector = "h1.font-white"

    register_adapter(_RoyalRoadAdapter)
    prog_store = ProgressStore(tmp_path / "progress")

    html = """
    <html><body>
      <h1 class="font-white">Chapter 1: The Beginning</h1>
      <div class="chapter-inner">
        <p>The dawn broke over the silent valley, casting long shadows across the ancient stone ruins that had stood for centuries.</p>
        <p>Arthur adjusted his heavy leather travel cloak against the bitter morning wind, watching the horizon with careful vigilance.</p>
        <p>Every step forward carried the weight of destiny, a path forged through countless trials and whispered prophecies of old.</p>
        <p>He drew his weathered sword and breathed in the cold mountain air, ready to face whatever perils lay ahead in the deep wilderness.</p>
      </div>
    </body></html>
    """
    url = "https://royalroad.com/fiction/1/ch1"
    prefetched = [(url, html)]
    run_cfg = RunConfig(output_dir=str(tmp_path / "output"))

    done_chapters = 0

    def on_done() -> None:
        nonlocal done_chapters
        done_chapters += 1

    state = await run_novel_task(
        url,
        index=0,
        pool=object(),
        progress_store=prog_store,
        run_config=run_cfg,
        prefetched_chapters=prefetched,
        on_chapter_done=on_done,
        issues_file=tmp_path / "issues.md",
    )

    assert state.chapter_count == 1
    assert done_chapters == 1


@pytest.mark.asyncio
async def test_run_web_tasks_auto_issue_reporter_and_from_to_range(
    tmp_path: Path,
    _isolated_registry: None,
) -> None:
    """run_web_tasks tự khởi tạo IssueReporter riêng cho từng truyện và truyền đúng from/to_chapter."""
    class _MultiAdapter(DeclarativeAdapter):
        domains = ("multi-runner.test",)
        toc_title_selector = "h1.book-title"
        toc_chapter_selector = "ul.toc li a"
        content_selector = "div.ch-body"
        title_selector = "h1.ch-title"

    register_adapter(_MultiAdapter)

    toc_url = "https://multi-runner.test/novel/1"
    ch1_url = "https://multi-runner.test/novel/1/chapter-1"
    ch2_url = "https://multi-runner.test/novel/1/chapter-2"
    ch3_url = "https://multi-runner.test/novel/1/chapter-3"
    blocked_url = "https://multi-runner.test/novel/2/chapter-1"

    class _MockPool:
        async def fetch(self, url: str, referer: str | None = None) -> tuple[int, str]:
            if url == toc_url:
                return (
                    200,
                    f"""<html><body>
                      <h1 class="book-title">Runner Novel</h1>
                      <ul class="toc">
                        <li><a href="{ch1_url}">Ch 1</a></li>
                        <li><a href="{ch2_url}">Ch 2</a></li>
                        <li><a href="{ch3_url}">Ch 3</a></li>
                      </ul>
                    </body></html>""",
                )
            if url in (ch1_url, ch2_url, ch3_url):
                num = url.rsplit("-", 1)[-1]
                return (
                    200,
                    f"""<html><body>
                      <h1 class="ch-title">Chapter {num}: Title {num}</h1>
                      <div class="ch-body">
                        <p>Rich story prose paragraph one for chapter {num} with enough words.</p>
                        <p>Rich story prose paragraph two for chapter {num} continuing cleanly.</p>
                      </div>
                    </body></html>""",
                )
            if url == blocked_url:
                return 403, "Access Denied"
            return 404, ""

    issues_path = tmp_path / "issues.md"
    prog_store = ProgressStore(tmp_path / "progress")
    run_cfg = RunConfig.create_for_mode("obsidian", str(tmp_path / "output"))

    async def no_sleep(_: float) -> None:
        return None

    results = await run_web_tasks(
        [toc_url, blocked_url],
        pool=_MockPool(),
        progress_store=prog_store,
        run_config=run_cfg,
        from_chapter=2,
        to_chapter=2,
        init_stagger=0.0,
        sleep_fn=no_sleep,
        issues_file=issues_path,
    )

    assert len(results) == 2
    st_ok = results[0]
    st_blocked = results[1]
    assert isinstance(st_ok, StoryState) and st_ok.chapter_count == 1
    assert isinstance(st_blocked, StoryState) and st_blocked.chapter_count == 0

    assert issues_path.exists()
    issues_text = issues_path.read_text(encoding="utf-8")
    assert issues_text.startswith("# Issue Log — GoGetNovel")
    assert blocked_url in issues_text
    assert "Bị chặn" in issues_text


@pytest.mark.asyncio
async def test_run_web_tasks_cancelled(tmp_path: Path) -> None:
    async def fake_sleep(d: float) -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await run_web_tasks(
            ["https://example.com/1", "https://example.com/2"],
            pool=object(),
            init_stagger=1.0,
            sleep_fn=fake_sleep,
        )


def test_silence_windows_transport_errors() -> None:
    """Kiểm tra handler bắt lỗi transport/pipe trên Windows mà không làm crash."""
    loop = asyncio.new_event_loop()
    try:
        delegated = []

        def custom_handler(_l: Any, context: dict[str, Any]) -> None:
            delegated.append(context)

        loop.set_exception_handler(custom_handler)
        silence_windows_transport_errors(loop)

        active_handler = loop.get_exception_handler()
        assert active_handler is not None

        pipe_context = {
            "message": "Fatal write error on pipe transport",
            "exception": RuntimeError("I/O operation on closed pipe"),
        }
        active_handler(loop, pipe_context)
        assert len(delegated) == 0

        real_context = {
            "message": "Real unhandled error",
            "exception": ValueError("critical failure"),
        }
        active_handler(loop, real_context)
        assert len(delegated) == 1
        assert delegated[0]["exception"].args[0] == "critical failure"
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_close_pools_normal_and_timeout() -> None:
    pool = AsyncMock()
    pw_pool = AsyncMock()

    await close_pools(pool, pw_pool, timeout=2.0)
    pool.close_all.assert_awaited_once()
    pw_pool.close.assert_awaited_once()

    hanging_pool = AsyncMock()

    async def hanging_close() -> None:
        await asyncio.sleep(10.0)

    hanging_pool.close_all.side_effect = hanging_close
    await close_pools(hanging_pool, None, timeout=0.05)


@pytest.mark.asyncio
async def test_run_web_tasks_ctrl_c_and_pool_cleanup(tmp_path: Path) -> None:
    pool = AsyncMock()
    pool.is_cf_domain = lambda _d: False
    pw_pool = AsyncMock()

    async def cancel_sleep(d: float) -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await run_web_tasks(
            ["https://example.com/novel/1", "https://example.com/novel/2"],
            pool=pool,
            pw_pool=pw_pool,
            init_stagger=1.0,
            sleep_fn=cancel_sleep,
            close_pools_on_finish=True,
        )

    pool.close_all.assert_awaited_once()
    pw_pool.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_heal_missing_indexes(tmp_path: Path) -> None:
    novels_dir = tmp_path / "Novels"
    novels_dir.mkdir()

    story1 = novels_dir / "Story_One"
    story1.mkdir()
    (story1 / "0001_Chap_1.md").write_text("---\ntitle: Chap 1\n---\nNội dung chương 1", encoding="utf-8")
    (story1 / "0002_Chap_2.md").write_text("---\ntitle: Chap 2\n---\nNội dung chương 2", encoding="utf-8")

    story2 = novels_dir / "Story_Two"
    story2.mkdir()
    (story2 / "0001_Chap_1.md").write_text("---\ntitle: Chap 1\n---\nNội dung", encoding="utf-8")
    (story2 / "0000_Index.md").write_text("# Existing Index", encoding="utf-8")

    story3 = novels_dir / "Empty_Story"
    story3.mkdir()

    healed_count = await heal_missing_indexes(novels_dir)
    assert healed_count == 1

    idx1 = story1 / "0000_Index.md"
    assert idx1.exists()
    content1 = idx1.read_text(encoding="utf-8")
    assert "Story One" in content1
    assert "0001_Chap_1.md" in content1
    assert "0002_Chap_2.md" in content1

    idx2 = story2 / "0000_Index.md"
    assert idx2.read_text(encoding="utf-8") == "# Existing Index"


@pytest.mark.asyncio
async def test_scrape_session_ctrl_c_saves_progress_shield(tmp_path: Path) -> None:
    prog_store = ProgressStore(tmp_path / "progress")

    class _ExampleOrgAdapter(DeclarativeAdapter):
        domains = ("example.org",)
        content_selector = "div.content"

    session = ScrapeSession(
        start_url="https://example.org/ch1",
        adapter=_ExampleOrgAdapter(),
        pool=object(),
        progress_store=prog_store,
    )

    with patch.object(session, "step", AsyncMock(side_effect=asyncio.CancelledError)):
        with pytest.raises(asyncio.CancelledError):
            await session.run()

    saved_state = await prog_store.load_state(session.story_key)
    assert saved_state is not None
    assert saved_state.start_url == "https://example.org/ch1"
