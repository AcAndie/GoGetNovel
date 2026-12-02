"""collect.py — Thu thập dữ liệu mẫu, đo JS-heavy và xuất bundle.json cho AI Skill phân tích."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from gogetnovel.extract.nav import RE_CHAP_KW, RE_CHAP_URL, find_next_url
from gogetnovel.learn.candidates import find_site_candidates
from gogetnovel.learn.skeleton import compress_dom_to_skeleton
from gogetnovel.models import SiteProfile
from gogetnovel.net.http import fetch_page, get_delay
from gogetnovel.settings import get_settings
from gogetnovel.storage import atomic_write_json, atomic_write_text
from gogetnovel.web.start import resolve_start_url

logger = logging.getLogger(__name__)


def normalize_domain(domain_or_url: str) -> str:
    """Chuẩn hóa domain: chữ thường, bỏ www., bỏ port và path."""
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


def get_domain_cache_dir(domain: str, cache_root: Path | str | None = None) -> Path:
    """Trả về thư mục cache học site cho domain: `<cache_root>/<normalized_domain>`."""
    root = Path(cache_root) if cache_root is not None else Path(get_settings().learn_cache_dir)
    norm = normalize_domain(domain)
    safe_name = norm.replace(":", "_") or "unknown"
    return root / safe_name


async def _fetch_raw_html(
    url: str,
    pool: Any,
    *,
    pw_pool: Any = None,
    referer: str | None = None,
    force_playwright: bool = False,
) -> tuple[int, str]:
    """Tải HTML qua Playwright hoặc DomainSessionPool/FakePool."""
    if force_playwright and pw_pool is not None:
        res = await pw_pool.fetch(url, referer=referer)
        if isinstance(res, tuple) and len(res) == 2:
            return int(res[0]), str(res[1] or "")
        return int(getattr(res, "status_code", 200)), str(getattr(res, "text", "") or "")

    if hasattr(pool, "is_cf_domain"):
        return await fetch_page(url, pool, pw_pool=pw_pool, referer=referer)

    res = await pool.fetch(url)
    if isinstance(res, tuple) and len(res) == 2:
        return int(res[0]), str(res[1] or "")
    status = getattr(res, "status_code", 200)
    text = getattr(res, "text", "") or ""
    return int(status), str(text)


def extract_index_link_candidates(
    soup: BeautifulSoup,
    base_url: str,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Trích xuất danh sách link ứng viên từ trang mục lục để AI chọn chương 1 khi cần."""
    seen: set[str] = set()
    chapter_like: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []

    for a in soup.find_all("a", href=True):
        raw_href = str(a.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
            continue
        full_href = urljoin(base_url, raw_href)
        if full_href in seen:
            continue
        seen.add(full_href)

        text = " ".join(a.get_text(" ", strip=True).split())
        if len(text) > 120:
            text = text[:117] + "..."
        is_chap = bool(RE_CHAP_URL.search(full_href) or (text and RE_CHAP_KW.search(text)))
        entry = {"text": text, "href": full_href, "is_chapter_like": is_chap}
        if is_chap:
            chapter_like.append(entry)
        elif text:
            others.append(entry)

    combined = chapter_like + others
    return combined[:limit]


async def fetch_sample_chapters(
    start_url: str,
    pool: Any,
    pw_pool: Any = None,
    *,
    max_chapters: int = 5,
    next_selector: str | None = None,
    force_playwright: bool = False,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[list[tuple[str, str]], bool]:
    """Tải 1..N chương mẫu liên tiếp bằng next_selector hoặc navigation heuristic."""
    if pool is None and not (force_playwright and pw_pool is not None):
        raise ValueError("Cần DomainSessionPool hoặc PlaywrightPool để tải chương mẫu.")

    settings = get_settings()
    domain = normalize_domain(start_url)
    chapters: list[tuple[str, str]] = []
    requires_playwright = bool(force_playwright)
    current_url: str | None = start_url
    referer: str | None = None

    nav_profile: SiteProfile | None = None
    if next_selector and next_selector.strip():
        nav_profile = SiteProfile(
            domain=domain,
            next_selector=next_selector.strip(),
            nav_type="selector",
        )

    for i in range(max_chapters):
        if not current_url:
            break

        logger.info("[%s] Thu thập mẫu chương %d/%d: %s", domain, i + 1, max_chapters, current_url)
        html = ""
        status = 0

        try:
            if i == 0 and pw_pool is not None and not force_playwright:
                pw_status, pw_html = 0, ""
                curl_status, curl_html = 0, ""

                try:
                    pw_res = await pw_pool.fetch(current_url, referer=referer)
                    if isinstance(pw_res, tuple) and len(pw_res) == 2:
                        pw_status, pw_html = int(pw_res[0]), str(pw_res[1] or "")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug("[%s] Playwright fetch mẫu 1 thất bại: %s", domain, e)

                if pool is not None:
                    try:
                        curl_status, curl_html = await _fetch_raw_html(
                            current_url, pool, pw_pool=None, referer=referer
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.debug("[%s] Curl fetch mẫu 1 thất bại: %s", domain, e)

                if pw_html and curl_html:
                    curl_len = len(BeautifulSoup(curl_html, "lxml").get_text(strip=True))
                    pw_len = len(BeautifulSoup(pw_html, "lxml").get_text(strip=True))
                    if (
                        pw_len > curl_len * settings.js_detection.content_ratio
                        and (pw_len - curl_len) > settings.js_detection.min_diff_chars
                    ):
                        requires_playwright = True
                        logger.info(
                            "[%s] Phát hiện JS-heavy (curl=%d, pw=%d) -> requires_playwright=True",
                            domain,
                            curl_len,
                            pw_len,
                        )
                    html = pw_html if requires_playwright else curl_html
                    status = pw_status if requires_playwright else curl_status
                elif pw_html:
                    requires_playwright = True
                    html, status = pw_html, pw_status
                else:
                    html, status = curl_html, curl_status
            else:
                use_pw = requires_playwright and pw_pool is not None
                status, html = await _fetch_raw_html(
                    current_url,
                    pool,
                    pw_pool=pw_pool,
                    referer=referer,
                    force_playwright=use_pw,
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[%s] Tải mẫu chương %d thất bại: %s", domain, i + 1, e)
            break

        if status >= 400 or len(html.strip()) < 200:
            logger.warning("[%s] Mẫu chương %d trả về status=%d hoặc HTML quá ngắn", domain, i + 1, status)
            break

        chapters.append((current_url, html))

        if i < max_chapters - 1:
            soup = BeautifulSoup(html, "lxml")
            next_url, _ = find_next_url(soup, current_url, profile=nav_profile)
            if not next_url:
                logger.warning("[%s] Không tìm thấy link chương tiếp theo sau mẫu %d", domain, i + 1)
                break
            referer = current_url
            current_url = next_url
            delay = get_delay(current_url)
            if delay > 0:
                await sleep_fn(delay)

    return chapters, requires_playwright


async def collect_site_bundle(
    url: str,
    *,
    pool: Any,
    pw_pool: Any = None,
    samples: int = 5,
    chapter1_url: str | None = None,
    next_selector: str | None = None,
    force_playwright: bool = False,
    cache_root: Path | str | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Thu thập mẫu trang web và tạo bundle.json cho AI CLI/IDE phân tích cấu trúc."""
    settings = get_settings()
    target_for_domain = chapter1_url or url
    norm_domain = normalize_domain(target_for_domain)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=cache_root)
    cache_dir.mkdir(parents=True, exist_ok=True)
    draft_path = cache_dir / "draft_profile.json"

    start_url = chapter1_url
    if not start_url:
        initial_html = ""
        try:
            _, initial_html = await _fetch_raw_html(
                url,
                pool,
                pw_pool=pw_pool,
                force_playwright=force_playwright,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[%s] Không thể tải URL ban đầu %s: %s", norm_domain, url, e)

        if initial_html:
            resolved_url, classification = await resolve_start_url(
                url,
                pool=pool,
                pw_pool=pw_pool,
                prefetched_html=initial_html,
            )
            if classification.page_type != "chapter" and (
                not classification.first_chapter_url or classification.confidence < 0.7
            ):
                index_path = cache_dir / "index.html"
                await asyncio.to_thread(atomic_write_text, index_path, initial_html)
                index_soup = BeautifulSoup(initial_html, "lxml")
                index_links = extract_index_link_candidates(index_soup, url)
                index_skeleton = await asyncio.to_thread(
                    compress_dom_to_skeleton,
                    initial_html,
                    max_chars=12000,
                )
                bundle = {
                    "status": "needs_chapter1",
                    "domain": norm_domain,
                    "input_url": url,
                    "cache_dir": str(cache_dir),
                    "index_html_file": str(index_path),
                    "index_links": index_links,
                    "index_skeleton": index_skeleton,
                    "draft_path": str(draft_path),
                    "message": (
                        "URL đầu vào có vẻ là trang mục lục nhưng chưa xác định chắc chắn link chương 1. "
                        "Hãy chọn URL chương 1 từ `index_links` và chạy lại `gogetnovel collect` với `--chapter1-url`."
                    ),
                }
                await asyncio.to_thread(atomic_write_json, cache_dir / "bundle.json", bundle)
                return bundle

            start_url = resolved_url
        else:
            start_url = url

    norm_domain = normalize_domain(start_url)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=cache_root)
    samples_dir = cache_dir / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)

    fetched_samples, requires_playwright = await fetch_sample_chapters(
        start_url,
        pool,
        pw_pool=pw_pool,
        max_chapters=samples,
        next_selector=next_selector,
        force_playwright=force_playwright,
        sleep_fn=sleep_fn,
    )
    if force_playwright:
        requires_playwright = True

    sample_meta: list[dict[str, Any]] = []
    for idx, (s_url, s_html) in enumerate(fetched_samples, start=1):
        sample_file = samples_dir / f"{idx:02d}.html"
        await asyncio.to_thread(atomic_write_text, sample_file, s_html)
        soup = BeautifulSoup(s_html, "lxml")
        title_tag = soup.title.get_text(strip=True) if soup.title else None
        h1_tag = soup.find("h1")
        h1_text = h1_tag.get_text(strip=True) if h1_tag else None
        body_len = len((soup.body or soup).get_text(strip=True))
        sample_meta.append({
            "index": idx,
            "url": s_url,
            "file": str(sample_file),
            "title_tag": title_tag,
            "h1": h1_text,
            "char_count": body_len,
        })

    meta = {
        "domain": norm_domain,
        "input_url": url,
        "start_url": start_url,
        "requires_playwright": requires_playwright,
        "collected_at": datetime.now(UTC).isoformat(),
        "samples": sample_meta,
    }
    await asyncio.to_thread(atomic_write_json, cache_dir / "meta.json", meta)

    if fetched_samples:
        site_candidates = await asyncio.to_thread(
            find_site_candidates,
            fetched_samples,
            min_chars=settings.learning.min_content,
        )
        skeletons = [
            {
                "index": idx,
                "url": s_url,
                "skeleton": compress_dom_to_skeleton(s_html, max_chars=12000),
            }
            for idx, (s_url, s_html) in enumerate(fetched_samples[:2], start=1)
        ]
        candidates_dict = site_candidates.to_prompt_dict()
        repeated_lines = list(site_candidates.repeated_lines[:25])
        raw_titles = list(site_candidates.raw_titles)
        suggested_profile = {
            "domain": norm_domain,
            "profile_version": 3,
            "content_selector": site_candidates.best_content_selector,
            "title_selector": site_candidates.best_title_selector,
            "next_selector": next_selector or site_candidates.best_next_selector,
            "nav_type": "selector" if next_selector else site_candidates.best_nav_type,
            "remove_selectors": [],
            "requires_playwright": requires_playwright,
            "ads_keywords_learned": [],
            "sample_urls": [s_url for s_url, _ in fetched_samples],
            "confidence": 0.8 if len(fetched_samples) >= 3 else 0.4,
        }
    else:
        candidates_dict = {}
        repeated_lines = []
        raw_titles = []
        skeletons = []
        suggested_profile = {
            "domain": norm_domain,
            "profile_version": 3,
            "requires_playwright": requires_playwright,
            "confidence": 0.0,
        }

    if len(fetched_samples) >= 3:
        status = "ready"
    elif len(fetched_samples) >= 1:
        status = "partial_samples"
    else:
        status = "failed"

    bundle = {
        "status": status,
        "domain": norm_domain,
        "input_url": url,
        "start_url": start_url,
        "requires_playwright": requires_playwright,
        "sample_count": len(fetched_samples),
        "cache_dir": str(cache_dir),
        "samples": sample_meta,
        "candidates": candidates_dict,
        "repeated_lines": repeated_lines,
        "raw_titles": raw_titles,
        "skeletons": skeletons,
        "suggested_profile": suggested_profile,
        "draft_path": str(draft_path),
    }
    await asyncio.to_thread(atomic_write_json, cache_dir / "bundle.json", bundle)
    return bundle


__all__ = [
    "collect_site_bundle",
    "extract_index_link_candidates",
    "fetch_sample_chapters",
    "get_domain_cache_dir",
    "normalize_domain",
]
