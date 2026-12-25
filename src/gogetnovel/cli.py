"""cli.py — Giao diện dòng lệnh đa lệnh con của GoGetNovel v3 (SiteAdapter + AI Skill).

Các lệnh hỗ trợ:
  - probe <url>      : Thăm dò cấu trúc web an toàn (Cache-First, Curl-Before-PW, Fail-Fast).
  - verify <target>  : Kiểm chứng SiteAdapter (mặc định 100% offline trên cache, tùy chọn --live/--freeze).
  - run [input]      : Cào tự động không AI từ links.md hoặc 1 URL đơn lẻ (mặc định khi bỏ trống lệnh).
  - sites            : Liệt kê các SiteAdapter đã đăng ký trong src/gogetnovel/sites/.
  - status           : Báo cáo nhanh số SiteAdapter, tiến độ truyện trong progress/ và issues.md gần nhất.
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
from gogetnovel.log import setup_logging, write_session_header
from gogetnovel.models import RunConfig
from gogetnovel.net.browser import PlaywrightPool
from gogetnovel.net.http import DomainSessionPool
from gogetnovel.probe import probe_site, verify_adapter, verify_all_adapters
from gogetnovel.settings import Settings, apply_cli_overrides, get_settings
from gogetnovel.sites.registry import AdapterMissingError, list_adapters
from gogetnovel.storage import ProgressStore, resolve_story_output_dir
from gogetnovel.web.manage import (
    check_for_updates,
    repair_story,
    reset_stories,
    resolve_tracked_targets,
    update_tracked_stories,
)
from gogetnovel.web.runner import (
    close_pools,
    is_valid_url,
    parse_links,
    run_web_tasks,
    silence_windows_transport_errors,
)
from gogetnovel.writers.exporter import convert_story, export_epub, export_txt
from gogetnovel.writers.nav_injector import (
    LIBRARY_FILENAME,
    build_library_index,
    heal_missing_indexes,
)

logger = logging.getLogger("gogetnovel.cli")

_SUBCOMMANDS = frozenset({
    "probe",
    "verify",
    "run",
    "update",
    "check",
    "repair",
    "reset",
    "convert",
    "export",
    "library",
    "sites",
    "status",
})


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
        description="GoGetNovel v3 — Học site qua AI Skill + SiteAdapter và cào tiểu thuyết web tự động.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"GoGetNovel v{__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    # ── probe ─────────────────────────────────────────────────────────────────
    p_probe = subparsers.add_parser(
        "probe",
        help="Thăm dò trang web an toàn (Cache-First, Curl-Before-PW, Fail-Fast) xuất input cho AI Skill.",
    )
    p_probe.add_argument("url", help="URL trang mục lục hoặc URL chương cần thăm dò.")
    p_probe.add_argument(
        "--kind",
        choices=["auto", "toc", "chapter"],
        default="auto",
        help="Loại trang đầu vào: auto (mặc định), toc, hoặc chapter.",
    )
    p_probe.add_argument(
        "--chapters",
        type=int,
        default=2,
        metavar="N",
        help="Số chương mẫu tối đa tải kèm khi thăm dò (mặc định: 2; 0 nếu chỉ tải URL đầu vào).",
    )
    p_probe.add_argument(
        "--refresh",
        action="store_true",
        help="Tải lại từ mạng, bỏ qua cache cục bộ tại data/probe/<domain>/.",
    )
    p_probe.add_argument(
        "--playwright",
        action="store_true",
        help="Ép sử dụng Playwright thay vì thử curl_cffi trước.",
    )
    p_probe.add_argument(
        "--capture-xhr",
        action="store_true",
        help="Bắt các API XHR/Fetch JSON thông qua Playwright (lưu network_xhr.json <= 2KB).",
    )
    p_probe.add_argument(
        "--json",
        action="store_true",
        help="Xuất kết quả dạng JSON sạch ra stdout.",
    )

    # ── verify ────────────────────────────────────────────────────────────────
    p_verify = subparsers.add_parser(
        "verify",
        help="Kiểm chứng SiteAdapter (mặc định 100%% offline trên cache, tùy chọn --all/--live/--freeze).",
    )
    p_verify.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Domain (vd: royalroad.com) hoặc URL cần kiểm chứng (bỏ trống khi dùng --all).",
    )
    p_verify.add_argument(
        "--all",
        dest="verify_all",
        action="store_true",
        help="Kiểm chứng offline hàng loạt toàn bộ SiteAdapter có sẵn cache trong data/probe/.",
    )
    p_verify.add_argument(
        "--chapters",
        type=int,
        default=None,
        metavar="N",
        help="Số chương kiểm chứng (mặc định: 3 khi offline, 2 khi --live).",
    )
    p_verify.add_argument(
        "--live",
        action="store_true",
        help="Chạy kiểm chứng trực tiếp qua mạng (tối đa 3 chương, tuần tự có delay + Fail-Fast).",
    )
    p_verify.add_argument(
        "--freeze",
        action="store_true",
        help="Lưu HTML kiểm chứng thành fixture test offline tại tests/fixtures_local/sites/<domain>/.",
    )
    p_verify.add_argument(
        "--min-chars",
        type=int,
        default=300,
        metavar="N",
        help="Độ dài tối thiểu của mỗi chương hợp lệ (mặc định: 300 ký tự).",
    )
    p_verify.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo kiểm chứng dạng JSON sạch ra stdout.",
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
        "--from",
        dest="from_chapter",
        type=int,
        default=None,
        metavar="N",
        help="Bắt đầu cào từ số thứ tự chương N (chế độ TOC-first).",
    )
    p_run.add_argument(
        "--to",
        dest="to_chapter",
        type=int,
        default=None,
        metavar="N",
        help="Dừng ở số thứ tự chương N (chế độ TOC-first / giới hạn phiên).",
    )
    p_run.add_argument(
        "--max-chapters",
        type=int,
        default=None,
        metavar="N",
        help="Giới hạn số chương tối đa cho mỗi truyện trong phiên chạy này.",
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

    # ── update / check ────────────────────────────────────────────────────────
    p_update = subparsers.add_parser(
        "update",
        aliases=["check"],
        help="Kiểm tra (--check / lệnh `check`) hoặc kéo chương mới cho các truyện đang theo dõi trong progress/.",
    )
    p_update.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Lọc 1 truyện theo số thứ tự (từ `status`), tên truyện, story_key hoặc URL (bỏ trống = tất cả).",
    )
    p_update.add_argument(
        "--check",
        "--dry-run",
        dest="check_only",
        action="store_true",
        help="Chỉ kiểm tra xem truyện nào có chương mới, không tải nội dung chương.",
    )
    p_update.add_argument(
        "--output-mode",
        choices=["obsidian", "translate", "raw"],
        default=None,
        help="Chế độ đầu ra khi kéo chương mới: obsidian, translate, hoặc raw.",
    )
    p_update.add_argument(
        "--output-dir",
        default=None,
        help="Thư mục lưu kết quả (ghi đè config.toml).",
    )
    p_update.add_argument(
        "--max-chapters",
        type=int,
        default=None,
        metavar="N",
        help="Giới hạn số chương mới tải tối đa cho mỗi truyện.",
    )
    p_update.add_argument(
        "--max-pw-instances",
        type=int,
        default=None,
        metavar="N",
        help="Số instance Playwright tối đa chạy đồng thời.",
    )
    p_update.add_argument(
        "--per-host-concurrency",
        type=int,
        default=None,
        metavar="N",
        help="Số request đồng thời tối đa trên mỗi domain.",
    )
    p_update.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── repair ────────────────────────────────────────────────────────────────
    p_repair = subparsers.add_parser(
        "repair",
        help="Tải bù ảnh lỗi (failed_images), phát hiện/cào bù chương thiếu và chạy lại AdsFilter offline.",
    )
    p_repair.add_argument(
        "target",
        help="Đường dẫn thư mục truyện trên đĩa hoặc số thứ tự/tên truyện/story_key/URL trong progress/.",
    )
    p_repair.add_argument(
        "--images",
        action="store_true",
        help="Chỉ tải bù các URL ảnh nằm trong failed_images của frontmatter.",
    )
    p_repair.add_argument(
        "--missing",
        action="store_true",
        help="Chỉ phát hiện và cào bù các chương bị khuyết chỉ số (yêu cầu adapter có TOC).",
    )
    p_repair.add_argument(
        "--reclean",
        action="store_true",
        help="Chỉ chạy lại AdsFilter offline trên các file chương đã tải (0 request mạng).",
    )
    p_repair.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ báo cáo những gì sẽ sửa, không tải mạng và không ghi đè file.",
    )
    p_repair.add_argument(
        "--output-mode",
        choices=["obsidian", "translate", "raw"],
        default=None,
        help="Chế độ writer dùng khi cào bù chương thiếu.",
    )
    p_repair.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── reset ─────────────────────────────────────────────────────────────────
    p_reset = subparsers.add_parser(
        "reset",
        help="Xóa tiến độ của 1 truyện (hoặc --all) trong progress/ để cào lại hoặc bỏ theo dõi.",
    )
    p_reset.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Số thứ tự (từ `status`), tên truyện, story_key hoặc URL (bỏ trống khi dùng --all).",
    )
    p_reset.add_argument(
        "--all",
        dest="reset_all",
        action="store_true",
        help="Xóa toàn bộ tiến độ đang theo dõi trong progress/.",
    )
    p_reset.add_argument(
        "--delete-output",
        action="store_true",
        help="Xóa kèm thư mục chương đã tải trên đĩa (mặc định giữ lại file truyện).",
    )
    p_reset.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── convert ───────────────────────────────────────────────────────────────
    p_convert = subparsers.add_parser(
        "convert",
        help="Chuyển đổi offline thư mục truyện Obsidian (.md) sang chế độ translate hoặc raw (0 request mạng).",
    )
    p_convert.add_argument(
        "target",
        help="Đường dẫn thư mục truyện trên đĩa hoặc số thứ tự/tên truyện/story_key/URL trong progress/.",
    )
    p_convert.add_argument(
        "--to",
        dest="target_mode",
        choices=["translate", "raw"],
        required=True,
        help="Định dạng đầu ra đích: translate hoặc raw.",
    )
    p_convert.add_argument(
        "--output-dir",
        dest="convert_output_dir",
        default=None,
        help="Thư mục đích (mặc định: <thư_mục_gốc>_<mode>).",
    )
    p_convert.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── export ────────────────────────────────────────────────────────────────
    p_export = subparsers.add_parser(
        "export",
        help="Đóng gói offline thư mục truyện thành EPUB3 hoặc gộp/chia nhỏ file .txt.",
    )
    p_export.add_argument(
        "target",
        help="Đường dẫn thư mục truyện trên đĩa hoặc số thứ tự/tên truyện/story_key/URL trong progress/.",
    )
    p_export.add_argument(
        "--format",
        dest="export_format",
        choices=["epub", "txt"],
        default="epub",
        help="Định dạng xuất: epub (mặc định) hoặc txt.",
    )
    p_export.add_argument(
        "-o",
        "--output",
        dest="output_path",
        default=None,
        help="Đường dẫn file hoặc thư mục đầu ra.",
    )
    p_export.add_argument(
        "--chunk",
        type=int,
        default=None,
        metavar="N",
        help="(Chỉ dùng với --format txt) Chia mỗi file N chương.",
    )
    p_export.add_argument(
        "--by-volume",
        action="store_true",
        help="(Chỉ dùng với --format txt) Chia thành từng file theo Volume.",
    )
    p_export.add_argument(
        "--strip-images",
        action="store_true",
        help="(Chỉ dùng với --format txt) Xóa hẳn ảnh thay vì giữ placeholder [IMAGE: alt].",
    )
    p_export.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── library ───────────────────────────────────────────────────────────────
    p_library = subparsers.add_parser(
        "library",
        help="Tạo hoặc cập nhật trang tổng hợp 0000_Library.md cho thư mục Obsidian Vault.",
    )
    p_library.add_argument(
        "dir",
        nargs="?",
        default=None,
        help="Thư mục gốc chứa các bộ truyện (mặc định theo output_dir trong config.toml).",
    )
    p_library.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo dạng JSON sạch ra stdout.",
    )

    # ── sites ─────────────────────────────────────────────────────────────────
    p_sites = subparsers.add_parser(
        "sites",
        help="Liệt kê các SiteAdapter đã đăng ký trong src/gogetnovel/sites/.",
    )
    p_sites.add_argument(
        "--json",
        action="store_true",
        help="Xuất danh sách SiteAdapter dạng JSON sạch ra stdout.",
    )

    # ── status ────────────────────────────────────────────────────────────────
    p_status = subparsers.add_parser(
        "status",
        help="Xem nhanh trạng thái SiteAdapter, tiến độ progress/ và issues.md gần nhất.",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Xuất báo cáo trạng thái dạng JSON sạch ra stdout.",
    )

    return parser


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

async def _handle_probe(args: argparse.Namespace, settings: Settings) -> int:
    pool = DomainSessionPool(
        per_host_concurrency=1,
        default_timeout=settings.http.request_timeout,
    )
    pw_pool = PlaywrightPool(max_concurrency=1)
    try:
        summary = await probe_site(
            args.url,
            pool=pool,
            pw_pool=pw_pool,
            kind=args.kind,
            max_sample_chapters=max(0, args.chapters),
            refresh=bool(args.refresh),
            force_playwright=bool(args.playwright),
            capture_xhr=bool(args.capture_xhr),
            probe_root=settings.probe_dir,
        )
    finally:
        await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    if args.json:
        _print_json(summary)
    else:
        status = summary.get("status")
        domain = summary.get("domain")
        if status == "blocked":
            print(
                f"🚫 [{domain}] Bị chặn khi thăm dò tại {summary.get('blocked_at')} "
                f"(status={summary.get('status_code')}, reason={summary.get('reason')}).\n"
                f"   Gợi ý: {summary.get('suggestion')}",
                flush=True,
            )
        elif status == "ok":
            cache_tag = "cache-hit (0 request)" if summary.get("cache_hit") else f"{summary.get('network_requests', 0)} request"
            print(
                f"✔ [{domain}] Thăm dò hoàn tất ({cache_tag}, mode={summary.get('fetch_mode')}, "
                f"playwright={summary.get('requires_playwright')}).\n"
                f"   Thư mục: {summary.get('probe_dir')}\n"
                f"   Chương mẫu: {len(summary.get('chapters') or [])} | XHR JSON: {len(summary.get('xhr_endpoints') or [])}",
                flush=True,
            )
        else:
            print(f"❌ [{domain}] Thăm dò thất bại (status={status}).", flush=True)

    return 0 if summary.get("status") == "ok" else 1


async def _handle_verify(args: argparse.Namespace, settings: Settings) -> int:
    verify_all = bool(getattr(args, "verify_all", False))
    if verify_all:
        if args.live:
            print("[ERR] --all chỉ hỗ trợ kiểm chứng offline (không dùng kèm --live) để đảm bảo Anti-Ban.", flush=True)
            return 1
        chapters = args.chapters if args.chapters is not None else 3
        summary = await verify_all_adapters(
            chapters=chapters,
            min_chars=args.min_chars,
            probe_root=settings.probe_dir,
        )
        if args.json:
            _print_json(summary)
        else:
            verdict = "ĐẠT" if summary.get("passed") else "TRƯỢT"
            print(
                f"🔎 Kiểm chứng hàng loạt (offline): {verdict} "
                f"({summary['passed_count']}/{summary['verified_count']} đạt, "
                f"{summary['failed_count']} trượt, {summary['skipped_count']} bỏ qua)",
                flush=True,
            )
            for item in summary.get("results") or []:
                dom = item.get("domain", "?")
                adp = item.get("adapter", "")
                st = item.get("status")
                if st == "skipped":
                    print(f"  [–] {dom} ({adp}): bỏ qua — {item.get('message')}", flush=True)
                elif item.get("passed"):
                    print(f"  [✔] {dom} ({adp}): C1–C5 ĐẠT", flush=True)
                else:
                    failed_ids = [
                        cid
                        for cid in ("C1", "C2", "C3", "C4", "C5")
                        if not ((item.get("checks") or {}).get(cid) or {}).get("passed", True)
                    ]
                    detail = f"trượt {', '.join(failed_ids)}" if failed_ids else str(item.get("message") or st)
                    print(f"  [✘] {dom} ({adp}): {detail}", flush=True)
        return 0 if summary.get("passed") else 1

    if not args.target:
        print("[ERR] Cần chỉ định <target> (domain hoặc URL) hoặc dùng cờ --all.", flush=True)
        return 1

    chapters = args.chapters if args.chapters is not None else (2 if args.live else 3)

    if args.live:
        pool = DomainSessionPool(
            per_host_concurrency=1,
            default_timeout=settings.http.request_timeout,
        )
        pw_pool = PlaywrightPool(max_concurrency=1)
        try:
            report = await verify_adapter(
                args.target,
                chapters=chapters,
                live=True,
                freeze=bool(args.freeze),
                min_chars=args.min_chars,
                pool=pool,
                pw_pool=pw_pool,
                probe_root=settings.probe_dir,
            )
        finally:
            await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)
    else:
        report = await verify_adapter(
            args.target,
            chapters=chapters,
            live=False,
            freeze=bool(args.freeze),
            min_chars=args.min_chars,
            probe_root=settings.probe_dir,
        )

    if args.json:
        _print_json(report)
    else:
        domain = report.get("domain")
        status = report.get("status")
        mode = report.get("mode", "offline")
        if status == "missing_cache":
            print(f"⚠️  [{domain}] {report.get('message')}", flush=True)
        elif status == "blocked":
            print(f"🚫 [{domain}] Bị chặn khi verify --live: {report.get('message')}", flush=True)
        else:
            verdict = "ĐẠT" if report.get("passed") else "TRƯỢT"
            print(f"🔎 Kết quả kiểm chứng [{domain}] ({mode}): {verdict}", flush=True)
            for cid in ("C1", "C2", "C3", "C4", "C5"):
                chk = (report.get("checks") or {}).get(cid)
                if chk:
                    icon = "✔" if chk["passed"] else "✘"
                    print(f"  [{icon}] {cid}: {chk['message']}", flush=True)
            for prev_file in report.get("preview_files") or []:
                print(f"  📄 Preview: {prev_file}", flush=True)
            stripped_items = report.get("stripped_elements") or []
            if stripped_items:
                print(f"  🧹 Phần tử ẩn đã lọc trong vùng nội dung ({len(stripped_items)}):", flush=True)
                for item in stripped_items[:10]:
                    snippet = item.get("text") or "(rỗng)"
                    print(
                        f"     - ch.{item.get('chapter', '?')} [{item.get('layer')}] "
                        f"<{item.get('tag')}> ({item.get('reason')}): {snippet!r}",
                        flush=True,
                    )
            if report.get("frozen_dir"):
                print(f"  🧊 Frozen fixtures: {report['frozen_dir']}", flush=True)

    return 0 if report.get("passed") else 1


async def _handle_sites(args: argparse.Namespace) -> int:
    items = list_adapters()
    if args.json:
        _print_json({"count": len(items), "sites": items})
    else:
        if not items:
            print("Chưa có SiteAdapter nào trong src/gogetnovel/sites/.", flush=True)
        else:
            print(f"Danh sách {len(items)} SiteAdapter đã đăng ký:", flush=True)
            for it in items:
                doms = ", ".join(it["domains"])
                print(
                    f"  - {doms} ({it['name']}) | toc={it['supports_toc']} "
                    f"| pw={it['requires_playwright']} | lang={it['language'] or '-'}",
                    flush=True,
                )
    return 0


async def _handle_status(args: argparse.Namespace, settings: Settings) -> int:
    adapters = list_adapters()
    site_domains = sorted({d for item in adapters for d in item.get("domains", [])})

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
        "sites_count": len(adapters),
        "site_domains": site_domains,
        "stories_count": len(stories),
        "stories": stories,
        "issues_file": str(issues_file),
        "issues_preview": issues_preview,
    }

    if args.json:
        _print_json(payload)
    else:
        print(f"📊 Trạng thái GoGetNovel v{__version__}", flush=True)
        print(f"  - SiteAdapters: {len(adapters)} ({', '.join(site_domains) or 'trống'})", flush=True)
        print(f"  - Truyện đang theo dõi: {len(stories)}", flush=True)
        for idx, st in enumerate(stories, start=1):
            status_tag = "xong" if st["completed"] else "đang cào"
            print(
                f"    #{idx} {st['story_title'] or st['story_key']}: {st['chapter_count']} chương ({status_tag})",
                flush=True,
            )
        print(f"  - Issues gần nhất ({issues_file}): {len(issues_preview)} dòng", flush=True)
    return 0


async def _handle_run(args: argparse.Namespace, settings: Settings) -> int:
    from_ch = getattr(args, "from_chapter", None)
    to_ch = getattr(args, "to_chapter", None)
    if (from_ch is not None and from_ch < 1) or (to_ch is not None and to_ch < 1):
        print("[ERR] --from và --to phải là số nguyên >= 1.", flush=True)
        return 1
    if from_ch is not None and to_ch is not None and from_ch > to_ch:
        print(f"[ERR] --from ({from_ch}) không thể lớn hơn --to ({to_ch}).", flush=True)
        return 1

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
        urls = parse_links(target_path)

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
            progress_store=progress_store,
            run_config=run_config,
            from_chapter=from_ch,
            to_chapter=to_ch,
            init_stagger=settings.scraper.init_stagger,
            on_chapter_done=on_ch_done,
            issue_reporter=None,
            issues_file=settings.paths.issues_file,
            auto_heal_indexes=False,
            close_pools_on_finish=False,
        )
    finally:
        await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    elapsed = format_elapsed(time.time() - t0)
    missing_adapters = [r for r in results if isinstance(r, AdapterMissingError)]
    other_errors = [
        r for r in results if isinstance(r, Exception) and not isinstance(r, AdapterMissingError)
    ]

    if missing_adapters:
        print("\n⚠️  Các domain chưa có SiteAdapter (cần học qua Skill trước khi chạy tự động):", flush=True)
        seen_domains: set[str] = set()
        for err in missing_adapters:
            if err.domain not in seen_domains:
                seen_domains.add(err.domain)
                print(f"   - {err.domain} -> gogetnovel probe {err.url}", flush=True)

    failed_count = len(missing_adapters) + len(other_errors)
    print(f"\n{'─' * 60}", flush=True)
    if failed_count > 0:
        print(
            f"⚠️  Tổng kết: {total_chapters_done} chương hoàn thành ({failed_count} lỗi) trong {elapsed}",
            flush=True,
        )
    else:
        print(f"✔ Tổng kết: {total_chapters_done} chương hoàn thành trong {elapsed}", flush=True)
    print(f"{'─' * 60}\n", flush=True)

    if run_config.output_mode == "obsidian" and run_config.output_dir and total_chapters_done > 0:
        try:
            await asyncio.to_thread(build_library_index, run_config.output_dir)
        except Exception as e:
            logger.debug("[Library] Tự động cập nhật %s gặp lỗi: %s", LIBRARY_FILENAME, e)

    return 0 if failed_count == 0 else 1


async def _handle_update(args: argparse.Namespace, settings: Settings) -> int:
    progress_store = ProgressStore(settings.paths.progress_dir)
    check_only = bool(getattr(args, "check_only", False)) or (args.command == "check")

    pool = DomainSessionPool(
        per_host_concurrency=1 if check_only else settings.scraper.per_host_concurrency,
        default_timeout=settings.http.request_timeout,
    )
    pw_pool = PlaywrightPool(
        max_concurrency=1 if check_only else settings.scraper.playwright_concurrency,
    )

    try:
        if check_only:
            report = await check_for_updates(
                progress_store,
                pool=pool,
                pw_pool=pw_pool,
                target=args.target,
            )
        else:
            run_config = RunConfig.from_settings(settings)
            report = await update_tracked_stories(
                progress_store,
                pool=pool,
                pw_pool=pw_pool,
                run_config=run_config,
                target=args.target,
                init_stagger=settings.scraper.init_stagger,
                issues_file=settings.paths.issues_file,
            )
    finally:
        await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    if args.json:
        _print_json(report)
    else:
        st_code = report.get("status")
        if st_code == "not_found":
            print(f"⚠️  Không tìm thấy truyện khớp với {args.target!r} trong progress/.", flush=True)
            return 1
        if st_code == "ambiguous":
            print(f"⚠️  Truy vấn {args.target!r} khớp nhiều truyện:", flush=True)
            for cand in report.get("candidates") or []:
                print(f"  - {cand['story_title']} ({cand['story_key']})", flush=True)
            return 1

        if check_only:
            checked = report.get("checked_count", 0)
            avail = report.get("updates_available", 0)
            total_new = report.get("total_new_chapters", 0)
            print(
                f"🔍 Kiểm tra cập nhật: {checked} truyện | {avail} bộ có chương mới (+{total_new} chương)",
                flush=True,
            )
            for item in report.get("items") or []:
                title = item.get("story_title") or item.get("story_key")
                ist = item.get("status")
                if ist == "update_available":
                    toc_total = item.get("total_toc_chapters")
                    extra = f" ({item.get('scraped_chapters', 0)}/{toc_total})" if toc_total else ""
                    print(f"  🆕 {title}: +{item.get('new_chapters_count', 0)} chương mới{extra}", flush=True)
                elif ist == "up_to_date":
                    print(f"  ✔ {title}: đã mới nhất ({item.get('scraped_chapters', 0)} chương)", flush=True)
                else:
                    print(f"  ⚠️  {title}: {ist} — {item.get('message', '')}", flush=True)
        else:
            if st_code == "empty":
                print("Chưa có truyện nào đang theo dõi trong progress/.", flush=True)
                return 0
            print(
                f"🔄 Cập nhật hoàn tất: {report.get('updated_stories', 0)} bộ có thêm "
                f"+{report.get('total_added_chapters', 0)} chương "
                f"({report.get('failed_count', 0)} lỗi)",
                flush=True,
            )
            for item in report.get("items") or []:
                title = item.get("story_title") or item.get("story_key")
                ist = item.get("status")
                if ist == "updated":
                    print(
                        f"  ✔ {title}: +{item['added_chapters']} chương "
                        f"({item['before_chapters']} -> {item['after_chapters']})",
                        flush=True,
                    )
                elif ist == "up_to_date":
                    print(f"  • {title}: không có chương mới ({item['after_chapters']} chương)", flush=True)
                else:
                    print(f"  ❌ {title}: {item.get('message', ist)}", flush=True)

    if check_only:
        return 0 if report.get("status") == "ok" else 1
    if (
        report.get("total_added_chapters", 0) > 0
        and settings.output.mode == "obsidian"
        and settings.paths.output_dir
    ):
        try:
            await asyncio.to_thread(build_library_index, settings.paths.output_dir)
        except Exception as e:
            logger.debug("[Library] Tự động cập nhật %s gặp lỗi: %s", LIBRARY_FILENAME, e)
    return 0 if report.get("failed_count", 0) == 0 and report.get("status") in ("ok", "empty") else 1


async def _handle_repair(args: argparse.Namespace, settings: Settings) -> int:
    progress_store = ProgressStore(settings.paths.progress_dir)
    run_config = RunConfig.from_settings(settings)

    any_specific = bool(args.images or args.missing or args.reclean)
    do_images = bool(args.images) if any_specific else True
    do_missing = bool(args.missing) if any_specific else True
    do_reclean = bool(args.reclean) if any_specific else True
    dry_run = bool(args.dry_run)

    needs_network = (not dry_run) and (do_images or do_missing)
    pool = None
    pw_pool = None
    if needs_network:
        pool = DomainSessionPool(
            per_host_concurrency=settings.scraper.per_host_concurrency,
            default_timeout=settings.http.request_timeout,
        )
        pw_pool = PlaywrightPool(max_concurrency=settings.scraper.playwright_concurrency)

    try:
        report = await repair_story(
            args.target,
            progress_store=progress_store,
            pool=pool,
            pw_pool=pw_pool,
            run_config=run_config,
            ads_db_file=settings.ads_db_file,
            do_images=do_images,
            do_missing=do_missing,
            do_reclean=do_reclean,
            dry_run=dry_run,
        )
    finally:
        if needs_network:
            await close_pools(pool=pool, pw_pool=pw_pool, timeout=5.0)

    if args.json:
        _print_json(report)
    else:
        if report.get("status") != "ok":
            print(f"⚠️  {report.get('message')}", flush=True)
            for cand in report.get("candidates") or []:
                print(f"  - {cand['story_title']} ({cand['story_key']})", flush=True)
            return 1

        tag = " (dry-run)" if dry_run else ""
        print(f"🛠️  Repair [{report.get('story_title')}]{tag}: {report.get('output_dir')}", flush=True)
        if "images" in report:
            im = report["images"]
            print(
                f"  - Ảnh lỗi: tìm thấy {im['total_failed_found']} ảnh ({im['files_with_failed_images']} file) | "
                f"tải bù {im['recovered']} | còn lỗi {im['still_failed']}",
                flush=True,
            )
        if "missing" in report:
            ms = report["missing"]
            gaps = ms.get("missing_indices") or []
            gap_preview = ", ".join(str(i) for i in gaps[:10]) + ("..." if len(gaps) > 10 else "")
            print(
                f"  - Chương khuyết: {len(gaps)} [{gap_preview or 'không có'}] | "
                f"đã cào bù {ms['backfilled']} | lỗi {ms['failed']}",
                flush=True,
            )
            if ms.get("note"):
                print(f"    ℹ️  {ms['note']}", flush=True)
        if "reclean" in report:
            rc_info = report["reclean"]
            print(
                f"  - Reclean AdsFilter: xóa {rc_info['lines_removed']} dòng ở {rc_info['files_cleaned']} file",
                flush=True,
            )

    return 0 if report.get("status") == "ok" else 1


async def _handle_reset(args: argparse.Namespace, settings: Settings) -> int:
    progress_store = ProgressStore(settings.paths.progress_dir)
    report = await reset_stories(
        progress_store,
        target=args.target,
        reset_all=bool(args.reset_all),
        delete_output=bool(args.delete_output),
        base_output_dir=settings.paths.output_dir,
    )

    if args.json:
        _print_json(report)
    else:
        if report.get("status") != "ok":
            print(f"⚠️  {report.get('message')}", flush=True)
            for cand in report.get("candidates") or []:
                print(f"  - {cand['story_title']} ({cand['story_key']})", flush=True)
            return 1

        count = report.get("reset_count", 0)
        if count == 0:
            print("Không có tiến độ nào trong progress/ để xóa.", flush=True)
        else:
            print(f"🧹 Đã xóa tiến độ của {count} truyện:", flush=True)
            for item in report.get("items") or []:
                del_tag = " + đã xóa thư mục output" if item.get("output_deleted") else ""
                print(f"  - {item['story_title']} ({item['story_key']}){del_tag}", flush=True)

    return 0 if report.get("status") == "ok" else 1


async def _resolve_story_dir_for_offline_cmd(
    target: str,
    settings: Settings,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Giải mã target thành thư mục truyện cục bộ (đường dẫn trực tiếp hoặc truy vấn trong progress/)."""
    direct = Path(target)
    if direct.is_dir():
        return direct, None

    progress_store = ProgressStore(settings.paths.progress_dir)
    matches, err = await resolve_tracked_targets(progress_store, target, allow_all=False)
    if err == "not_found":
        return None, {
            "status": "not_found",
            "message": f"Không tìm thấy thư mục hoặc truyện khớp với {target!r}.",
        }
    if err == "ambiguous":
        return None, {
            "status": "ambiguous",
            "message": f"Truy vấn {target!r} khớp {len(matches)} truyện — hãy chỉ định rõ hơn.",
            "candidates": [
                {"story_key": s.story_key, "story_title": s.story_name_clean or s.story_title or s.story_key}
                for s in matches
            ],
        }
    out_dir = resolve_story_output_dir(matches[0], settings.paths.output_dir)
    if not out_dir.is_dir():
        return None, {
            "status": "missing_output",
            "message": f"Không tìm thấy thư mục truyện trên đĩa: {out_dir}",
        }
    return out_dir, None


