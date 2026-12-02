"""tests/test_cli.py — Kiểm thử toàn diện CLI đa lệnh con của GoGetNovel v3 (offline 100%)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gogetnovel
from gogetnovel.cli import main, normalize_argv
from gogetnovel.models import SiteProfile, StoryState
from gogetnovel.settings import Settings, set_settings
from gogetnovel.storage import ProfileStore, ProgressStore
from gogetnovel.web.runner import ProfileMissingError


@pytest.fixture(autouse=True)
def _reset_settings_singleton() -> Any:
    set_settings(None)
    yield
    set_settings(None)


def _setup_test_settings(tmp_path: Path) -> Settings:
    cfg = Settings()
    cfg.paths.data_dir = str(tmp_path / "data")
    cfg.paths.learn_cache_dir = str(tmp_path / "data" / "learn_cache")
    cfg.paths.output_dir = str(tmp_path / "output")
    cfg.output.dir = str(tmp_path / "output")
    cfg.paths.progress_dir = str(tmp_path / "progress")
    cfg.paths.links_file = str(tmp_path / "links.md")
    cfg.paths.issues_file = str(tmp_path / "issues.md")
    set_settings(cfg)
    return cfg


def test_version_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Kiểm tra --version và --help cho GoGetNovel v3."""
    assert gogetnovel.__version__ == "3.0.0"

    with pytest.raises(SystemExit) as exc_help:
        main(["--help"])
    assert exc_help.value.code == 0
    out_help = capsys.readouterr().out
    assert "gogetnovel" in out_help
    assert "collect" in out_help
    assert "test" in out_help
    assert "save" in out_help
    assert "run" in out_help

    with pytest.raises(SystemExit) as exc_ver:
        main(["--version"])
    assert exc_ver.value.code == 0
    assert "3.0.0" in capsys.readouterr().out


def test_normalize_argv_defaults_to_run() -> None:
    """Khi bỏ trống hoặc truyền file/URL/cờ không phải subcommand -> tự thêm 'run'."""
    assert normalize_argv([]) == ["run"]
    assert normalize_argv(["--output-mode", "translate"]) == ["run", "--output-mode", "translate"]
    assert normalize_argv(["links.md"]) == ["run", "links.md"]
    assert normalize_argv(["https://example.com/ch1"]) == ["run", "https://example.com/ch1"]
    assert normalize_argv(["collect", "https://example.com/ch1"]) == ["collect", "https://example.com/ch1"]
    assert normalize_argv(["--help"]) == ["--help"]


