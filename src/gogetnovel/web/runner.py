"""runner.py — Điều phối chạy song song các task cào web tự động dùng SiteAdapter (0 AI API).

Hỗ trợ:
  - Đọc và phân tích cú pháp links.md / links.txt (URL hợp lệ, comment #).
  - Tra cứu SiteAdapter bắt buộc qua registry; thiếu -> raise AdapterMissingError.
  - Tự khởi tạo IssueReporter riêng cho từng truyện để ghi lỗi thật vào issues.md.
  - Cào các truyện song song qua asyncio.gather với giãn cách init_stagger.
  - Xử lý Ctrl+C an toàn: lưu tiến độ trong asyncio.shield, đóng pool không treo.
  - Tự động lọc lỗi transport/pipe trên Windows khi thoát.
  - Tự động heal missing 0000_Index.md do phiên trước bị Ctrl+C gián đoạn.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from gogetnovel.html.ads import AdsFilter
from gogetnovel.log import IssueReporter
from gogetnovel.models import RunConfig, StoryState
from gogetnovel.settings import get_settings
from gogetnovel.sites.registry import AdapterMissingError, get_adapter
from gogetnovel.sites.registry import normalize_domain as _reg_normalize_domain
from gogetnovel.storage import ProgressStore
from gogetnovel.web.session import ScrapeSession
from gogetnovel.writers.nav_injector import heal_missing_indexes

if TYPE_CHECKING:
    from gogetnovel.sites.base import SiteAdapter

logger = logging.getLogger("gogetnovel.web.runner")

_UNRAISABLE_HOOK_INSTALLED = False


def _install_windows_unraisable_hook() -> None:
    """Chặn cảnh báo ValueError('I/O operation on closed pipe') trong __del__ của Proactor khi thoát."""
    global _UNRAISABLE_HOOK_INSTALLED
    if _UNRAISABLE_HOOK_INSTALLED or sys.platform != "win32":
        return

    orig_hook = sys.unraisablehook

    def _filtered_hook(unraisable: Any) -> None:
        exc_val = getattr(unraisable, "exc_value", None)
        obj = getattr(unraisable, "object", None)
        if isinstance(exc_val, ValueError) and "closed pipe" in str(exc_val).lower():
            obj_name = getattr(obj, "__qualname__", "") or str(obj or "")
            if "Transport" in obj_name or "Proactor" in obj_name:
                return
        orig_hook(unraisable)

    sys.unraisablehook = _filtered_hook
    _UNRAISABLE_HOOK_INSTALLED = True


def silence_windows_transport_errors(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Thiết lập exception handler cho event loop và unraisablehook để dọn lỗi transport/pipe trên Windows."""
    _install_windows_unraisable_hook()
    try:
        target_loop = loop if loop is not None else asyncio.get_running_loop()
    except RuntimeError:
        try:
            target_loop = asyncio.get_event_loop()
        except RuntimeError:
            return

    old_handler = target_loop.get_exception_handler()

    def _handler(current_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        msg = str(context.get("message", "") or "")
        exc = context.get("exception")
        exc_str = str(exc) if exc is not None else ""
        combined = f"{msg} {exc_str}".lower()
        if any(
            kw in combined
            for kw in (
                "i/o operation on closed",
                "transport",
                "pipe",
                "event loop is closed",
            )
        ):
            return
        if old_handler is not None:
            old_handler(current_loop, context)
        else:
            current_loop.default_exception_handler(context)

    target_loop.set_exception_handler(_handler)


async def close_pools(
    pool: Any = None,
    pw_pool: Any = None,
    *,
    timeout: float = 5.0,
) -> None:
    """Đóng DomainSessionPool và PlaywrightPool an toàn trong asyncio.shield, có timeout để không treo."""
    async def _do_close() -> None:
        if pool is not None:
            if hasattr(pool, "close_all"):
                try:
                    await pool.close_all()
                except Exception as e:
                    logger.warning("Đóng DomainSessionPool thất bại: %s", e)
            elif hasattr(pool, "close"):
                try:
                    await pool.close()
                except Exception as e:
                    logger.warning("Đóng pool thất bại: %s", e)

        if pw_pool is not None and hasattr(pw_pool, "close"):
            try:
                await pw_pool.close()
            except Exception as e:
                logger.warning("Đóng PlaywrightPool thất bại: %s", e)

    try:
        await asyncio.wait_for(asyncio.shield(_do_close()), timeout=timeout)
    except TimeoutError:
        logger.warning("Hết thời gian chờ (%.1fs) khi đóng pools — bỏ qua để thoát an toàn", timeout)
    except Exception as e:
        logger.warning("Lỗi khi đóng pools: %s", e)


def normalize_domain(domain_or_url: str) -> str:
    """Chuẩn hóa domain: chữ thường, bỏ www., bỏ port và đường dẫn nếu có."""
    return _reg_normalize_domain(domain_or_url)


def is_valid_url(url: str) -> bool:
    """Kiểm tra URL có hợp lệ (scheme http/https và có netloc)."""
    try:
        p = urlparse(url.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def parse_links(content_or_path: str | Path) -> list[str]:
    """Phân tích nội dung hoặc file links -> danh sách URL hợp lệ."""
    text: str
    if isinstance(content_or_path, Path):
        text = content_or_path.read_text(encoding="utf-8")
    elif isinstance(content_or_path, str) and "\n" not in content_or_path and Path(content_or_path).is_file():
        text = Path(content_or_path).read_text(encoding="utf-8")
    else:
        text = str(content_or_path)

    urls: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue

        if line.lower().startswith("!relearn"):
            logger.warning(
                "Bỏ qua chỉ thị cũ '%s' — hãy sửa src/gogetnovel/sites/<domain>.py hoặc chạy `gogetnovel probe`.",
                line,
            )
            continue

        if is_valid_url(line):
            urls.append(line)
        else:
            logger.warning("Bỏ qua URL không hợp lệ: %r", line)

    return urls


async def run_novel_task(
    url: str,
    *,
    index: int = 0,
    pool: Any,
    pw_pool: Any = None,
    adapter: SiteAdapter | None = None,
    progress_store: ProgressStore | None = None,
    run_config: RunConfig | None = None,
    from_chapter: int | None = None,
    to_chapter: int | None = None,
    init_stagger: float = 0.0,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_chapter_done: Callable[[], Any] | None = None,
    issue_reporter: IssueReporter | None = None,
    issues_file: str | Path | None = None,
    prefetched_chapters: list[tuple[str, str]] | dict[str, str] | None = None,
    ads_filter: Any = None,
) -> StoryState:
    """Thực hiện tác vụ cào một bộ truyện web qua SiteAdapter (0 request nếu thiếu adapter)."""
    domain = normalize_domain(url)
    cfg = run_config or RunConfig()
    prog_store = progress_store or ProgressStore()

    if index > 0 and init_stagger > 0:
        delay = index * init_stagger
        logger.info("[%s] Task #%d giãn cách khởi động %.1fs...", domain, index, delay)
        await sleep_fn(delay)

    site_adapter = adapter or get_adapter(url)
    session_ads = ads_filter if ads_filter is not None else AdsFilter.load(domain)

    task_reporter = issue_reporter
    if task_reporter is None:
        target_issues = (
            Path(issues_file)
            if issues_file is not None
            else Path(get_settings().paths.issues_file)
        )
        task_reporter = IssueReporter(domain=domain, issues_file=target_issues)

    session = ScrapeSession(
        start_url=url,
        adapter=site_adapter,
        pool=pool,
        pw_pool=pw_pool,
        progress_store=prog_store,
        run_config=cfg,
        ads_filter=session_ads,
        issue_reporter=task_reporter,
        prefetched_chapters=prefetched_chapters,
        from_chapter=from_chapter,
        to_chapter=to_chapter,
        sleep_fn=sleep_fn,
        on_chapter_done=on_chapter_done,
    )

    return await session.run()


async def run_web_tasks(
    urls_or_file: list[str] | str | Path,
    *,
    pool: Any,
    pw_pool: Any = None,
    progress_store: ProgressStore | None = None,
    run_config: RunConfig | None = None,
    from_chapter: int | None = None,
    to_chapter: int | None = None,
    init_stagger: float | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_chapter_done: Callable[[], Any] | None = None,
    issue_reporter: IssueReporter | None = None,
    issues_file: str | Path | None = None,
    auto_heal_indexes: bool = True,
    close_pools_on_finish: bool = False,
) -> list[StoryState | Exception]:
    """Chạy song song các tác vụ cào truyện web từ danh sách URL hoặc file links."""
    silence_windows_transport_errors()

    prog_store = progress_store or ProgressStore()
    cfg = run_config or RunConfig()

    if auto_heal_indexes and cfg.output_dir:
        try:
            await heal_missing_indexes(cfg.output_dir)
        except Exception as e:
            logger.warning("[Heal] Tự động sửa Index gặp lỗi: %s", e)

    urls: list[str] = []
    if isinstance(urls_or_file, (str, Path)):
        urls = parse_links(urls_or_file)
    else:
        urls = [u.strip() for u in urls_or_file if is_valid_url(u)]

    if not urls:
        logger.warning("Không có URL hợp lệ nào để cào.")
        return []

    if init_stagger is None:
        init_stagger = get_settings().scraper.init_stagger

    logger.info(
        "Bắt đầu điều phối %d truyện web (init_stagger=%.1fs)...",
        len(urls),
        init_stagger,
    )

    tasks = [
        run_novel_task(
            url,
            index=i,
            pool=pool,
            pw_pool=pw_pool,
            progress_store=prog_store,
            run_config=cfg,
            from_chapter=from_chapter,
            to_chapter=to_chapter,
            init_stagger=init_stagger,
            sleep_fn=sleep_fn,
            on_chapter_done=on_chapter_done,
            issue_reporter=issue_reporter,
            issues_file=issues_file,
        )
        for i, url in enumerate(urls)
    ]

    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, asyncio.CancelledError):
                raise res
        return list(results)
    except asyncio.CancelledError:
        logger.warning("⚠️ Nhận tín hiệu dừng (Ctrl+C). Tiến độ đã được lưu trong asyncio.shield.")
        raise
    finally:
        if close_pools_on_finish:
            await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)


__all__ = [
    "AdapterMissingError",
    "close_pools",
    "is_valid_url",
    "normalize_domain",
    "parse_links",
    "run_novel_task",
    "run_web_tasks",
    "silence_windows_transport_errors",
]
