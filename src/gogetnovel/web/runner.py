"""runner.py — Điều phối chạy song song các task cào web tự động (0 AI API).

Hỗ trợ:
  - Đọc và phân tích cú pháp links.md / links.txt: URL hợp lệ, comment #, !relearn <domain>.
  - Kiểm tra profile bắt buộc qua ProfileStore; nếu thiếu hoặc chưa usable -> raise ProfileMissingError.
  - Cào các truyện song song qua asyncio.gather với giãn cách init_stagger.
  - Xử lý Ctrl+C an toàn: lưu tiến độ trong asyncio.shield, đóng pool không treo.
  - Tự động lọc lỗi transport/pipe trên Windows khi thoát.
  - Tự động heal missing 0000_Index.md do phiên trước bị Ctrl+C gián đoạn.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gogetnovel.html.ads import AdsFilter
from gogetnovel.log import IssueReporter
from gogetnovel.models import RunConfig, SiteProfile, StoryState
from gogetnovel.settings import get_settings
from gogetnovel.storage import ProfileStore, ProgressStore
from gogetnovel.web.session import ScrapeSession
from gogetnovel.web.start import ClassificationStore, resolve_start_url
from gogetnovel.writers.nav_injector import heal_missing_indexes

logger = logging.getLogger("gogetnovel.web.runner")


class ProfileMissingError(RuntimeError):
    """Báo lỗi khi domain chưa có SiteProfile v3 hợp lệ để cào tự động."""

    def __init__(self, domain: str, url: str) -> None:
        self.domain = domain
        self.url = url
        super().__init__(
            f"Domain '{domain}' chưa có profile v3 hợp lệ. "
            f"Hãy chạy Skill GoGetNovel hoặc lệnh: gogetnovel collect {url}"
        )


def silence_windows_transport_errors(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Thiết lập exception handler cho event loop để dọn dẹp lỗi transport/pipe rác khi thoát trên Windows."""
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
    text = domain_or_url.strip().lower()
    if "://" in text:
        text = urlparse(text).netloc
    elif "/" in text:
        text = text.split("/", 1)[0]

    if ":" in text:
        text = text.split(":", 1)[0]
    if text.startswith("www."):
        text = text[4:]
    return text.strip()


