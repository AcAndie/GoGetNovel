"""exporter.py — Chuyển đổi định dạng và đóng gói truyện 100% offline (0 request mạng).

Chức năng:
  - load_story_chapters() : Đọc chương + metadata từ thư mục truyện Obsidian (.md) hoặc .txt.
  - convert_story()       : Chuyển đổi offline thư mục truyện sang chế độ `translate` hoặc `raw`.
  - export_txt()          : Gộp thành 1 file .txt hoặc chia nhỏ theo `--chunk N` / `--by-volume`.
  - export_epub()         : Đóng gói EPUB3 chuẩn (zipfile thuần Python, nhúng bìa, ảnh local, TOC theo Volume).
"""
from __future__ import annotations

import hashlib
import html as html_lib
import logging
import mimetypes
import os
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from gogetnovel.images.web import find_existing_cover
from gogetnovel.models import CleanedChapter, RunConfig
from gogetnovel.storage import atomic_write_text
from gogetnovel.writers.factory import build_writer
from gogetnovel.writers.nav_injector import (
    _NAV_BOT_RE,
    _NAV_TOP_RE,
    INDEX_FILENAME,
    LIBRARY_FILENAME,
    _read_frontmatter,
)
from gogetnovel.writers.obsidian import _PARA_INDENT, slugify_filename
from gogetnovel.writers.raw import RawWriter
from gogetnovel.writers.translation import TranslationWriter

logger = logging.getLogger(__name__)

_CHAPTER_FILE_RE = re.compile(r"^(\d{4})(?:_.*)?\.(md|txt)$")
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)
_LEGACY_NAV_RE = re.compile(
    r"\n*(?:---\s*\n)?<!-- nav-links -->.*?<!-- /nav-links -->\n*",
    re.DOTALL,
)
_IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_LINK_MD_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_UND_RE = re.compile(r"__(.+?)__")
_ITAL_STAR_RE = re.compile(r"(?<!\*)\*([^*\s][^*\n]*?[^*\s]|[^*\s])\*(?!\*)")
_ITAL_UND_RE = re.compile(r"(?<!_)_([^_\s][^_\n]*?[^_\s]|[^_\s])_(?!_)")
_DIV_CENTER_OPEN_RE = re.compile(r"<div\s+align=[\"']center[\"']\s*>", re.IGNORECASE)
_DIV_CLOSE_RE = re.compile(r"</div>", re.IGNORECASE)

_MEDIA_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}


# ── Đọc thư mục truyện cục bộ ─────────────────────────────────────────────────

def _strip_obsidian_chrome(text: str) -> str:
    """Bỏ YAML frontmatter, khối điều hướng và ký tự lùi đầu dòng em-space."""
    body = _FRONTMATTER_RE.sub("", text, count=1)
    body = _NAV_TOP_RE.sub("", body)
    body = _NAV_BOT_RE.sub("", body)
    body = _LEGACY_NAV_RE.sub("", body)

    lines = [
        line[1:] if line.startswith(_PARA_INDENT) else line
        for line in body.strip().splitlines()
    ]
    return "\n".join(lines).strip()