def test_cli_profiles_list_and_delete(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Kiểm tra lệnh `profiles --json` và `profiles --delete`."""
    cfg = _setup_test_settings(tmp_path)
    p_file = Path(cfg.profiles_file)
    p_file.parent.mkdir(parents=True, exist_ok=True)
    p_file.write_text(
        json.dumps({
            "royalroad.com": SiteProfile(
                domain="royalroad.com",
                content_selector="div.chapter-inner",
                title_selector="h1",
            ).model_dump(),
        }),
        encoding="utf-8",
    )

    rc = main(["profiles", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 1
    assert data["profiles"][0]["domain"] == "royalroad.com"

    rc_del = main(["profiles", "--delete", "www.royalroad.com", "--json"])
    assert rc_del == 0
    del_data = json.loads(capsys.readouterr().out)
    assert del_data["deleted"] is True

    rc_after = main(["profiles", "--json"])
    assert rc_after == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0


def test_cli_status_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Kiểm tra lệnh `status --json` báo cáo profiles, progress và issues."""
    cfg = _setup_test_settings(tmp_path)
    prog_story = Path(cfg.paths.progress_dir) / "example_story_123"
    prog_story.mkdir(parents=True, exist_ok=True)
    (prog_story / "state.json").write_text(
        json.dumps({
            "story_key": "example_story_123",
            "start_url": "https://example.com/ch1",
            "story_title": "Test Story",
            "chapter_count": 12,
            "completed": False,
        }),
        encoding="utf-8",
    )
    Path(cfg.paths.issues_file).write_text("# Issue Log\n\n- Sample warning\n", encoding="utf-8")

    rc = main(["status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["profiles_count"] == 0
    assert payload["stories_count"] == 1
    assert payload["stories"][0]["story_title"] == "Test Story"
    assert payload["stories"][0]["chapter_count"] == 12
    assert len(payload["issues_preview"]) == 2


def test_cli_collect_test_save_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Kiểm tra trọn vẹn CLI `collect --json` -> viết draft -> `test --json` -> `save --json`."""
    cfg = _setup_test_settings(tmp_path)

    class MockPool:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def is_cf_domain(self, _d: str) -> bool:
            return False

        async def fetch(self, url: str, **kw: Any) -> tuple[int, str]:
            idx = int(url.rsplit("-", 1)[-1])
            nxt = f"https://example.org/story/ch-{idx + 1}" if idx < 4 else None
            nxt_tag = f'<a class="next" href="{nxt}">Next</a>' if nxt else ""
            prose = f"Long valid narrative prose for chapter {idx} exploring ancient ruins. " * 6
            return (
                200,
                f"<html><head><title>Chapter {idx} | My Story</title></head><body>"
                f'<h1 class="t">Chapter {idx}: Part {idx}</h1>'
                f'<div class="c"><p>{prose}</p><p>Second prose paragraph in chapter {idx}.</p></div>'
                f"{nxt_tag}</body></html>",
            )

        async def close_all(self) -> None:
            pass

    mock_pw = MagicMock()
    mock_pw.fetch = AsyncMock(return_value=(200, ""))
    mock_pw.close = AsyncMock()

    with patch("gogetnovel.cli.DomainSessionPool", MockPool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw):
        rc_collect = main(["collect", "https://example.org/story/ch-1", "--samples", "4", "--json"])

    assert rc_collect == 0
    bundle = json.loads(capsys.readouterr().out)
    assert bundle["status"] == "ready"
    assert bundle["sample_count"] == 4

    draft_path = Path(bundle["draft_path"])
    draft_path.write_text(
        json.dumps({
            "domain": "example.org",
            "content_selector": "div.c",
            "title_selector": "h1.t",
            "next_selector": "a.next",
            "nav_type": "selector",
            "confidence": 0.95,
        }),
        encoding="utf-8",
    )

    rc_test = main(["test", "example.org", "--preview", "2", "--json"])
    assert rc_test == 0
    report = json.loads(capsys.readouterr().out)
    assert report["passed"] is True
    assert len(report["previews"]) == 2
    assert Path(report["previews"][0]["preview_file"]).exists()

    rc_save = main(["save", "example.org", "--json"])
    assert rc_save == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["saved"] is True
    assert Path(cfg.profiles_file).exists()


def test_cli_run_single_url_and_missing_profile_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra `run <url>` và báo lỗi rõ ràng khi gặp ProfileMissingError."""
    _setup_test_settings(tmp_path)

    mock_pool = MagicMock()
    mock_pool.close_all = AsyncMock()
    mock_pw = MagicMock()
    mock_pw.close = AsyncMock()

    # 1. Chạy với 1 URL đơn lẻ thành công (mock run_web_tasks)
    async def ok_tasks(urls: list[str], **kw: Any) -> list[StoryState]:
        assert urls == ["https://known.com/ch-1"]
        assert kw["run_config"].output_mode == "translate"
        assert kw["run_config"].max_chapters == 5
        return [StoryState(story_key="k", start_url=urls[0], chapter_count=2, completed=True)]

    with patch("gogetnovel.cli.DomainSessionPool", return_value=mock_pool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw), \
         patch("gogetnovel.cli.run_web_tasks", side_effect=ok_tasks):
        rc_ok = main(["run", "https://known.com/ch-1", "--output-mode", "translate", "--max-chapters", "5"])
    assert rc_ok == 0

    # 2. Chạy links.md gặp ProfileMissingError -> trả về exit code 1 và in hướng dẫn `gogetnovel collect`
    links_file = tmp_path / "links.md"
    links_file.write_text("https://newsite.io/book/ch-1\n", encoding="utf-8")

    async def missing_tasks(urls: list[str], **kw: Any) -> list[Exception]:
        return [ProfileMissingError("newsite.io", urls[0])]

    with patch("gogetnovel.cli.DomainSessionPool", return_value=mock_pool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw), \
         patch("gogetnovel.cli.run_web_tasks", side_effect=missing_tasks):
        rc_miss = main([str(links_file)])

    assert rc_miss == 1
    out_text = capsys.readouterr().out
    assert "newsite.io" in out_text
    assert "gogetnovel collect https://newsite.io/book/ch-1" in out_text


def test_cli_run_missing_file_returns_1(tmp_path: Path) -> None:
    _setup_test_settings(tmp_path)
    assert main(["run", str(tmp_path / "non_existent.md")]) == 1
    assert isinstance(ProfileStore(tmp_path / "data" / "site_profiles.json"), ProfileStore)
    assert isinstance(ProgressStore(tmp_path / "progress"), ProgressStore)
