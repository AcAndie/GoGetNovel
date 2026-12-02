"""cli.py — Giao diện dòng lệnh đa lệnh con của GoGetNovel v3 (Skill + CLI tự động).

Các lệnh hỗ trợ:
  - collect <url>  : Thu thập mẫu HTML, đo JS-heavy và xuất bundle.json cho AI Skill.
  - test <domain>  : Chạy kiểm chứng V1–V6, xuất preview Markdown và (tùy chọn) live test.
  - save <domain>  : Kiểm chứng và lưu SiteProfile v3 vào data/site_profiles.json.
  - run [input]    : Cào tự động 100% không AI từ links.md hoặc 1 URL đơn lẻ (mặc định khi bỏ trống lệnh).
  - profiles       : Liệt kê hoặc xóa các profile đã lưu.
  - status         : Báo cáo nhanh số profile, tiến độ truyện trong progress/ và issues.md gần nhất.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gogetnovel import __version__
from gogetnovel.learn.collect import collect_site_bundle, get_domain_cache_dir, normalize_domain
from gogetnovel.learn.test_runner import (
    load_draft_profile,
    run_live_test,
    save_verified_profile,
    test_draft_profile,
)
from gogetnovel.log import setup_logging, write_session_header
from gogetnovel.models import RunConfig
from gogetnovel.net.browser import PlaywrightPool
from gogetnovel.net.http import DomainSessionPool
from gogetnovel.settings import Settings, get_settings
from gogetnovel.storage import ProfileStore, ProgressStore
from gogetnovel.web.runner import (
    ProfileMissingError,
    apply_relearn,
    close_pools,
    is_valid_url,
    parse_links,
    run_web_tasks,
    silence_windows_transport_errors,
)
from gogetnovel.writers.nav_injector import heal_missing_indexes

logger = logging.getLogger("gogetnovel.cli")

_SUBCOMMANDS = frozenset({"collect", "test", "save", "run", "profiles", "status"})


def normalize_argv(argv: Sequence[str] | None = None) -> list[str]:
    """Chuẩn hóa argv để mặc định chạy `run` khi user không gõ tên subcommand."""
    raw = list(sys.argv[1:]) if argv is None else list(argv)
    if not raw:
        return ["run"]
    if raw[0] in _SUBCOMMANDS or raw[0] in {"-h", "--help", "--version"}:
        return raw
    return ["run", *raw]


def build_parser() -> argparse.ArgumentParser:
    """Khởi tạo ArgumentParser với đầy đủ các subcommand của GoGetNovel v3."""
    parser = argparse.ArgumentParser(
        prog="gogetnovel",
        description="GoGetNovel v3 — Học site qua AI Skill và cào tiểu thuyết web tự động.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"GoGetNovel v{__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    # ── collect ───────────────────────────────────────────────────────────────
    p_collect = subparsers.add_parser(
        "collect",
        help="Thu thập chương mẫu, đo JS-heavy và tạo bundle.json cho AI Skill phân tích.",
    )
    p_collect.add_argument("url", help="URL trang truyện hoặc URL chương 1 cần thu thập.")
    p_collect.add_argument(
        "--samples",
        type=int,
        default=None,
        metavar="N",
        help="Số chương mẫu tối đa cần thu thập (mặc định: 5).",
    )
    p_collect.add_argument(
        "--chapter1-url",
        default=None,
        help="URL chương 1 tường minh (dùng khi trang ban đầu là mục lục chưa rõ chương 1).",
    )
    p_collect.add_argument(
        "--next-selector",
        default=None,
        help="CSS selector nút Next tạm thời để đi qua các chương mẫu nếu heuristic chưa tìm thấy.",
    )
    p_collect.add_argument(
        "--use-playwright",
        action="store_true",
        help="Ép dùng Playwright ngay từ bước thu thập mẫu.",
    )
    p_collect.add_argument(
        "--json",
        action="store_true",
        help="Xuất kết quả dạng JSON sạch ra stdout.",
    )

    # ── test ──────────────────────────────────────────────────────────────────
    p_test = subparsers.add_parser(
        "test",
        help="Kiểm chứng draft_profile.json (V1–V6), render preview Markdown và tùy chọn cào thử live.",
    )
    p_test.add_argument("domain", help="Domain cần kiểm chứng (ví dụ: royalroad.com).")
    p_test.add_argument(
        "--draft",
        default=None,
        help="Đường dẫn tới file draft_profile.json (mặc định: data/learn_cache/<domain>/draft_profile.json).",
    )
    p_test.add_argument(
        "--preview",
        type=int,
        default=2,
        metavar="N",
        help="Số chương mẫu render ra file Markdown preview (mặc định: 2).",
    )
    p_test.add_argument(
        "--live",
        type=int,
        default=0,
        metavar="N",
        help="Cào thử trực tiếp N chương vào thư mục tạm cô lập sau khi V1–V6 đạt (mặc định: 0).",
    )
    p_test.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── save ──────────────────────────────────────────────────────────────────
    p_save = subparsers.add_parser(
        "save",
        help="Kiểm chứng và lưu draft_profile.json vào data/site_profiles.json.",
    )
    p_save.add_argument("domain", help="Domain cần lưu profile.")
    p_save.add_argument(
        "--draft",
        default=None,
        help="Đường dẫn tới file draft_profile.json (mặc định: data/learn_cache/<domain>/draft_profile.json).",
    )
    p_save.add_argument(
        "--force",
        action="store_true",
        help="Lưu bất chấp lỗi kiểm chứng V1–V6 trên bộ mẫu.",
    )
    p_save.add_argument(
        "--clean-cache",
        action="store_true",
        help="Xóa thư mục cache data/learn_cache/<domain> sau khi lưu thành công.",
    )
    p_save.add_argument(
        "--json",
        action="store_true",
        help="Xuất kết quả dạng JSON sạch ra stdout.",
    )

    # ── run ───────────────────────────────────────────────────────────────────
    p_run = subparsers.add_parser(
        "run",
        help="Cào tự động không AI từ file links.md hoặc 1 URL đơn lẻ (lệnh mặc định).",
    )
    p_run.add_argument(
        "input",
        nargs="?",
        default=None,
        help="URL truyện web đơn lẻ hoặc đường dẫn file links.md/.txt (mặc định theo config.toml).",
    )
    p_run.add_argument(
        "--output-mode",
        choices=["obsidian", "translate", "raw"],
        default=None,
        help="Chế độ đầu ra: obsidian (mặc định), translate, hoặc raw.",
    )
    p_run.add_argument(
        "--output-dir",
        default=None,
        help="Thư mục lưu kết quả (ghi đè config.toml).",
    )
    p_run.add_argument(
        "--max-pw-instances",
        type=int,
        default=None,
        metavar="N",
        help="Số instance Playwright tối đa chạy đồng thời (mặc định: 2).",
    )
    p_run.add_argument(
        "--per-host-concurrency",
        type=int,
        default=None,
        metavar="N",
        help="Số request đồng thời tối đa trên mỗi domain (mặc định: 3).",
    )
    p_run.add_argument(
        "--max-chapters",
        type=int,
        default=None,
        metavar="N",
        help="Giới hạn số chương tối đa cho mỗi truyện trong phiên chạy này.",
    )

    # ── profiles ──────────────────────────────────────────────────────────────
    p_profiles = subparsers.add_parser(
        "profiles",
        help="Liệt kê hoặc xóa các SiteProfile trong data/site_profiles.json.",
    )
    p_profiles.add_argument(
        "--delete",
        default=None,
        metavar="DOMAIN",
        help="Xóa profile của domain chỉ định.",
    )
    p_profiles.add_argument(
        "--json",
        action="store_true",
        help="Xuất danh sách profile dạng JSON sạch ra stdout.",
    )

    # ── status ────────────────────────────────────────────────────────────────
    p_status = subparsers.add_parser(
        "status",
        help="Xem nhanh trạng thái profiles, tiến độ progress/ và issues.md gần nhất.",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo trạng thái dạng JSON sạch ra stdout.",
    )

    return parser


def apply_cli_overrides(args: argparse.Namespace, settings: Settings) -> None:
    """Cập nhật các thiết lập ghi đè từ CLI vào Settings."""
    if getattr(args, "output_mode", None) is not None:
        settings.output.mode = args.output_mode
    if getattr(args, "output_dir", None) is not None:
        settings.paths.output_dir = args.output_dir
        settings.output.dir = args.output_dir
    if getattr(args, "max_pw_instances", None) is not None:
        settings.scraper.playwright_concurrency = args.max_pw_instances
    if getattr(args, "per_host_concurrency", None) is not None:
        settings.scraper.per_host_concurrency = args.per_host_concurrency
    if getattr(args, "max_chapters", None) is not None:
        settings.scraper.max_chapters = args.max_chapters


def format_elapsed(seconds: float) -> str:
    """Định dạng thời gian chạy hh:mm:ss."""
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}"


def _print_json(data: Any) -> None:
    """In dữ liệu JSON UTF-8 chuẩn ra stdout."""
    print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)


# ── Subcommand Handlers ───────────────────────────────────────────────────────

async def _handle_collect(args: argparse.Namespace, settings: Settings) -> int:
    samples_count = args.samples if args.samples is not None else settings.learning.samples
    pool = DomainSessionPool(
        per_host_concurrency=settings.scraper.per_host_concurrency,
        default_timeout=settings.http.request_timeout,
    )
    pw_pool = PlaywrightPool(
        max_concurrency=settings.scraper.playwright_concurrency,
    )
    try:
        bundle = await collect_site_bundle(
            args.url,
            pool=pool,
            pw_pool=pw_pool,
            samples=max(1, samples_count),
            chapter1_url=args.chapter1_url,
            next_selector=args.next_selector,
            force_playwright=args.use_playwright,
            cache_root=settings.learn_cache_dir,
        )
    finally:
        await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    if args.json:
        _print_json(bundle)
    else:
        status = bundle.get("status")
        domain = bundle.get("domain")
        cache_dir = bundle.get("cache_dir")
        if status == "needs_chapter1":
            print(
                f"ℹ️  [{domain}] URL đầu vào là trang mục lục chưa rõ chương 1. "
                f"Đã lưu {len(bundle.get('index_links') or [])} link ứng viên vào {cache_dir}\\bundle.json",
                flush=True,
            )
        else:
            print(
                f"✔ [{domain}] Thu thập xong {bundle.get('sample_count', 0)} mẫu "
                f"(status={status}, playwright={bundle.get('requires_playwright')}).\n"
                f"   Bundle: {cache_dir}\\bundle.json\n"
                f"   Draft gợi ý viết tại: {bundle.get('draft_path')}",
                flush=True,
            )

    return 1 if bundle.get("status") == "failed" else 0


async def _handle_test(args: argparse.Namespace, settings: Settings) -> int:
    norm_domain = normalize_domain(args.domain)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=settings.learn_cache_dir)
    draft_path = Path(args.draft) if args.draft else (cache_dir / "draft_profile.json")

    try:
        report = test_draft_profile(
            norm_domain,
            draft_path,
            cache_root=settings.learn_cache_dir,
            preview_count=max(0, args.preview),
        )
    except (FileNotFoundError, ValueError) as e:
        if args.json:
            _print_json({"domain": norm_domain, "passed": False, "error": str(e)})
        else:
            print(f"[ERR] {e}", flush=True)
        return 1

    if args.live > 0 and report.get("passed"):
        start_url = report.get("start_url")
        if start_url:
            profile = load_draft_profile(norm_domain, draft_path)
            pool = DomainSessionPool(
                per_host_concurrency=settings.scraper.per_host_concurrency,
                default_timeout=settings.http.request_timeout,
            )
            pw_pool = PlaywrightPool(
                max_concurrency=settings.scraper.playwright_concurrency,
            )
            try:
                live_res = await run_live_test(
                    start_url,
                    profile,
                    chapters=args.live,
                    pool=pool,
                    pw_pool=pw_pool,
                    cache_dir=cache_dir,
                )
                report["live_test"] = live_res
            finally:
                await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    if args.json:
        _print_json(report)
    else:
        print(f"🔎 Kết quả kiểm chứng [{norm_domain}]: {'ĐẠT' if report['passed'] else 'TRƯỢT'}", flush=True)
        for rid in ("V1", "V2", "V3", "V4", "V5", "V6"):
            r = report.get("rules", {}).get(rid)
            if r:
                icon = "✔" if r["passed"] else "✘"
                print(f"  [{icon}] {rid}: {r['message']}", flush=True)
        for prev in report.get("previews", []):
            print(
                f"  📄 Preview #{prev['index']}: {prev['title']} ({prev['char_count']} chars) -> {prev['preview_file']}",
                flush=True,
            )
        if "live_test" in report:
            lt = report["live_test"]
            print(
                f"  🌐 Live test: ghi {lt['chapters_written']} chương vào {lt['output_dir']}",
                flush=True,
            )

    return 0 if report.get("passed") else 1


async def _handle_save(args: argparse.Namespace, settings: Settings) -> int:
    norm_domain = normalize_domain(args.domain)
    cache_dir = get_domain_cache_dir(norm_domain, cache_root=settings.learn_cache_dir)
    draft_path = Path(args.draft) if args.draft else (cache_dir / "draft_profile.json")
    profile_store = ProfileStore(settings.profiles_file)

    try:
        result = await save_verified_profile(
            norm_domain,
            draft_path,
            profile_store=profile_store,
            cache_root=settings.learn_cache_dir,
            force=args.force,
            clean_cache=args.clean_cache,
        )
    except (FileNotFoundError, ValueError) as e:
        if args.json:
            _print_json({"saved": False, "domain": norm_domain, "error": str(e)})
        else:
            print(f"[ERR] {e}", flush=True)
        return 1

    if args.json:
        _print_json(result)
    elif result.get("saved"):
        print(
            f"✔ Đã lưu profile v3 cho '{norm_domain}' vào {result['profiles_file']}",
            flush=True,
        )
    else:
        print(f"❌ Không thể lưu profile '{norm_domain}' vì kiểm chứng V1–V6 chưa đạt:", flush=True)
        for err in result.get("errors", []):
            print(f"   - {err}", flush=True)

    return 0 if result.get("saved") else 1


async def _handle_profiles(args: argparse.Namespace, settings: Settings) -> int:
    profile_store = ProfileStore(settings.profiles_file)

    if args.delete:
        norm = normalize_domain(args.delete)
        deleted = False
        for candidate in (args.delete.strip(), norm, f"www.{norm}"):
            if await profile_store.delete(candidate):
                deleted = True
        payload = {"deleted": deleted, "domain": norm}
        if args.json:
            _print_json(payload)
        elif deleted:
            print(f"🗑 Đã xóa profile của '{norm}'.", flush=True)
        else:
            print(f"Không tìm thấy profile nào cho '{norm}'.", flush=True)
        return 0 if deleted else 1

    profiles = await profile_store.load_all()
    items = [
        {
            "domain": dom,
            "profile_version": p.profile_version,
            "confidence": p.confidence,
            "content_selector": p.content_selector,
            "title_selector": p.title_selector,
            "next_selector": p.next_selector,
            "nav_type": p.nav_type,
            "requires_playwright": p.requires_playwright,
            "last_learned": p.last_learned,
        }
        for dom, p in sorted(profiles.items())
    ]

    if args.json:
        _print_json({"profiles_file": str(profile_store.profiles_file), "count": len(items), "profiles": items})
    else:
        if not items:
            print("Chưa có profile nào trong data/site_profiles.json.", flush=True)
        else:
            print(f"Danh sách {len(items)} profile ({profile_store.profiles_file}):", flush=True)
            for it in items:
                print(
                    f"  - {it['domain']} | v{it['profile_version']} | conf={it['confidence']:.2f} "
                    f"| content={it['content_selector']!r} | nav={it['nav_type']} "
                    f"| pw={it['requires_playwright']}",
                    flush=True,
                )
    return 0


async def _handle_status(args: argparse.Namespace, settings: Settings) -> int:
    profile_store = ProfileStore(settings.profiles_file)
    profiles = await profile_store.load_all()

    progress_dir = Path(settings.paths.progress_dir)
    stories: list[dict[str, Any]] = []
    if progress_dir.is_dir():
        for entry in sorted(progress_dir.iterdir()):
            if not entry.is_dir():
                continue
            state_file = entry / "state.json"
            if not state_file.exists():
                continue
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
                stories.append({
                    "story_key": data.get("story_key", entry.name),
                    "story_title": data.get("story_title") or data.get("story_name_clean"),
                    "start_url": data.get("start_url"),
                    "chapter_count": data.get("chapter_count", 0),
                    "completed": bool(data.get("completed", False)),
                    "last_scraped_url": data.get("last_scraped_url"),
                })
            except Exception as e:
                logger.debug("Không thể đọc state %s: %s", state_file, e)

    issues_file = Path(settings.paths.issues_file)
    issues_preview: list[str] = []
    if issues_file.is_file():
        try:
            lines = issues_file.read_text(encoding="utf-8").splitlines()
            issues_preview = [line for line in lines if line.strip()][:20]
        except OSError:
            pass

    payload = {
        "profiles_count": len(profiles),
        "profile_domains": sorted(profiles.keys()),
        "stories_count": len(stories),
        "stories": stories,
        "issues_file": str(issues_file),
        "issues_preview": issues_preview,
    }

    if args.json:
        _print_json(payload)
    else:
        print(f"📊 Trạng thái GoGetNovel v{__version__}", flush=True)
        print(f"  - Profiles đã học: {len(profiles)} ({', '.join(sorted(profiles)) or 'trống'})", flush=True)
        print(f"  - Truyện đang theo dõi: {len(stories)}", flush=True)
        for st in stories:
            status_tag = "xong" if st["completed"] else "đang cào"
            print(
                f"    • {st['story_title'] or st['story_key']}: {st['chapter_count']} chương ({status_tag})",
                flush=True,
            )
        print(f"  - Issues gần nhất ({issues_file}): {len(issues_preview)} dòng", flush=True)
    return 0


async def _handle_run(args: argparse.Namespace, settings: Settings) -> int:
    profile_store = ProfileStore(settings.profiles_file)
    progress_store = ProgressStore(settings.paths.progress_dir)
    run_config = RunConfig.from_settings(settings)

    print(
        f"⚙️  [Cấu hình] mode={run_config.output_mode} | "
        f"tải ảnh={run_config.download_images} | "
        f"output={run_config.output_dir!r}",
        flush=True,
    )

    if run_config.output_dir:
        try:
            await heal_missing_indexes(run_config.output_dir)
        except Exception as e:
            logger.debug("[Heal] Tự động sửa Index gặp lỗi: %s", e)

    urls: list[str] = []
    if args.input and is_valid_url(args.input):
        urls = [args.input.strip()]
    else:
        target_input = args.input or settings.paths.links_file
        target_path = Path(target_input)
        if not target_path.exists():
            print(f"[ERR] Không tìm thấy file đầu vào: {target_input}", flush=True)
            return 1
        urls, relearn_domains = parse_links(target_path)
        if relearn_domains:
            removed = await apply_relearn(relearn_domains, profile_store)
            if removed:
                print(f"  [Config] 🗑 Đã xóa {removed} profile theo chỉ thị !relearn", flush=True)

        if not urls:
            print(f"[ERR] Không tìm thấy URL hợp lệ nào trong {target_input}", flush=True)
            return 1

    print(f"📚 {len(urls)} truyện web cần cào\n", flush=True)
    write_session_header(len(urls), issues_file=settings.paths.issues_file)

    pool = DomainSessionPool(
        per_host_concurrency=settings.scraper.per_host_concurrency,
        default_timeout=settings.http.request_timeout,
    )
    pw_pool = PlaywrightPool(
        max_concurrency=settings.scraper.playwright_concurrency,
    )

    total_chapters_done = 0

    def on_ch_done() -> None:
        nonlocal total_chapters_done
        total_chapters_done += 1

    t0 = time.time()
    try:
        results = await run_web_tasks(
            urls,
            pool=pool,
            pw_pool=pw_pool,
            profile_store=profile_store,
            progress_store=progress_store,
            run_config=run_config,
            init_stagger=settings.scraper.init_stagger,
            on_chapter_done=on_ch_done,
            issue_reporter=None,
            auto_heal_indexes=False,
            close_pools_on_finish=False,
        )
    finally:
        await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    elapsed = format_elapsed(time.time() - t0)
    missing_profiles = [r for r in results if isinstance(r, ProfileMissingError)]
    other_errors = [
        r for r in results if isinstance(r, Exception) and not isinstance(r, ProfileMissingError)
    ]

    if missing_profiles:
        print("\n⚠️  Các domain chưa có profile (cần học qua Skill trước khi chạy tự động):", flush=True)
        seen_domains: set[str] = set()
        for err in missing_profiles:
            if err.domain not in seen_domains:
                seen_domains.add(err.domain)
                print(f"   - {err.domain} -> gogetnovel collect {err.url}", flush=True)

    failed_count = len(missing_profiles) + len(other_errors)
    print(f"\n{'─' * 60}", flush=True)
    if failed_count > 0:
        print(
            f"⚠️  Tổng kết: {total_chapters_done} chương hoàn thành ({failed_count} lỗi) trong {elapsed}",
            flush=True,
        )
    else:
        print(f"✔ Tổng kết: {total_chapters_done} chương hoàn thành trong {elapsed}", flush=True)
    print(f"{'─' * 60}\n", flush=True)

    return 0 if failed_count == 0 else 1


async def async_main(argv: Sequence[str] | None = None) -> int:
    """Hàm bất đồng bộ chính của CLI."""
    parser = build_parser()
    normalized = normalize_argv(argv)
    args = parser.parse_args(normalized)

    json_mode = bool(getattr(args, "json", False))
    if json_mode:
        setup_logging(level=logging.WARNING, stream=sys.stderr)
    else:
        setup_logging()

    settings = get_settings()
    apply_cli_overrides(args, settings)

    cmd = args.command or "run"
    if cmd == "collect":
        return await _handle_collect(args, settings)
    if cmd == "test":
        return await _handle_test(args, settings)
    if cmd == "save":
        return await _handle_save(args, settings)
    if cmd == "profiles":
        return await _handle_profiles(args, settings)
    if cmd == "status":
        return await _handle_status(args, settings)
    return await _handle_run(args, settings)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point đồng bộ cho CLI với xử lý an toàn tín hiệu Windows/Unix."""
    if sys.platform == "win32":
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if isinstance(sys.stderr, io.TextIOWrapper):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    silence_windows_transport_errors()

    try:
        return asyncio.run(async_main(argv))
    except KeyboardInterrupt:
        print("\n⚠️  Nhận tín hiệu dừng (Ctrl+C). Tiến độ đã được lưu.", flush=True)
        return 130
    except asyncio.CancelledError:
        print("\n⚠️  Tiến trình bị hủy bỏ. Tiến độ đã được lưu.", flush=True)
        return 130
    except Exception as e:
        print(f"\n❌ Lỗi nghiêm trọng: {e}", flush=True)
        logger.exception("Lỗi không mong muốn trong main: %s", e)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
