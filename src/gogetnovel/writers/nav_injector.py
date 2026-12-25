"""nav_injector.py — Tạo mục lục 0000_Index.md và chèn điều hướng chương cho Obsidian.

Chức năng:
  1. Quét các file chương trong thư mục (theo mẫu `NNNN_*.md`).
  2. Tạo hoặc cập nhật file mục lục `0000_Index.md`.
  3. Chèn điều hướng cuối mỗi chương dạng 3-line nav stack:
       [← 0001_Prev](<0001_Prev.md>)
       [🏠 Index](<0000_Index.md>)
       [0003_Next →](<0003_Next.md>)
  4. Cơ chế idempotent: có thể chạy lại nhiều lần mà không làm nhân đôi hay hỏng nội dung.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gogetnovel.images.web import find_existing_cover
from gogetnovel.storage import atomic_write_text

logger = logging.getLogger(__name__)

# Markers
_NAV_TOP_BEGIN = "<!-- nav-top -->"
_NAV_TOP_END = "<!-- /nav-top -->"
_NAV_BOT_BEGIN = "<!-- nav-bottom -->"
_NAV_BOT_END = "<!-- /nav-bottom -->"

_NAV_TOP_RE = re.compile(
    rf"\n*{re.escape(_NAV_TOP_BEGIN)}.*?{re.escape(_NAV_TOP_END)}\n*",
    re.DOTALL,
)

_NAV_BOT_RE = re.compile(
    rf"\n*(?:---\s*\n)?{re.escape(_NAV_BOT_BEGIN)}.*?{re.escape(_NAV_BOT_END)}\n*$",
    re.DOTALL,
)

_LEGACY_NAV_RE = re.compile(
    r"\n*(?:---\s*\n)?<!-- nav-links -->.*?<!-- /nav-links -->\n*",
    re.DOTALL,
)

_INDEX_PREFIX_RE = re.compile(r"^(\d{4})_")
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
_YAML_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")

INDEX_FILENAME = "0000_Index.md"
LIBRARY_FILENAME = "0000_Library.md"


def _list_chapter_files(output_dir: str | Path, extension: str = ".md") -> list[Path]:
    """Lấy danh sách các file chương đã sắp xếp theo số thứ tự 4 số đầu."""
    d = Path(output_dir)
    if not d.is_dir():
        return []
    files = [
        p
        for p in d.iterdir()
        if p.is_file()
        and p.suffix == extension
        and p.name != INDEX_FILENAME
        and _INDEX_PREFIX_RE.match(p.name)
    ]
    files.sort(key=lambda p: int(_INDEX_PREFIX_RE.match(p.name).group(1)))  # type: ignore[union-attr]
    return files


def _read_frontmatter(path: Path) -> dict[str, str]:
    """Đọc và bóc tách các trường trong YAML frontmatter đơn giản."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        kv = _YAML_LINE_RE.match(line)
        if kv:
            key = kv.group(1)
            val = kv.group(2).strip().strip("'\"")
            meta[key] = val
    return meta


def _md_link(label: str, target: str) -> str:
    """Tạo link Markdown an toàn cho Obsidian (escape [, ], wrap target trong <...>)."""
    safe_label = label.replace("\\", r"\\").replace("[", r"\[").replace("]", r"\]")
    safe_target = target.replace("<", "%3C").replace(">", "%3E")
    return f"[{safe_label}](<{safe_target}>)"


def _nav_block(prev: Path | None, nxt: Path | None) -> str:
    """Tạo khối điều hướng 3 dòng ngăn cách bởi hard line break (2 dấu cách cuối dòng)."""
    lines: list[str] = []
    if prev:
        lines.append(_md_link(f"← {prev.stem}", prev.name))
    lines.append(_md_link("🏠 Index", INDEX_FILENAME))
    if nxt:
        lines.append(_md_link(f"{nxt.stem} →", nxt.name))
    return "  \n".join(lines)


