"""tests/test_cli.py — Kiểm thử toàn diện CLI GoGetNovel v3 (probe, verify, run, sites, status)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gogetnovel
from gogetnovel.cli import main, normalize_argv
from gogetnovel.models import StoryState
from gogetnovel.settings import Settings, set_settings
from gogetnovel.sites.base import DeclarativeAdapter
from gogetnovel.sites.registry import AdapterMissingError, _default_registry, register_adapter
from gogetnovel.storage import ProgressStore


@pytest.fixture(autouse=True)
def _reset_settings_and_registry() -> Any:
    set_settings(None)
    snapshot = dict(_default_registry._adapters)
    discovered = _default_registry._discovered
    yield
    set_settings(None)
    _default_registry._adapters.clear()
    _default_registry._adapters.update(snapshot)
    _default_registry._discovered = discovered


def _setup_test_settings(tmp_path: Path) -> Settings:
    cfg = Settings()
    cfg.paths.data_dir = str(tmp_path / "data")
    cfg.paths.probe_dir = str(tmp_path / "data" / "probe")
    cfg.paths.output_dir = str(tmp_path / "output")
    cfg.output.dir = str(tmp_path / "output")
    cfg.paths.progress_dir = str(tmp_path / "progress")
    cfg.paths.links_file = str(tmp_path / "links.md")
    cfg.paths.issues_file = str(tmp_path / "issues.md")
    set_settings(cfg)
    return cfg


def test_version_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Kiểm tra --version và --help cho GoGetNovel v3 với 5 subcommands mới."""
    assert gogetnovel.__version__ == "3.0.0"

    with pytest.raises(SystemExit) as exc_help:
        main(["--help"])
    assert exc_help.value.code == 0
    out_help = capsys.readouterr().out
    assert "gogetnovel" in out_help
    for sub in ("probe", "verify", "run", "sites", "status"):
        assert sub in out_help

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
    assert normalize_argv(["probe", "https://example.com/book"]) == ["probe", "https://example.com/book"]
    assert normalize_argv(["verify", "example.com"]) == ["verify", "example.com"]
    assert normalize_argv(["sites", "--json"]) == ["sites", "--json"]
    assert normalize_argv(["status", "--json"]) == ["status", "--json"]
    assert normalize_argv(["--help"]) == ["--help"]


