"""tests/test_manage.py — Kiểm thử offline cho Nhóm 2: update/check, repair và reset."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gogetnovel.cli import main, normalize_argv
from gogetnovel.models import RunConfig, StoryState
from gogetnovel.net.http import CloudflareBlockedError
from gogetnovel.settings import Settings, set_settings
from gogetnovel.sites.base import DeclarativeAdapter
from gogetnovel.sites.registry import _default_registry, register_adapter
from gogetnovel.storage import ProgressStore, make_story_key
from gogetnovel.web.manage import (
    check_for_updates,
    repair_story,
    reset_stories,
    update_tracked_stories,
)


async def _noop_sleep(_: float) -> None:
    return None


@pytest.fixture(autouse=True)
def _isolate_settings_and_registry() -> Any:
    set_settings(None)
    snapshot = dict(_default_registry._adapters)
    discovered = _default_registry._discovered
    yield
    set_settings(None)
    _default_registry._adapters.clear()
    _default_registry._adapters.update(snapshot)
    _default_registry._discovered = discovered


def _setup_settings(tmp_path: Path) -> Settings:
    cfg = Settings()
    cfg.paths.data_dir = str(tmp_path / "data")
    cfg.paths.probe_dir = str(tmp_path / "data" / "probe")
    cfg.paths.output_dir = str(tmp_path / "vault")
    cfg.output.dir = str(tmp_path / "vault")
    cfg.paths.progress_dir = str(tmp_path / "progress")
    cfg.paths.links_file = str(tmp_path / "links.md")
    cfg.paths.issues_file = str(tmp_path / "issues.md")
    set_settings(cfg)
    return cfg


class _TocManageAdapter(DeclarativeAdapter):
    domains = ("manage-toc.example",)
    language = "en"
    toc_title_selector = "h1.book-title"
    toc_author_selector = ".book-author"
    toc_chapter_selector = "ul.toc li a"
    content_selector = "div.chapter-content"
    title_selector = "h1.chap-title"


class _NextManageAdapter(DeclarativeAdapter):
    domains = ("manage-next.example",)
    language = "en"
    content_selector = "div.chapter-content"
    title_selector = "h1.chap-title"
    next_selector = "a.btn-next"
    nav_type = "selector"


def _make_toc_html(title: str, chapters: list[tuple[str, str]]) -> str:
    items = "\n".join(f'<li><a href="{u}">{t}</a></li>' for u, t in chapters)
    return (
        f"<html><body><h1 class='book-title'>{title}</h1>"
        f"<span class='book-author'>Author A</span>"
        f"<ul class='toc'>{items}</ul></body></html>"
    )


def _make_ch_html(title: str, body: str, next_url: str | None = None) -> str:
    nxt = f'<a class="btn-next" href="{next_url}">Next</a>' if next_url else ""
    return (
        f"<html><body><h1 class='chap-title'>{title}</h1>"
        f"<div class='chapter-content'><p>{body}</p>"
        f"<p>Additional unique narrative prose paragraph for test completeness.</p></div>"
        f"{nxt}</body></html>"
    )


class _FakeManagePool:
    def __init__(
        self,
        pages: dict[str, tuple[int, str]] | None = None,
        bytes_map: dict[str, tuple[int, bytes, str | None]] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.pages = pages or {}
        self.bytes_map = bytes_map or {}
        self.errors = errors or {}
        self.calls: list[str] = []
        self.bytes_calls: list[str] = []

    async def fetch(self, url: str, timeout: float | None = None, referer: str | None = None) -> tuple[int, str]:
        self.calls.append(url)
        if url in self.errors:
            raise self.errors[url]
        return self.pages.get(url, (404, "<html><title>404 Not Found</title></html>"))

    async def fetch_bytes(
        self, url: str, timeout: float | None = None, referer: str | None = None
    ) -> tuple[int, bytes, str | None]:
        self.bytes_calls.append(url)
        return self.bytes_map.get(url, (404, b"", None))

    async def close_all(self) -> None:
        pass


# ── Tests: normalize_argv & ProgressStore lookup / reset ──────────────────────


def test_normalize_argv_recognizes_manage_subcommands() -> None:
    assert normalize_argv(["update", "--check"]) == ["update", "--check"]
    assert normalize_argv(["check", "1"]) == ["check", "1"]
    assert normalize_argv(["repair", "Vault/Novels/Book"]) == ["repair", "Vault/Novels/Book"]
    assert normalize_argv(["reset", "--all"]) == ["reset", "--all"]


@pytest.mark.asyncio
async def test_progress_store_lookup_and_reset_stories(tmp_path: Path) -> None:
    """Kiểm tra list_states, find_states (theo index/title/key/url) và reset an toàn."""
    prog = ProgressStore(tmp_path / "progress")
    vault = tmp_path / "vault"

    out1 = vault / "Alpha_Chronicle"
    out2 = vault / "Alpha_Legacy"
    out1.mkdir(parents=True)
    out2.mkdir(parents=True)
    (out1 / "0001_Ch1.md").write_text("content", encoding="utf-8")

    st1 = StoryState(
        story_key="aaa_story_1",
        start_url="https://manage-toc.example/book/1",
        story_title="Alpha Chronicle",
        story_name_clean="Alpha Chronicle",
        output_dir_final=str(out1),
        chapter_count=10,
    )
    st2 = StoryState(
        story_key="bbb_story_2",
        start_url="https://manage-toc.example/book/2",
        story_title="Alpha Legacy",
        story_name_clean="Alpha Legacy",
        output_dir_final=str(out2),
        chapter_count=5,
    )
    await prog.save_state(st1)
    await prog.save_state(st2)

    all_st = await prog.list_states()
    assert [s.story_key for s in all_st] == ["aaa_story_1", "bbb_story_2"]
    assert [s.story_key for s in await prog.find_states("1")] == ["aaa_story_1"]
    assert [s.story_key for s in await prog.find_states("Chronicle")] == ["aaa_story_1"]

    # Truy vấn mơ hồ khớp 2 truyện -> báo ambiguous, KHÔNG xóa nhầm
    amb = await reset_stories(prog, target="Alpha", base_output_dir=vault)
    assert amb["status"] == "ambiguous"
    assert len(amb["candidates"]) == 2
    assert len(await prog.list_states()) == 2

    # Reset truyện #1 mặc định GIỮ nguyên thư mục output trên đĩa
    res1 = await reset_stories(prog, target="1", delete_output=False, base_output_dir=vault)
    assert res1["status"] == "ok"
    assert res1["reset_count"] == 1
    assert res1["items"][0]["output_deleted"] is False
    assert out1.exists()
    assert not prog.get_story_dir("aaa_story_1").exists()

    # Reset --all kèm --delete-output xóa luôn thư mục truyện còn lại
    res_all = await reset_stories(prog, reset_all=True, delete_output=True, base_output_dir=vault)
    assert res_all["status"] == "ok"
    assert res_all["reset_count"] == 1
    assert res_all["items"][0]["output_deleted"] is True
    assert not out2.exists()
    assert await prog.list_states() == []


# ── Tests: check_for_updates & update_tracked_stories ─────────────────────────


@pytest.mark.asyncio
async def test_check_for_updates_toc_next_link_and_blocked(tmp_path: Path) -> None:
    """check_for_updates phát hiện +N chương mới ở TOC & Next-link, không ghi state, chịu lỗi blocked."""
    register_adapter(_TocManageAdapter)
    register_adapter(_NextManageAdapter)

    prog = ProgressStore(tmp_path / "progress")

    # 1. TOC story: đã có 1 chương, TOC giờ có 3 chương (+2 mới)
    toc_url = "https://manage-toc.example/book/10"
    c1, c2, c3 = f"{toc_url}/c1", f"{toc_url}/c2", f"{toc_url}/c3"
    st_toc = StoryState(
        story_key=make_story_key(toc_url, tmp_path / "vault"),
        start_url=toc_url,
        story_title="Sky Tale",
        chapter_count=1,
        completed=True,
    )
    await prog.save_state(st_toc)
    await prog.record_seen(st_toc.story_key, c1, fingerprint="fp1", chapter_num=1)

    # 2. Next-link story: chương cuối giờ có nút next sang c2 (+1 mới)
    n1 = "https://manage-next.example/novel/5/chapter-1"
    n2 = "https://manage-next.example/novel/5/chapter-2"
    st_next = StoryState(
        story_key=make_story_key(n1, tmp_path / "vault"),
        start_url=n1,
        story_title="Next Tale",
        chapter_count=1,
        completed=True,
        completed_at_url=n1,
        last_scraped_url=n1,
    )
    await prog.save_state(st_next)
    await prog.record_seen(st_next.story_key, n1, fingerprint="fpn1", chapter_num=1)

    # 3. Blocked TOC story: gặp CloudflareBlockedError -> không làm hỏng kết quả truyện khác
    blocked_url = "https://manage-toc.example/book/99"
    st_blocked = StoryState(
        story_key=make_story_key(blocked_url, tmp_path / "vault"),
        start_url=blocked_url,
        story_title="Blocked Tale",
        chapter_count=2,
    )
    await prog.save_state(st_blocked)

    pool = _FakeManagePool(
        pages={
            toc_url: (200, _make_toc_html("Sky Tale", [(c1, "Ch 1"), (c2, "Ch 2"), (c3, "Ch 3")])),
            n1: (200, _make_ch_html("Chapter 1", "Body of ch 1 " * 10, next_url=n2)),
        },
        errors={blocked_url: CloudflareBlockedError(blocked_url, status_code=403, detail="CF")},
    )

    rep = await check_for_updates(prog, pool=pool, sleep_fn=_noop_sleep)
    assert rep["status"] == "ok"
    assert rep["checked_count"] == 3
    assert rep["updates_available"] == 2
    assert rep["total_new_chapters"] == 3  # +2 TOC + 1 Next-link

    by_title = {it["story_title"]: it for it in rep["items"]}
    assert by_title["Sky Tale"]["new_chapters_count"] == 2
    assert by_title["Sky Tale"]["total_toc_chapters"] == 3
    assert by_title["Next Tale"]["has_update"] is True
    assert by_title["Blocked Tale"]["status"] == "blocked"

    # Đảm bảo check_for_updates KHÔNG tải nội dung c2/c3 và không thay đổi state
    assert c2 not in pool.calls
    assert c3 not in pool.calls
    reloaded = await prog.load_state(st_toc.story_key)
    assert reloaded is not None and reloaded.chapter_count == 1


@pytest.mark.asyncio
async def test_update_tracked_stories_pulls_new_chapters(tmp_path: Path) -> None:
    """update_tracked_stories kéo đúng các chương mới và cập nhật 0000_Index.md."""
    register_adapter(_TocManageAdapter)
    prog = ProgressStore(tmp_path / "progress")
    vault = tmp_path / "vault"

    toc_url = "https://manage-toc.example/book/20"
    c1, c2 = f"{toc_url}/c1", f"{toc_url}/c2"
    out_dir = vault / "Wind_Book"
    out_dir.mkdir(parents=True)
    (out_dir / "0001_One.md").write_text(
        "---\ntitle: 'Chapter 1: One'\nchapter_index: 1\nstory_name: 'Wind Book'\n---\n\nExisting ch 1.",
        encoding="utf-8",
    )

    st = StoryState(
        story_key=make_story_key(toc_url, vault),
        start_url=toc_url,
        story_title="Wind Book",
        story_name_clean="Wind Book",
        output_dir_final=str(out_dir),
        chapter_count=1,
        completed=True,
    )
    await prog.save_state(st)
    await prog.record_seen(st.story_key, c1, fingerprint="fp_existing", chapter_num=1)

    pool = _FakeManagePool(
        pages={
            toc_url: (200, _make_toc_html("Wind Book", [(c1, "Chapter 1: One"), (c2, "Chapter 2: Two")])),
            c2: (200, _make_ch_html("Chapter 2: Two", "Brand new chapter two prose text " * 10)),
        }
    )

    run_cfg = RunConfig.create_for_mode("obsidian", str(vault), download_images=False)
    rep = await update_tracked_stories(
        prog,
        pool=pool,
        run_config=run_cfg,
        sleep_fn=_noop_sleep,
    )
    assert rep["status"] == "ok"
    assert rep["updated_stories"] == 1
    assert rep["total_added_chapters"] == 1
    assert rep["items"][0]["before_chapters"] == 1
    assert rep["items"][0]["after_chapters"] == 2
    assert (out_dir / "0002_Two.md").is_file()
    assert (out_dir / "0000_Index.md").is_file()


# ── Tests: repair_story (images, missing chapters, reclean) ───────────────────


@pytest.mark.asyncio
async def test_repair_story_images_missing_and_reclean(tmp_path: Path) -> None:
    """repair_story tải bù failed_images, cào bù chương khuyết #2 và reclean AdsFilter sạch sẽ."""
    register_adapter(_TocManageAdapter)
    prog = ProgressStore(tmp_path / "progress")
    vault = tmp_path / "vault"
    out_dir = vault / "Repair_Book"
    out_dir.mkdir(parents=True)

    toc_url = "https://manage-toc.example/book/30"
    c1, c2, c3 = f"{toc_url}/c1", f"{toc_url}/c2", f"{toc_url}/c3"
    ok_img = "https://cdn.example/ok.png"
    bad_img = "https://cdn.example/still-bad.png"

    # Ghi chương 1 (có 2 failed_images + 1 dòng quảng cáo) và chương 3 (thiếu chương 2!)
    (out_dir / "0001_First.md").write_text(
        "---\n"
        "title: 'Chapter 1: First'\n"
        "chapter_index: 1\n"
        f"source_url: {c1}\n"
        "story_name: 'Repair Book'\n"
        f"failed_images: ['{ok_img}', '{bad_img}']\n"
        "---\n\n"
        " Normal narrative line one.\n\n"
        " Spammy promo line join our discord server now\n\n"
        f"![Hero]({ok_img})\n\n"
        f"![Broken]({bad_img})\n\n"
        "---\n"
        "<!-- nav-bottom -->\n"
        "[🏠 Index](<0000_Index.md>)\n"
        "<!-- /nav-bottom -->\n",
        encoding="utf-8",
    )
    (out_dir / "0003_Third.md").write_text(
        "---\n"
        "title: 'Chapter 3: Third'\n"
        "chapter_index: 3\n"
        f"source_url: {c3}\n"
        "story_name: 'Repair Book'\n"
        "---\n\n"
        " Normal chapter three line.\n",
        encoding="utf-8",
    )

    ads_db = tmp_path / "data" / "ads_keywords.json"
    ads_db.parent.mkdir(parents=True)
    ads_db.write_text(
        json.dumps({"manage-toc.example": ["spammy promo line join our discord server now"]}),
        encoding="utf-8",
    )

    st = StoryState(
        story_key=make_story_key(toc_url, vault),
        start_url=toc_url,
        story_title="Repair Book",
        story_name_clean="Repair Book",
        output_dir_final=str(out_dir),
        chapter_count=2,
    )
    await prog.save_state(st)
    await prog.record_seen(st.story_key, c1, fingerprint="fp1", chapter_num=1)
    await prog.record_seen(st.story_key, c3, fingerprint="fp3", chapter_num=3)

    pool = _FakeManagePool(
        pages={
            toc_url: (
                200,
                _make_toc_html("Repair Book", [(c1, "Chapter 1: First"), (c2, "Chapter 2: Second"), (c3, "Chapter 3: Third")]),
            ),
            c2: (200, _make_ch_html("Chapter 2: Second", "Recovered chapter two prose content " * 10)),
        },
        bytes_map={
            ok_img: (200, b"\x89PNG\r\n\x1a\nrecovered_png", "image/png"),
            bad_img: (404, b"", None),
        },
    )

    run_cfg = RunConfig.create_for_mode("obsidian", str(vault), download_images=False)

    # 1. Dry-run không tải mạng và không sửa file
    dry = await repair_story(
        str(out_dir),
        progress_store=prog,
        pool=pool,
        run_config=run_cfg,
        ads_db_file=ads_db,
        dry_run=True,
        sleep_fn=_noop_sleep,
    )
    assert dry["status"] == "ok"
    assert dry["images"]["total_failed_found"] == 2
    assert dry["images"]["recovered"] == 0
    assert dry["missing"]["missing_indices"] == [2]
    assert dry["reclean"]["lines_removed"] == 1
    assert pool.calls == []
    assert pool.bytes_calls == []

    # 2. Chạy sửa thật
    res = await repair_story(
        "Repair Book",
        progress_store=prog,
        pool=pool,
        run_config=run_cfg,
        ads_db_file=ads_db,
        dry_run=False,
        sleep_fn=_noop_sleep,
    )
    assert res["status"] == "ok"
    assert res["images"]["recovered"] == 1
    assert res["images"]["still_failed"] == 1
    assert res["missing"]["backfilled"] == 1
    assert res["reclean"]["lines_removed"] == 1
    assert res.get("index_refreshed") is True

    # Kiểm tra file chương 1: ảnh ok đã đổi sang local, failed_images chỉ còn bad_img, quảng cáo đã bị xóa, nav còn nguyên
    ch1_text = (out_dir / "0001_First.md").read_text(encoding="utf-8")
    assert "![Hero](images/ch_0001_r0.png)" in ch1_text
    assert (out_dir / "images" / "ch_0001_r0.png").is_file()
    assert f"failed_images: ['{bad_img}']" in ch1_text
    assert ok_img not in ch1_text
    assert "spammy promo line" not in ch1_text.lower()
    assert "<!-- nav-bottom -->" in ch1_text

    # Kiểm tra chương 2 đã được cào bù và có mặt trong 0000_Index.md
    assert (out_dir / "0002_Second.md").is_file()
    idx_text = (out_dir / "0000_Index.md").read_text(encoding="utf-8")
    assert "0002_Second.md" in idx_text