async def _handle_convert(args: argparse.Namespace, settings: Settings) -> int:
    src_dir, err_payload = await _resolve_story_dir_for_offline_cmd(args.target, settings)
    if err_payload is not None or src_dir is None:
        if args.json:
            _print_json(err_payload)
        else:
            print(f"⚠️  {(err_payload or {}).get('message', 'Không tìm thấy nguồn.')}", flush=True)
        return 1

    out_override = getattr(args, "convert_output_dir", None)
    report = await convert_story(
        src_dir,
        target_mode=args.target_mode,
        output_dir=out_override,
    )
    if args.json:
        _print_json(report)
    else:
        if report.get("status") != "ok":
            print(f"⚠️  {report.get('message')}", flush=True)
            return 1
        print(
            f"✔ Đã chuyển đổi {report['chapters_converted']} chương ({report['story_title']}) "
            f"sang chế độ {report['target_mode']} -> {report['output_dir']}",
            flush=True,
        )
    return 0 if report.get("status") == "ok" else 1


async def _handle_export(args: argparse.Namespace, settings: Settings) -> int:
    if args.chunk is not None and args.chunk < 1:
        print("[ERR] --chunk phải là số nguyên >= 1.", flush=True)
        return 1
    if args.chunk is not None and args.by_volume:
        print("[ERR] Không dùng đồng thời --chunk và --by-volume.", flush=True)
        return 1

    src_dir, err_payload = await _resolve_story_dir_for_offline_cmd(args.target, settings)
    if err_payload is not None or src_dir is None:
        if args.json:
            _print_json(err_payload)
        else:
            print(f"⚠️  {(err_payload or {}).get('message', 'Không tìm thấy nguồn.')}", flush=True)
        return 1

    if args.export_format == "epub":
        report = await asyncio.to_thread(
            export_epub,
            src_dir,
            output_path=args.output_path,
        )
    else:
        report = await asyncio.to_thread(
            export_txt,
            src_dir,
            output_path=args.output_path,
            chunk_size=args.chunk,
            by_volume=bool(args.by_volume),
            strip_images=bool(args.strip_images),
        )

    if args.json:
        _print_json(report)
    else:
        if report.get("status") != "ok":
            print(f"⚠️  {report.get('message')}", flush=True)
            return 1
        if args.export_format == "epub":
            print(
                f"📘 Đã xuất EPUB3 ({report['chapters_exported']} chương, "
                f"{report['images_embedded']} ảnh) -> {report['output_file']}",
                flush=True,
            )
        else:
            files = report.get("files") or []
            print(
                f"📄 Đã xuất {len(files)} file TXT ({report['chapters_exported']} chương): "
                f"{files[0] if len(files) == 1 else str(Path(files[0]).parent)}",
                flush=True,
            )
    return 0 if report.get("status") == "ok" else 1


