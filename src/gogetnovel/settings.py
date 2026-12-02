"""Settings (dataclass): nạp cấu hình từ config.toml + os.environ + CLI (0 API key).

Thứ tự ưu tiên nguồn cấu hình:
    CLI flag > Biến môi trường (os.environ) > config.toml > Mặc định trong code.

Các mục cấu hình cũ như [ai] hoặc [epub] trong config.toml người dùng sẽ được bỏ qua nhẹ nhàng.
"""
from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _find_project_root() -> Path:
    """Xác định thư mục gốc của dự án (thư mục chứa pyproject.toml hoặc .git)."""
    current = Path(__file__).resolve().parent
    for parent in [current, *current.parents]:
        if (parent / "pyproject.toml").exists() or (parent / ".git").exists():
            return parent
    return Path(__file__).resolve().parent.parent.parent


@dataclass
class OutputSettings:
    """Cấu hình định dạng và thư mục đầu ra ([output])."""

    mode: str = "obsidian"  # obsidian | translate | raw
    dir: str = "output"
    download_images: bool = True


@dataclass
class PathsSettings:
    """Cấu hình đường dẫn tập tin và thư mục dữ liệu ([paths])."""

    data_dir: str = "data"
    learn_cache_dir: str = "data/learn_cache"
    output_dir: str = "output"
    progress_dir: str = "progress"
    issues_file: str = "issues.md"
    links_file: str = "input/links.txt"


@dataclass
class ScraperSettings:
    """Cấu hình giới hạn an toàn và vòng lặp cào ([scraper])."""

    max_chapters: int = 5000
    max_consecutive_errors: int = 5
    max_consecutive_timeouts: int = 3
    timeout_backoff_base: float = 30.0
    playwright_concurrency: int = 2
    per_host_concurrency: int = 3
    init_stagger: float = 2.0
    empty_backoff_schedule: list[int] = field(default_factory=lambda: [60, 120, 300])


@dataclass
class LearningSettings:
    """Cấu hình thu thập mẫu cho luồng học qua Skill ([learning])."""

    samples: int = 5
    min_content: int = 300
    profile_max_age_days: int = 30


@dataclass
class HttpSettings:
    """Cấu hình kết nối HTTP ([http])."""

    request_timeout: float = 60.0


@dataclass
class JsDetectionSettings:
    """Ngưỡng nhận diện site cần Playwright ([js_detection])."""

    content_ratio: float = 1.5
    min_diff_chars: int = 500


@dataclass
class Settings:
    """Tổng hợp cấu hình toàn bộ ứng dụng GoGetNovel (không phụ thuộc API key)."""

    output: OutputSettings = field(default_factory=OutputSettings)
    paths: PathsSettings = field(default_factory=PathsSettings)
    scraper: ScraperSettings = field(default_factory=ScraperSettings)
    learning: LearningSettings = field(default_factory=LearningSettings)
    http: HttpSettings = field(default_factory=HttpSettings)
    js_detection: JsDetectionSettings = field(default_factory=JsDetectionSettings)

    # ── Convenience properties ───────────────────────────────────────────────

    @property
    def output_mode(self) -> str:
        return self.output.mode

    @property
    def output_dir(self) -> str:
        return self.paths.output_dir

    @property
    def download_images(self) -> bool:
        return self.output.download_images

    @property
    def profiles_file(self) -> str:
        return str(Path(self.paths.data_dir) / "site_profiles.json")

    @property
    def ads_db_file(self) -> str:
        return str(Path(self.paths.data_dir) / "ads_keywords.json")

    @property
    def url_classifications_file(self) -> str:
        return str(Path(self.paths.data_dir) / "url_classifications.json")

    @property
    def learn_cache_dir(self) -> str:
        return self.paths.learn_cache_dir

    # ── Factory Loader ────────────────────────────────────────────────────────

    @classmethod
    def load(
        cls,
        cli_args: dict[str, Any] | Any | None = None,
        *,
        config_path: Path | str | None = None,
        env_dict: dict[str, str] | None = None,
        project_root: Path | str | None = None,
    ) -> Settings:
        """Khởi tạo Settings theo thứ tự ưu tiên: CLI > env > config.toml > default."""
        root = Path(project_root) if project_root else _find_project_root()

        # 1. Mặc định
        cfg = cls()

        # 2. Đọc config.toml (nếu có) — bỏ qua nhẹ nhàng các mục cũ như [ai], [epub]
        toml_file = Path(config_path) if config_path else (root / "config.toml")
        toml_data: dict[str, Any] = {}
        if toml_file.exists():
            try:
                with open(toml_file, "rb") as f:
                    toml_data = tomllib.load(f) or {}
            except (tomllib.TOMLDecodeError, OSError) as e:
                logger.warning("Không thể đọc file config.toml (%s): %s — dùng mặc định.", toml_file, e)

        if toml_data:
            _apply_toml(cfg, toml_data)

        # 3. Nạp biến môi trường
        merged_env: dict[str, str] = dict(env_dict) if env_dict is not None else dict(os.environ)
        _apply_env(cfg, merged_env)

        # 4. Ghi đè bằng CLI arguments
        if cli_args is not None:
            _apply_cli(cfg, cli_args)

        return cfg