def _inject_chapter_nav(content: str, prev: Path | None, nxt: Path | None) -> str:
    """Xóa bỏ các khối nav cũ và chèn khối điều hướng mới vào cuối chương."""
    nav = _nav_block(prev, nxt)

    # 1. Dọn dẹp tất cả nav markers cũ
    stripped = _NAV_TOP_RE.sub("", content)
    stripped = _NAV_BOT_RE.sub("", stripped)
    stripped = _LEGACY_NAV_RE.sub("", stripped)

    # 2. Tách frontmatter và body
    fm_text: str = ""
    body_text: str = stripped.lstrip()
    fm_match = _FRONTMATTER_RE.match(body_text)
    if not fm_match:
        loose = re.match(r"^---\n(.*?)\n---", body_text, re.DOTALL)
        if loose:
            fm_text = body_text[: loose.end()]
            body_text = body_text[loose.end() :].lstrip()
    else:
        fm_text = body_text[: fm_match.end()].rstrip()
        body_text = body_text[fm_match.end() :].lstrip()

    # 3. Ghép lại nội dung hoàn chỉnh
    parts: list[str] = []
    if fm_text:
        parts.append(fm_text.rstrip())
        parts.append("")
    parts.append(body_text.rstrip())
    parts.append("")
    parts.append("---")
    parts.append(_NAV_BOT_BEGIN)
    parts.append(nav)
    parts.append(_NAV_BOT_END)
    return "\n".join(parts) + "\n"


def _yaml_scalar(value: str) -> str:
    """Định dạng chuỗi hợp lệ chuẩn YAML double-quoted (an toàn với dấu ngoặc và ký tự Unicode)."""
    return json.dumps(value, ensure_ascii=False)


def _build_index_content(
    story_name: str,
    chapters: list[tuple[Path, str, str | None]],
    source: str | None,
    *,
    author: str | None = None,
    language: str | None = None,
    status: str | None = None,
    source_url: str | None = None,
    cover_path: str | None = None,
) -> str:
    """Tạo nội dung cho 0000_Index.md kèm YAML frontmatter, ảnh bìa và phân nhóm theo Volume."""
    today = datetime.now().strftime("%Y-%m-%d")
    parts: list[str] = []

    # 1. YAML Frontmatter (tương thích Obsidian Properties / Dataview / Bases)
    parts.append("---")
    parts.append(f"title: {_yaml_scalar(story_name)}")
    parts.append("type: novel-index")
    if author:
        parts.append(f"author: {_yaml_scalar(author)}")
    if language:
        parts.append(f"language: {_yaml_scalar(language)}")
    parts.append(f"chapters: {len(chapters)}")
    if status:
        parts.append(f"status: {status}")
    if source:
        parts.append(f"source: {source}")
    if source_url:
        parts.append(f"source_url: {source_url}")
    if cover_path:
        parts.append(f"cover: {_yaml_scalar(cover_path)}")
    parts.append(f"updated: {today}")
    parts.append("---")
    parts.append("")

    # 2. Tiêu đề + Ảnh bìa (nếu có) + Callout thông tin
    parts.append(f"# {story_name}\n")
    if cover_path:
        parts.append(f"![Cover](<{cover_path}>)\n")

    parts.append("> [!abstract] Story Info")
    if author:
        parts.append(f"> - **Author**: {author}")
    if language:
        parts.append(f"> - **Language**: {language}")
    parts.append(f"> - **Chapters**: {len(chapters)}")
    if status:
        parts.append(f"> - **Status**: {status}")
    if source:
        parts.append(f"> - **Source**: {source}")
    parts.append(f"> - **Last updated**: {today}")
    parts.append("")

    # 3. Mục lục chương (tự động gom theo Volume nếu có ít nhất 1 chương gắn volume)
    parts.append("## Chapters")
    parts.append("")
    has_volumes = any(vol for _, _, vol in chapters)
    if not has_volumes:
        for i, (path, title, _) in enumerate(chapters, 1):
            parts.append(f"{i}. {_md_link(title, path.name)}")
    else:
        current_vol: str | None = None
        for i, (path, title, vol) in enumerate(chapters, 1):
            vol_label = (vol or "").strip() or None
            if vol_label != current_vol:
                if current_vol is not None or i > 1:
                    parts.append("")
                heading = vol_label or "Other"
                parts.append(f"### {heading}")
                parts.append("")
                current_vol = vol_label
            parts.append(f"{i}. {_md_link(title, path.name)}")

    parts.append("")
    return "\n".join(parts)