def test_cli_sites_json_and_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra lệnh `sites --json` và dạng chữ thường."""
    _setup_test_settings(tmp_path)

    class _DemoCliAdapter(DeclarativeAdapter):
        domains = ("cli-demo.example",)
        language = "en"
        toc_chapter_selector = "ul.toc a"
        content_selector = "div.content"

    register_adapter(_DemoCliAdapter)

    rc = main(["sites", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] >= 1
    matching = [s for s in payload["sites"] if "cli-demo.example" in s["domains"]]
    assert len(matching) == 1
    assert matching[0]["supports_toc"] is True

    rc_text = main(["sites"])
    assert rc_text == 0
    assert "cli-demo.example" in capsys.readouterr().out


def test_cli_status_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Kiểm tra lệnh `status --json` báo cáo sites, progress và issues."""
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
    Path(cfg.paths.issues_file).write_text("# Issue Log — GoGetNovel\n\n- Sample warning\n", encoding="utf-8")

    rc = main(["status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "sites_count" in payload
    assert "site_domains" in payload
    assert payload["stories_count"] == 1
    assert payload["stories"][0]["story_title"] == "Test Story"
    assert payload["stories"][0]["chapter_count"] == 12
    assert len(payload["issues_preview"]) == 2


def test_cli_probe_and_verify_offline_and_live_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra trọn vòng `probe --json` (cache-first + 429 blocked) -> `verify` offline -> `verify --live`."""
    _setup_test_settings(tmp_path)

    async def _noop_sleep(_: float) -> None:
        return None

    class _MockPool:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def fetch(self, url: str, **kw: Any) -> tuple[int, str]:
            if "blocked429" in url:
                return 429, ""
            if url.endswith("/book/1"):
                return (
                    200,
                    "<html><head><title>CLI Tale | Royal Road</title></head><body>"
                    "<h1 class='book-title'>CLI Tale</h1>"
                    "<div class='synopsis'>" + ("Long synopsis text. " * 35) + "</div>"
                    "<ul class='toc'>"
                    "<li><a href='https://cli-probe.example/book/1/chapter-1'>Chapter 1: Dawn</a></li>"
                    "<li><a href='https://cli-probe.example/book/1/chapter-2'>Chapter 2: Dusk</a></li>"
                    "</ul></body></html>",
                )
            idx = 1 if url.endswith("chapter-1") else 2
            nxt = "<a class='next' href='https://cli-probe.example/book/1/chapter-2'>Next</a>" if idx == 1 else ""
            prose = f"Long valid narrative prose for chapter {idx} exploring ancient ruins. " * 8
            return (
                200,
                f"<html><head><title>Chapter {idx} | CLI Tale</title></head><body>"
                f"<h1 class='t'>Chapter {idx}: Part {idx}</h1>"
                f"<div class='c'><p>{prose}</p><p>Second prose paragraph in chapter {idx}.</p></div>"
                f"{nxt}</body></html>",
            )

        async def close_all(self) -> None:
            pass

    mock_pw = MagicMock()
    mock_pw.close = AsyncMock()

    with patch("gogetnovel.cli.DomainSessionPool", _MockPool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw), \
         patch("gogetnovel.probe.collector.asyncio.sleep", side_effect=_noop_sleep):
        rc_probe = main(["probe", "https://cli-probe.example/book/1", "--json"])

    assert rc_probe == 0
    probe_out = json.loads(capsys.readouterr().out)
    assert probe_out["status"] == "ok"
    assert probe_out["cache_hit"] is False
    assert len(probe_out["chapters"]) == 2

    # Gọi probe lần 2 -> cache_hit=True, network_requests=0
    with patch("gogetnovel.cli.DomainSessionPool", _MockPool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw):
        rc_probe2 = main(["probe", "https://cli-probe.example/book/1", "--json"])
    assert rc_probe2 == 0
    probe_out2 = json.loads(capsys.readouterr().out)
    assert probe_out2["cache_hit"] is True
    assert probe_out2["network_requests"] == 0

    # Gặp 429 khi probe -> Fail-Fast exit code 1 + status == blocked
    with patch("gogetnovel.cli.DomainSessionPool", _MockPool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw):
        rc_blocked = main(["probe", "https://blocked429.example/book/1", "--json"])
    assert rc_blocked == 1
    blocked_out = json.loads(capsys.readouterr().out)
    assert blocked_out["status"] == "blocked"
    assert blocked_out["reason"] == "rate_limited"

    # Đăng ký adapter rồi verify offline (KHÔNG được khởi tạo pool mạng!)
    class _CliProbeAdapter(DeclarativeAdapter):
        domains = ("cli-probe.example",)
        language = "en"
        toc_title_selector = "h1.book-title"
        toc_chapter_selector = "ul.toc li a"
        content_selector = "div.c"
        title_selector = "h1.t"
        next_selector = "a.next"

    register_adapter(_CliProbeAdapter)

    with patch("gogetnovel.cli.DomainSessionPool", side_effect=AssertionError("Offline verify must not init pool")):
        rc_verify = main(["verify", "cli-probe.example", "--json"])
    assert rc_verify == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["mode"] == "offline"
    assert verify_out["passed"] is True
    assert verify_out["network_requests"] == 0
    assert Path(verify_out["preview_files"][0]).exists()

    # verify --live --chapters 2
    with patch("gogetnovel.cli.DomainSessionPool", _MockPool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw), \
         patch("gogetnovel.probe.verifier.asyncio.sleep", side_effect=_noop_sleep):
        rc_live = main(["verify", "https://cli-probe.example/book/1", "--live", "--chapters", "2", "--json"])
    assert rc_live == 0
    live_out = json.loads(capsys.readouterr().out)
    assert live_out["mode"] == "live"
    assert live_out["passed"] is True
    assert live_out["network_requests"] == 3


def test_cli_run_from_to_and_missing_adapter_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra `run <url> --from --to`, validation phạm vi và báo lỗi AdapterMissingError."""
    _setup_test_settings(tmp_path)

    # Phạm vi --from > --to trả về 1 ngay lập tức
    rc_bad_range = main(["run", "https://known.com/book/1", "--from", "5", "--to", "2"])
    assert rc_bad_range == 1
    assert "--from" in capsys.readouterr().out

    mock_pool = MagicMock()
    mock_pool.close_all = AsyncMock()
    mock_pw = MagicMock()
    mock_pw.close = AsyncMock()

    async def ok_tasks(urls: list[str], **kw: Any) -> list[StoryState]:
        assert urls == ["https://known.com/book/1"]
        assert kw["run_config"].output_mode == "translate"
        assert kw["run_config"].max_chapters == 5
        assert kw["from_chapter"] == 2
        assert kw["to_chapter"] == 4
        return [StoryState(story_key="k", start_url=urls[0], chapter_count=3, completed=False)]

    with patch("gogetnovel.cli.DomainSessionPool", return_value=mock_pool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw), \
         patch("gogetnovel.cli.run_web_tasks", side_effect=ok_tasks):
        rc_ok = main([
            "run",
            "https://known.com/book/1",
            "--output-mode",
            "translate",
            "--from",
            "2",
            "--to",
            "4",
            "--max-chapters",
            "5",
        ])
    assert rc_ok == 0

    links_file = tmp_path / "links.md"
    links_file.write_text("https://newsite.io/book/1\n", encoding="utf-8")

    async def missing_tasks(urls: list[str], **kw: Any) -> list[Exception]:
        return [AdapterMissingError("newsite.io", urls[0])]

    with patch("gogetnovel.cli.DomainSessionPool", return_value=mock_pool), \
         patch("gogetnovel.cli.PlaywrightPool", return_value=mock_pw), \
         patch("gogetnovel.cli.run_web_tasks", side_effect=missing_tasks):
        rc_miss = main([str(links_file)])

    assert rc_miss == 1
    out_text = capsys.readouterr().out
    assert "newsite.io" in out_text
    assert "gogetnovel probe https://newsite.io/book/1" in out_text


def test_cli_run_missing_file_returns_1(tmp_path: Path) -> None:
    _setup_test_settings(tmp_path)
    assert main(["run", str(tmp_path / "non_existent.md")]) == 1
    assert isinstance(ProgressStore(tmp_path / "progress"), ProgressStore)


def test_cli_verify_all_offline_and_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra `verify --all` chạy 100% offline trên cache, skip site chưa cache và chặn --all --live."""
    cfg = _setup_test_settings(tmp_path)

    # 1. Không truyền target và không --all -> trả về 1
    assert main(["verify"]) == 1
    assert "--all" in capsys.readouterr().out

    # 2. Dùng kèm --all --live -> bị chặn Anti-Ban (trả về 1)
    assert main(["verify", "--all", "--live"]) == 1
    assert "Anti-Ban" in capsys.readouterr().out

    # 3. Đăng ký 2 adapter test: 1 có probe cache, 1 chưa có cache
    class _CachedBatchAdapter(DeclarativeAdapter):
        domains = ("batch-ok.example",)
        language = "en"
        toc_title_selector = "h1.t"
        toc_chapter_selector = "ul a"
        content_selector = "div.c"
        title_selector = "h1.ct"

    class _UncachedBatchAdapter(DeclarativeAdapter):
        domains = ("batch-skip.example",)
        language = "en"
        content_selector = "div.c"

    _default_registry._adapters.clear()
    _default_registry._discovered = True
    register_adapter(_CachedBatchAdapter)
    register_adapter(_UncachedBatchAdapter)

    pdir = Path(cfg.paths.probe_dir) / "batch-ok.example"
    pdir.mkdir(parents=True, exist_ok=True)
    toc_url = "https://batch-ok.example/book/1"
    ch1_url = "https://batch-ok.example/book/1/ch1"
    ch2_url = "https://batch-ok.example/book/1/ch2"

    (pdir / "toc_raw.html").write_text(
        f'<html><body><h1 class="t">Batch Book</h1><ul>'
        f'<li><a href="{ch1_url}">Chapter 1: One</a></li>'
        f'<li><a href="{ch2_url}">Chapter 2: Two</a></li>'
        f'</ul></body></html>',
        encoding="utf-8",
    )
    (pdir / "ch01_raw.html").write_text(
        '<html><body><h1 class="ct">Chapter 1: One</h1>'
        f'<div class="c"><p>{"Long narrative prose for chapter one in batch verify. " * 10}</p></div></body></html>',
        encoding="utf-8",
    )
    (pdir / "ch02_raw.html").write_text(
        '<html><body><h1 class="ct">Chapter 2: Two</h1>'
        f'<div class="c"><p>{"Distinct narrative prose for chapter two in batch verify. " * 10}</p></div></body></html>',
        encoding="utf-8",
    )
    (pdir / "summary.json").write_text(
        json.dumps({
            "status": "ok",
            "domain": "batch-ok.example",
            "input_url": toc_url,
            "toc": {"url": toc_url},
            "chapters": [{"url": ch1_url}, {"url": ch2_url}],
            "cached_urls": {
                toc_url: {"raw_file": "toc_raw.html"},
                ch1_url: {"raw_file": "ch01_raw.html"},
                ch2_url: {"raw_file": "ch02_raw.html"},
            },
        }),
        encoding="utf-8",
    )

    with patch("gogetnovel.cli.DomainSessionPool", side_effect=AssertionError("verify --all must not init pool")):
        rc = main(["verify", "--all", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["network_requests"] == 0
    assert payload["passed_count"] == 1
    assert payload["failed_count"] == 0
    assert payload["skipped_count"] == 1

    # Chạy bản text để đảm bảo formatting không lỗi
    rc_text = main(["verify", "--all"])
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "batch-ok.example" in out_text
    assert "batch-skip.example" in out_text
