"""test_runner.py — Kiểm chứng draft SiteProfile (V1–V6 + Markdown preview + live test) và lưu vào ProfileStore."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gogetnovel.extract.page import process_page
from gogetnovel.html.ads import AdsFilter
from gogetnovel.html.cleaner import strip_duplicate_title_header, strip_nav_edges
from gogetnovel.learn.collect import get_domain_cache_dir, normalize_domain
from gogetnovel.learn.verify import VerificationResult, verify_site_profile
from gogetnovel.models import RunConfig, SiteProfile
from gogetnovel.storage import ProfileStore, ProgressStore, atomic_write_text
from gogetnovel.web.session import ScrapeSession
from gogetnovel.writers.nav_injector import INDEX_FILENAME

logger = logging.getLogger(__name__)


def load_cached_samples(
    domain: str,
    cache_root: Path | str | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Đọc meta.json và toàn bộ các file HTML mẫu đã thu thập của domain."""
    norm_domain = normalize_domain(domain)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=cache_root)
    meta_path = cache_dir / "meta.json"
    if not meta_path.exists():
        raise FileNotFoundError(
            f"Chưa có dữ liệu mẫu cho domain '{norm_domain}' tại {meta_path}. "
            f"Hãy chạy `gogetnovel collect <url>` trước."
        )

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    raw_samples = meta.get("samples") or []
    samples: list[tuple[str, str]] = []
    for item in raw_samples:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        file_path = Path(str(item.get("file") or ""))
        if not file_path.is_absolute() and not file_path.exists():
            candidate = cache_dir / "samples" / file_path.name
            if candidate.exists():
                file_path = candidate
        if url and file_path.exists():
            html = file_path.read_text(encoding="utf-8")
            samples.append((url, html))

    if not samples:
        raise FileNotFoundError(
            f"Thư mục mẫu của '{norm_domain}' không có file HTML hợp lệ nào ({cache_dir})."
        )
    return meta, samples


def load_draft_profile(domain: str, draft_path: Path | str) -> SiteProfile:
    """Đọc và validate file draft_profile.json thành đối tượng SiteProfile v3."""
    path = Path(draft_path)
    if not path.exists():
        raise FileNotFoundError(f"Không tìm thấy file draft profile: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"File draft profile không phải JSON object hợp lệ: {path}")

    data = dict(raw)
    data["domain"] = normalize_domain(domain)
    data["profile_version"] = 3
    return SiteProfile.model_validate(data)


def _format_verification_dict(verification: VerificationResult) -> dict[str, Any]:
    """Chuyển VerificationResult thành dict chuẩn để xuất JSON."""
    rules_dict: dict[str, dict[str, Any]] = {}
    for rid in ("V1", "V2", "V3", "V4", "V5", "V6"):
        rule = verification.rules.get(rid)
        if rule is not None:
            rules_dict[rid] = {
                "passed": rule.passed,
                "name": rule.name,
                "message": rule.message,
                "details": rule.details,
            }
    return {
        "passed": verification.passed,
        "rules": rules_dict,
        "errors": list(verification.errors),
        "warnings": list(verification.warnings),
    }


def _render_sample_markdown(url: str, html: str, profile: SiteProfile) -> tuple[str, dict[str, Any]]:
    """Render một chương HTML mẫu qua process_page + AdsFilter + cleaner giống pipeline thật."""
    page_res = process_page(html, url, profile, source="web")
    title = page_res.title or "Unknown Title"
    raw_content = page_res.content_md or ""

    ads_filter = AdsFilter(
        profile.domain,
        known_keywords=set(profile.ads_keywords_learned or []),
    )
    base_for_ads = page_res.diagnostics.get("cleaned_before_strip") or raw_content
    content = ads_filter.filter(base_for_ads, chapter_url=url)
    stripped = strip_nav_edges(content)
    if stripped and len(stripped.strip()) >= 100:
        content = stripped
    content = ads_filter.filter(content, chapter_url=url)
    content = strip_duplicate_title_header(content, title)

    info = {
        "url": url,
        "title": title,
        "title_method": page_res.title_method,
        "next_url": page_res.next_url,
        "nav_method": page_res.nav_method,
        "selector_used": page_res.selector_used,
        "char_count": len(content),
    }
    return content, info


def test_draft_profile(
    domain: str,
    draft_path: Path | str,
    *,
    cache_root: Path | str | None = None,
    preview_count: int = 2,
) -> dict[str, Any]:
    """Chạy kiểm chứng V1–V6 trên mẫu đã cache và xuất file preview Markdown để AI soi kỹ."""
    norm_domain = normalize_domain(domain)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=cache_root)
    meta, samples = load_cached_samples(norm_domain, cache_root=cache_root)
    profile = load_draft_profile(norm_domain, draft_path)

    verification = verify_site_profile(profile, samples)
    report = _format_verification_dict(verification)

    previews_dir = cache_dir / "previews"
    previews_dir.mkdir(parents=True, exist_ok=True)

    previews: list[dict[str, Any]] = []
    limit = max(0, min(preview_count, len(samples)))
    for idx in range(limit):
        s_url, s_html = samples[idx]
        rendered_md, info = _render_sample_markdown(s_url, s_html, profile)
        preview_file = previews_dir / f"{idx + 1:02d}.md"
        doc_text = (
            f"# {info['title']}\n\n"
            f"<!-- source: {s_url} | selector: {info['selector_used']} | next: {info['next_url']} -->\n\n"
            f"{rendered_md}\n"
        )
        atomic_write_text(preview_file, doc_text)

        head_snippet = rendered_md[:300]
        tail_snippet = rendered_md[-300:] if len(rendered_md) > 300 else rendered_md
        previews.append({
            "index": idx + 1,
            **info,
            "preview_file": str(preview_file),
            "head_snippet": head_snippet,
            "tail_snippet": tail_snippet,
        })

    return {
        "domain": norm_domain,
        "start_url": meta.get("start_url"),
        **report,
        "previews": previews,
    }


