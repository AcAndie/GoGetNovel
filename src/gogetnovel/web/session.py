"""ScrapeSession: vòng lặp cào web thuần Python dùng SiteAdapter (TOC-first + Next-link fallback)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urlparse

from bs4 import BeautifulSoup

from gogetnovel.extract.nav import find_next_url
from gogetnovel.html.cleaner import strip_duplicate_title_header, strip_nav_edges
from gogetnovel.images.stage import apply_image_stage
from gogetnovel.images.web import WebImageFetcher, download_cover_image
from gogetnovel.log import IssueReporter
from gogetnovel.models import (
    BookInfo,
    ChapterData,
    ChapterRef,
    CleanedChapter,
    RunConfig,
    StoryState,
)
from gogetnovel.net.http import (
    CloudflareBlockedError,
    HttpError,
    RateLimitedError,
    fetch_page,
    get_delay,
    is_cloudflare_challenge,
)
from gogetnovel.sites.base import SiteAdapter
from gogetnovel.sites.registry import get_adapter
from gogetnovel.storage import (
    ProgressStore,
    make_story_key,
    resolve_story_output_dir,
)
from gogetnovel.web.start import (
    build_story_id_regex,
    extract_story_title,
    resolve_start_url,
    story_id_ok,
)
from gogetnovel.writers.base import ChapterWriter
from gogetnovel.writers.factory import build_writer
from gogetnovel.writers.nav_injector import inject_nav_and_index

logger = logging.getLogger(__name__)

# ── Hằng số các bộ bảo vệ ────────────────────────────────────────────────────

MAX_EMPTY_STREAK: int = 5
MAX_CONSECUTIVE_ERRORS: int = 5
MAX_CONSECUTIVE_TIMEOUTS: int = 3
TIMEOUT_BACKOFF_BASE: float = 30.0
EMPTY_BACKOFF_SCHEDULE: list[float] = [60.0, 120.0, 300.0]
MAX_CHAPTERS: int = 5000
_CANCEL_SAVE_TIMEOUT_SEC: float = 3.0

_JUNK_PATTERNS = [
    re.compile(r"<title>\s*404\b[^<]*</title>", re.IGNORECASE),
    re.compile(r"<title>\s*(?:page\s+)?not\s+found\b[^<]*</title>", re.IGNORECASE),
    re.compile(r"<title>\s*(?:internal\s+server\s+)?error\b[^<]*</title>", re.IGNORECASE),
    re.compile(r"<title>\s*access\s+denied\b[^<]*</title>", re.IGNORECASE),
    re.compile(r"<title>\s*forbidden\b[^<]*</title>", re.IGNORECASE),
]

# HTTP 429 KHÔNG nằm trong _JUNK_STATUSES (429 là rate limit tạm thời, không phải hết truyện)
_JUNK_STATUSES = frozenset({400, 401, 403, 404, 410, 500, 502, 503, 504})


class Outcome(StrEnum):
    """Kết quả xử lý từng chương trong ScrapeSession."""

    WROTE = "WROTE"
    EMPTY = "EMPTY"
    DUPLICATE = "DUPLICATE"
    END = "END"
    BLOCKED = "BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    ERROR = "ERROR"


@dataclass
class StepResult:
    """Thông tin chi tiết kết quả một bước cào chương."""

    outcome: Outcome
    url: str
    next_url: str | None = None
    chapter_num: int = 0
    title: str | None = None
    filepath: Path | None = None
    detail: str | None = None


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_fingerprint(content: str) -> str:
    """Tạo mã băm MD5 16 ký tự từ nội dung chương đã chuẩn hóa khoảng trắng."""
    normalized = re.sub(r"\s+", " ", content.strip())
    return hashlib.md5(normalized.encode("utf-8", errors="replace")).hexdigest()[:16]


def is_junk_page(html: str, status: int = 200) -> bool:
    """Kiểm tra trang lỗi/rỗng (404, 403, 500, HTML < 200 ký tự). Không coi 429 là junk."""
    if not html or len(html.strip()) < 200:
        return True
    if status in _JUNK_STATUSES:
        return True
    sample = html[:2000]
    return any(pattern.search(sample) for pattern in _JUNK_PATTERNS)


def _norm_url(url: str | None) -> str:
    """Chuẩn hóa URL để so khớp seen/TOC chính xác (bỏ fragment và dấu / cuối)."""
    if not url:
        return ""
    defrag, _ = urldefrag(url.strip())
    return defrag.rstrip("/")


def _is_fatal_browser_error(msg: str) -> bool:
    """Nhận diện lỗi hạ tầng Playwright không thể khắc phục bằng retry (vd thiếu Chromium)."""
    low = (msg or "").lower()
    return "executable doesn't exist" in low or "playwright install" in low


class _SessionFetcher:
    """Triển khai Fetcher bọc DomainSessionPool / FakePool và prefetched_map của ScrapeSession."""

    def __init__(
        self,
        pool: Any,
        pw_pool: Any,
        prefetched_map: dict[str, str],
    ) -> None:
        self._pool = pool
        self._pw_pool = pw_pool
        self._prefetched_map = prefetched_map

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        if url in self._prefetched_map:
            return 200, self._prefetched_map.pop(url)

        if hasattr(self._pool, "is_cf_domain"):
            return await fetch_page(
                url,
                self._pool,
                pw_pool=self._pw_pool,
                profile={"requires_playwright": use_playwright},
                referer=referer,
            )

        try:
            res = await self._pool.fetch(url, referer=referer)
        except TypeError:
            res = await self._pool.fetch(url)

        if isinstance(res, tuple) and len(res) == 2:
            status, html = int(res[0]), str(res[1] or "")
        else:
            status = int(getattr(res, "status_code", 200))
            html = str(getattr(res, "text", "") or "")

        if status == 429 and not html.strip():
            raise RateLimitedError(url, status_code=429, detail="HTML body is empty")
        return status, html

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        status, text = await self.get_html(url, referer=referer, use_playwright=use_playwright)
        if not text or not text.strip():
            raise HttpError(f"Empty JSON response from {url} (status={status})")

        stripped = text.strip()
        try:
            return status, json.loads(stripped)
        except json.JSONDecodeError as orig_err:
            if stripped.startswith("<"):
                soup = await asyncio.to_thread(BeautifulSoup, stripped, "html.parser")
                pre = soup.find("pre")
                if pre is not None:
                    try:
                        return status, json.loads(pre.get_text(strip=True))
                    except json.JSONDecodeError:
                        pass
            raise HttpError(f"Invalid JSON from {url}: {orig_err}") from None

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        if hasattr(self._pool, "fetch_bytes"):
            return await self._pool.fetch_bytes(url, referer=referer)
        raise HttpError(f"Pool does not support fetch_bytes for {url}")


# ── ScrapeSession ─────────────────────────────────────────────────────────────

class ScrapeSession:
    """Quản lý trạng thái và vòng lặp cào cho một bộ truyện web (0 AI API)."""

    def __init__(
        self,
        start_url: str,
        adapter: SiteAdapter | None = None,
        pool: Any = None,
        *,
        pw_pool: Any = None,
        progress_store: ProgressStore | None = None,
        run_config: RunConfig | None = None,
        ads_filter: Any = None,
        issue_reporter: IssueReporter | None = None,
        writer: ChapterWriter | None = None,
        prefetched_chapters: list[tuple[str, str]] | dict[str, str] | None = None,
        story_key: str | None = None,
        from_chapter: int | None = None,
        to_chapter: int | None = None,
        max_chapters: int | None = None,
        max_empty_streak: int = MAX_EMPTY_STREAK,
        max_consecutive_errors: int = MAX_CONSECUTIVE_ERRORS,
        max_consecutive_timeouts: int = MAX_CONSECUTIVE_TIMEOUTS,
        timeout_backoff_base: float = TIMEOUT_BACKOFF_BASE,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_chapter_done: Callable[[], Any] | None = None,
    ) -> None:
        if from_chapter is not None and to_chapter is not None and from_chapter > to_chapter:
            raise ValueError(f"from_chapter ({from_chapter}) không thể lớn hơn to_chapter ({to_chapter})")

        self.start_url = start_url
        self.domain = urlparse(start_url).netloc.lower()
        self.adapter: SiteAdapter = adapter if adapter is not None else get_adapter(start_url)
        self.pool = pool
        self.pw_pool = pw_pool
        self.progress_store = progress_store or ProgressStore()
        self.run_config = run_config or RunConfig()
        self.ads_filter = ads_filter
        self.issue_reporter = issue_reporter
        self._custom_writer = writer
        self.writer: ChapterWriter | None = writer

        if isinstance(prefetched_chapters, dict):
            self.prefetched_map: dict[str, str] = dict(prefetched_chapters)
        elif prefetched_chapters:
            self.prefetched_map = {u: h for u, h in prefetched_chapters}
        else:
            self.prefetched_map = {}

        self._fetcher = _SessionFetcher(self.pool, self.pw_pool, self.prefetched_map)
        self._uses_default_fetch_chapter = type(self.adapter).fetch_chapter is SiteAdapter.fetch_chapter

        self.story_key = story_key or make_story_key(start_url, self.run_config.output_dir)
        self.from_chapter = from_chapter
        self.to_chapter = to_chapter
        self.max_chapters = (
            max_chapters
            if max_chapters is not None
            else (self.run_config.max_chapters or MAX_CHAPTERS)
        )
        self.max_empty_streak = max_empty_streak
        self.max_consecutive_errors = max_consecutive_errors
        self.max_consecutive_timeouts = max_consecutive_timeouts
        self.timeout_backoff_base = timeout_backoff_base
        self.sleep_fn = sleep_fn
        self.on_chapter_done = on_chapter_done

        self.state: StoryState = StoryState(story_key=self.story_key, start_url=start_url)
        self.visited_urls: set[str] = set()
        self._visited_norm: set[str] = set()
        self.fingerprints: set[str] = set()
        self.output_dir: Path = Path(self.run_config.output_dir)

        self.book_info: BookInfo | None = None
        self._toc_mode: bool = False
        self._toc_queue: list[tuple[int, ChapterRef]] = []
        self._toc_reaches_end: bool = False
        self._toc_fetched_network: bool = False

        self.consecutive_empty: int = 0
        self.consecutive_errors: int = 0
        self.consecutive_timeouts: int = 0
        self._initialized: bool = False

    def _maybe_set_clean_story_name(self, candidate: str | None) -> None:
        """Đặt story_name_clean cho truyện mới (chưa khóa output_dir_final) để đặt tên thư mục đẹp."""
        if not candidate:
            return
        cleaned = candidate.strip()
        if not cleaned or cleaned.lower() in {"unknown novel", "unknown title", "untitled"}:
            return
        if not self.state.story_name_clean and not self.state.output_dir_final and self.state.chapter_count == 0:
            self.state.story_name_clean = cleaned

    def _init_runtime_components(self, *, create_dir: bool = True) -> None:
        """Khởi tạo thư mục output, Writer, IssueReporter label và AdsFilter."""
        self.output_dir = resolve_story_output_dir(self.state, self.run_config.output_dir)
        if create_dir:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            if self._custom_writer is None:
                self.writer = build_writer(self.output_dir, self.run_config)

        story_display = (
            self.state.story_name_clean
            or self.state.story_title
            or (self.book_info.title if self.book_info else None)
            or self.domain
        )
        if self.issue_reporter:
            self.issue_reporter.set_story_label(story_display)

        if self.ads_filter is not None:
            if hasattr(self.ads_filter, "set_story_title"):
                self.ads_filter.set_story_title(
                    self.state.story_name_clean
                    or self.state.story_title
                    or (self.book_info.title if self.book_info else None)
                )
            if self.adapter.ads_keywords and hasattr(self.ads_filter, "apply_verified"):
                self.ads_filter.apply_verified(list(self.adapter.ads_keywords))

    def _find_next_no_slug(self, html: str, url: str) -> str | None:
        """Tìm next_url từ HTML hiện có mà không dùng slug_increment."""
        soup = BeautifulSoup(html, "lxml")
        next_sel = getattr(self.adapter, "next_selector", None)
        nav_type = getattr(self.adapter, "nav_type", None)
        next_url, _ = find_next_url(
            soup,
            url,
            {"next_selector": next_sel, "nav_type": nav_type},
            allow_slug_increment=False,
        )
        return next_url

    async def setup(self) -> str | None:
        """Khởi tạo trạng thái truyện, ưu tiên TOC-first, fallback Next-link khi không có TOC."""
        self.state = await self.progress_store.load_or_create(
            self.start_url,
            story_key=self.story_key,
            base_output_dir=self.run_config.output_dir,
        )
        self.visited_urls, self.fingerprints = await self.progress_store.load_seen(self.state.story_key)
        self._visited_norm = {_norm_url(u) for u in self.visited_urls if u}

        self._toc_mode = False
        self._toc_queue = []
        self._toc_reaches_end = False
        self._toc_fetched_network = False

        # 1. Nhánh TOC-first (nếu adapter hỗ trợ và suy ra được URL mục lục)
        if self.adapter.has_toc_support():
            toc_url = self.adapter.to_toc_url(self.start_url)
            if toc_url is not None:
                was_prefetched = toc_url in self.prefetched_map
                book: BookInfo | None = None
                try:
                    book = await self.adapter.fetch_toc(toc_url, self._fetcher)
                except asyncio.CancelledError:
                    raise
                except CloudflareBlockedError as e:
                    if self.issue_reporter:
                        self.issue_reporter.report("BLOCKED", toc_url, detail=str(e)[:120])
                    self._init_runtime_components(create_dir=False)
                    self._initialized = True
                    return None
                except RateLimitedError as e:
                    if self.issue_reporter:
                        self.issue_reporter.report("RATE_LIMITED", toc_url, detail=str(e)[:120])
                    self._init_runtime_components(create_dir=False)
                    self._initialized = True
                    return None
                except Exception as e:
                    logger.warning("[%s] Tải TOC thất bại cho %s: %s", self.domain, toc_url, e)
                    if not self.state.current_url or _is_fatal_browser_error(str(e)):
                        if self.issue_reporter:
                            self.issue_reporter.report("ERROR", toc_url, detail=f"TOC failed: {str(e)[:120]}")
                        self._init_runtime_components(create_dir=False)
                        self._initialized = True
                        return None

                if book is not None and book.chapters:
                    self._toc_mode = True
                    self.book_info = book
                    self._toc_fetched_network = not was_prefetched
                    if book.title and not self.state.story_title:
                        self.state.story_title = book.title
                    self._maybe_set_clean_story_name(book.title)

                    all_items = [
                        (ref.index if ref.index is not None else idx, ref)
                        for idx, ref in enumerate(book.chapters, start=1)
                    ]
                    ranged_items = [
                        (idx, ref)
                        for idx, ref in all_items
                        if (self.from_chapter is None or idx >= self.from_chapter)
                        and (self.to_chapter is None or idx <= self.to_chapter)
                    ]
                    self._toc_reaches_end = (
                        self.to_chapter is None or self.to_chapter >= all_items[-1][0]
                    )
                    self._toc_queue = [
                        (idx, ref)
                        for idx, ref in ranged_items
                        if _norm_url(ref.url) not in self._visited_norm
                    ]

                    if self._toc_queue:
                        if self.state.completed:
                            logger.info(
                                "[%s] Phát hiện %d chương mới trong TOC",
                                self.domain,
                                len(self._toc_queue),
                            )
                            self.state.completed = False
                            self.state.completed_at = None
                            self.state.completed_at_url = None
                        self.state.current_url = self._toc_queue[0][1].url
                    elif not self.state.completed and self._toc_reaches_end and self.from_chapter is None:
                        self.state.mark_completed(all_items[-1][1].url)
                        self.state.current_url = None

                    self._init_runtime_components()
                    if (
                        self.run_config.output_mode == "obsidian"
                        and self.run_config.download_images
                        and book.cover_url
                    ):
                        await download_cover_image(
                            self.pool,
                            book.cover_url,
                            self.output_dir,
                            referer=book.source_url or toc_url,
                        )
                    await self.progress_store.save_state(self.state)
                    self._initialized = True
                    return self._toc_queue[0][1].url if self._toc_queue else None

        # 2. Nhánh Next-link fallback: kiểm tra chương mới nếu truyện đã hoàn thành
        if self.state.completed:
            last_url = (
                self.state.completed_at_url
                or self.state.last_scraped_url
                or self.state.current_url
            )
            if last_url:
                logger.info("[%s] Truyện đã hoàn thành — kiểm tra chương mới từ %s", self.domain, last_url)
                try:
                    status, html = await self._fetcher.get_html(
                        last_url,
                        use_playwright=self.adapter.requires_playwright,
                    )
                    if html and not is_junk_page(html, status):
                        chap_res = await asyncio.to_thread(self.adapter.parse_chapter, html, last_url)
                        next_url = chap_res.next_url
                        if (
                            next_url
                            and _norm_url(next_url) not in self._visited_norm
                            and story_id_ok(next_url, self.state.story_id_regex)
                        ):
                            logger.info("[%s] Phát hiện chương mới: %s", self.domain, next_url)
                            self.state.completed = False
                            self.state.completed_at = None
                            self.state.completed_at_url = None
                            self.state.current_url = next_url
                            await self.progress_store.save_state(self.state)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("[%s] Kiểm tra chương mới thất bại: %s", self.domain, e)

            if self.state.completed:
                self._initialized = True
                return None

        # 3. Xác định URL bắt đầu / resume cho Next-link mode
        if self.state.current_url:
            current_url = self.state.current_url
        elif self.adapter.is_chapter_url(self.start_url):
            current_url = self.start_url
            self.state.current_url = current_url
        else:
            prefetched_start = self.prefetched_map.get(self.start_url)
            resolved_url, classification = await resolve_start_url(
                self.start_url,
                pool=self.pool,
                pw_pool=self.pw_pool,
                prefetched_html=prefetched_start,
            )
            if classification.story_title and not self.state.story_title:
                self.state.story_title = classification.story_title
            self._maybe_set_clean_story_name(classification.story_title)
            current_url = resolved_url
            self.state.current_url = current_url

        # 4. Khóa Story-ID regex để chống nhảy sang truyện khác
        if not self.state.story_id_locked:
            sid_regex = build_story_id_regex(current_url) or build_story_id_regex(self.start_url)
            if sid_regex:
                self.state.story_id_regex = sid_regex
                self.state.story_id_locked = True

        self._init_runtime_components()
        await self.progress_store.save_state(self.state)
        self._initialized = True
        return current_url

    async def step(
        self,
        url: str,
        *,
        prefetched_html: str | None = None,
        chapter_index: int | None = None,
        fallback_title: str | None = None,
        volume: str | None = None,
    ) -> StepResult:
        """Xử lý một chương đơn lẻ qua SiteAdapter và trả về StepResult."""
        if not self._initialized:
            await self.setup()

        target_index = chapter_index if chapter_index is not None else (self.state.chapter_count + 1)
        norm_url = _norm_url(url)

        # ── Guard 1: URL đã thăm -> tìm next (không dùng slug_increment) thay vì cào lại ──
        if norm_url in self._visited_norm or url in self.visited_urls:
            if self._toc_mode:
                return StepResult(
                    outcome=Outcome.DUPLICATE,
                    url=url,
                    next_url=None,
                    chapter_num=self.state.chapter_count,
                    detail="already_visited_url",
                )

            try:
                if prefetched_html is not None:
                    html = prefetched_html
                else:
                    _, html = await self._fetcher.get_html(
                        url,
                        referer=self.state.last_scraped_url,
                        use_playwright=self.adapter.requires_playwright,
                    )
                next_url = await asyncio.to_thread(self._find_next_no_slug, html, url)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[%s] Không thể tìm next cho URL đã thăm %s: %s", self.domain, url, e)
                next_url = None

            if (
                next_url
                and _norm_url(next_url) not in self._visited_norm
                and story_id_ok(next_url, self.state.story_id_regex)
            ):
                self.state.current_url = next_url
                await self.progress_store.save_state(self.state)
                return StepResult(
                    outcome=Outcome.DUPLICATE,
                    url=url,
                    next_url=next_url,
                    chapter_num=self.state.chapter_count,
                    detail="already_visited_url",
                )

            return StepResult(
                outcome=Outcome.END,
                url=url,
                next_url=None,
                chapter_num=self.state.chapter_count,
                detail="already_visited_no_next",
            )

        # ── Bước 1: Tải & Parse chương qua SiteAdapter ───────────────────────
        referer_url = self.state.last_scraped_url or (self.book_info.source_url if self.book_info else None)
        raw_html: str | None = prefetched_html
        chap_data: ChapterData

        try:
            if prefetched_html is not None:
                status, html = 200, prefetched_html
                chap_data = await asyncio.to_thread(self.adapter.parse_chapter, html, url)
            elif self._uses_default_fetch_chapter:
                status, html = await self._fetcher.get_html(
                    url,
                    referer=referer_url,
                    use_playwright=self.adapter.requires_playwright,
                )
                raw_html = html

                # Guard 2: HTTP 429 TRƯỚC is_junk_page
                if status == 429:
                    return StepResult(
                        outcome=Outcome.RATE_LIMITED,
                        url=url,
                        chapter_num=target_index,
                        detail=f"HTTP 429 rate limited: {url}",
                    )

                # Guard 3: 403 / Cloudflare / Junk page
                if status == 403 or is_cloudflare_challenge(html):
                    detail_msg = f"HTTP {status}" if status == 403 else "Cloudflare challenge"
                    if self.issue_reporter:
                        self.issue_reporter.report("BLOCKED", url, detail=detail_msg, chapter_num=target_index)
                    return StepResult(
                        outcome=Outcome.BLOCKED,
                        url=url,
                        chapter_num=target_index,
                        detail=detail_msg,
                    )

                if not html or is_junk_page(html, status):
                    return StepResult(
                        outcome=Outcome.END,
                        url=url,
                        chapter_num=target_index,
                        detail=f"junk_page (status={status})",
                    )

                chap_data = await asyncio.to_thread(self.adapter.parse_chapter, html, url)
            else:
                chap_data = await self.adapter.fetch_chapter(url, self._fetcher, referer=referer_url)
                status = int(chap_data.extra.get("status_code", 200))
                if status == 429:
                    return StepResult(
                        outcome=Outcome.RATE_LIMITED,
                        url=url,
                        chapter_num=target_index,
                        detail=f"HTTP 429 rate limited: {url}",
                    )
                if status == 403:
                    if self.issue_reporter:
                        self.issue_reporter.report("BLOCKED", url, detail="HTTP 403", chapter_num=target_index)
                    return StepResult(
                        outcome=Outcome.BLOCKED,
                        url=url,
                        chapter_num=target_index,
                        detail="HTTP 403",
                    )
                if status >= 400 and not (chap_data.body_markdown or "").strip():
                    return StepResult(
                        outcome=Outcome.END,
                        url=url,
                        chapter_num=target_index,
                        detail=f"http_error (status={status})",
                    )
        except asyncio.CancelledError:
            raise
        except RateLimitedError as e:
            return StepResult(
                outcome=Outcome.RATE_LIMITED,
                url=url,
                chapter_num=target_index,
                detail=str(e),
            )
        except CloudflareBlockedError as e:
            if self.issue_reporter:
                self.issue_reporter.report("BLOCKED", url, detail=str(e)[:120], chapter_num=target_index)
            return StepResult(
                outcome=Outcome.BLOCKED,
                url=url,
                chapter_num=target_index,
                detail=str(e),
            )
        except TimeoutError as e:
            return StepResult(
                outcome=Outcome.ERROR,
                url=url,
                chapter_num=target_index,
                detail=f"[{url}] TimeoutError: {e}",
            )
        except Exception as e:
            err_msg = str(e) or repr(e)
            if any(kw in err_msg.lower() for kw in ("403", "captcha", "cloudflare", "blocked")):
                if self.issue_reporter:
                    self.issue_reporter.report("BLOCKED", url, detail=err_msg[:120], chapter_num=target_index)
                return StepResult(
                    outcome=Outcome.BLOCKED,
                    url=url,
                    chapter_num=target_index,
                    detail=f"[{url}] {type(e).__name__}: {err_msg}",
                )
            if "429" in err_msg:
                return StepResult(
                    outcome=Outcome.RATE_LIMITED,
                    url=url,
                    chapter_num=target_index,
                    detail=f"[{url}] HTTP 429: {err_msg}",
                )
            return StepResult(
                outcome=Outcome.ERROR,
                url=url,
                chapter_num=target_index,
                detail=f"[{url}] {type(e).__name__}: {err_msg}",
            )

        # ── Guard 4: Trang index guard (chỉ áp dụng ở Next-link mode) ─────────
        if not self._toc_mode and not self.adapter.is_chapter_url(url) and chap_data.is_index_page:
            logger.info("[%s] Trang index guard kích hoạt tại %s -> đánh dấu hoàn thành", self.domain, url)
            self.state.mark_completed(url)
            self.state.current_url = None
            await self.progress_store.save_state(self.state)
            return StepResult(
                outcome=Outcome.END,
                url=url,
                next_url=None,
                chapter_num=self.state.chapter_count,
                detail="index_page_guard",
            )

        content = chap_data.body_markdown
        title = chap_data.title or fallback_title or "Unknown Title"
        title_method = str(chap_data.extra.get("title_method") or "")
        next_url = chap_data.next_url
        nav_method = str(chap_data.extra.get("nav_method") or "")

        # ── Guard 5: Nội dung rỗng (<100 ký tự) ──────────────────────────────
        if not content or len(content.strip()) < 100:
            if self.issue_reporter:
                self.issue_reporter.report(
                    "CONTENT_SUSPICIOUS",
                    url,
                    detail="pipeline returned <100 chars",
                    chapter_num=target_index,
                )
                if not self._toc_mode and not next_url:
                    self.issue_reporter.report(
                        "NEXT_URL_MISSING",
                        url,
                        detail="Empty-content chapter",
                        chapter_num=target_index,
                    )

            if not self._toc_mode:
                if (
                    next_url
                    and _norm_url(next_url) not in self._visited_norm
                    and story_id_ok(next_url, self.state.story_id_regex)
                ):
                    self.state.current_url = next_url
                    await self.progress_store.save_state(self.state)
                else:
                    next_url = None
            else:
                next_url = None

            return StepResult(
                outcome=Outcome.EMPTY,
                url=url,
                next_url=next_url,
                chapter_num=target_index,
                detail="empty_content",
            )

        # ── Bước 2: AdsFilter 2-pass & strip_nav_edges & Title deduplication ─
        if self.ads_filter is not None and hasattr(self.ads_filter, "filter"):
            base_for_ads = chap_data.extra.get("cleaned_before_strip") or content
            content = self.ads_filter.filter(base_for_ads, chapter_url=url)

        stripped = await asyncio.to_thread(strip_nav_edges, content)
        if stripped and len(stripped.strip()) >= 100:
            content = stripped

        if self.ads_filter is not None and hasattr(self.ads_filter, "filter"):
            content = self.ads_filter.filter(content, chapter_url=url)

        if (title_method == "url_slug" or title == "Unknown Title") and self.issue_reporter:
            self.issue_reporter.report(
                "TITLE_FALLBACK",
                url,
                detail=f"Title='{title}' — URL slug fallback",
                chapter_num=target_index,
            )

        content = strip_duplicate_title_header(content, title)

        # ── Guard 6: Phát hiện trùng fingerprint nội dung (chương khóa/lỗi) ─
        fp = make_fingerprint(content)
        if fp in self.fingerprints:
            logger.info("[%s] Phát hiện trùng fingerprint tại %s -> bỏ qua không ghi đè", self.domain, url)
            self.visited_urls.add(url)
            if norm_url:
                self._visited_norm.add(norm_url)
            await self.progress_store.record_seen(
                self.state.story_key,
                url,
                fingerprint=None,
                chapter_num=self.state.chapter_count,
            )

            if self._toc_mode:
                return StepResult(
                    outcome=Outcome.DUPLICATE,
                    url=url,
                    next_url=None,
                    chapter_num=self.state.chapter_count,
                    detail="duplicate_fingerprint",
                )

            dup_next = next_url if nav_method != "slug_increment" else None
            if not dup_next and raw_html:
                dup_next = await asyncio.to_thread(self._find_next_no_slug, raw_html, url)

            if (
                dup_next
                and _norm_url(dup_next) not in self._visited_norm
                and story_id_ok(dup_next, self.state.story_id_regex)
            ):
                self.state.current_url = dup_next
                await self.progress_store.save_state(self.state)
                return StepResult(
                    outcome=Outcome.DUPLICATE,
                    url=url,
                    next_url=dup_next,
                    chapter_num=self.state.chapter_count,
                    detail="duplicate_fingerprint",
                )

            return StepResult(
                outcome=Outcome.END,
                url=url,
                next_url=None,
                chapter_num=self.state.chapter_count,
                detail="duplicate_fingerprint_no_next",
            )

        # ── Bước 3: Cập nhật story_title ở chương 1 nếu chưa có ──────────────
        if (
            not self.state.story_title
            and not self.state.story_name_clean
            and self.state.chapter_count == 0
            and raw_html
        ):
            soup_for_title = await asyncio.to_thread(BeautifulSoup, raw_html, "lxml")
            title_tag = soup_for_title.find("title")
            if title_tag:
                candidate_st = extract_story_title(title_tag.get_text(strip=True))
                if candidate_st:
                    self.state.story_title = candidate_st
                    if self.ads_filter is not None and hasattr(self.ads_filter, "set_story_title"):
                        self.ads_filter.set_story_title(candidate_st)

        # ── Bước 4: Image stage & Ghi file chương ────────────────────────────
        if chap_data.images:
            strategy = WebImageFetcher(self.pool, target_index) if self.run_config.download_images else None
            content = await apply_image_stage(
                content=content,
                image_refs=chap_data.images,
                strategy=strategy,
                run_config=self.run_config,
                out_dir=self.output_dir,
                chapter_num=target_index,
            )

        if self.writer is None:
            self.writer = build_writer(self.output_dir, self.run_config)

        story_display = (
            self.state.story_name_clean
            or self.state.story_title
            or (self.book_info.title if self.book_info else "")
            or ""
        )
        metadata: dict[str, Any] = {"story_name": story_display}
        author = self.book_info.author if self.book_info else None
        language = (self.book_info.language if self.book_info else None) or self.adapter.language
        if author:
            metadata["author"] = author
        if language:
            metadata["language"] = language
        if volume:
            metadata["volume"] = volume

        chapter_dto = CleanedChapter(
            index=target_index,
            title=title,
            body_markdown=content,
            images=list(chap_data.images),
            source_url=url,
            metadata=metadata,
        )
        filepath = await self.writer.write(chapter_dto)

        if self.ads_filter is not None and hasattr(self.ads_filter, "scan_edges_for_suspects"):
            self.ads_filter.scan_edges_for_suspects(content)

        # ── Guard 7: Chỉ thêm fingerprint / tăng chapter_count SAU KHI ghi file thành công ─
        self.fingerprints.add(fp)
        self.visited_urls.add(url)
        if norm_url:
            self._visited_norm.add(norm_url)
        self.state.chapter_count += 1
        self.state.last_title = title
        self.state.last_scraped_url = url
        await self.progress_store.record_seen(
            self.state.story_key,
            url,
            fingerprint=fp,
            chapter_num=target_index,
        )

        if self._toc_mode:
            return StepResult(
                outcome=Outcome.WROTE,
                url=url,
                next_url=None,
                chapter_num=target_index,
                title=title,
                filepath=filepath,
            )

        # ── Bước 5 (Next-link mode): Kiểm tra next_url cho chương kế tiếp ────
        if not next_url:
            if self.issue_reporter:
                self.issue_reporter.report(
                    "NEXT_URL_MISSING",
                    url,
                    detail="Adapter navigation found no next URL",
                    chapter_num=target_index,
                )
            self.state.mark_completed(url)
            self.state.current_url = None
            await self.progress_store.save_state(self.state)
            return StepResult(
                outcome=Outcome.WROTE,
                url=url,
                next_url=None,
                chapter_num=target_index,
                title=title,
                filepath=filepath,
                detail="completed_no_next_url",
            )

        # Guard 8: Story-ID guard
        if not story_id_ok(next_url, self.state.story_id_regex):
            logger.info("[%s] Story-ID guard chặn next_url khác truyện: %s", self.domain, next_url)
            self.state.current_url = None
            await self.progress_store.save_state(self.state)
            return StepResult(
                outcome=Outcome.WROTE,
                url=url,
                next_url=None,
                chapter_num=target_index,
                title=title,
                filepath=filepath,
                detail="stopped_story_id_guard",
            )

        # Guard 9: next_url đã thăm -> dừng
        if _norm_url(next_url) in self._visited_norm or next_url in self.visited_urls:
            logger.info("[%s] next_url đã thăm (%s) -> dừng vòng lặp", self.domain, next_url)
            self.state.current_url = None
            await self.progress_store.save_state(self.state)
            return StepResult(
                outcome=Outcome.WROTE,
                url=url,
                next_url=None,
                chapter_num=target_index,
                title=title,
                filepath=filepath,
                detail="stopped_next_url_already_visited",
            )

        self.state.current_url = next_url
        await self.progress_store.save_state(self.state)
        return StepResult(
            outcome=Outcome.WROTE,
            url=url,
            next_url=next_url,
            chapter_num=target_index,
            title=title,
            filepath=filepath,
        )

    async def _run_toc_loop(self) -> None:
        """Vòng lặp cào theo danh sách chương TOC-first với đầy đủ guards."""
        pos = 0
        written_this_run = 0
        aborted = False

        while pos < len(self._toc_queue) and written_this_run < self.max_chapters:
            ch_idx, ref = self._toc_queue[pos]
            chap_url = ref.url

            should_delay = (pos > 0 or self._toc_fetched_network) and chap_url not in self.prefetched_map
            if should_delay:
                delay = get_delay(chap_url)
                if delay > 0:
                    await self.sleep_fn(delay)

            step_res = await self.step(
                chap_url,
                chapter_index=ch_idx,
                fallback_title=ref.title or None,
                volume=ref.volume,
            )
            outcome = step_res.outcome
            logger.info(
                "[%s] TOC Step kết quả: %s (ch=%s, detail=%s)",
                self.domain,
                outcome,
                step_res.chapter_num,
                step_res.detail,
            )

            if outcome == Outcome.WROTE:
                self.consecutive_empty = 0
                self.consecutive_errors = 0
                self.consecutive_timeouts = 0
                written_this_run += 1
                if self.on_chapter_done is not None:
                    cb_res = self.on_chapter_done()
                    if asyncio.iscoroutine(cb_res) or hasattr(cb_res, "__await__"):
                        await cb_res
                pos += 1
                self.state.current_url = self._toc_queue[pos][1].url if pos < len(self._toc_queue) else None
                await self.progress_store.save_state(self.state)

            elif outcome == Outcome.DUPLICATE:
                self.consecutive_errors = 0
                self.consecutive_timeouts = 0
                pos += 1
                self.state.current_url = self._toc_queue[pos][1].url if pos < len(self._toc_queue) else None
                await self.progress_store.save_state(self.state)

            elif outcome == Outcome.EMPTY:
                self.consecutive_errors = 0
                self.consecutive_timeouts = 0
                self.consecutive_empty += 1
                if self.consecutive_empty >= self.max_empty_streak:
                    logger.warning("[%s] Chạm ngưỡng %d chương rỗng liên tiếp -> dừng", self.domain, self.max_empty_streak)
                    if self.issue_reporter:
                        self.issue_reporter.report(
                            "EMPTY_STREAK",
                            chap_url,
                            detail=f"{self.max_empty_streak} consecutive empty chapters.",
                            chapter_num=ch_idx,
                        )
                    await self.progress_store.save_state(self.state)
                    aborted = True
                    break
                pos += 1

            elif outcome in (Outcome.END, Outcome.BLOCKED):
                aborted = True
                break

            elif outcome == Outcome.RATE_LIMITED:
                self.consecutive_errors += 1
                if self.consecutive_errors >= self.max_consecutive_errors:
                    logger.warning("[%s] Chạm ngưỡng %d lỗi 429 liên tiếp -> dừng", self.domain, self.max_consecutive_errors)
                    aborted = True
                    break
                idx = min(self.consecutive_errors - 1, len(EMPTY_BACKOFF_SCHEDULE) - 1)
                await self.sleep_fn(EMPTY_BACKOFF_SCHEDULE[idx])

            elif outcome == Outcome.ERROR:
                detail_lower = (step_res.detail or "").lower()
                if _is_fatal_browser_error(detail_lower):
                    logger.error("[%s] Lỗi hạ tầng Playwright -> dừng ngay không retry", self.domain)
                    aborted = True
                    break
                if "timeout" in detail_lower:
                    self.consecutive_timeouts += 1
                    if self.consecutive_timeouts >= self.max_consecutive_timeouts:
                        logger.warning("[%s] Chạm ngưỡng %d lần timeout liên tiếp -> dừng", self.domain, self.max_consecutive_timeouts)
                        aborted = True
                        break
                    await self.sleep_fn(self.timeout_backoff_base * self.consecutive_timeouts)
                else:
                    self.consecutive_errors += 1
                    if self.consecutive_errors >= self.max_consecutive_errors:
                        logger.warning("[%s] Chạm ngưỡng %d lỗi liên tiếp -> dừng", self.domain, self.max_consecutive_errors)
                        aborted = True
                        break
                    await self.sleep_fn(self.timeout_backoff_base)

        if not aborted and pos >= len(self._toc_queue):
            self.state.current_url = None
            if self._toc_reaches_end and self.from_chapter is None and self._toc_queue:
                self.state.mark_completed(self._toc_queue[-1][1].url)
            await self.progress_store.save_state(self.state)

    async def _run_next_link_loop(self, start_url: str) -> None:
        """Vòng lặp cào tuần tự theo next_url fallback với đầy đủ guards."""
        current_url: str | None = start_url
        first_step = True

        while (
            current_url
            and self.state.chapter_count < self.max_chapters
            and not self.state.completed
        ):
            should_delay = (
                not first_step or self.state.chapter_count > 0
            ) and current_url not in self.prefetched_map
            if should_delay:
                delay = get_delay(current_url)
                if delay > 0:
                    await self.sleep_fn(delay)
            first_step = False

            step_res = await self.step(current_url)
            outcome = step_res.outcome
            logger.info(
                "[%s] Step kết quả: %s (ch=%s, detail=%s, next=%s)",
                self.domain,
                outcome,
                step_res.chapter_num,
                step_res.detail,
                step_res.next_url,
            )

            if outcome == Outcome.WROTE:
                self.consecutive_empty = 0
                self.consecutive_errors = 0
                self.consecutive_timeouts = 0
                if self.on_chapter_done is not None:
                    cb_res = self.on_chapter_done()
                    if asyncio.iscoroutine(cb_res) or hasattr(cb_res, "__await__"):
                        await cb_res
                if self.to_chapter is not None and self.state.chapter_count >= self.to_chapter:
                    break
                current_url = step_res.next_url

            elif outcome == Outcome.DUPLICATE:
                self.consecutive_errors = 0
                self.consecutive_timeouts = 0
                current_url = step_res.next_url

            elif outcome == Outcome.EMPTY:
                self.consecutive_errors = 0
                self.consecutive_timeouts = 0
                self.consecutive_empty += 1
                if self.consecutive_empty >= self.max_empty_streak:
                    logger.warning("[%s] Chạm ngưỡng %d chương rỗng liên tiếp -> dừng", self.domain, self.max_empty_streak)
                    if self.issue_reporter:
                        self.issue_reporter.report(
                            "EMPTY_STREAK",
                            current_url,
                            detail=f"{self.max_empty_streak} consecutive empty chapters.",
                            chapter_num=self.state.chapter_count + 1,
                        )
                    await self.progress_store.save_state(self.state)
                    break

                if not step_res.next_url:
                    break
                current_url = step_res.next_url

            elif outcome in (Outcome.END, Outcome.BLOCKED):
                break

            elif outcome == Outcome.RATE_LIMITED:
                self.consecutive_errors += 1
                if self.consecutive_errors >= self.max_consecutive_errors:
                    logger.warning("[%s] Chạm ngưỡng %d lỗi 429 liên tiếp -> dừng", self.domain, self.max_consecutive_errors)
                    break
                idx = min(self.consecutive_errors - 1, len(EMPTY_BACKOFF_SCHEDULE) - 1)
                await self.sleep_fn(EMPTY_BACKOFF_SCHEDULE[idx])

            elif outcome == Outcome.ERROR:
                detail_lower = (step_res.detail or "").lower()
                if _is_fatal_browser_error(detail_lower):
                    logger.error("[%s] Lỗi hạ tầng Playwright -> dừng ngay không retry", self.domain)
                    break
                if "timeout" in detail_lower:
                    self.consecutive_timeouts += 1
                    if self.consecutive_timeouts >= self.max_consecutive_timeouts:
                        logger.warning("[%s] Chạm ngưỡng %d lần timeout liên tiếp -> dừng", self.domain, self.max_consecutive_timeouts)
                        break
                    await self.sleep_fn(self.timeout_backoff_base * self.consecutive_timeouts)
                else:
                    self.consecutive_errors += 1
                    if self.consecutive_errors >= self.max_consecutive_errors:
                        logger.warning("[%s] Chạm ngưỡng %d lỗi liên tiếp -> dừng", self.domain, self.max_consecutive_errors)
                        break
                    await self.sleep_fn(self.timeout_backoff_base)

    async def run(self) -> StoryState:
        """Chạy toàn bộ vòng lặp cào truyện (TOC-first hoặc Next-link fallback) kèm bảo vệ Ctrl+C."""
        current_url = await self.setup()
        if not current_url:
            if self.issue_reporter:
                self.issue_reporter.summarize(self.state.chapter_count)
            return self.state

        cancelled = False
        try:
            try:
                if self._toc_mode:
                    await self._run_toc_loop()
                else:
                    await self._run_next_link_loop(current_url)
            except asyncio.CancelledError:
                cancelled = True
                try:
                    await asyncio.wait_for(
                        asyncio.shield(self.progress_store.save_state(self.state)),
                        timeout=_CANCEL_SAVE_TIMEOUT_SEC,
                    )
                except (TimeoutError, Exception) as save_err:
                    logger.warning("[%s] Lưu tiến độ khi cancel gặp lỗi: %s", self.domain, save_err)
                raise
        finally:
            if self.issue_reporter:
                self.issue_reporter.summarize(self.state.chapter_count)

            if (
                self.writer is not None
                and self.writer.__class__.__name__ == "ObsidianWriter"
                and self.state.chapter_count > 0
            ):
                try:
                    story_display = (
                        self.state.story_name_clean
                        or self.state.story_title
                        or (self.book_info.title if self.book_info else None)
                        or self.domain
                    )
                    index_meta = {
                        "author": self.book_info.author if self.book_info else None,
                        "language": (self.book_info.language if self.book_info else None) or self.adapter.language,
                        "status": "completed" if self.state.completed else "ongoing",
                        "source_url": (self.book_info.source_url if self.book_info else None) or self.start_url,
                    }
                    await asyncio.wait_for(
                        asyncio.shield(
                            asyncio.to_thread(
                                inject_nav_and_index,
                                self.output_dir,
                                story_display,
                                metadata=index_meta,
                            )
                        ),
                        timeout=5.0,
                    )
                except Exception as e:
                    logger.warning("[%s] Chèn nav và index thất bại: %s", self.domain, e)

            if self.ads_filter is not None and hasattr(self.ads_filter, "finalize"):
                try:
                    await asyncio.wait_for(
                        asyncio.shield(
                            self.ads_filter.finalize(
                                output_dir=self.output_dir,
                                total_chapters=self.state.chapter_count,
                                cancelled=cancelled,
                            )
                        ),
                        timeout=30.0,
                    )
                except Exception as e:
                    logger.warning("[%s] Hoàn tất AdsFilter thất bại: %s", self.domain, e)

        return self.state


__all__ = [
    "EMPTY_BACKOFF_SCHEDULE",
    "MAX_CHAPTERS",
    "MAX_CONSECUTIVE_ERRORS",
    "MAX_CONSECUTIVE_TIMEOUTS",
    "MAX_EMPTY_STREAK",
    "Outcome",
    "ScrapeSession",
    "StepResult",
    "TIMEOUT_BACKOFF_BASE",
    "is_junk_page",
    "make_fingerprint",
]
