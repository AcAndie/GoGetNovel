from __future__ import annotations

import argparse
from pathlib import Path

from gogetnovel.settings import Settings, apply_cli_overrides


def test_settings_defaults() -> None:
    """Kiểm tra các giá trị mặc định chuẩn của Settings (0 API key)."""
    cfg = Settings()
    assert cfg.output.mode == "obsidian"
    assert cfg.output.dir == "output"
    assert cfg.output.download_images is True
    assert cfg.paths.data_dir == "data"
    assert cfg.paths.probe_dir == "data/probe"
    assert cfg.scraper.max_chapters == 5000
    assert cfg.scraper.per_host_concurrency == 3
    assert cfg.scraper.playwright_concurrency == 2
    assert cfg.http.request_timeout == 60.0
    assert cfg.js_detection.content_ratio == 1.5
    assert cfg.js_detection.min_diff_chars == 500

    assert cfg.output_mode == "obsidian"
    assert cfg.output_dir == "output"
    assert cfg.download_images is True
    assert cfg.ads_db_file.endswith("ads_keywords.json")
    assert cfg.probe_dir == "data/probe"


def test_priority_order_cli_over_env_over_toml_over_default(tmp_path: Path) -> None:
    """Kiểm tra thứ tự ưu tiên: CLI > env > config.toml > code default."""
    toml_content = """
[output]
mode = "translate"
dir = "toml_output"

[scraper]
per_host_concurrency = 5
playwright_concurrency = 4
"""
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(toml_content, encoding="utf-8")

    # 1. Chỉ toml -> toml đè default
    cfg1 = Settings.load(
        config_path=toml_file,
        env_dict={},
    )
    assert cfg1.output.mode == "translate"
    assert cfg1.output.dir == "toml_output"
    assert cfg1.paths.output_dir == "toml_output"
    assert cfg1.scraper.per_host_concurrency == 5
    assert cfg1.scraper.playwright_concurrency == 4

    # 2. Env đè toml
    mock_env = {
        "OUTPUT_MODE": "raw",
        "PER_HOST_CONCURRENCY": "8",
        "PROBE_DIR": "custom_probe",
    }
    cfg2 = Settings.load(
        config_path=toml_file,
        env_dict=mock_env,
    )
    assert cfg2.output.mode == "raw"
    assert cfg2.scraper.per_host_concurrency == 8
    assert cfg2.scraper.playwright_concurrency == 4
    assert cfg2.paths.probe_dir == "custom_probe"
    assert cfg2.probe_dir == "custom_probe"

    # 3. CLI đè env và toml
    cli_args = {
        "output_mode": "obsidian",
        "per_host_concurrency": 1,
        "max_pw_instances": 1,
        "max_chapters": 25,
    }
    cfg3 = Settings.load(
        cli_args=cli_args,
        config_path=toml_file,
        env_dict=mock_env,
    )
    assert cfg3.output.mode == "obsidian"
    assert cfg3.scraper.per_host_concurrency == 1
    assert cfg3.scraper.playwright_concurrency == 1
    assert cfg3.scraper.max_chapters == 25


def test_toml_sections_and_legacy_ignored(tmp_path: Path) -> None:
    """Kiểm tra nạp đầy đủ config.toml mới và bỏ qua an toàn [ai]/[epub] cũ."""
    toml_content = """
[output]
mode = "translate"
dir = "Vault/Novels"
download_images = false

[paths]
data_dir = "custom_data"
probe_dir = "custom_data/probe"
output_dir = "Vault/Novels"
progress_dir = "custom_progress"
issues_file = "custom_issues.md"
links_file = "custom_links.txt"

[scraper]
max_chapters = 2000
max_consecutive_errors = 8
max_consecutive_timeouts = 4
timeout_backoff_base = 45.0
playwright_concurrency = 3
per_host_concurrency = 2
init_stagger = 3.5
empty_backoff_schedule = [30, 90, 180]

[learning]
chapters = 7
min_content = 500
profile_max_age_days = 60

[ai]
model = "gemini-3.8-flash"
max_rpm = 10

[http]
request_timeout = 90.0

[js_detection]
content_ratio = 2.0
min_diff_chars = 600

[epub]
analyzer = "rules"
"""
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(toml_content, encoding="utf-8")

    cfg = Settings.load(
        config_path=toml_file,
        env_dict={},
    )

    assert cfg.output.mode == "translate"
    assert cfg.output.dir == "Vault/Novels"
    assert cfg.output.download_images is False

    assert cfg.paths.data_dir == "custom_data"
    assert cfg.paths.output_dir == "Vault/Novels"
    assert cfg.paths.progress_dir == "custom_progress"
    assert cfg.paths.issues_file == "custom_issues.md"
    assert cfg.paths.links_file == "custom_links.txt"

    assert cfg.scraper.max_chapters == 2000
    assert cfg.scraper.max_consecutive_errors == 8
    assert cfg.scraper.max_consecutive_timeouts == 4
    assert cfg.scraper.timeout_backoff_base == 45.0
    assert cfg.scraper.playwright_concurrency == 3
    assert cfg.scraper.per_host_concurrency == 2
    assert cfg.scraper.init_stagger == 3.5
    assert cfg.scraper.empty_backoff_schedule == [30, 90, 180]

    assert cfg.http.request_timeout == 90.0
    assert cfg.js_detection.content_ratio == 2.0
    assert cfg.js_detection.min_diff_chars == 600


def test_corrupt_toml_fallback_to_default_without_crash(tmp_path: Path) -> None:
    """Khi config.toml bị lỗi cú pháp, Settings.load không crash mà dùng mặc định."""
    bad_toml = tmp_path / "bad_config.toml"
    bad_toml.write_text("this is invalid toml = = = [", encoding="utf-8")

    cfg = Settings.load(
        config_path=bad_toml,
        env_dict={},
    )
    assert cfg.output.mode == "obsidian"
    assert cfg.scraper.max_chapters == 5000


def test_probe_dir_from_toml_and_apply_cli_overrides(tmp_path: Path) -> None:
    """Kiểm tra suy ra probe_dir từ data_dir/probe_dir trong toml và apply_cli_overrides."""
    toml_auto = tmp_path / "auto.toml"
    toml_auto.write_text('[paths]\ndata_dir = "d1"\n', encoding="utf-8")
    cfg_auto = Settings.load(config_path=toml_auto, env_dict={})
    assert Path(cfg_auto.probe_dir) == Path("d1") / "probe"

    toml_explicit = tmp_path / "explicit.toml"
    toml_explicit.write_text('[paths]\ndata_dir = "d1"\nprobe_dir = "d2/probes"\n', encoding="utf-8")
    cfg_exp = Settings.load(config_path=toml_explicit, env_dict={})
    assert cfg_exp.probe_dir == "d2/probes"

    ns = argparse.Namespace(
        output_mode="translate",
        output_dir="out_ns",
        max_pw_instances=1,
        per_host_concurrency=1,
        max_chapters=12,
    )
    apply_cli_overrides(cfg_exp, ns)
    assert cfg_exp.output.mode == "translate"
    assert cfg_exp.output_dir == "out_ns"
    assert cfg_exp.scraper.playwright_concurrency == 1
    assert cfg_exp.scraper.per_host_concurrency == 1
    assert cfg_exp.scraper.max_chapters == 12