test_draft_profile.__test__ = False  # type: ignore[attr-defined]


async def run_live_test(
    start_url: str,
    profile: SiteProfile,
    *,
    chapters: int = 2,
    pool: Any,
    pw_pool: Any = None,
    cache_dir: Path | str,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Cào thử trực tiếp tối đa N chương vào thư mục tạm cô lập (không đụng Vault/progress thật)."""
    live_dir = Path(cache_dir) / "live_test"
    if live_dir.exists():
        shutil.rmtree(live_dir, ignore_errors=True)

    progress_dir = live_dir / "progress"
    output_base = live_dir / "output"
    progress_dir.mkdir(parents=True, exist_ok=True)
    output_base.mkdir(parents=True, exist_ok=True)

    progress_store = ProgressStore(progress_dir)
    run_config = RunConfig.create_for_mode(
        "obsidian",
        output_dir=str(output_base),
        max_chapters=max(1, chapters),
    )

    session = ScrapeSession(
        start_url=start_url,
        profile=profile,
        pool=pool,
        pw_pool=pw_pool,
        progress_store=progress_store,
        run_config=run_config,
        max_chapters=max(1, chapters),
        sleep_fn=sleep_fn,
    )
    state = await session.run()

    written_files: list[dict[str, Any]] = []
    if session.output_dir.is_dir():
        for fpath in sorted(session.output_dir.iterdir()):
            if fpath.is_file() and fpath.suffix == ".md" and fpath.name != INDEX_FILENAME:
                written_files.append({
                    "filename": fpath.name,
                    "path": str(fpath),
                    "char_count": len(fpath.read_text(encoding="utf-8")),
                })

    return {
        "chapters_written": state.chapter_count,
        "output_dir": str(session.output_dir),
        "files": written_files,
        "completed": state.completed,
        "last_url": state.last_scraped_url,
    }


async def save_verified_profile(
    domain: str,
    draft_path: Path | str,
    *,
    profile_store: ProfileStore,
    cache_root: Path | str | None = None,
    force: bool = False,
    clean_cache: bool = False,
) -> dict[str, Any]:
    """Kiểm chứng (trừ khi force=True) và lưu SiteProfile v3 vào data/site_profiles.json."""
    norm_domain = normalize_domain(domain)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=cache_root)
    profile = load_draft_profile(norm_domain, draft_path)

    meta_path = cache_dir / "meta.json"
    verification_dict: dict[str, Any] | None = None

    if meta_path.exists():
        _, samples = load_cached_samples(norm_domain, cache_root=cache_root)
        if not profile.sample_urls:
            profile.sample_urls = [u for u, _ in samples[:5]]

        if not force:
            verification = verify_site_profile(profile, samples)
            verification_dict = _format_verification_dict(verification)
            if not verification.passed:
                return {
                    "saved": False,
                    "domain": norm_domain,
                    "errors": list(verification.errors),
                    "warnings": list(verification.warnings),
                    "verification": verification_dict,
                }

    profile.last_learned = datetime.now(UTC).isoformat()
    profile.profile_version = 3
    await profile_store.save(profile)

    if clean_cache and cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)

    return {
        "saved": True,
        "domain": norm_domain,
        "profiles_file": str(profile_store.profiles_file),
        "verification": verification_dict,
        "profile": profile.model_dump(),
    }


__all__ = [
    "load_cached_samples",
    "load_draft_profile",
    "run_live_test",
    "save_verified_profile",
    "test_draft_profile",
]