def inject_nav_and_index(
    output_dir: str | Path,
    story_name: str | None = None,
    extension: str = ".md",
    *,
    metadata: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """Tạo mục lục 0000_Index.md và chèn điều hướng đáy trang cho toàn bộ file chương."""
    out = Path(output_dir)
    files = _list_chapter_files(out, extension)
    if not files:
        return 0, False

    extra_meta = metadata or {}
    chapters_meta: list[tuple[Path, str, str | None]] = []
    source: str | None = None
    source_url: str | None = str(extra_meta.get("source_url") or "").strip() or None
    author: str | None = str(extra_meta.get("author") or "").strip() or None
    language: str | None = str(extra_meta.get("language") or "").strip() or None
    status: str | None = str(extra_meta.get("status") or "").strip() or None

    for f in files:
        meta = _read_frontmatter(f)
        title = meta.get("title") or f.stem
        vol = meta.get("volume") or None
        chapters_meta.append((f, title, vol))

        if source is None and meta.get("source_url"):
            try:
                source = urlparse(meta["source_url"]).netloc or None
            except Exception as e:
                logger.debug("[NavInjector] urlparse failed for %r: %s", meta["source_url"], e)
        if story_name is None and meta.get("story_name"):
            story_name = meta["story_name"]
        if author is None and meta.get("author"):
            author = meta["author"]
        if language is None and meta.get("language"):
            language = meta["language"]

    if source is None and source_url:
        try:
            source = urlparse(source_url).netloc or None
        except Exception:
            source = None

    if not story_name:
        story_name = out.name.replace("_", " ")

    cover_path = str(extra_meta.get("cover_path") or "").strip() or find_existing_cover(out)

    # 1. Ghi Index TOC
    index_path = out / INDEX_FILENAME
    index_content = _build_index_content(
        story_name=story_name,
        chapters=chapters_meta,
        source=source,
        author=author,
        language=language,
        status=status,
        source_url=source_url,
        cover_path=cover_path,
    )
    try:
        existing = index_path.read_text(encoding="utf-8") if index_path.exists() else ""
        index_written = existing != index_content
        if index_written:
            atomic_write_text(index_path, index_content)
    except OSError as e:
        logger.warning("[NavInjector] write index failed: %s", e)
        index_written = False

    # 2. Chèn nav cho từng chương
    updated = 0
    for i, f in enumerate(files):
        prev = files[i - 1] if i > 0 else None
        nxt = files[i + 1] if i < len(files) - 1 else None

        try:
            original = f.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning("[NavInjector] read %s failed: %s", f.name, e)
            continue

        new_content = _inject_chapter_nav(original, prev, nxt)
        if new_content == original:
            continue

        try:
            atomic_write_text(f, new_content)
            updated += 1
        except OSError as e:
            logger.warning("[NavInjector] write %s failed: %s", f.name, e)

    return updated, index_written


inject_nav_links = inject_nav_and_index


async def heal_missing_indexes(output_root: str | Path) -> int:
    """Quét output_root, regenerate 0000_Index.md cho mỗi story folder có chapters nhưng thiếu Index.

    Idempotent — chỉ chạy khi folder có chapter nhưng chưa có index.
    Khắc phục trường hợp Ctrl+C giữa scrape làm gián đoạn dọn dẹp cuối phiên (§6.1).
    """
    root = Path(output_root)
    if not root.is_dir():
        return 0

    healed = 0
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        chapter_files = [
            f for f in entry.iterdir()
            if f.is_file() and f.suffix == ".md" and f.name != INDEX_FILENAME
        ]
        if not chapter_files:
            continue
        idx_path = entry / INDEX_FILENAME
        if idx_path.exists():
            continue

        story_name = entry.name.replace("_", " ")
        try:
            _n_nav, idx_written = await asyncio.to_thread(
                inject_nav_and_index, entry, story_name
            )
            if idx_written:
                healed += 1
                logger.info("[Heal] Đã tái tạo index cho %s", entry.name)
        except Exception as e:
            logger.warning("[Heal] Tái tạo index cho %s thất bại: %s", entry.name, e)

    return healed


def _escape_md_table_cell(text: str) -> str:
    return (text or "").replace("|", r"\|").replace("\n", " ").strip()


def build_library_index(vault_root: str | Path) -> tuple[int, bool]:
    """Tạo/cập nhật trang tổng hợp `0000_Library.md` cho toàn bộ thư mục truyện trong Obsidian Vault.

    Trả về (số_truyện, file_có_thay_đổi). Idempotent.
    """
    root = Path(vault_root)
    if not root.is_dir():
        return 0, False

    rows: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        idx_file = entry / INDEX_FILENAME
        ch_files = _list_chapter_files(entry, ".md")
        if not idx_file.is_file() and not ch_files:
            continue

        meta = _read_frontmatter(idx_file) if idx_file.is_file() else {}
        if not meta and ch_files:
            meta = _read_frontmatter(ch_files[0])

        title = meta.get("title") or meta.get("story_name") or entry.name.replace("_", " ")
        author = meta.get("author") or "—"
        language = meta.get("language") or "—"
        status = meta.get("status") or "—"
        source = meta.get("source") or "—"
        if source == "—" and meta.get("source_url"):
            try:
                source = urlparse(meta["source_url"]).netloc or "—"
            except Exception:
                source = "—"
        updated = meta.get("updated") or ""
        chapters_count = len(ch_files)
        if chapters_count == 0 and meta.get("chapters", "").isdigit():
            chapters_count = int(meta["chapters"])

        link_target = f"{entry.name}/{INDEX_FILENAME}" if idx_file.is_file() else f"{entry.name}/{ch_files[0].name}"
        rows.append({
            "title": title,
            "link_target": link_target,
            "author": author,
            "language": language,
            "chapters": chapters_count,
            "status": status,
            "source": source,
            "updated": updated or "—",
        })

    if not rows:
        return 0, False

    today = datetime.now().strftime("%Y-%m-%d")
    total_chapters = sum(int(r["chapters"]) for r in rows)

    parts: list[str] = [
        "---",
        f'title: {_yaml_scalar("Novel Library")}',
        "type: novel-library",
        f"novels: {len(rows)}",
        f"total_chapters: {total_chapters}",
        f"updated: {today}",
        "---",
        "",
        "# Novel Library",
        "",
        "> [!info] Library Summary",
        f"> - **Novels**: {len(rows)}",
        f"> - **Total chapters**: {total_chapters}",
        f"> - **Last updated**: {today}",
        "",
        "| # | Novel | Author | Lang | Chapters | Status | Source | Updated |",
        "|---:|---|---|---|---:|---|---|---|",
    ]

    for i, r in enumerate(rows, start=1):
        novel_link = _md_link(_escape_md_table_cell(r["title"]), r["link_target"])
        parts.append(
            f"| {i} | {novel_link} | {_escape_md_table_cell(r['author'])} | "
            f"{_escape_md_table_cell(r['language'])} | {r['chapters']} | "
            f"{_escape_md_table_cell(r['status'])} | {_escape_md_table_cell(r['source'])} | "
            f"{_escape_md_table_cell(r['updated'])} |"
        )

    parts.append("")
    content = "\n".join(parts)

    lib_path = root / LIBRARY_FILENAME
    try:
        existing = lib_path.read_text(encoding="utf-8") if lib_path.exists() else ""
        if existing == content:
            return len(rows), False
        atomic_write_text(lib_path, content)
        return len(rows), True
    except OSError as e:
        logger.warning("[Library] Ghi %s thất bại: %s", lib_path, e)
        return len(rows), False


__all__ = [
    "INDEX_FILENAME",
    "LIBRARY_FILENAME",
    "build_library_index",
    "heal_missing_indexes",
    "inject_nav_and_index",
    "inject_nav_links",
]