def _apply_toml(cfg: Settings, data: dict[str, Any]) -> None:
    """Ghi đè cấu hình từ dữ liệu config.toml (tự động bỏ qua các mục không còn dùng)."""
    # [output]
    out_sec = data.get("output", {})
    if isinstance(out_sec, dict):
        if "mode" in out_sec:
            cfg.output.mode = str(out_sec["mode"])
        if "dir" in out_sec:
            cfg.output.dir = str(out_sec["dir"])
            cfg.paths.output_dir = str(out_sec["dir"])
        if "download_images" in out_sec:
            cfg.output.download_images = bool(out_sec["download_images"])

    # [paths]
    paths_sec = data.get("paths", {})
    if isinstance(paths_sec, dict):
        if "data_dir" in paths_sec:
            cfg.paths.data_dir = str(paths_sec["data_dir"])
            if "learn_cache_dir" not in paths_sec:
                cfg.paths.learn_cache_dir = str(Path(cfg.paths.data_dir) / "learn_cache")
        if "learn_cache_dir" in paths_sec:
            cfg.paths.learn_cache_dir = str(paths_sec["learn_cache_dir"])
        if "output_dir" in paths_sec:
            cfg.paths.output_dir = str(paths_sec["output_dir"])
            cfg.output.dir = str(paths_sec["output_dir"])
        if "progress_dir" in paths_sec:
            cfg.paths.progress_dir = str(paths_sec["progress_dir"])
        if "issues_file" in paths_sec:
            cfg.paths.issues_file = str(paths_sec["issues_file"])
        if "links_file" in paths_sec:
            cfg.paths.links_file = str(paths_sec["links_file"])

    # [scraper]
    scr_sec = data.get("scraper", {})
    if isinstance(scr_sec, dict):
        if "max_chapters" in scr_sec:
            cfg.scraper.max_chapters = int(scr_sec["max_chapters"])
        if "max_consecutive_errors" in scr_sec:
            cfg.scraper.max_consecutive_errors = int(scr_sec["max_consecutive_errors"])
        if "max_consecutive_timeouts" in scr_sec:
            cfg.scraper.max_consecutive_timeouts = int(scr_sec["max_consecutive_timeouts"])
        if "timeout_backoff_base" in scr_sec:
            cfg.scraper.timeout_backoff_base = float(scr_sec["timeout_backoff_base"])
        if "playwright_concurrency" in scr_sec:
            cfg.scraper.playwright_concurrency = int(scr_sec["playwright_concurrency"])
        if "per_host_concurrency" in scr_sec:
            cfg.scraper.per_host_concurrency = int(scr_sec["per_host_concurrency"])
        if "init_stagger" in scr_sec:
            cfg.scraper.init_stagger = float(scr_sec["init_stagger"])
        if "empty_backoff_schedule" in scr_sec:
            cfg.scraper.empty_backoff_schedule = [int(x) for x in scr_sec["empty_backoff_schedule"]]

    # [learning]
    learn_sec = data.get("learning", {})
    if isinstance(learn_sec, dict):
        if "samples" in learn_sec:
            cfg.learning.samples = int(learn_sec["samples"])
        elif "chapters" in learn_sec:
            # Tương thích ngược với config.toml cũ
            cfg.learning.samples = int(learn_sec["chapters"])
        if "min_content" in learn_sec:
            cfg.learning.min_content = int(learn_sec["min_content"])
        if "profile_max_age_days" in learn_sec:
            cfg.learning.profile_max_age_days = int(learn_sec["profile_max_age_days"])

    # [http]
    http_sec = data.get("http", {})
    if isinstance(http_sec, dict):
        if "request_timeout" in http_sec:
            cfg.http.request_timeout = float(http_sec["request_timeout"])

    # [js_detection]
    js_sec = data.get("js_detection", {})
    if isinstance(js_sec, dict):
        if "content_ratio" in js_sec:
            cfg.js_detection.content_ratio = float(js_sec["content_ratio"])
        if "min_diff_chars" in js_sec:
            cfg.js_detection.min_diff_chars = int(js_sec["min_diff_chars"])


