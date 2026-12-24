"""collector.py — Thăm dò cấu trúc web truyện an toàn theo Anti-Ban / Safe-Probe Protocol.

Các nguyên tắc bắt buộc:
  1. Cache-First: Nếu URL đã có trong data/probe/<domain>/ và không truyền --refresh -> dùng cache (0 request).
  2. Curl-Before-Playwright: Thử curl_cffi trước; chỉ fallback Playwright khi 403/CF hoặc text < 500 ký tự.
  3. Tuần tự (concurrency = 1), chờ get_probe_delay(url) (>= 3-6s) giữa các request, giữ Referer tự nhiên.
  4. Fail-Fast: Gặp 403 / 429 / Cloudflare Turnstile / CAPTCHA -> dừng ngay, cấm retry mù quáng.
  5. Cắt gọn XHR JSON snippet <= 2KB để nhẹ token cho AI Skill.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup, Tag

from gogetnovel.extract.content import _score_density_element
from gogetnovel.extract.nav import RE_CHAP_KW, RE_CHAP_URL, detect_page_type, find_next_url
from gogetnovel.html.filter import _CSS_HIDDEN_DECL_RE, _CSS_RULE_RE
from gogetnovel.net.http import (
    CloudflareBlockedError,
    RateLimitedError,
    get_delay,
    is_cloudflare_challenge,
)
from gogetnovel.probe.skeleton import compress_dom_to_skeleton
from gogetnovel.settings import get_settings
from gogetnovel.sites.registry import find_adapter, normalize_domain
from gogetnovel.storage import async_atomic_write_json, async_atomic_write_text

logger = logging.getLogger(__name__)

_MIN_PROBE_DELAY: tuple[float, float] = (3.0, 6.0)
_JS_RENDER_TEXT_THRESHOLD: int = 500
_MAX_XHR_SNIPPET_CHARS: int = 2048

_INTERSTITIAL_TITLE_RE = re.compile(
    r"<title>[^<]*(?:attention required|access denied|ddos-guard|verify you are human"
    r"|human verification|security check|captcha)[^<]*</title>",
    re.IGNORECASE,
)
_CAPTCHA_WIDGET_RE = re.compile(
    r"(?:cf-turnstile|challenges\.cloudflare\.com/turnstile|g-recaptcha|h-captcha|arkoselabs)",
    re.IGNORECASE,
)
_PAGINATION_RE = re.compile(
    r"(?:[?&](?:page|p)=\d+|/page/\d+|/chapters?(?:\?|$))",
    re.IGNORECASE,
)
_START_READ_RE = re.compile(
    r"^(?:start reading|read from (?:the )?beginning|read now|read first|chương 1\b|chapter 1\b|đọc từ đầu)",
    re.IGNORECASE | re.UNICODE,
)


def _normalize_url_key(url: str) -> str:
    """Chuẩn hóa URL làm khóa tra cứu cache cục bộ."""
    defrag, _ = urldefrag(url.strip())
    return defrag.rstrip("/")


def get_probe_dir(domain_or_url: str, probe_root: Path | str | None = None) -> Path:
    """Trả về thư mục probe cục bộ: `<probe_root>/<normalized_domain>`."""
    if probe_root is not None:
        root = Path(probe_root)
    else:
        settings = get_settings()
        configured = getattr(settings.paths, "probe_dir", None)
        root = Path(configured) if configured else (Path(settings.paths.data_dir) / "probe")
    norm = normalize_domain(domain_or_url)
    safe_name = norm.replace(":", "_") or "unknown"
    return root / safe_name


def get_probe_delay(url: str) -> float:
    """Lấy thời gian trễ có jitter cho probe (tối thiểu 3–6s, giữ trần cao hơn nếu domain yêu cầu)."""
    base = get_delay(url)
    floor = random.uniform(*_MIN_PROBE_DELAY)
    return max(base, floor)


def _visible_text_len(html: str) -> int:
    """Đếm độ dài văn bản hiển thị của HTML sau khi bỏ script/style."""
    if not html or not html.strip():
        return 0
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()
    return len(soup.get_text(" ", strip=True))


def detect_block_reason(status: int, html: str) -> str | None:
    """Nhận diện các trạng thái bị chặn cần Fail-Fast (429 / 403 / CF / CAPTCHA)."""
    if status == 429:
        return "rate_limited"
    if is_cloudflare_challenge(html):
        return "cloudflare_challenge"

    sample = (html or "")[:8000]
    if _INTERSTITIAL_TITLE_RE.search(sample):
        return "captcha_or_interstitial"

    if _CAPTCHA_WIDGET_RE.search(html or ""):
        if status in (403, 503) or _visible_text_len(html) < 800:
            return "captcha_or_turnstile"

    if status == 403:
        return "http_403"
    return None


def _block_suggestion(reason: str) -> str:
    """Gợi ý xử lý an toàn khi probe gặp chặn."""
    if reason == "rate_limited":
        return "Server trả HTTP 429. Dừng ngay và chờ cooldown trước khi thử lại."
    if reason in ("captcha_or_turnstile", "captcha_or_interstitial"):
        return "Trang bị CAPTCHA/Turnstile bảo vệ. Dừng thăm dò theo quy tắc an toàn."
    if reason in ("http_403", "cloudflare_challenge"):
        return "Bị chặn 403/Cloudflare. Thử lại với `--playwright` hoặc dừng nếu vẫn bị chặn."
    return "Trang bị chặn truy cập. Không retry mù quáng."


async def _call_curl(pool: Any, url: str, referer: str | None) -> tuple[int, str]:
    """Gọi 1 request duy nhất qua DomainSessionPool/FakePool (không auto-fallback)."""
    if pool is None:
        raise ValueError("Cần pool để tải HTML.")
    try:
        res = await pool.fetch(url, referer=referer)
    except TypeError:
        res = await pool.fetch(url)

    if isinstance(res, tuple) and len(res) == 2:
        return int(res[0]), str(res[1] or "")
    status = getattr(res, "status_code", 200)
    text = getattr(res, "text", "") or ""
    return int(status), str(text)


async def _call_playwright(
    pw_pool: Any,
    url: str,
    referer: str | None,
    *,
    max_snippet_chars: int = _MAX_XHR_SNIPPET_CHARS,
) -> tuple[int, str, list[dict[str, Any]]]:
    """Gọi 1 request qua PlaywrightPool (ưu tiên fetch_with_xhr để bắt JSON API)."""
    if hasattr(pw_pool, "fetch_with_xhr"):
        try:
            res = await pw_pool.fetch_with_xhr(
                url,
                referer=referer,
                max_snippet_chars=max_snippet_chars,
            )
            return int(res[0]), str(res[1] or ""), list(res[2] or [])
        except TypeError:
            res = await pw_pool.fetch_with_xhr(url, referer=referer)
            return int(res[0]), str(res[1] or ""), list(res[2] or [])

    try:
        res = await pw_pool.fetch(url, referer=referer)
    except TypeError:
        res = await pw_pool.fetch(url)
    return int(res[0]), str(res[1] or ""), []


async def _fetch_probe_url(
    url: str,
    *,
    pool: Any,
    pw_pool: Any = None,
    referer: str | None = None,
    prefer_playwright: bool = False,
    capture_xhr: bool = False,
) -> dict[str, Any]:
    """Thực thi Curl-Before-Playwright & Fail-Fast cho một URL đơn lẻ."""
    use_pw_directly = prefer_playwright or capture_xhr
    if use_pw_directly:
        if pw_pool is None:
            return {
                "blocked": True,
                "reason": "playwright_unavailable",
                "status_code": 0,
                "suggestion": "Yêu cầu Playwright/XHR nhưng PlaywrightPool chưa sẵn sàng.",
                "url": url,
            }
        try:
            pw_status, pw_html, xhrs = await _call_playwright(pw_pool, url, referer)
        except asyncio.CancelledError:
            raise
        except RateLimitedError as e:
            return {
                "blocked": True,
                "reason": "rate_limited",
                "status_code": e.status_code,
                "suggestion": _block_suggestion("rate_limited"),
                "url": url,
            }
        except CloudflareBlockedError as e:
            return {
                "blocked": True,
                "reason": "cloudflare_challenge",
                "status_code": e.status_code,
                "suggestion": _block_suggestion("cloudflare_challenge"),
                "url": url,
            }
        except Exception as e:
            return {
                "blocked": True,
                "reason": "fetch_error",
                "status_code": 0,
                "suggestion": f"Playwright lỗi: {e}",
                "url": url,
            }

        block_reason = detect_block_reason(pw_status, pw_html)
        if block_reason is not None:
            return {
                "blocked": True,
                "reason": block_reason,
                "status_code": pw_status,
                "suggestion": _block_suggestion(block_reason),
                "url": url,
            }

        pw_len = await asyncio.to_thread(_visible_text_len, pw_html)
        return {
            "blocked": False,
            "status_code": pw_status,
            "html": pw_html,
            "fetch_mode": "playwright",
            "requires_playwright": True,
            "curl_text_len": None,
            "pw_text_len": pw_len,
            "js_suspected": False,
            "xhr_entries": xhrs,
        }

    # Mặc định: Curl-Before-Playwright (1 request curl_cffi trước)
    curl_status = 0
    curl_html = ""
    curl_block: str | None = None
    try:
        curl_status, curl_html = await _call_curl(pool, url, referer)
    except asyncio.CancelledError:
        raise
    except RateLimitedError as e:
        return {
            "blocked": True,
            "reason": "rate_limited",
            "status_code": e.status_code,
            "suggestion": _block_suggestion("rate_limited"),
            "url": url,
        }
    except CloudflareBlockedError as e:
        curl_status = e.status_code
        curl_block = "cloudflare_challenge"
    except Exception as e:
        return {
            "blocked": True,
            "reason": "fetch_error",
            "status_code": 0,
            "suggestion": f"Lỗi kết nối curl_cffi: {e}",
            "url": url,
        }

    if curl_block is None:
        curl_block = detect_block_reason(curl_status, curl_html)

    # Rate limit hoặc CAPTCHA: Fail-Fast ngay, tuyệt đối không fallback Playwright
    if curl_block in ("rate_limited", "captcha_or_turnstile", "captcha_or_interstitial"):
        return {
            "blocked": True,
            "reason": curl_block,
            "status_code": curl_status,
            "suggestion": _block_suggestion(curl_block),
            "url": url,
        }

    curl_len = await asyncio.to_thread(_visible_text_len, curl_html)
    need_pw = (
        curl_block in ("http_403", "cloudflare_challenge")
        or (curl_status < 400 and curl_len < _JS_RENDER_TEXT_THRESHOLD)
    )

    if not need_pw:
        return {
            "blocked": False,
            "status_code": curl_status,
            "html": curl_html,
            "fetch_mode": "curl",
            "requires_playwright": False,
            "curl_text_len": curl_len,
            "pw_text_len": None,
            "js_suspected": False,
            "xhr_entries": [],
        }

    if pw_pool is None:
        if curl_block is not None:
            return {
                "blocked": True,
                "reason": curl_block,
                "status_code": curl_status,
                "suggestion": _block_suggestion(curl_block),
                "url": url,
            }
        # HTML ngắn nghi JS-rendered nhưng không có pw_pool -> giữ kết quả kèm cờ gợi ý
        return {
            "blocked": False,
            "status_code": curl_status,
            "html": curl_html,
            "fetch_mode": "curl",
            "requires_playwright": False,
            "curl_text_len": curl_len,
            "pw_text_len": None,
            "js_suspected": True,
            "xhr_entries": [],
        }

    # Fallback tuần tự sang Playwright khi curl bị 403/CF hoặc text quá ngắn
    try:
        pw_status, pw_html, xhrs = await _call_playwright(pw_pool, url, referer)
    except asyncio.CancelledError:
        raise
    except RateLimitedError as e:
        return {
            "blocked": True,
            "reason": "rate_limited",
            "status_code": e.status_code,
            "suggestion": _block_suggestion("rate_limited"),
            "url": url,
        }
    except CloudflareBlockedError as e:
        return {
            "blocked": True,
            "reason": "cloudflare_challenge",
            "status_code": e.status_code,
            "suggestion": _block_suggestion("cloudflare_challenge"),
            "url": url,
        }
    except Exception as e:
        return {
            "blocked": True,
            "reason": "fetch_error",
            "status_code": 0,
            "suggestion": f"Playwright fallback lỗi: {e}",
            "url": url,
        }

    pw_block = detect_block_reason(pw_status, pw_html)
    if pw_block is not None:
        return {
            "blocked": True,
            "reason": pw_block,
            "status_code": pw_status,
            "suggestion": _block_suggestion(pw_block),
            "url": url,
        }

    pw_len = await asyncio.to_thread(_visible_text_len, pw_html)
    return {
        "blocked": False,
        "status_code": pw_status,
        "html": pw_html,
        "fetch_mode": "playwright",
        "requires_playwright": bool(curl_block or pw_len > curl_len),
        "curl_text_len": curl_len,
        "pw_text_len": pw_len,
        "js_suspected": False,
        "xhr_entries": xhrs,
    }


def _css_selector_hint(el: Tag) -> str:
    """Tạo CSS selector ngắn gọn gợi ý cho một phần tử DOM."""
    tag = el.name or "div"
    el_id = el.get("id")
    if el_id:
        return f"{tag}#{el_id}"
    classes = [str(c) for c in (el.get("class") or []) if len(str(c)) < 40]
    if classes:
        return f"{tag}." + ".".join(classes[:2])
    return tag


def _extract_meta_info(soup: BeautifulSoup) -> dict[str, str]:
    """Trích xuất các thẻ meta quan trọng (og:title, author, description)."""
    meta: dict[str, str] = {}
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        meta["og_title"] = str(og_title["content"]).strip()
    author = soup.find("meta", attrs={"name": "author"})
    if author and author.get("content"):
        meta["author"] = str(author["content"]).strip()
    return meta


def _analyze_toc_html(html: str, url: str) -> dict[str, Any]:
    """Phân tích trang mục lục thành bản tóm tắt nhẹ token + gợi ý link chương mẫu."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(" ", strip=True) if soup.title else None
    h1_tag = soup.find("h1")
    h1_text = h1_tag.get_text(" ", strip=True) if h1_tag else None
    meta = _extract_meta_info(soup)

    seen: set[str] = set()
    chapter_links: list[dict[str, str]] = []
    start_links: list[str] = []
    pagination_links: list[str] = []

    for a in soup.find_all("a", href=True):
        raw_href = str(a.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
            continue
        abs_url = urldefrag(urljoin(url, raw_href)).url
        if not abs_url:
            continue
        text = " ".join(a.get_text(" ", strip=True).split())[:100]

        if _START_READ_RE.search(text) and abs_url not in start_links:
            start_links.append(abs_url)
        if _PAGINATION_RE.search(abs_url) and abs_url not in pagination_links:
            pagination_links.append(abs_url)

        is_chap = bool(RE_CHAP_URL.search(abs_url) or (text and RE_CHAP_KW.search(text)))
        if is_chap and abs_url not in seen:
            seen.add(abs_url)
            chapter_links.append({"text": text, "href": abs_url})

    if len(chapter_links) > 30:
        links_summary = chapter_links[:20] + chapter_links[-10:]
    else:
        links_summary = list(chapter_links)

    # Nếu đã có adapter hỗ trợ TOC thì ưu tiên danh sách chương từ adapter
    sample_candidates: list[str] = []
    adapter = find_adapter(url)
    if adapter is not None and adapter.has_toc_support():
        try:
            book = adapter.parse_toc(html, url)
            if book and book.chapters:
                sample_candidates = [c.url for c in book.chapters]
        except Exception as e:
            logger.debug("[Probe] Adapter parse_toc failed on %s: %s", url, e)

    if not sample_candidates:
        if start_links:
            sample_candidates.append(start_links[0])
        for item in chapter_links:
            if item["href"] not in sample_candidates:
                sample_candidates.append(item["href"])

    return {
        "url": url,
        "page_title": page_title,
        "h1": h1_text,
        "meta": meta,
        "total_chapter_links": len(chapter_links),
        "links_summary": links_summary,
        "pagination_links": pagination_links[:10],
        "sample_candidates": sample_candidates,
    }


def _analyze_chapter_html(html: str, url: str) -> dict[str, Any]:
    """Phân tích HTML chương mẫu: top 5 content_blocks, hidden_css_rules, next_url."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(" ", strip=True) if soup.title else None
    h1_tag = soup.find("h1")
    h1_text = h1_tag.get_text(" ", strip=True) if h1_tag else None

    hidden_css_rules: list[str] = []
    for style_tag in soup.find_all("style"):
        css_text = style_tag.get_text() or ""
        for m in _CSS_RULE_RE.finditer(css_text):
            sel_text = m.group(1).strip()
            decl_text = m.group(2).strip()
            if _CSS_HIDDEN_DECL_RE.search(decl_text):
                for part in sel_text.split(","):
                    p = part.strip()
                    if ("." in p or "#" in p) and p not in hidden_css_rules:
                        hidden_css_rules.append(p)

    # Gỡ script/style để tính mật độ chính xác
    for noise in soup.find_all(["script", "style", "noscript", "iframe", "svg"]):
        noise.decompose()

    text_len = len((soup.body or soup).get_text(" ", strip=True))
    blocks: list[tuple[float, dict[str, Any]]] = []
    for el in soup.find_all(["article", "main", "section", "div"]):
        score, el_len = _score_density_element(el)
        if score <= 0 or el_len < 150:
            continue
        link_text = "".join(a.get_text(" ", strip=True) for a in el.find_all("a"))
        blocks.append((
            score,
            {
                "selector": _css_selector_hint(el),
                "text_len": el_len,
                "p_count": len(el.find_all("p")),
                "link_density": round(len(link_text) / max(el_len, 1), 3),
            },
        ))

    blocks.sort(key=lambda item: item[0], reverse=True)
    top_blocks = [info for _, info in blocks[:5]]

    next_url, nav_method = find_next_url(soup, url)

    return {
        "url": url,
        "page_title": page_title,
        "h1": h1_text,
        "text_len": text_len,
        "content_blocks": top_blocks,
        "hidden_css_rules": hidden_css_rules[:20],
        "detected_next_url": next_url,
        "detected_nav_method": nav_method,
    }


def _classify_probe_kind(url: str, html: str, kind: Literal["auto", "toc", "chapter"]) -> Literal["toc", "chapter"]:
    """Xác định trang probe đầu vào là mục lục (toc) hay chương (chapter)."""
    if kind in ("toc", "chapter"):
        return kind
    if RE_CHAP_URL.search(url):
        return "chapter"
    soup = BeautifulSoup(html, "html.parser")
    if detect_page_type(soup, url) == "chapter":
        return "chapter"
    return "toc"


def _load_existing_summary(summary_path: Path) -> dict[str, Any]:
    """Đọc summary.json hiện có nếu hợp lệ."""
    if not summary_path.exists():
        return {}
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _merge_xhr_entries(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    max_snippet_chars: int = _MAX_XHR_SNIPPET_CHARS,
) -> list[dict[str, Any]]:
    """Gộp danh sách XHR JSON theo (method, url) và bảo đảm cắt gọn <= 2KB."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in [*existing, *incoming]:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "")
        m = str(item.get("method") or "GET").upper()
        if not u:
            continue
        snippet = str(item.get("body_snippet") or "")
        truncated = bool(item.get("truncated", False)) or (len(snippet) > max_snippet_chars)
        by_key[(m, u)] = {
            "url": u,
            "method": m,
            "status": int(item.get("status", 200)),
            "content_type": str(item.get("content_type") or ""),
            "body_snippet": snippet[:max_snippet_chars],
            "truncated": truncated,
        }
    return list(by_key.values())


async def probe_site(
    url: str,
    *,
    pool: Any,
    pw_pool: Any = None,
    kind: Literal["auto", "toc", "chapter"] = "auto",
    max_sample_chapters: int = 2,
    refresh: bool = False,
    force_playwright: bool = False,
    capture_xhr: bool = False,
    probe_root: Path | str | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Thăm dò 1 site mới và xuất Input nhẹ token cho AI Skill vào data/probe/<domain>/."""
    norm_domain = normalize_domain(url)
    probe_dir = get_probe_dir(norm_domain, probe_root=probe_root)
    probe_dir.mkdir(parents=True, exist_ok=True)
    summary_path = probe_dir / "summary.json"
    xhr_path = probe_dir / "network_xhr.json"

    existing_summary = {} if refresh else await asyncio.to_thread(_load_existing_summary, summary_path)
    norm_input_url = _normalize_url_key(url)
    cached_urls: dict[str, dict[str, str]] = (
        dict(existing_summary.get("cached_urls") or {}) if not refresh else {}
    )

    # 1. Cache-First: URL đã được probe thành công -> trả về cache (0 request mạng)
    if (
        not refresh
        and existing_summary.get("status") == "ok"
        and norm_input_url in cached_urls
    ):
        cached_entry = cached_urls[norm_input_url]
        cached_file = probe_dir / str(cached_entry.get("raw_file") or "")
        if cached_file.exists():
            logger.info("[Probe] Cache hit cho %s -> 0 request mạng", url)
            return {**existing_summary, "cache_hit": True, "network_requests": 0}

    network_requests = 0
    existing_xhrs: list[dict[str, Any]] = []
    if not refresh and xhr_path.exists():
        try:
            loaded_xhrs = await asyncio.to_thread(lambda: json.loads(xhr_path.read_text(encoding="utf-8")))
            if isinstance(loaded_xhrs, list):
                existing_xhrs = loaded_xhrs
        except Exception:
            existing_xhrs = []

    collected_xhrs: list[dict[str, Any]] = list(existing_xhrs)
    prefer_pw = bool(force_playwright or existing_summary.get("requires_playwright", False))

    # 2. Tải trang đầu tiên (tuần tự, Curl-Before-Playwright)
    first_res = await _fetch_probe_url(
        url,
        pool=pool,
        pw_pool=pw_pool,
        referer=None,
        prefer_playwright=prefer_pw,
        capture_xhr=capture_xhr,
    )
    network_requests += 1

    if first_res.get("blocked"):
        blocked_summary = {
            **existing_summary,
            "status": "blocked",
            "cache_hit": False,
            "domain": norm_domain,
            "input_url": url,
            "probe_dir": str(probe_dir),
            "blocked_at": url,
            "reason": first_res.get("reason"),
            "status_code": first_res.get("status_code"),
            "suggestion": first_res.get("suggestion"),
            "network_requests": network_requests,
            "probed_at": datetime.now(UTC).isoformat(),
        }
        await async_atomic_write_json(summary_path, blocked_summary)
        return blocked_summary

    first_html = str(first_res["html"])
    requires_pw = bool(first_res["requires_playwright"] or force_playwright)
    collected_xhrs = _merge_xhr_entries(collected_xhrs, first_res.get("xhr_entries") or [])

    detected_kind = await asyncio.to_thread(_classify_probe_kind, url, first_html, kind)
    toc_summary: dict[str, Any] | None = existing_summary.get("toc") if not refresh else None
    chapter_entries: list[dict[str, Any]] = []
    files_map: dict[str, str] = dict(existing_summary.get("files") or {}) if not refresh else {}

    sample_urls_to_fetch: list[tuple[str, str | None]] = []

    if detected_kind == "toc":
        toc_raw_path = probe_dir / "toc_raw.html"
        toc_skel_path = probe_dir / "toc_skeleton.html"
        toc_skel = await asyncio.to_thread(compress_dom_to_skeleton, first_html, max_chars=15000)
        await async_atomic_write_text(toc_raw_path, first_html)
        await async_atomic_write_text(toc_skel_path, toc_skel)
        files_map["toc_raw"] = str(toc_raw_path)
        files_map["toc_skeleton"] = str(toc_skel_path)

        cached_urls[norm_input_url] = {
            "kind": "toc",
            "raw_file": "toc_raw.html",
            "skeleton_file": "toc_skeleton.html",
        }

        toc_info = await asyncio.to_thread(_analyze_toc_html, first_html, url)
        candidates = list(toc_info.pop("sample_candidates", []))
        toc_summary = {
            **toc_info,
            "status_code": first_res["status_code"],
            "fetch_mode": first_res["fetch_mode"],
            "curl_text_len": first_res["curl_text_len"],
            "pw_text_len": first_res["pw_text_len"],
            "js_suspected": first_res["js_suspected"],
        }

        prev_ref: str | None = url
        for cand_url in candidates[: max(0, max_sample_chapters)]:
            sample_urls_to_fetch.append((cand_url, prev_ref))
            prev_ref = cand_url
    else:
        # Trang đầu vào là chapter -> lưu ngay vào ch01
        ch1_raw_path = probe_dir / "ch01_raw.html"
        ch1_skel_path = probe_dir / "ch01_skeleton.html"
        ch1_skel = await asyncio.to_thread(compress_dom_to_skeleton, first_html, max_chars=15000)
        await async_atomic_write_text(ch1_raw_path, first_html)
        await async_atomic_write_text(ch1_skel_path, ch1_skel)
        files_map["ch01_raw"] = str(ch1_raw_path)
        files_map["ch01_skeleton"] = str(ch1_skel_path)
        cached_urls[norm_input_url] = {
            "kind": "chapter",
            "raw_file": "ch01_raw.html",
            "skeleton_file": "ch01_skeleton.html",
        }

        ch1_info = await asyncio.to_thread(_analyze_chapter_html, first_html, url)
        ch1_entry = {
            "index": 1,
            **ch1_info,
            "status_code": first_res["status_code"],
            "fetch_mode": first_res["fetch_mode"],
            "curl_text_len": first_res["curl_text_len"],
            "pw_text_len": first_res["pw_text_len"],
            "js_suspected": first_res["js_suspected"],
            "raw_file": str(ch1_raw_path),
            "skeleton_file": str(ch1_skel_path),
        }
        chapter_entries.append(ch1_entry)

        next_u = ch1_info.get("detected_next_url")
        if max_sample_chapters >= 2 and next_u and _normalize_url_key(next_u) != norm_input_url:
            sample_urls_to_fetch.append((next_u, url))

    # 3. Tải các chương mẫu còn lại (tuần tự, delay >= 3-6s, giữ Referer, cache-first)
    start_idx = len(chapter_entries) + 1
    for offset, (chap_url, referer_url) in enumerate(sample_urls_to_fetch):
        chap_idx = start_idx + offset
        raw_name = f"ch{chap_idx:02d}_raw.html"
        skel_name = f"ch{chap_idx:02d}_skeleton.html"
        raw_path = probe_dir / raw_name
        skel_path = probe_dir / skel_name

        norm_chap_url = _normalize_url_key(chap_url)
        cached_chap = cached_urls.get(norm_chap_url) if not refresh else None
        if cached_chap and (probe_dir / str(cached_chap.get("raw_file") or "")).exists():
            existing_raw = probe_dir / str(cached_chap["raw_file"])
            chap_html = await asyncio.to_thread(existing_raw.read_text, encoding="utf-8")
            chap_res: dict[str, Any] = {
                "status_code": 200,
                "fetch_mode": "cache",
                "curl_text_len": None,
                "pw_text_len": None,
                "js_suspected": False,
            }
        else:
            delay = get_probe_delay(chap_url)
            if delay > 0:
                await sleep_fn(delay)

            chap_res = await _fetch_probe_url(
                chap_url,
                pool=pool,
                pw_pool=pw_pool,
                referer=referer_url,
                prefer_playwright=requires_pw,
                capture_xhr=capture_xhr,
            )
            network_requests += 1

            if chap_res.get("blocked"):
                blocked_summary = {
                    **existing_summary,
                    "status": "blocked",
                    "cache_hit": False,
                    "domain": norm_domain,
                    "input_url": url,
                    "probe_dir": str(probe_dir),
                    "toc": toc_summary,
                    "chapters": chapter_entries,
                    "blocked_at": chap_url,
                    "reason": chap_res.get("reason"),
                    "status_code": chap_res.get("status_code"),
                    "suggestion": chap_res.get("suggestion"),
                    "files": files_map,
                    "cached_urls": cached_urls,
                    "network_requests": network_requests,
                    "probed_at": datetime.now(UTC).isoformat(),
                }
                await async_atomic_write_json(summary_path, blocked_summary)
                return blocked_summary

            chap_html = str(chap_res["html"])
            if chap_res.get("requires_playwright"):
                requires_pw = True
            collected_xhrs = _merge_xhr_entries(collected_xhrs, chap_res.get("xhr_entries") or [])

        chap_skel = await asyncio.to_thread(compress_dom_to_skeleton, chap_html, max_chars=15000)
        await async_atomic_write_text(raw_path, chap_html)
        await async_atomic_write_text(skel_path, chap_skel)
        files_map[f"ch{chap_idx:02d}_raw"] = str(raw_path)
        files_map[f"ch{chap_idx:02d}_skeleton"] = str(skel_path)
        cached_urls[norm_chap_url] = {
            "kind": "chapter",
            "raw_file": raw_name,
            "skeleton_file": skel_name,
        }

        chap_info = await asyncio.to_thread(_analyze_chapter_html, chap_html, chap_url)
        chapter_entries.append({
            "index": chap_idx,
            **chap_info,
            "status_code": chap_res["status_code"],
            "fetch_mode": chap_res["fetch_mode"],
            "curl_text_len": chap_res["curl_text_len"],
            "pw_text_len": chap_res["pw_text_len"],
            "js_suspected": chap_res["js_suspected"],
            "raw_file": str(raw_path),
            "skeleton_file": str(skel_path),
        })

    if collected_xhrs:
        await async_atomic_write_json(xhr_path, collected_xhrs)
        files_map["network_xhr"] = str(xhr_path)

    xhr_summary = [
        {
            "method": item["method"],
            "url": item["url"],
            "status": item["status"],
            "content_type": item["content_type"],
            "truncated": item["truncated"],
        }
        for item in collected_xhrs
    ]

    summary = {
        "status": "ok",
        "cache_hit": False,
        "domain": norm_domain,
        "input_url": url,
        "kind": detected_kind,
        "probe_dir": str(probe_dir),
        "fetch_mode": "playwright" if requires_pw else first_res["fetch_mode"],
        "requires_playwright": requires_pw,
        "js_suspected": bool(first_res.get("js_suspected") or any(c.get("js_suspected") for c in chapter_entries)),
        "toc": toc_summary,
        "chapters": chapter_entries,
        "xhr_endpoints": xhr_summary,
        "files": files_map,
        "cached_urls": cached_urls,
        "network_requests": network_requests,
        "probed_at": datetime.now(UTC).isoformat(),
    }
    await async_atomic_write_json(summary_path, summary)
    return summary


__all__ = [
    "detect_block_reason",
    "get_probe_delay",
    "get_probe_dir",
    "probe_site",
]
