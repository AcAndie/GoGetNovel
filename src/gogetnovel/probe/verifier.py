"""verifier.py — Kiểm chứng SiteAdapter (Offline-First mặc định + --live + --freeze).

Quy tắc Anti-Ban:
  - Mặc định (`live=False`): chạy 100% OFFLINE trên cache data/probe/<domain>/ (0 request mạng).
  - Chế độ `--live`: giới hạn tối đa 3 chương (mặc định CLI là 2), concurrency=1,
    luôn chờ get_probe_delay(url), giữ Referer tự nhiên và Fail-Fast khi gặp 403/429/CF/CAPTCHA.
  - Hợp đồng C1–C5:
      C1: Nạp được SiteAdapter hợp lệ cho domain.
      C2: TOC hợp lệ (có title + >= 1 ChapterRef URL hợp lệ) hoặc Next-link điều hướng hợp lệ.
      C3: Nội dung chương đạt độ dài tối thiểu (>= min_chars) và không rò thẻ HTML/script thô.
      C4: Tiêu đề hợp lệ (3..200 ký tự) và phân biệt giữa các chương (>= 2 chương khác nhau).
      C5: Không có 2 chương trùng fingerprint nội dung.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import re
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urlparse

from gogetnovel.html.ads import AdsFilter
from gogetnovel.images.stage import apply_image_stage
from gogetnovel.models import BookInfo, ChapterData, CleanedChapter, RunConfig
from gogetnovel.net.http import CloudflareBlockedError, HttpError, RateLimitedError
from gogetnovel.probe.collector import (
    _fetch_probe_url,
    get_probe_delay,
    get_probe_dir,
)
from gogetnovel.sites.base import SiteAdapter
from gogetnovel.sites.registry import (
    AdapterMissingError,
    find_adapter,
    get_adapter,
    list_adapters,
    normalize_domain,
    reload_adapters,
)
from gogetnovel.storage import async_atomic_write_json, async_atomic_write_text
from gogetnovel.web.session import make_fingerprint
from gogetnovel.writers.obsidian import ObsidianWriter

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# Kiểm tra thẻ HTML/script bị rò vào Markdown (cho phép <div align="center"> và </div> của ảnh)
_RAW_HTML_LEAK_RE = re.compile(
    r"<(?:script|style|iframe|table|tr|td|th|ul|ol|li|span|p|a|section|article|header|footer|nav|form)\b",
    re.IGNORECASE,
)


class OfflineCacheMissError(HttpError):
    """Báo lỗi khi verify offline nhưng adapter yêu cầu URL chưa có trong probe cache."""


def _normalize_url(url: str | None) -> str:
    if not url:
        return ""
    defrag, _ = urldefrag(url.strip())
    return defrag.rstrip("/")


def _is_valid_http_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class OfflineProbeFetcher:
    """Fetcher 100% offline đọc trực tiếp từ HTML và XHR đã cache trong data/probe/<domain>/."""

    def __init__(self, probe_dir: Path, summary: dict[str, Any]) -> None:
        self.probe_dir = probe_dir
        self.summary = summary
        self._html_map: dict[str, str] = {}
        self._json_map: dict[str, Any] = {}
        self._load_maps()

    def _load_maps(self) -> None:
        cached_urls = self.summary.get("cached_urls") or {}
        if isinstance(cached_urls, dict):
            for raw_url, meta in cached_urls.items():
                if not isinstance(meta, dict):
                    continue
                raw_file = self.probe_dir / str(meta.get("raw_file") or "")
                if raw_file.is_file():
                    self._html_map[_normalize_url(raw_url)] = raw_file.read_text(encoding="utf-8")

        xhr_file = self.probe_dir / "network_xhr.json"
        if xhr_file.is_file():
            try:
                xhrs = json.loads(xhr_file.read_text(encoding="utf-8"))
                if isinstance(xhrs, list):
                    for item in xhrs:
                        if not isinstance(item, dict) or item.get("truncated"):
                            continue
                        u = str(item.get("url") or "")
                        snippet = str(item.get("body_snippet") or "")
                        if u and snippet:
                            try:
                                self._json_map[_normalize_url(u)] = json.loads(snippet)
                            except json.JSONDecodeError:
                                pass
            except Exception as e:
                logger.debug("[Verifier] Cannot read network_xhr.json: %s", e)

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        key = _normalize_url(url)
        if key not in self._html_map:
            raise OfflineCacheMissError(
                f"URL '{url}' chưa có trong probe cache ({self.probe_dir}). "
                f"Hãy probe URL này hoặc dùng `--live`."
            )
        return 200, self._html_map[key]

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        key = _normalize_url(url)
        if key in self._json_map:
            return 200, self._json_map[key]
        if key in self._html_map:
            try:
                return 200, json.loads(self._html_map[key])
            except json.JSONDecodeError as e:
                raise HttpError(f"Cached body for {url} is not valid JSON: {e}") from None
        raise OfflineCacheMissError(
            f"JSON endpoint '{url}' chưa có trong probe cache ({self.probe_dir})."
        )

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        return 200, b"", "image/png"


class _SafeLiveFetcher:
    """Fetcher tuần tự cho `--live` verify: chờ delay, giữ Referer, lưu HTML phục vụ `--freeze`, Fail-Fast."""

    def __init__(
        self,
        *,
        pool: Any,
        pw_pool: Any,
        sleep_fn: Callable[[float], Awaitable[None]],
    ) -> None:
        self.pool = pool
        self.pw_pool = pw_pool
        self.sleep_fn = sleep_fn
        self.network_requests: int = 0
        self.last_url: str | None = None
        self.captured_html: dict[str, str] = {}

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        if self.network_requests > 0:
            delay = get_probe_delay(url)
            if delay > 0:
                await self.sleep_fn(delay)

        effective_referer = referer if referer is not None else self.last_url
        res = await _fetch_probe_url(
            url,
            pool=self.pool,
            pw_pool=self.pw_pool,
            referer=effective_referer,
            prefer_playwright=use_playwright,
            capture_xhr=False,
        )
        self.network_requests += 1

        if res.get("blocked"):
            reason = str(res.get("reason") or "blocked")
            status_code = int(res.get("status_code") or 403)
            if reason == "rate_limited":
                raise RateLimitedError(url, status_code=status_code, detail=str(res.get("suggestion") or ""))
            raise CloudflareBlockedError(url, status_code=status_code, detail=f"{reason}: {res.get('suggestion') or ''}")

        html = str(res.get("html") or "")
        self.last_url = url
        self.captured_html[_normalize_url(url)] = html
        return int(res.get("status_code") or 200), html

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        status, text = await self.get_html(url, referer=referer, use_playwright=use_playwright)
        try:
            return status, json.loads(text)
        except json.JSONDecodeError as e:
            raise HttpError(f"Invalid JSON from {url}: {e}") from None

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        return 200, b"", "image/png"


def _load_adapter_fresh(target: str) -> SiteAdapter:
    """Nạp mới module adapter từ đĩa (nếu thuộc sites/) hoặc dùng adapter đã đăng ký."""
    existing = find_adapter(target)
    if existing is not None and not type(existing).__module__.startswith("gogetnovel.sites"):
        return existing

    reload_adapters()
    adapter = get_adapter(target)
    mod_name = type(adapter).__module__
    mod = sys.modules.get(mod_name)
    if mod is not None and getattr(mod, "__spec__", None) is not None:
        try:
            importlib.reload(mod)
            reload_adapters()
            adapter = get_adapter(target)
        except Exception as e:
            logger.debug("[Verifier] Module reload warning for %s: %s", mod_name, e)
    return adapter


def _check_contract(
    adapter: SiteAdapter,
    *,
    book: BookInfo | None,
    used_toc: bool,
    chapters: list[ChapterData],
    min_chars: int,
) -> dict[str, dict[str, Any]]:
    """Kiểm tra bộ hợp đồng C1–C5 trên kết quả bóc tách của adapter."""
    checks: dict[str, dict[str, Any]] = {
        "C1": {
            "name": "adapter_loaded",
            "passed": True,
            "message": f"Đã nạp adapter {type(adapter).__name__}",
        }
    }

    # C2: TOC hoặc Next-link hợp lệ
    c2_ok = False
    c2_msg = ""
    if used_toc:
        if book is None or not book.title.strip() or not book.chapters:
            c2_msg = "BookInfo rỗng hoặc không trích xuất được danh sách chương."
        else:
            invalid_urls = [c.url for c in book.chapters if not _is_valid_http_url(c.url)]
            unique_urls = {_normalize_url(c.url) for c in book.chapters}
            if invalid_urls:
                c2_msg = f"Có {len(invalid_urls)} ChapterRef URL không hợp lệ (ví dụ: {invalid_urls[0]})."
            elif len(unique_urls) != len(book.chapters):
                c2_msg = "Danh sách chương TOC có URL bị trùng lặp."
            else:
                c2_ok = True
                c2_msg = f"TOC hợp lệ: '{book.title}' ({len(book.chapters)} chương)."
    else:
        if not chapters:
            c2_msg = "Không có chương nào để kiểm tra điều hướng."
        elif len(chapters) >= 2:
            n0 = chapters[0].next_url
            u1 = chapters[1].url
            if _is_valid_http_url(n0) and _normalize_url(n0) == _normalize_url(u1):
                c2_ok = True
                c2_msg = "Next-link ở chương 1 khớp chính xác URL chương 2."
            elif _is_valid_http_url(n0):
                c2_ok = True
                c2_msg = f"Tìm thấy next_url hợp lệ: {n0}"
            else:
                c2_msg = f"Chương 1 thiếu hoặc sai next_url ({n0!r}, kỳ vọng {u1!r})."
        else:
            if _is_valid_http_url(chapters[0].next_url):
                c2_ok = True
                c2_msg = f"Tìm thấy next_url hợp lệ: {chapters[0].next_url}"
            else:
                c2_msg = "Không tìm thấy next_url hợp lệ trên trang chương."

    checks["C2"] = {"name": "toc_or_navigation", "passed": c2_ok, "message": c2_msg}

    # C3: Độ dài tối thiểu & không rò HTML/script thô
    if not chapters:
        checks["C3"] = {
            "name": "content_quality",
            "passed": False,
            "message": "Không có chương nào được bóc tách.",
        }
    else:
        bad_c3: list[str] = []
        for idx, ch in enumerate(chapters, start=1):
            body = (ch.body_markdown or "").strip()
            if len(body) < min_chars:
                bad_c3.append(f"Ch.{idx} quá ngắn ({len(body)} < {min_chars} ký tự)")
                continue
            leak = _RAW_HTML_LEAK_RE.search(body)
            if leak:
                bad_c3.append(f"Ch.{idx} rò thẻ HTML thô ({leak.group(0)})")
        checks["C3"] = {
            "name": "content_quality",
            "passed": len(bad_c3) == 0,
            "message": (
                f"Toàn bộ {len(chapters)} chương đạt >= {min_chars} ký tự và sạch HTML."
                if not bad_c3
                else "; ".join(bad_c3)
            ),
        }

    # C4: Tiêu đề hợp lệ & biến thiên giữa các chương
    if not chapters:
        checks["C4"] = {
            "name": "title_variance",
            "passed": False,
            "message": "Không có chương nào để kiểm tra tiêu đề.",
        }
    else:
        titles = [(ch.title or "").strip() for ch in chapters]
        invalid_titles = [t for t in titles if not (3 <= len(t) <= 200)]
        if invalid_titles:
            checks["C4"] = {
                "name": "title_variance",
                "passed": False,
                "message": f"Có tiêu đề không đạt độ dài 3..200 ký tự: {invalid_titles[:2]}",
            }
        elif len(chapters) >= 2 and len(set(titles)) < 2:
            checks["C4"] = {
                "name": "title_variance",
                "passed": False,
                "message": f"Tiêu đề bị lặp giống hệt nhau giữa các chương ({titles[0]!r}).",
            }
        else:
            checks["C4"] = {
                "name": "title_variance",
                "passed": True,
                "message": f"Tiêu đề hợp lệ và phân biệt ({len(set(titles))}/{len(chapters)} duy nhất).",
            }

    # C5: Không trùng fingerprint nội dung
    if not chapters:
        checks["C5"] = {
            "name": "unique_fingerprints",
            "passed": False,
            "message": "Không có chương nào để kiểm tra fingerprint.",
        }
    else:
        fps = [make_fingerprint(ch.body_markdown or "") for ch in chapters]
        if len(chapters) >= 2 and len(set(fps)) < len(chapters):
            checks["C5"] = {
                "name": "unique_fingerprints",
                "passed": False,
                "message": "Phát hiện 2 chương có nội dung trùng fingerprint (nghi selector tĩnh/lỗi).",
            }
        else:
            checks["C5"] = {
                "name": "unique_fingerprints",
                "passed": True,
                "message": f"Toàn bộ {len(chapters)} chương có fingerprint nội dung duy nhất.",
            }

    return checks


async def _render_previews(
    domain: str,
    probe_dir: Path,
    adapter: SiteAdapter,
    book: BookInfo | None,
    chapters: list[ChapterData],
) -> list[str]:
    """Chạy nội dung chương qua AdsFilter + Image placeholder + ObsidianWriter ra preview/*.md."""
    preview_dir = probe_dir / "preview"
    preview_dir.mkdir(parents=True, exist_ok=True)
    for old_md in preview_dir.glob("*.md"):
        try:
            old_md.unlink()
        except OSError:
            pass

    ads_filter = AdsFilter(domain, known_keywords=set(adapter.ads_keywords or ()))
    if book and book.title:
        ads_filter.set_story_title(book.title)

    run_cfg = RunConfig.create_for_mode("obsidian", output_dir=str(preview_dir))
    writer = ObsidianWriter(preview_dir, run_cfg)

    story_name = book.title if book and book.title else ""
    author = book.author if book else None
    language = (book.language if book and book.language else None) or adapter.language

    preview_files: list[str] = []
    for idx, ch in enumerate(chapters, start=1):
        filtered_body = ads_filter.filter(ch.body_markdown or "", chapter_url=ch.url)
        if ch.images:
            filtered_body = await apply_image_stage(
                content=filtered_body,
                image_refs=ch.images,
                strategy=None,
                run_config=run_cfg,
                out_dir=preview_dir,
                chapter_num=idx,
            )

        cleaned_dto = CleanedChapter(
            index=idx,
            title=ch.title or f"Chapter {idx}",
            body_markdown=filtered_body,
            images=list(ch.images),
            source_url=ch.url,
            metadata={
                "story_name": story_name,
                "author": author,
                "language": language,
            },
        )
        rendered = writer._build_content(cleaned_dto)
        out_path = preview_dir / f"{idx:04d}.md"
        await async_atomic_write_text(out_path, rendered)
        preview_files.append(str(out_path))

    return preview_files


async def _freeze_fixtures(
    domain: str,
    fixtures_root: Path | str | None,
    *,
    toc_url: str | None,
    toc_html: str | None,
    chapter_items: list[tuple[str, str, str]],
) -> str:
    """Lưu bộ HTML kiểm chứng làm fixture test offline cho domain."""
    root = Path(fixtures_root) if fixtures_root is not None else (_PROJECT_ROOT / "tests" / "fixtures_local" / "sites")
    target_dir = root / domain
    target_dir.mkdir(parents=True, exist_ok=True)

    meta: dict[str, Any] = {
        "domain": domain,
        "toc_url": toc_url,
        "toc_file": None,
        "chapters": [],
    }
    if toc_html is not None:
        toc_path = target_dir / "toc.html"
        await async_atomic_write_text(toc_path, toc_html)
        meta["toc_file"] = "toc.html"

    for idx, (ch_url, ch_title, ch_html) in enumerate(chapter_items, start=1):
        fname = f"ch{idx:02d}.html"
        await async_atomic_write_text(target_dir / fname, ch_html)
        meta["chapters"].append({"file": fname, "url": ch_url, "title": ch_title})

    await async_atomic_write_json(target_dir / "meta.json", meta)
    return str(target_dir)


async def verify_adapter(
    target: str,
    *,
    chapters: int = 3,
    live: bool = False,
    freeze: bool = False,
    min_chars: int = 300,
    pool: Any = None,
    pw_pool: Any = None,
    probe_root: Path | str | None = None,
    fixtures_root: Path | str | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Kiểm chứng SiteAdapter (mặc định 100% OFFLINE trên cache probe, tùy chọn --live và --freeze)."""
    norm_domain = normalize_domain(target)
    probe_dir = get_probe_dir(norm_domain, probe_root=probe_root)
    mode = "live" if live else "offline"

    # C1: Nạp adapter
    try:
        adapter = _load_adapter_fresh(target)
    except AdapterMissingError as e:
        return {
            "status": "failed",
            "mode": mode,
            "domain": norm_domain,
            "passed": False,
            "checks": {
                "C1": {"name": "adapter_loaded", "passed": False, "message": str(e)},
            },
            "preview_files": [],
            "network_requests": 0,
        }
    except Exception as e:
        return {
            "status": "failed",
            "mode": mode,
            "domain": norm_domain,
            "passed": False,
            "checks": {
                "C1": {
                    "name": "adapter_loaded",
                    "passed": False,
                    "message": f"Lỗi khi nạp adapter cho '{norm_domain}': {e}",
                },
            },
            "preview_files": [],
            "network_requests": 0,
        }

    summary_path = probe_dir / "summary.json"
    summary: dict[str, Any] = {}
    if summary_path.exists():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                summary = loaded
        except Exception:
            summary = {}

    if not live and not summary:
        return {
            "status": "missing_cache",
            "mode": "offline",
            "domain": norm_domain,
            "passed": False,
            "message": (
                f"Chưa có probe cache cho '{norm_domain}' tại {probe_dir}. "
                f"Hãy chạy `gogetnovel probe <url>` trước."
            ),
            "checks": {},
            "preview_files": [],
            "network_requests": 0,
        }

    target_url = target if _is_valid_http_url(target) else str(summary.get("input_url") or "")
    fetcher: Any = (
        _SafeLiveFetcher(pool=pool, pw_pool=pw_pool, sleep_fn=sleep_fn)
        if live
        else OfflineProbeFetcher(probe_dir, summary)
    )

    book: BookInfo | None = None
    used_toc = False
    toc_url_used: str | None = None
    verified_chapters: list[ChapterData] = []

    try:
        if adapter.has_toc_support():
            toc_candidate = (
                target_url
                if (live and _is_valid_http_url(target_url) and not adapter.is_chapter_url(target_url))
                else str((summary.get("toc") or {}).get("url") or "")
            )
            if not toc_candidate and _is_valid_http_url(target_url) and not adapter.is_chapter_url(target_url):
                toc_candidate = target_url

            if toc_candidate:
                used_toc = True
                toc_url_used = toc_candidate
                book = await adapter.fetch_toc(toc_candidate, fetcher)

        limit = max(1, min(chapters, 3)) if live else max(1, chapters)
        chapter_urls: list[str] = []

        if live:
            if book and book.chapters:
                chapter_urls = [c.url for c in book.chapters[:limit]]
            elif _is_valid_http_url(target_url):
                chapter_urls = [target_url]
        else:
            cached_urls_dict = summary.get("cached_urls") or {}
            cached_chapter_urls = [
                u
                for u, info in cached_urls_dict.items()
                if isinstance(info, dict) and info.get("kind") == "chapter"
            ]
            # Ưu tiên lấy đúng thứ tự từ summary["chapters"] rồi đến book.chapters khớp cache
            summary_ch_urls = [
                str(item.get("url"))
                for item in (summary.get("chapters") or [])
                if isinstance(item, dict) and item.get("url")
            ]
            if book and book.chapters:
                cached_norm = {_normalize_url(u) for u in cached_chapter_urls}
                matched = [c.url for c in book.chapters if _normalize_url(c.url) in cached_norm]
                chapter_urls = (matched or summary_ch_urls or cached_chapter_urls)[:limit]
            else:
                chapter_urls = (summary_ch_urls or cached_chapter_urls)[:limit]

        # Tải và parse tuần tự từng chương
        if live and not (book and book.chapters) and chapter_urls:
            curr: str | None = chapter_urls[0]
            ref: str | None = toc_url_used
            for _ in range(limit):
                if not curr:
                    break
                ch_data = await adapter.fetch_chapter(curr, fetcher, referer=ref)
                verified_chapters.append(ch_data)
                ref = curr
                curr = ch_data.next_url
        else:
            ref = toc_url_used
            for ch_url in chapter_urls:
                ch_data = await adapter.fetch_chapter(ch_url, fetcher, referer=ref)
                verified_chapters.append(ch_data)
                ref = ch_url

    except asyncio.CancelledError:
        raise
    except (RateLimitedError, CloudflareBlockedError) as e:
        return {
            "status": "blocked",
            "mode": mode,
            "domain": norm_domain,
            "passed": False,
            "reason": "rate_limited" if isinstance(e, RateLimitedError) else "blocked",
            "message": str(e),
            "checks": {
                "C1": {"name": "adapter_loaded", "passed": True, "message": f"Đã nạp adapter {type(adapter).__name__}"},
            },
            "preview_files": [],
            "network_requests": getattr(fetcher, "network_requests", 0),
        }
    except Exception as e:
        return {
            "status": "failed",
            "mode": mode,
            "domain": norm_domain,
            "passed": False,
            "message": f"Lỗi khi chạy adapter: {e}",
            "checks": {
                "C1": {"name": "adapter_loaded", "passed": True, "message": f"Đã nạp adapter {type(adapter).__name__}"},
            },
            "preview_files": [],
            "network_requests": getattr(fetcher, "network_requests", 0),
        }

    checks = _check_contract(
        adapter,
        book=book,
        used_toc=used_toc,
        chapters=verified_chapters,
        min_chars=min_chars,
    )
    passed = all(c["passed"] for c in checks.values())

    preview_files = await _render_previews(
        norm_domain,
        probe_dir,
        adapter,
        book,
        verified_chapters,
    )

    frozen_dir: str | None = None
    if freeze:
        html_source = getattr(fetcher, "captured_html", None) or getattr(fetcher, "_html_map", {})
        toc_html = html_source.get(_normalize_url(toc_url_used)) if toc_url_used else None
        ch_items: list[tuple[str, str, str]] = []
        for ch in verified_chapters:
            ch_html = html_source.get(_normalize_url(ch.url))
            if ch_html is not None:
                ch_items.append((ch.url, ch.title, ch_html))
        frozen_dir = await _freeze_fixtures(
            norm_domain,
            fixtures_root,
            toc_url=toc_url_used,
            toc_html=toc_html,
            chapter_items=ch_items,
        )

    toc_summary = None
    if book is not None:
        toc_summary = {
            "title": book.title,
            "author": book.author,
            "language": book.language or adapter.language,
            "total_chapters": len(book.chapters),
            "first_3": [{"index": c.index, "title": c.title, "url": c.url} for c in book.chapters[:3]],
            "last_2": [{"index": c.index, "title": c.title, "url": c.url} for c in book.chapters[-2:]],
        }

    chapters_summary = [
        {
            "index": idx,
            "url": ch.url,
            "title": ch.title,
            "char_count": len((ch.body_markdown or "").strip()),
            "image_count": len(ch.images),
            "next_url": ch.next_url,
        }
        for idx, ch in enumerate(verified_chapters, start=1)
    ]

    stripped_elements: list[dict[str, Any]] = []
    seen_stripped: set[tuple[str, str, str]] = set()
    for idx, ch in enumerate(verified_chapters, start=1):
        for item in ch.extra.get("stripped_elements") or []:
            key = (item.get("layer", ""), item.get("tag", ""), item.get("text", ""))
            if key in seen_stripped:
                continue
            seen_stripped.add(key)
            stripped_elements.append({"chapter": idx, **item})

    return {
        "status": "ok" if passed else "failed",
        "mode": mode,
        "domain": norm_domain,
        "adapter": type(adapter).__name__,
        "passed": passed,
        "checks": checks,
        "toc_summary": toc_summary,
        "chapters_verified": chapters_summary,
        "stripped_elements": stripped_elements,
        "preview_files": preview_files,
        "frozen_dir": frozen_dir,
        "network_requests": getattr(fetcher, "network_requests", 0),
    }


async def verify_all_adapters(
    *,
    chapters: int = 3,
    min_chars: int = 300,
    probe_root: str | Path | None = None,
) -> dict[str, Any]:
    """Kiểm chứng offline hàng loạt toàn bộ SiteAdapter đã đăng ký có sẵn probe cache (0 request mạng)."""
    adapters = list_adapters()
    results: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    skipped_count = 0

    for item in adapters:
        adapter_name = str(item.get("name") or "")
        domains = [str(d) for d in (item.get("domains") or []) if d]
        cached_domain: str | None = None
        for dom in domains:
            pdir = get_probe_dir(dom, probe_root)
            if (pdir / "summary.json").is_file():
                cached_domain = dom
                break

        if cached_domain is None:
            skipped_count += 1
            results.append({
                "status": "skipped",
                "mode": "offline",
                "domain": domains[0] if domains else adapter_name,
                "adapter": adapter_name,
                "passed": None,
                "message": "Chưa có probe cache (data/probe/<domain>/summary.json).",
                "network_requests": 0,
            })
            continue

        report = await verify_adapter(
            cached_domain,
            chapters=chapters,
            live=False,
            freeze=False,
            min_chars=min_chars,
            probe_root=probe_root,
        )
        if report.get("passed"):
            passed_count += 1
        else:
            failed_count += 1
        results.append(report)

    verified_count = passed_count + failed_count
    overall_passed = failed_count == 0 and verified_count > 0

    return {
        "status": "ok" if overall_passed else ("empty" if verified_count == 0 else "failed"),
        "mode": "offline",
        "total_adapters": len(adapters),
        "verified_count": verified_count,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "passed": overall_passed,
        "network_requests": 0,
        "results": results,
    }


__all__ = [
    "OfflineCacheMissError",
    "OfflineProbeFetcher",
    "verify_adapter",
    "verify_all_adapters",
]