# ── Tests: CLI integration cho check, update, repair --reclean, reset ─────────


def test_cli_repair_reclean_offline_and_reset_and_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra CLI `repair --reclean` (0 pool mạng), `check --json` và `reset --json`."""
    cfg = _setup_settings(tmp_path)
    register_adapter(_TocManageAdapter)

    book_dir = Path(cfg.paths.output_dir) / "Offline_Book"
    book_dir.mkdir(parents=True)
    (book_dir / "0001_One.md").write_text(
        "---\ntitle: 'Ch 1'\nchapter_index: 1\nsource_url: https://royalroad.com/fiction/1/ch1\n---\n\n"
        " Clean story paragraph.\n\n"
        " Read the original on Royal Road to support.\n",
        encoding="utf-8",
    )

    # 1. `repair --reclean` PHẢI chạy 100% offline (không khởi tạo DomainSessionPool)
    with patch("gogetnovel.cli.DomainSessionPool", side_effect=AssertionError("reclean must be offline")):
        rc_rep = main(["repair", str(book_dir), "--reclean", "--json"])
    assert rc_rep == 0
    rep_out = json.loads(capsys.readouterr().out)
    assert rep_out["reclean"]["lines_removed"] == 1
    assert "Royal Road" not in (book_dir / "0001_One.md").read_text(encoding="utf-8")

    # 2. Tạo 1 state để test `check --json` và `reset --json` qua CLI
    toc_url = "https://manage-toc.example/book/55"
    c1 = f"{toc_url}/c1"
    pdir = Path(cfg.paths.progress_dir) / "cli_story_55"
    pdir.mkdir(parents=True)
    (pdir / "state.json").write_text(
        json.dumps({
            "story_key": "cli_story_55",
            "start_url": toc_url,
            "story_title": "CLI Check Book",
            "chapter_count": 0,
            "completed": False,
        }),
        encoding="utf-8",
    )

    fake_pool = _FakeManagePool(pages={toc_url: (200, _make_toc_html("CLI Check Book", [(c1, "Ch 1")]))})
    mock_pw = MagicMock()
    mock_pw.close = AsyncMock()

    with patch("gogetnovel.cli.DomainSessionPool", return_value=fake_pool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw):
        rc_chk = main(["check", "--json"])
    assert rc_chk == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["updates_available"] == 1
    assert chk_out["total_new_chapters"] == 1

    # 3. `reset 1 --json` xóa đúng state đã tạo
    rc_rst = main(["reset", "1", "--json"])
    assert rc_rst == 0
    rst_out = json.loads(capsys.readouterr().out)
    assert rst_out["reset_count"] == 1
    assert not pdir.exists()