def load_story_chapters(source_dir: str | Path) -> tuple[dict[str, Any], list[CleanedChapter]]:
    """Đọc metadata bộ truyện và danh sách CleanedChapter từ thư mục đã cào cục bộ."""
    src = Path(source_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"Không tìm thấy thư mục truyện: {src}")

    index_meta: dict[str, str] = {}
    idx_file = src / INDEX_FILENAME
    if idx_file.is_file():
        index_meta = _read_frontmatter(idx_file)

    candidates: list[tuple[int, Path]] = []
    for p in src.iterdir():
        if not p.is_file() or p.name in (INDEX_FILENAME, LIBRARY_FILENAME):
            continue
        m = _CHAPTER_FILE_RE.match(p.name)
        if m:
            ch_idx = int(m.group(1))
            if ch_idx >= 1:
                candidates.append((ch_idx, p))

    candidates.sort(key=lambda pair: (pair[0], pair[1].name))

    chapters: list[CleanedChapter] = []
    story_name = index_meta.get("title") or ""
    author = index_meta.get("author") or ""
    language = index_meta.get("language") or ""
    source_url = index_meta.get("source_url") or ""

    for ch_idx, fpath in candidates:
        raw = fpath.read_text(encoding="utf-8")
        if fpath.suffix == ".md":
            fm = _read_frontmatter(fpath)
            title = fm.get("title") or fpath.stem
            body = _strip_obsidian_chrome(raw)
            if not story_name and fm.get("story_name"):
                story_name = fm["story_name"]
            if not author and fm.get("author"):
                author = fm["author"]
            if not language and fm.get("language"):
                language = fm["language"]
            if not source_url and fm.get("source_url"):
                source_url = fm["source_url"]

            meta: dict[str, Any] = {}
            for key in ("story_name", "author", "language", "volume"):
                if fm.get(key):
                    meta[key] = fm[key]

            chapters.append(
                CleanedChapter(
                    index=ch_idx,
                    title=title,
                    body_markdown=body,
                    source_url=fm.get("source_url"),
                    metadata=meta,
                )
            )
        else:
            parts = raw.split("\n\n", 1)
            title = parts[0].strip() if parts else f"Chapter {ch_idx}"
            body = parts[1].strip() if len(parts) > 1 else ""
            chapters.append(
                CleanedChapter(
                    index=ch_idx,
                    title=title,
                    body_markdown=body,
                    metadata={},
                )
            )

    story_meta: dict[str, Any] = {
        "title": story_name or src.name.replace("_", " "),
        "author": author or None,
        "language": language or "en",
        "source_url": source_url or None,
        "cover_path": index_meta.get("cover") or find_existing_cover(src),
        "source_dir": str(src),
    }
    return story_meta, chapters


# ── #7: Chuyển đổi định dạng offline (obsidian -> translate / raw) ───────────

