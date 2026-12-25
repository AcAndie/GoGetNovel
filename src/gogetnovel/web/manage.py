"""manage.py — Quản lý vòng đời bộ sưu tập truyện: check/update, repair và reset.

Chức năng:
  - reset_stories()          : Xóa tiến độ progress/<story_key>/ (tùy chọn xóa thư mục output).
  - check_for_updates()      : Kiểm tra TOC / chương cuối xem truyện nào có chương mới (chỉ đọc, 0 ghi).
  - update_tracked_stories() : Kéo chương mới cho các truyện đang theo dõi qua run_web_tasks().
  - repair_story()           : Tải bù ảnh lỗi (failed_images), phát hiện/cào bù chương thiếu,
                               và chạy lại AdsFilter offline (--reclean).
"""
from __future__ import annotations

import ast
import asyncio
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from gogetnovel.html.ads import AdsFilter
from gogetnovel.images.stage import apply_image_stage
from gogetnovel.images.web import MAX_IMAGE_SIZE, WebImageFetcher, detect_image_extension
from gogetnovel.models import CleanedChapter, RunConfig, StoryState
from gogetnovel.net.http import (
    CloudflareBlockedError,
    RateLimitedError,
    get_delay,
)
from gogetnovel.sites.registry import AdapterMissingError, find_adapter, get_adapter
from gogetnovel.storage import (
    ProgressStore,
    atomic_write_text,
    resolve_story_output_dir,
)
from gogetnovel.web.runner import normalize_domain, run_web_tasks
from gogetnovel.web.session import _norm_url, _SessionFetcher, is_junk_page, make_fingerprint
from gogetnovel.web.start import story_id_ok
from gogetnovel.writers.factory import build_writer
from gogetnovel.writers.nav_injector import INDEX_FILENAME, _read_frontmatter, inject_nav_and_index

logger = logging.getLogger("gogetnovel.web.manage")

_CHAPTER_FILE_RE = re.compile(r"^(\d{4})(?:_.*)?\.(md|txt)$")
_FRONTMATTER_BLOCK_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)
_NAV_BOTTOM_RE = re.compile(
    r"\n*(?:---\s*\n)?<!-- nav-bottom -->.*?<!-- /nav-bottom -->\n*$",
    re.DOTALL,
)


# ── Helpers chung ─────────────────────────────────────────────────────────────

def _story_label(state: StoryState) -> str:
    return state.story_name_clean or state.story_title or state.story_key


async def resolve_tracked_targets(
    progress_store: ProgressStore,
    target: str | None = None,
    *,
    allow_all: bool = False,
) -> tuple[list[StoryState], str | None]:
    """Giải mã target thành danh sách StoryState; trả về (matches, error_code)."""
    if allow_all and not target:
        return await progress_store.list_states(), None
    if not target:
        return [], "missing_target"
    matches = await progress_store.find_states(target)
    if not matches:
        return [], "not_found"
    if not allow_all and len(matches) > 1:
        return matches, "ambiguous"
    return matches, None


# ── #6: Reset tiến độ truyện ──────────────────────────────────────────────────