async def _handle_library(args: argparse.Namespace, settings: Settings) -> int:
    target_dir = Path(args.dir or settings.paths.output_dir)
    if not target_dir.is_dir():
        payload = {"status": "not_found", "message": f"Không tìm thấy thư mục: {target_dir}"}
        if args.json:
            _print_json(payload)
        else:
            print(f"⚠️  {payload['message']}", flush=True)
        return 1

    novels_count, updated = await asyncio.to_thread(build_library_index, target_dir)
    lib_path = target_dir / LIBRARY_FILENAME
    payload = {
        "status": "ok" if novels_count > 0 else "empty",
        "directory": str(target_dir),
        "library_file": str(lib_path),
        "novels_count": novels_count,
        "updated": updated,
    }
    if args.json:
        _print_json(payload)
    else:
        if novels_count == 0:
            print(f"Chưa tìm thấy bộ truyện nào trong {target_dir}.", flush=True)
        else:
            state_txt = "đã cập nhật" if updated else "đã mới nhất"
            print(f"📚 {LIBRARY_FILENAME} ({novels_count} bộ truyện, {state_txt}) -> {lib_path}", flush=True)
    return 0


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
    apply_cli_overrides(settings, args)

    cmd = args.command or "run"
    if cmd == "probe":
        return await _handle_probe(args, settings)
    if cmd == "verify":
        return await _handle_verify(args, settings)
    if cmd in ("update", "check"):
        return await _handle_update(args, settings)
    if cmd == "repair":
        return await _handle_repair(args, settings)
    if cmd == "reset":
        return await _handle_reset(args, settings)
    if cmd == "convert":
        return await _handle_convert(args, settings)
    if cmd == "export":
        return await _handle_export(args, settings)
    if cmd == "library":
        return await _handle_library(args, settings)
    if cmd == "sites":
        return await _handle_sites(args)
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