async def convert_story(
    source_dir: str | Path,
    *,
    target_mode: Literal["translate", "raw"],
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Chuyển đổi thư mục truyện cục bộ sang chế độ `translate` hoặc `raw` (0 request mạng)."""
    src = Path(source_dir)
    story_meta, chapters = load_story_chapters(src)
    if not chapters:
        return {
            "status": "empty",
            "message": f"Không tìm thấy file chương nào trong {src}.",
            "chapters_converted": 0,
        }

    out_dir = Path(output_dir) if output_dir else src.parent / f"{src.name}_{target_mode}"
    out_dir.mkdir(parents=True, exist_ok=True)

    run_cfg = RunConfig.create_for_mode(target_mode, str(out_dir))
    writer = build_writer(out_dir, run_cfg)

    written_files: list[str] = []
    for ch in chapters:
        out_path = await writer.write(ch)
        written_files.append(str(out_path))

    return {
        "status": "ok",
        "source_dir": str(src),
        "output_dir": str(out_dir),
        "target_mode": target_mode,
        "story_title": story_meta["title"],
        "chapters_converted": len(written_files),
    }


# ── #8a: Xuất TXT gộp / chia chunk / chia theo Volume ─────────────────────────

def _chapter_to_plain_block(chapter: CleanedChapter, *, strip_images: bool) -> str:
    body = chapter.body_markdown or ""
    body = _DIV_CENTER_OPEN_RE.sub("", body)
    body = _DIV_CLOSE_RE.sub("", body)
    plain = (
        RawWriter._strip_markdown(body)
        if strip_images
        else TranslationWriter._strip_markdown(body)
    ).strip()
    title = (chapter.title or f"Chapter {chapter.index}").strip()
    return f"{title}\n\n{plain}"


def export_txt(
    source_dir: str | Path,
    *,
    output_path: str | Path | None = None,
    chunk_size: int | None = None,
    by_volume: bool = False,
    strip_images: bool = False,
) -> dict[str, Any]:
    """Xuất truyện ra file .txt gộp, chia theo số chương (--chunk) hoặc chia theo Volume (--by-volume)."""
    src = Path(source_dir)
    story_meta, chapters = load_story_chapters(src)
    if not chapters:
        return {
            "status": "empty",
            "message": f"Không tìm thấy file chương nào trong {src}.",
            "files": [],
            "chapters_exported": 0,
        }

    story_slug = slugify_filename(story_meta["title"], max_len=80)
    sep = "\n\n" + ("=" * 40) + "\n\n"
    written: list[str] = []

    if by_volume:
        groups: list[tuple[str, list[CleanedChapter]]] = []
        current_label: str | None = None
        current_bucket: list[CleanedChapter] = []
        for ch in chapters:
            vol = str(ch.metadata.get("volume") or "").strip() or "Other"
            if vol != current_label:
                if current_bucket and current_label is not None:
                    groups.append((current_label, current_bucket))
                current_label = vol
                current_bucket = [ch]
            else:
                current_bucket.append(ch)
        if current_bucket and current_label is not None:
            groups.append((current_label, current_bucket))

        out_dir = Path(output_path) if output_path else src.parent / f"{story_slug}_txt"
        out_dir.mkdir(parents=True, exist_ok=True)
        for v_idx, (vol_label, bucket) in enumerate(groups, start=1):
            fname = f"{v_idx:02d}_{slugify_filename(vol_label, max_len=80)}.txt"
            target = out_dir / fname
            header = f"{story_meta['title']} — {vol_label}\n"
            body = sep.join(_chapter_to_plain_block(c, strip_images=strip_images) for c in bucket)
            atomic_write_text(target, f"{header}\n{body}\n")
            written.append(str(target))

    elif chunk_size is not None and chunk_size > 0:
        out_dir = Path(output_path) if output_path else src.parent / f"{story_slug}_txt"
        out_dir.mkdir(parents=True, exist_ok=True)
        for start in range(0, len(chapters), chunk_size):
            bucket = chapters[start : start + chunk_size]
            first_idx = bucket[0].index
            last_idx = bucket[-1].index
            fname = f"{story_slug}_{first_idx:04d}-{last_idx:04d}.txt"
            target = out_dir / fname
            body = sep.join(_chapter_to_plain_block(c, strip_images=strip_images) for c in bucket)
            atomic_write_text(target, body + "\n")
            written.append(str(target))

    else:
        target = Path(output_path) if output_path else src.parent / f"{story_slug}.txt"
        if target.is_dir():
            target = target / f"{story_slug}.txt"
        header_lines = [story_meta["title"]]
        if story_meta.get("author"):
            header_lines.append(f"Author: {story_meta['author']}")
        header = "\n".join(header_lines)
        body = sep.join(_chapter_to_plain_block(c, strip_images=strip_images) for c in chapters)
        atomic_write_text(target, f"{header}\n\n{'=' * 40}\n\n{body}\n")
        written.append(str(target))

    return {
        "status": "ok",
        "format": "txt",
        "story_title": story_meta["title"],
        "chapters_exported": len(chapters),
        "files": written,
    }


# ── #8b: Xuất EPUB3 chuẩn bằng zipfile thuần Python ──────────────────────────

_EPUB_CSS = """body {
  font-family: Georgia, "Times New Roman", serif;
  line-height: 1.65;
  margin: 1em;
}
h1, h2, h3 {
  line-height: 1.3;
  margin-top: 1.2em;
  margin-bottom: 0.6em;
}
p {
  margin: 0.55em 0;
  text-indent: 1.2em;
}
blockquote {
  border-left: 3px solid #888;
  margin: 1em 0;
  padding: 0.2em 1em;
  font-style: italic;
}
hr {
  border: none;
  border-top: 1px solid #bbb;
  margin: 1.5em auto;
  width: 50%;
}
img {
  max-width: 100%;
  height: auto;
  display: block;
  margin: 1em auto;
}
table {
  border-collapse: collapse;
  width: 100%;
  margin: 1em 0;
}
th, td {
  border: 1px solid #999;
  padding: 0.4em 0.6em;
}
.cover-page {
  text-align: center;
  margin: 0;
  padding: 0;
}
.cover-page img {
  max-height: 95vh;
  max-width: 100%;
}
"""


def _render_inline_xhtml(text: str, image_map: dict[str, str]) -> str:
    """Chuyển cú pháp Markdown inline (ảnh, link, bold, italic, code) sang XHTML an toàn."""
    tokens: list[str] = []

    def _stash(raw_html: str) -> str:
        idx = len(tokens)
        tokens.append(raw_html)
        return f"\x00TOK{idx}\x00"

    def _img_sub(m: re.Match[str]) -> str:
        alt = html_lib.escape(m.group(1).strip(), quote=True)
        raw_src = m.group(2).strip().strip("<>")
        mapped = image_map.get(raw_src)
        if mapped:
            return _stash(f'<img src="{html_lib.escape(mapped, quote=True)}" alt="{alt}"/>')
        if alt:
            return _stash(f"<em>[Image: {alt}]</em>")
        return ""

    def _link_sub(m: re.Match[str]) -> str:
        label = html_lib.escape(m.group(1).strip())
        href = html_lib.escape(m.group(2).strip().strip("<>"), quote=True)
        if href.startswith(("http://", "https://")):
            return _stash(f'<a href="{href}">{label}</a>')
        return _stash(label)

    def _code_sub(m: re.Match[str]) -> str:
        return _stash(f"<code>{html_lib.escape(m.group(1))}</code>")

    s = _IMG_MD_RE.sub(_img_sub, text)
    s = _LINK_MD_RE.sub(_link_sub, s)
    s = _INLINE_CODE_RE.sub(_code_sub, s)
    s = html_lib.escape(s)
    s = _BOLD_STAR_RE.sub(r"<strong>\1</strong>", s)
    s = _BOLD_UND_RE.sub(r"<strong>\1</strong>", s)
    s = _ITAL_STAR_RE.sub(r"<em>\1</em>", s)
    s = _ITAL_UND_RE.sub(r"<em>\1</em>", s)

    for idx, val in enumerate(tokens):
        s = s.replace(f"\x00TOK{idx}\x00", val)
    return s


def _markdown_to_xhtml(body_md: str, image_map: dict[str, str]) -> str:
    """Chuyển thân bài Markdown sang chuỗi phần tử XHTML5 well-formed."""
    cleaned = _DIV_CENTER_OPEN_RE.sub("", body_md or "")
    cleaned = _DIV_CLOSE_RE.sub("", cleaned)

    lines = cleaned.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        raw_line = lines[i]
        stripped = raw_line.strip()

        if not stripped:
            i += 1
            continue

        # HR divider
        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", stripped):
            out.append("<hr/>")
            i += 1
            continue

        # Heading (#..######)
        hm = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if hm:
            lvl = min(6, max(2, len(hm.group(1)) + 1))
            out.append(f"<h{lvl}>{_render_inline_xhtml(hm.group(2).strip(), image_map)}</h{lvl}>")
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            bq_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                bq_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            inner = "<br/>".join(_render_inline_xhtml(ln, image_map) for ln in bq_lines if ln.strip())
            if inner:
                out.append(f"<blockquote><p>{inner}</p></blockquote>")
            continue

        # Markdown table
        if stripped.startswith("|") and stripped.endswith("|"):
            tbl_lines: list[str] = []
            while i < n and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            rows_html: list[str] = []
            for r_idx, row in enumerate(tbl_lines):
                cells = [c.strip() for c in row.strip("|").split("|")]
                if all(re.match(r"^:?-{2,}:?$", c) for c in cells if c):
                    continue
                tag = "th" if r_idx == 0 else "td"
                cells_html = "".join(f"<{tag}>{_render_inline_xhtml(c, image_map)}</{tag}>" for c in cells)
                rows_html.append(f"<tr>{cells_html}</tr>")
            if rows_html:
                out.append("<table>" + "".join(rows_html) + "</table>")
            continue

        # Bullet list
        if re.match(r"^[-*+]\s+", stripped):
            li_items: list[str] = []
            while i < n and re.match(r"^[-*+]\s+", lines[i].strip()):
                item_txt = re.sub(r"^[-*+]\s+", "", lines[i].strip())
                li_items.append(f"<li>{_render_inline_xhtml(item_txt, image_map)}</li>")
                i += 1
            out.append("<ul>" + "".join(li_items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            li_items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_txt = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                li_items.append(f"<li>{_render_inline_xhtml(item_txt, image_map)}</li>")
                i += 1
            out.append("<ol>" + "".join(li_items) + "</ol>")
            continue

        # Standalone image paragraph
        if _IMG_MD_RE.fullmatch(stripped):
            rendered = _render_inline_xhtml(stripped, image_map)
            if rendered:
                out.append(f"<p>{rendered}</p>")
            i += 1
            continue

        # Regular paragraph (gom các dòng liền kề cho đến dòng trống/khối mới)
        para_lines: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if not cur or cur.startswith(("#", ">", "|")) or re.match(r"^(?:-{3,}|\*{3,}|_{3,}|[-*+]\s+|\d+\.\s+)", cur):
                break
            para_lines.append(cur)
            i += 1
        joined = "<br/>".join(_render_inline_xhtml(ln, image_map) for ln in para_lines)
        if joined:
            out.append(f"<p>{joined}</p>")

    return "\n".join(out)


def _guess_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MEDIA_TYPES:
        return _MEDIA_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _build_xhtml_doc(title: str, body_html: str, *, lang: str = "en", body_class: str = "") -> str:
    esc_title = html_lib.escape(title)
    esc_lang = html_lib.escape(lang or "en", quote=True)
    cls_attr = f' class="{body_class}"' if body_class else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{esc_lang}" lang="{esc_lang}">\n'
        "<head>\n"
        f"  <title>{esc_title}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        f"<body{cls_attr}>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )


def export_epub(
    source_dir: str | Path,
    *,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Đóng gói thư mục truyện thành file EPUB3 chuẩn kèm bìa, ảnh local và mục lục Volume."""
    src = Path(source_dir)
    story_meta, chapters = load_story_chapters(src)
    if not chapters:
        return {
            "status": "empty",
            "message": f"Không tìm thấy file chương nào trong {src}.",
            "output_file": None,
            "chapters_exported": 0,
        }

    title = str(story_meta["title"])
    author = str(story_meta.get("author") or "Unknown")
    lang = str(story_meta.get("language") or "en")
    story_slug = slugify_filename(title, max_len=80)

    target = Path(output_path) if output_path else src.parent / f"{story_slug}.epub"
    if target.is_dir():
        target = target / f"{story_slug}.epub"
    target.parent.mkdir(parents=True, exist_ok=True)

    # Thu thập ảnh bìa + ảnh local trong chương
    image_map: dict[str, str] = {}  # raw_ref -> epub href (images/...)
    embedded_images: list[tuple[str, str, Path, str, bool]] = []  # (id, href, abs_path, mime, is_cover)
    seen_abs: dict[Path, str] = {}

    cover_href: str | None = None
    cover_rel = story_meta.get("cover_path")
    if cover_rel:
        cover_abs = (src / str(cover_rel)).resolve()
        if cover_abs.is_file():
            cover_href = f"images/{cover_abs.name}"
            seen_abs[cover_abs] = cover_href
            embedded_images.append(("cover-image", cover_href, cover_abs, _guess_media_type(cover_abs), True))

    img_counter = 0
    for ch in chapters:
        for match in _IMG_MD_RE.finditer(ch.body_markdown or ""):
            raw_ref = match.group(2).strip().strip("<>")
            if not raw_ref or raw_ref.startswith(("http://", "https://", "data:")):
                continue
            cand = (src / raw_ref).resolve()
            if not cand.is_file():
                continue
            if cand in seen_abs:
                image_map[raw_ref] = seen_abs[cand]
                continue
            img_counter += 1
            href = f"images/{cand.name}"
            seen_abs[cand] = href
            image_map[raw_ref] = href
            embedded_images.append((f"img-{img_counter}", href, cand, _guess_media_type(cand), False))

    # Tạo XHTML từng chương
    chapter_entries: list[tuple[str, str, str, str | None, str]] = []  # (id, href, title, volume, xhtml)
    for idx, ch in enumerate(chapters, start=1):
        cid = f"ch-{idx:04d}"
        href = f"ch_{idx:04d}.xhtml"
        ch_title = (ch.title or f"Chapter {ch.index}").strip()
        vol = str(ch.metadata.get("volume") or "").strip() or None
        body_inner = f"<h1>{html_lib.escape(ch_title)}</h1>\n" + _markdown_to_xhtml(ch.body_markdown, image_map)
        xhtml = _build_xhtml_doc(ch_title, body_inner, lang=lang)
        chapter_entries.append((cid, href, ch_title, vol, xhtml))

    # Tạo nav.xhtml (EPUB3 TOC — gom Volume nếu có)
    has_volumes = any(vol for _, _, _, vol, _ in chapter_entries)
    nav_items: list[str] = []
    if not has_volumes:
        for _, href, ch_title, _, _ in chapter_entries:
            nav_items.append(f'      <li><a href="{href}">{html_lib.escape(ch_title)}</a></li>')
    else:
        vol_groups: list[tuple[str, list[tuple[str, str]]]] = []
        cur_v: str | None = None
        cur_list: list[tuple[str, str]] = []
        for _, href, ch_title, vol, _ in chapter_entries:
            v_label = vol or "Other"
            if v_label != cur_v:
                if cur_list and cur_v is not None:
                    vol_groups.append((cur_v, cur_list))
                cur_v = v_label
                cur_list = [(href, ch_title)]
            else:
                cur_list.append((href, ch_title))
        if cur_list and cur_v is not None:
            vol_groups.append((cur_v, cur_list))

        for v_label, items in vol_groups:
            first_href = items[0][0]
            sub = "\n".join(
                f'          <li><a href="{h}">{html_lib.escape(t)}</a></li>'
                for h, t in items
            )
            nav_items.append(
                f'      <li><a href="{first_href}">{html_lib.escape(v_label)}</a>\n'
                f"        <ol>\n{sub}\n        </ol>\n      </li>"
            )

    nav_body = (
        '<nav epub:type="toc" id="toc">\n'
        "  <h1>Table of Contents</h1>\n"
        "  <ol>\n" + "\n".join(nav_items) + "\n  </ol>\n"
        "</nav>"
    )
    nav_xhtml = _build_xhtml_doc(f"{title} — Table of Contents", nav_body, lang=lang)

    # Tạo toc.ncx (tương thích ngược EPUB2/Kindle)
    book_uid = "urn:gogetnovel:" + hashlib.sha1(f"{title}:{author}".encode()).hexdigest()[:16]
    ncx_points = "\n".join(
        f'    <navPoint id="np-{i}" playOrder="{i}">'
        f"<navLabel><text>{html_lib.escape(ch_title)}</text></navLabel>"
        f'<content src="{href}"/></navPoint>'
        for i, (_, href, ch_title, _, _) in enumerate(chapter_entries, start=1)
    )
    toc_ncx = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{book_uid}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{html_lib.escape(title)}</text></docTitle>\n"
        f"  <navMap>\n{ncx_points}\n  </navMap>\n"
        "</ncx>\n"
    )

    # Tạo content.opf
    modified_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest_lines = [
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '    <item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine_lines: list[str] = []

    if cover_href:
        manifest_lines.append('    <item id="cover-page" href="cover.xhtml" media-type="application/xhtml+xml"/>')
        spine_lines.append('    <itemref idref="cover-page"/>')

    for cid, href, _, _, _ in chapter_entries:
        manifest_lines.append(f'    <item id="{cid}" href="{href}" media-type="application/xhtml+xml"/>')
        spine_lines.append(f'    <itemref idref="{cid}"/>')

    for img_id, href, _, mime, is_cover in embedded_images:
        prop = ' properties="cover-image"' if is_cover else ""
        manifest_lines.append(f'    <item id="{img_id}" href="{href}" media-type="{mime}"{prop}/>')

    cover_meta = '    <meta name="cover" content="cover-image"/>\n' if cover_href else ""
    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="bookid">{book_uid}</dc:identifier>\n'
        f"    <dc:title>{html_lib.escape(title)}</dc:title>\n"
        f"    <dc:creator>{html_lib.escape(author)}</dc:creator>\n"
        f"    <dc:language>{html_lib.escape(lang)}</dc:language>\n"
        f'    <meta property="dcterms:modified">{modified_iso}</meta>\n'
        f"{cover_meta}"
        "  </metadata>\n"
        "  <manifest>\n" + "\n".join(manifest_lines) + "\n  </manifest>\n"
        '  <spine toc="ncx">\n' + "\n".join(spine_lines) + "\n  </spine>\n"
        "</package>\n"
    )

    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    # Ghi atomic file .epub (.tmp -> os.replace)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # Chuẩn EPUB: mimetype PHẢI là entry đầu tiên và KHÔNG nén (ZIP_STORED)
            zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", container_xml)
            zf.writestr("OEBPS/content.opf", content_opf)
            zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
            zf.writestr("OEBPS/toc.ncx", toc_ncx)
            zf.writestr("OEBPS/style.css", _EPUB_CSS)

            if cover_href:
                cover_body = f'<div class="cover-page"><img src="{html_lib.escape(cover_href, quote=True)}" alt="Cover"/></div>'
                zf.writestr("OEBPS/cover.xhtml", _build_xhtml_doc(title, cover_body, lang=lang, body_class="cover-page"))

            for _, href, _, _, xhtml in chapter_entries:
                zf.writestr(f"OEBPS/{href}", xhtml)

            for _, href, abs_path, _, _ in embedded_images:
                zf.write(abs_path, f"OEBPS/{href}")

        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    return {
        "status": "ok",
        "format": "epub",
        "story_title": title,
        "output_file": str(target),
        "chapters_exported": len(chapter_entries),
        "images_embedded": len(embedded_images),
        "has_cover": cover_href is not None,
    }


__all__ = [
    "convert_story",
    "export_epub",
    "export_txt",
    "load_story_chapters",
]