def is_valid_url(url: str) -> bool:
    """Kiểm tra URL có hợp lệ (scheme http/https và có netloc)."""
    try:
        p = urlparse(url.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def parse_links(content_or_path: str | Path) -> tuple[list[str], list[str]]:
    """Phân tích nội dung hoặc file links -> (urls, relearn_domains)."""
    text: str
    if isinstance(content_or_path, Path):
        text = content_or_path.read_text(encoding="utf-8")
    elif isinstance(content_or_path, str) and "\n" not in content_or_path and Path(content_or_path).is_file():
        text = Path(content_or_path).read_text(encoding="utf-8")
    else:
        text = str(content_or_path)

    urls: list[str] = []
    relearn_domains: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue

        if line.lower().startswith("!relearn"):
            parts = line.split(None, 1)
            if len(parts) == 2:
                dom = normalize_domain(parts[1])
                if dom:
                    relearn_domains.append(dom)
                    logger.info("Yêu cầu xóa profile để học lại cho domain: %s", dom)
            else:
                logger.warning("Bỏ qua chỉ thị !relearn không hợp lệ: %r", line)
            continue

        if is_valid_url(line):
            urls.append(line)
        else:
            logger.warning("Bỏ qua URL không hợp lệ: %r", line)

    return urls, relearn_domains


async def apply_relearn(
    relearn_domains: list[str],
    profile_store: ProfileStore,
) -> int:
    """Xóa profile của các domain được yêu cầu re-learn (cả dạng thường và www.)."""
    if not relearn_domains:
        return 0

    removed = 0
    for dom in relearn_domains:
        norm = normalize_domain(dom)
        variants = {norm, f"www.{norm}"}
        for v in variants:
            if await profile_store.delete(v):
                removed += 1
                logger.info("Đã xóa profile '%s' để học lại qua Skill", v)
    return removed


async def run_novel_task(
    url: str,
    *,
    index: int = 0,
    pool: Any,
    pw_pool: Any = None,
    profile_store: ProfileStore,
    progress_store: ProgressStore | None = None,
    run_config: RunConfig | None = None,
    init_stagger: float = 0.0,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_chapter_done: Callable[[], Any] | None = None,
    issue_reporter: IssueReporter | None = None,
    classify_cache: ClassificationStore | None = None,
    prefetched_chapters: list[tuple[str, str]] | dict[str, str] | None = None,
    ads_filter: Any = None,
) -> StoryState:
    """Thực hiện tác vụ cào một bộ truyện web (bắt buộc phải có profile trước)."""
    domain = normalize_domain(url)
    cfg = run_config or RunConfig()
    prog_store = progress_store or ProgressStore()

    if index > 0 and init_stagger > 0:
        delay = index * init_stagger
        logger.info("[%s] Task #%d giãn cách khởi động %.1fs...", domain, index, delay)
        await sleep_fn(delay)

    resolved_url = url
    try:
        prefetched_html = None
        if prefetched_chapters:
            if isinstance(prefetched_chapters, dict):
                prefetched_html = prefetched_chapters.get(url)
            else:
                for u, h in prefetched_chapters:
                    if u == url:
                        prefetched_html = h
                        break

        resolved_url, _ = await resolve_start_url(
            url,
            pool=pool,
            pw_pool=pw_pool,
            cache_store=classify_cache,
            prefetched_html=prefetched_html,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("[%s] Phân loại URL thất bại cho %s: %s (dùng URL ban đầu)", domain, url, e)
        resolved_url = url

    resolved_domain = normalize_domain(resolved_url)

    profile: SiteProfile | None = await profile_store.get(resolved_domain)
    if profile is None or not profile.is_usable():
        raise ProfileMissingError(resolved_domain, resolved_url)

    session_ads = ads_filter if ads_filter is not None else AdsFilter.load(resolved_domain)

    session = ScrapeSession(
        start_url=resolved_url,
        profile=profile,
        pool=pool,
        pw_pool=pw_pool,
        progress_store=prog_store,
        profile_store=profile_store,
        run_config=cfg,
        ads_filter=session_ads,
        issue_reporter=issue_reporter,
        prefetched_chapters=prefetched_chapters,
        sleep_fn=sleep_fn,
        on_chapter_done=on_chapter_done,
    )

    return await session.run()


async def run_web_tasks(
    urls_or_file: list[str] | str | Path,
    *,
    pool: Any,
    pw_pool: Any = None,
    profile_store: ProfileStore | None = None,
    progress_store: ProgressStore | None = None,
    run_config: RunConfig | None = None,
    init_stagger: float | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_chapter_done: Callable[[], Any] | None = None,
    issue_reporter: IssueReporter | None = None,
    classify_cache: ClassificationStore | None = None,
    auto_heal_indexes: bool = True,
    close_pools_on_finish: bool = False,
) -> list[StoryState | Exception]:
    """Chạy song song các tác vụ cào truyện web từ danh sách URL hoặc file links."""
    silence_windows_transport_errors()

    prof_store = profile_store or ProfileStore()
    prog_store = progress_store or ProgressStore()
    cfg = run_config or RunConfig()

    if auto_heal_indexes and cfg.output_dir:
        try:
            await heal_missing_indexes(cfg.output_dir)
        except Exception as e:
            logger.warning("[Heal] Tự động sửa Index gặp lỗi: %s", e)

    urls: list[str] = []
    if isinstance(urls_or_file, (str, Path)):
        parsed_urls, relearn_domains = parse_links(urls_or_file)
        if relearn_domains:
            await apply_relearn(relearn_domains, prof_store)
        urls = parsed_urls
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
            profile_store=prof_store,
            progress_store=prog_store,
            run_config=cfg,
            init_stagger=init_stagger,
            sleep_fn=sleep_fn,
            on_chapter_done=on_chapter_done,
            issue_reporter=issue_reporter,
            classify_cache=classify_cache,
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
    "ProfileMissingError",
    "apply_relearn",
    "close_pools",
    "is_valid_url",
    "normalize_domain",
    "parse_links",
    "run_novel_task",
    "run_web_tasks",
    "silence_windows_transport_errors",
]