def _apply_env(cfg: Settings, env: dict[str, str | None]) -> None:
    """Ghi đè cấu hình từ biến môi trường."""
    pw_env = env.get("PW_MAX_CONCURRENCY") or env.get("PLAYWRIGHT_CONCURRENCY")
    if pw_env:
        try:
            cfg.scraper.playwright_concurrency = int(str(pw_env).strip())
        except ValueError:
            pass

    ph_env = env.get("PER_HOST_MAX_CONCURRENCY") or env.get("PER_HOST_CONCURRENCY")
    if ph_env:
        try:
            cfg.scraper.per_host_concurrency = int(str(ph_env).strip())
        except ValueError:
            pass

    if env.get("OUTPUT_MODE"):
        cfg.output.mode = str(env["OUTPUT_MODE"]).strip()
    out_dir_env = env.get("OUTPUT_DIR")
    if out_dir_env:
        d = str(out_dir_env).strip()
        cfg.output.dir = d
        cfg.paths.output_dir = d
    if env.get("LINKS_FILE"):
        cfg.paths.links_file = str(env["LINKS_FILE"]).strip()
    if env.get("ISSUES_FILE"):
        cfg.paths.issues_file = str(env["ISSUES_FILE"]).strip()
    if env.get("LEARN_CACHE_DIR"):
        cfg.paths.learn_cache_dir = str(env["LEARN_CACHE_DIR"]).strip()


def _apply_cli(cfg: Settings, args: dict[str, Any] | Any) -> None:
    """Ghi đè cấu hình từ tham số dòng lệnh (CLI)."""
    arg_dict = args if isinstance(args, dict) else vars(args)

    if arg_dict.get("output_mode"):
        cfg.output.mode = str(arg_dict["output_mode"])
    if arg_dict.get("output_dir"):
        d = str(arg_dict["output_dir"])
        cfg.output.dir = d
        cfg.paths.output_dir = d
    if arg_dict.get("max_pw_instances") is not None:
        cfg.scraper.playwright_concurrency = int(arg_dict["max_pw_instances"])
    if arg_dict.get("per_host_concurrency") is not None:
        cfg.scraper.per_host_concurrency = int(arg_dict["per_host_concurrency"])
    if arg_dict.get("max_chapters") is not None:
        cfg.scraper.max_chapters = int(arg_dict["max_chapters"])


# Global singleton access
_ACTIVE_SETTINGS: Settings | None = None


def get_settings() -> Settings:
    """Lấy hoặc khởi tạo cấu hình singleton cho ứng dụng."""
    global _ACTIVE_SETTINGS
    if _ACTIVE_SETTINGS is None:
        _ACTIVE_SETTINGS = Settings.load()
    return _ACTIVE_SETTINGS


def set_settings(settings: Settings | None) -> None:
    """Gán cấu hình singleton (thường dùng cho test hoặc sau khi parse CLI)."""
    global _ACTIVE_SETTINGS
    _ACTIVE_SETTINGS = settings