async def reset_stories(
    progress_store: ProgressStore,
    *,
    target: str | None = None,
    reset_all: bool = False,
    delete_output: bool = False,
    base_output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Xóa tiến độ của 1 truyện (hoặc tất cả với reset_all=True); tùy chọn xóa luôn thư mục output."""
    if not reset_all and not target:
        return {
            "status": "error",
            "reason": "missing_target",
            "message": "Cần chỉ định <target> (số thứ tự, tên truyện, story_key, URL) hoặc dùng --all.",
            "reset_count": 0,
            "items": [],
        }

    if reset_all:
        targets = await progress_store.list_states()
    else:
        matches, err = await resolve_tracked_targets(progress_store, target, allow_all=False)
        if err == "not_found":
            return {
                "status": "not_found",
                "reason": "not_found",
                "message": f"Không tìm thấy truyện nào khớp với {target!r} trong progress/.",
                "reset_count": 0,
                "items": [],
            }
        if err == "ambiguous":
            return {
                "status": "ambiguous",
                "reason": "ambiguous",
                "message": (
                    f"Truy vấn {target!r} khớp {len(matches)} truyện — "
                    "hãy truyền số thứ tự từ `gogetnovel status` hoặc tên/story_key cụ thể hơn."
                ),
                "reset_count": 0,
                "candidates": [
                    {
                        "story_key": st.story_key,
                        "story_title": _story_label(st),
                        "start_url": st.start_url,
                        "chapter_count": st.chapter_count,
                    }
                    for st in matches
                ],
                "items": [],
            }
        targets = matches

    base_resolved = Path(base_output_dir).resolve() if base_output_dir else None
    items: list[dict[str, Any]] = []

    for st in targets:
        out_dir = resolve_story_output_dir(st, base_output_dir)
        removed_progress = await progress_store.remove_story(st.story_key)
        deleted_out = False

        if delete_output and out_dir.exists() and out_dir.is_dir():
            resolved_out = out_dir.resolve()
            # Bảo vệ không bao giờ xóa nhầm thư mục gốc output
            if base_resolved is None or resolved_out != base_resolved:
                await asyncio.to_thread(shutil.rmtree, resolved_out)
                deleted_out = True

        items.append({
            "story_key": st.story_key,
            "story_title": _story_label(st),
            "start_url": st.start_url,
            "chapter_count": st.chapter_count,
            "progress_removed": removed_progress,
            "output_dir": str(out_dir),
            "output_deleted": deleted_out,
        })

    return {
        "status": "ok",
        "reset_count": len(items),
        "items": items,
    }


# ── #4: Kiểm tra & cập nhật chương mới ────────────────────────────────────────

async def check_for_updates(
    progress_store: ProgressStore,
    *,
    pool: Any,
    pw_pool: Any = None,
    target: str | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Kiểm tra chương mới (chỉ đọc, không tải nội dung chương, không ghi progress)."""
    if target:
        targets, err = await resolve_tracked_targets(progress_store, target, allow_all=False)
        if err in ("not_found", "ambiguous"):
            return {
                "status": err,
                "checked_count": 0,
                "updates_available": 0,
                "total_new_chapters": 0,
                "items": [],
                "candidates": [
                    {"story_key": s.story_key, "story_title": _story_label(s)} for s in targets
                ] if err == "ambiguous" else [],
            }
    else:
        targets = await progress_store.list_states()

    items: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    updates_available = 0
    total_new_chapters = 0

    for st in targets:
        url = st.start_url
        domain = normalize_domain(url)
        label = _story_label(st)

        try:
            adapter = get_adapter(url)
        except AdapterMissingError:
            items.append({
                "story_key": st.story_key,
                "story_title": label,
                "domain": domain,
                "start_url": url,
                "status": "missing_adapter",
                "has_update": False,
                "new_chapters_count": 0,
                "scraped_chapters": st.chapter_count,
                "message": f"Chưa có SiteAdapter cho {domain}",
            })
            continue

        # Anti-Ban: giãn cách khi kiểm tra nhiều truyện cùng domain
        if domain in seen_domains:
            delay = get_delay(url)
            if delay > 0:
                await sleep_fn(delay)
        seen_domains.add(domain)

        seen_urls, _ = await progress_store.load_seen(st.story_key)
        seen_norm = {_norm_url(u) for u in seen_urls if u}
        fetcher = _SessionFetcher(pool, pw_pool, {})

        try:
            if adapter.has_toc_support() and adapter.to_toc_url(url) is not None:
                toc_url = adapter.to_toc_url(url)
                assert toc_url is not None
                book = await adapter.fetch_toc(toc_url, fetcher)
                if book is None or not book.chapters:
                    items.append({
                        "story_key": st.story_key,
                        "story_title": label,
                        "domain": domain,
                        "start_url": url,
                        "status": "empty_toc",
                        "has_update": False,
                        "new_chapters_count": 0,
                        "scraped_chapters": st.chapter_count,
                        "message": "Không lấy được danh sách chương từ TOC.",
                    })
                    continue

                unseen = [c for c in book.chapters if _norm_url(c.url) not in seen_norm]
                has_upd = len(unseen) > 0
                if has_upd:
                    updates_available += 1
                    total_new_chapters += len(unseen)
                items.append({
                    "story_key": st.story_key,
                    "story_title": book.title or label,
                    "domain": domain,
                    "start_url": url,
                    "mode": "toc",
                    "status": "update_available" if has_upd else "up_to_date",
                    "has_update": has_upd,
                    "new_chapters_count": len(unseen),
                    "scraped_chapters": st.chapter_count,
                    "total_toc_chapters": len(book.chapters),
                    "new_chapter_titles": [c.title for c in unseen[:5] if c.title],
                })
            else:
                probe_url = st.completed_at_url or st.last_scraped_url or st.current_url or url
                status_code, html = await fetcher.get_html(
                    probe_url,
                    use_playwright=adapter.requires_playwright,
                )
                if not html or is_junk_page(html, status_code):
                    items.append({
                        "story_key": st.story_key,
                        "story_title": label,
                        "domain": domain,
                        "start_url": url,
                        "mode": "next_link",
                        "status": "error",
                        "has_update": False,
                        "new_chapters_count": 0,
                        "scraped_chapters": st.chapter_count,
                        "message": f"Trang cuối không hợp lệ (HTTP {status_code}).",
                    })
                    continue

                chap = await asyncio.to_thread(adapter.parse_chapter, html, probe_url)
                nxt = chap.next_url
                has_upd = bool(
                    nxt
                    and _norm_url(nxt) not in seen_norm
                    and story_id_ok(nxt, st.story_id_regex)
                )
                if has_upd:
                    updates_available += 1
                    total_new_chapters += 1
                items.append({
                    "story_key": st.story_key,
                    "story_title": label,
                    "domain": domain,
                    "start_url": url,
                    "mode": "next_link",
                    "status": "update_available" if has_upd else "up_to_date",
                    "has_update": has_upd,
                    "new_chapters_count": 1 if has_upd else 0,
                    "scraped_chapters": st.chapter_count,
                    "next_url": nxt if has_upd else None,
                })
        except asyncio.CancelledError:
            raise
        except RateLimitedError as e:
            items.append({
                "story_key": st.story_key,
                "story_title": label,
                "domain": domain,
                "start_url": url,
                "status": "rate_limited",
                "has_update": False,
                "new_chapters_count": 0,
                "scraped_chapters": st.chapter_count,
                "message": str(e),
            })
        except CloudflareBlockedError as e:
            items.append({
                "story_key": st.story_key,
                "story_title": label,
                "domain": domain,
                "start_url": url,
                "status": "blocked",
                "has_update": False,
                "new_chapters_count": 0,
                "scraped_chapters": st.chapter_count,
                "message": str(e),
            })
        except Exception as e:
            items.append({
                "story_key": st.story_key,
                "story_title": label,
                "domain": domain,
                "start_url": url,
                "status": "error",
                "has_update": False,
                "new_chapters_count": 0,
                "scraped_chapters": st.chapter_count,
                "message": str(e),
            })

    return {
        "status": "ok",
        "checked_count": len(items),
        "updates_available": updates_available,
        "total_new_chapters": total_new_chapters,
        "items": items,
    }


async def update_tracked_stories(
    progress_store: ProgressStore,
    *,
    pool: Any,
    pw_pool: Any = None,
    run_config: RunConfig,
    target: str | None = None,
    init_stagger: float = 0.0,
    issues_file: str | Path | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_chapter_done: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Kéo chương mới cho các truyện đang theo dõi trong progress/ (tái sử dụng run_web_tasks)."""
    if target:
        targets, err = await resolve_tracked_targets(progress_store, target, allow_all=False)
        if err in ("not_found", "ambiguous"):
            return {
                "status": err,
                "updated_stories": 0,
                "total_added_chapters": 0,
                "failed_count": 1,
                "items": [],
                "candidates": [
                    {"story_key": s.story_key, "story_title": _story_label(s)} for s in targets
                ] if err == "ambiguous" else [],
            }
    else:
        targets = await progress_store.list_states()

    if not targets:
        return {
            "status": "empty",
            "updated_stories": 0,
            "total_added_chapters": 0,
            "failed_count": 0,
            "items": [],
        }

    before_counts = {st.story_key: st.chapter_count for st in targets}
    urls = [st.start_url for st in targets]

    results = await run_web_tasks(
        urls,
        pool=pool,
        pw_pool=pw_pool,
        progress_store=progress_store,
        run_config=run_config,
        init_stagger=init_stagger,
        sleep_fn=sleep_fn,
        on_chapter_done=on_chapter_done,
        issues_file=issues_file,
        auto_heal_indexes=False,
        close_pools_on_finish=False,
    )

    items: list[dict[str, Any]] = []
    updated_stories = 0
    total_added = 0
    failed_count = 0

    for st, res in zip(targets, results, strict=True):
        label = _story_label(st)
        before = before_counts[st.story_key]
        if isinstance(res, Exception):
            failed_count += 1
            items.append({
                "story_key": st.story_key,
                "story_title": label,
                "start_url": st.start_url,
                "status": "missing_adapter" if isinstance(res, AdapterMissingError) else "error",
                "before_chapters": before,
                "after_chapters": before,
                "added_chapters": 0,
                "message": str(res),
            })
        else:
            added = max(0, res.chapter_count - before)
            if added > 0:
                updated_stories += 1
                total_added += added
            items.append({
                "story_key": st.story_key,
                "story_title": _story_label(res),
                "start_url": st.start_url,
                "status": "updated" if added > 0 else "up_to_date",
                "before_chapters": before,
                "after_chapters": res.chapter_count,
                "added_chapters": added,
                "completed": res.completed,
            })

    return {
        "status": "ok" if failed_count == 0 else "partial_error",
        "updated_stories": updated_stories,
        "total_added_chapters": total_added,
        "failed_count": failed_count,
        "items": items,
    }


# ── #5: Sửa chữa / cào bù truyện (repair) ─────────────────────────────────────

def _parse_failed_images_from_text(text: str) -> list[str]:
    """Bóc danh sách URL từ dòng `failed_images: [...]` trong YAML frontmatter."""
    fm_match = _FRONTMATTER_BLOCK_RE.match(text)
    if not fm_match:
        return []
    for line in fm_match.group(1).splitlines():
        if line.startswith("failed_images:"):
            raw = line.split(":", 1)[1].strip()
            if not raw:
                return []
            try:
                val = ast.literal_eval(raw)
                if isinstance(val, list):
                    return [str(u).strip() for u in val if isinstance(u, str) and u.strip()]
            except (SyntaxError, ValueError):
                return []
    return []


def _update_failed_images_in_text(text: str, remaining_failed: list[str]) -> str:
    """Cập nhật hoặc xóa dòng `failed_images:` trong YAML frontmatter."""
    fm_match = _FRONTMATTER_BLOCK_RE.match(text)
    if not fm_match:
        return text

    fm_lines = fm_match.group(1).splitlines()
    new_fm_lines: list[str] = []
    for line in fm_lines:
        if line.startswith("failed_images:"):
            if remaining_failed:
                new_fm_lines.append(f"failed_images: {remaining_failed}")
            continue
        new_fm_lines.append(line)

    rest = text[fm_match.end():]
    return "---\n" + "\n".join(new_fm_lines) + "\n---\n" + rest


def _detect_missing_chapter_indices(output_dir: Path) -> list[int]:
    """Phát hiện các chỉ số chương bị khuyết (khoảng trống trong dãy 1..max_index)."""
    if not output_dir.is_dir():
        return []
    present: set[int] = set()
    for p in output_dir.iterdir():
        if not p.is_file() or p.name == INDEX_FILENAME:
            continue
        m = _CHAPTER_FILE_RE.match(p.name)
        if m:
            idx = int(m.group(1))
            if idx >= 1:
                present.add(idx)
    if not present:
        return []
    return [i for i in range(1, max(present) + 1) if i not in present]


def _detect_domain_from_output_dir(output_dir: Path) -> str | None:
    """Suy ra domain từ frontmatter của 0000_Index.md hoặc các file chương .md."""
    candidates: list[Path] = []
    idx_file = output_dir / INDEX_FILENAME
    if idx_file.is_file():
        candidates.append(idx_file)
    for p in sorted(output_dir.glob("*.md")):
        if p.name != INDEX_FILENAME:
            candidates.append(p)
            if len(candidates) >= 5:
                break

    for p in candidates:
        meta = _read_frontmatter(p)
        src_url = meta.get("source_url")
        if src_url:
            dom = normalize_domain(src_url)
            if dom:
                return dom
        src = meta.get("source")
        if src:
            return normalize_domain(src)
    return None


def _reclean_chapter_file(path: Path, ads_filter: AdsFilter, *, dry_run: bool = False) -> int:
    """Chạy AdsFilter.filter() lên phần thân bài của 1 file chương (giữ nguyên frontmatter và nav)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0

    if path.suffix == ".md":
        prefix = ""
        body = text
        fm_match = _FRONTMATTER_BLOCK_RE.match(text)
        if fm_match:
            prefix = text[: fm_match.end()]
            body = text[fm_match.end():]

        suffix = ""
        nav_match = _NAV_BOTTOM_RE.search(body)
        if nav_match:
            suffix = body[nav_match.start():]
            body = body[: nav_match.start()]

        orig_non_empty = sum(1 for ln in body.splitlines() if ln.strip())
        filtered_body = ads_filter.filter(body)
        new_non_empty = sum(1 for ln in filtered_body.splitlines() if ln.strip())
        removed = max(0, orig_non_empty - new_non_empty)
        if removed > 0 and not dry_run:
            rebuilt = prefix + filtered_body.rstrip("\n") + "\n" + suffix.lstrip("\n") if suffix else (prefix + filtered_body)
            if text.endswith("\n") and not rebuilt.endswith("\n"):
                rebuilt += "\n"
            atomic_write_text(path, rebuilt)
        return removed

    if path.suffix == ".txt":
        parts = text.split("\n\n", 1)
        if len(parts) == 2:
            head, body = parts[0] + "\n\n", parts[1]
        else:
            head, body = "", text
        orig_non_empty = sum(1 for ln in body.splitlines() if ln.strip())
        filtered_body = ads_filter.filter(body)
        new_non_empty = sum(1 for ln in filtered_body.splitlines() if ln.strip())
        removed = max(0, orig_non_empty - new_non_empty)
        if removed > 0 and not dry_run:
            rebuilt = head + filtered_body
            if text.endswith("\n") and not rebuilt.endswith("\n"):
                rebuilt += "\n"
            atomic_write_text(path, rebuilt)
        return removed

    return 0


async def _repair_failed_images(
    output_dir: Path,
    *,
    pool: Any,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Quét và tải bù các URL nằm trong `failed_images` của frontmatter các file .md."""
    files_with_failed = 0
    total_found = 0
    recovered = 0
    still_failed = 0
    details: list[dict[str, Any]] = []

    md_files = sorted(
        p for p in output_dir.glob("*.md")
        if p.name != INDEX_FILENAME and _CHAPTER_FILE_RE.match(p.name)
    )

    for md_path in md_files:
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            continue

        failed_urls = _parse_failed_images_from_text(text)
        if not failed_urls:
            continue

        files_with_failed += 1
        total_found += len(failed_urls)
        if dry_run:
            details.append({"file": md_path.name, "failed_urls": failed_urls})
            continue

        if pool is None or not hasattr(pool, "fetch_bytes"):
            still_failed += len(failed_urls)
            continue

        m = _CHAPTER_FILE_RE.match(md_path.name)
        ch_idx = int(m.group(1)) if m else 0
        meta = _read_frontmatter(md_path)
        referer = meta.get("source_url") or None

        updated_text = text
        remaining: list[str] = []
        file_recovered = 0
        images_dir = output_dir / "images"

        for img_pos, img_url in enumerate(failed_urls):
            try:
                try:
                    status, data, ct = await pool.fetch_bytes(img_url, timeout=30, referer=referer)
                except TypeError:
                    status, data, ct = await pool.fetch_bytes(img_url, timeout=30)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Repair] Tải lại ảnh thất bại %s: %s", img_url, e)
                remaining.append(img_url)
                still_failed += 1
                continue

            if status != 200 or not data or len(data) > MAX_IMAGE_SIZE:
                remaining.append(img_url)
                still_failed += 1
                continue

            ext = detect_image_extension(ct, data[:16])
            images_dir.mkdir(parents=True, exist_ok=True)
            filename = f"ch_{ch_idx:04d}_r{img_pos}{ext}"
            rel_path = f"images/{filename}"
            abs_path = images_dir / filename
            tmp_path = abs_path.with_suffix(abs_path.suffix + ".tmp")

            def _save_bytes(p_tmp: Path = tmp_path, p_abs: Path = abs_path, payload: bytes = data) -> None:
                try:
                    p_tmp.write_bytes(payload)
                    os.replace(p_tmp, p_abs)
                except BaseException:
                    if p_tmp.exists():
                        try:
                            p_tmp.unlink()
                        except OSError:
                            pass
                    raise

            await asyncio.to_thread(_save_bytes)
            updated_text = updated_text.replace(f"]({img_url})", f"]({rel_path})")
            recovered += 1
            file_recovered += 1

        if file_recovered > 0:
            updated_text = _update_failed_images_in_text(updated_text, remaining)
            await asyncio.to_thread(atomic_write_text, md_path, updated_text)
            details.append({
                "file": md_path.name,
                "recovered": file_recovered,
                "remaining_failed": len(remaining),
            })

    return {
        "files_with_failed_images": files_with_failed,
        "total_failed_found": total_found,
        "recovered": recovered,
        "still_failed": still_failed,
        "details": details,
    }


async def _repair_missing_chapters(
    output_dir: Path,
    *,
    state: StoryState | None,
    progress_store: ProgressStore,
    pool: Any,
    pw_pool: Any = None,
    run_config: RunConfig,
    ads_db_file: str | Path | None = None,
    dry_run: bool = False,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Phát hiện khoảng trống số chương và (nếu có TOC) cào bù các chương bị thiếu."""
    missing_indices = _detect_missing_chapter_indices(output_dir)
    report: dict[str, Any] = {
        "missing_indices": missing_indices,
        "backfilled": 0,
        "failed": 0,
        "note": None,
    }

    if not missing_indices or dry_run:
        return report

    if state is None:
        report["note"] = "Thư mục không gắn tiến độ trong progress/ — chỉ liệt kê chỉ số chương thiếu."
        return report

    try:
        adapter = get_adapter(state.start_url)
    except AdapterMissingError as e:
        report["note"] = str(e)
        return report

    if not adapter.has_toc_support() or adapter.to_toc_url(state.start_url) is None:
        report["note"] = f"Adapter {type(adapter).__name__} không hỗ trợ TOC nên không thể cào bù theo chỉ số."
        return report

    toc_url = adapter.to_toc_url(state.start_url)
    assert toc_url is not None
    fetcher = _SessionFetcher(pool, pw_pool, {})
    book = await adapter.fetch_toc(toc_url, fetcher)
    if book is None or not book.chapters:
        report["note"] = "Không tải được TOC để xác định URL chương thiếu."
        return report

    toc_by_idx = {
        (ref.index if ref.index is not None else i): ref
        for i, ref in enumerate(book.chapters, start=1)
    }
    domain = normalize_domain(state.start_url)
    ads_filter = AdsFilter.load(domain, ads_db_file=ads_db_file, story_title=book.title or state.story_title)
    if adapter.ads_keywords:
        ads_filter.apply_verified(list(adapter.ads_keywords))
    writer = build_writer(output_dir, run_config)

    story_display = state.story_name_clean or state.story_title or book.title or ""
    language = book.language or adapter.language

    for pos, ch_idx in enumerate(missing_indices):
        ref = toc_by_idx.get(ch_idx)
        if ref is None:
            continue
        if pos > 0:
            delay = get_delay(ref.url)
            if delay > 0:
                await sleep_fn(delay)

        try:
            chap_data = await adapter.fetch_chapter(ref.url, fetcher, referer=toc_url)
            content = (chap_data.body_markdown or "").strip()
            if not content:
                report["failed"] += 1
                continue

            content = ads_filter.filter(content, chapter_url=ref.url)
            if chap_data.images:
                strategy = WebImageFetcher(pool, ch_idx) if run_config.download_images else None
                content = await apply_image_stage(
                    content=content,
                    image_refs=chap_data.images,
                    strategy=strategy,
                    run_config=run_config,
                    out_dir=output_dir,
                    chapter_num=ch_idx,
                )

            meta: dict[str, Any] = {"story_name": story_display}
            if book.author:
                meta["author"] = book.author
            if language:
                meta["language"] = language
            if ref.volume:
                meta["volume"] = ref.volume

            title = (chap_data.title or ref.title or f"Chapter {ch_idx}").strip()
            dto = CleanedChapter(
                index=ch_idx,
                title=title,
                body_markdown=content,
                images=list(chap_data.images),
                source_url=ref.url,
                metadata=meta,
            )
            await writer.write(dto)
            await progress_store.record_seen(
                state.story_key,
                ref.url,
                fingerprint=make_fingerprint(content),
                chapter_num=ch_idx,
            )
            state.chapter_count += 1
            report["backfilled"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[Repair] Cào bù chương #%d (%s) thất bại: %s", ch_idx, ref.url, e)
            report["failed"] += 1

    if report["backfilled"] > 0:
        await progress_store.save_state(state)

    return report


async def repair_story(
    target: str,
    *,
    progress_store: ProgressStore,
    pool: Any = None,
    pw_pool: Any = None,
    run_config: RunConfig,
    ads_db_file: str | Path | None = None,
    do_images: bool = True,
    do_missing: bool = True,
    do_reclean: bool = True,
    dry_run: bool = False,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Sửa chữa một truyện theo target (thư mục trên đĩa hoặc truy vấn truyện trong progress/)."""
    state: StoryState | None = None
    output_dir: Path | None = None

    target_path = Path(target)
    if target_path.is_dir():
        output_dir = target_path
        # Cố gắng ghép StoryState tương ứng nếu có trong progress/
        for st in await progress_store.list_states():
            resolved = resolve_story_output_dir(st, run_config.output_dir)
            if resolved.resolve() == output_dir.resolve():
                state = st
                break
    else:
        matches, err = await resolve_tracked_targets(progress_store, target, allow_all=False)
        if err == "not_found":
            return {
                "status": "not_found",
                "message": f"Không tìm thấy thư mục hoặc truyện khớp với {target!r}.",
            }
        if err == "ambiguous":
            return {
                "status": "ambiguous",
                "message": f"Truy vấn {target!r} khớp {len(matches)} truyện — hãy chỉ định rõ hơn.",
                "candidates": [{"story_key": s.story_key, "story_title": _story_label(s)} for s in matches],
            }
        state = matches[0]
        output_dir = resolve_story_output_dir(state, run_config.output_dir)
        if not output_dir.is_dir():
            return {
                "status": "missing_output",
                "message": f"Không tìm thấy thư mục truyện trên đĩa: {output_dir}",
            }

    assert output_dir is not None
    result: dict[str, Any] = {
        "status": "ok",
        "dry_run": dry_run,
        "output_dir": str(output_dir),
        "story_key": state.story_key if state else None,
        "story_title": _story_label(state) if state else output_dir.name,
    }

    index_needs_refresh = False

    # 1. Tải bù ảnh lỗi (failed_images)
    if do_images:
        img_rep = await _repair_failed_images(output_dir, pool=pool, dry_run=dry_run)
        result["images"] = img_rep

    # 2. Phát hiện & cào bù chương bị khuyết
    if do_missing:
        miss_rep = await _repair_missing_chapters(
            output_dir,
            state=state,
            progress_store=progress_store,
            pool=pool,
            pw_pool=pw_pool,
            run_config=run_config,
            ads_db_file=ads_db_file,
            dry_run=dry_run,
            sleep_fn=sleep_fn,
        )
        result["missing"] = miss_rep
        if miss_rep.get("backfilled", 0) > 0:
            index_needs_refresh = True

    # 3. Chạy lại AdsFilter offline (--reclean)
    if do_reclean:
        domain = (
            normalize_domain(state.start_url)
            if state is not None
            else (_detect_domain_from_output_dir(output_dir) or "")
        )
        story_title = (state.story_name_clean or state.story_title) if state else None
        ads_filter = AdsFilter.load(domain, ads_db_file=ads_db_file, story_title=story_title)
        adapter = find_adapter(domain) if domain else None
        if adapter is not None and adapter.ads_keywords:
            ads_filter.apply_verified(list(adapter.ads_keywords))

        files_cleaned = 0
        lines_removed = 0
        for fpath in sorted(output_dir.iterdir()):
            if not fpath.is_file() or fpath.name == INDEX_FILENAME:
                continue
            if not _CHAPTER_FILE_RE.match(fpath.name):
                continue
            removed = await asyncio.to_thread(_reclean_chapter_file, fpath, ads_filter, dry_run=dry_run)
            if removed > 0:
                files_cleaned += 1
                lines_removed += removed

        result["reclean"] = {
            "domain": domain or None,
            "files_cleaned": files_cleaned,
            "lines_removed": lines_removed,
        }

    # Cập nhật lại 0000_Index.md và điều hướng nếu có chương mới được cào bù
    if index_needs_refresh and not dry_run and run_config.output_mode == "obsidian":
        story_name = (state.story_name_clean or state.story_title) if state else None
        idx_meta: dict[str, Any] | None = None
        if state is not None:
            idx_meta = {
                "status": "completed" if state.completed else "ongoing",
                "source_url": state.start_url,
            }
        await asyncio.to_thread(inject_nav_and_index, output_dir, story_name, metadata=idx_meta)
        result["index_refreshed"] = True

    return result


__all__ = [
    "check_for_updates",
    "repair_story",
    "reset_stories",
    "resolve_tracked_targets",
    "update_tracked_stories",
]
