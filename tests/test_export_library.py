"""tests/test_export_library.py — Kiểm thử 100% offline cho Nhóm 3: convert, export (EPUB3/TXT) và 0000_Library.md."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from gogetnovel.cli import main, normalize_argv
from gogetnovel.settings import Settings, set_settings
from gogetnovel.writers import (
    LIBRARY_FILENAME,
    build_library_index,
    convert_story,
    export_epub,
    export_txt,
    inject_nav_and_index,
)


def _setup_settings(tmp_path: Path) -> Settings:
    cfg = Settings()
    cfg.paths.data_dir = str(tmp_path / "data")
    cfg.paths.probe_dir = str(tmp_path / "data" / "probe")
    cfg.paths.output_dir = str(tmp_path / "vault")
    cfg.output.dir = str(tmp_path / "vault")
    cfg.paths.progress_dir = str(tmp_path / "progress")
    cfg.paths.links_file = str(tmp_path / "links.md")
    cfg.paths.issues_file = str(tmp_path / "issues.md")
    set_settings(cfg)
    return cfg


def _create_sample_obsidian_novel(
    novel_dir: Path,
    *,
    title: str = "Starlight & Shadows",
    author: str = "Elena Vance",
    language: str = "en",
    with_cover: bool = True,
) -> Path:
    """Tạo thư mục truyện Obsidian mẫu gồm 3 chương, 2 Volume, ảnh bìa + ảnh minh họa + bảng + blockquote."""
    novel_dir.mkdir(parents=True, exist_ok=True)
    img_dir = novel_dir / "images"
    img_dir.mkdir(exist_ok=True)
    if with_cover:
        (img_dir / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\nfake_cover_data")
    (img_dir / "ch_0001_0.jpg").write_bytes(b"\xff\xd8\xff\xe0fake_jpg_data")

    (novel_dir / "0001_Dawn.md").write_text(
        "---\n"
        "title: 'Chapter 1: Dawn & Rise'\n"
        "chapter_index: 1\n"
        f"story_name: {title!r}\n"
        f"author: {author!r}\n"
        f"language: {language!r}\n"
        "volume: 'Volume 1: Awakening'\n"
        "source_url: https://novel.example/book/1/ch1\n"
        "---\n\n"
        " The **first** light broke over the *silent* peaks.\n\n"
        "> System Notice: Level Up <1 -> 2>!\n\n"
        "| Stat | Value |\n"
        "| --- | --- |\n"
        "| HP | 100 |\n\n"
        "![Mountain art](images/ch_0001_0.jpg)\n",
        encoding="utf-8",
    )
    (novel_dir / "0002_Midday.md").write_text(
        "---\n"
        "title: 'Chapter 2: Midday'\n"
        "chapter_index: 2\n"
        f"story_name: {title!r}\n"
        f"author: {author!r}\n"
        f"language: {language!r}\n"
        "volume: 'Volume 1: Awakening'\n"
        "---\n\n"
        " A fierce storm gathered above the valley.\n\n"
        "---\n\n"
        "- Sword\n"
        "- Shield\n",
        encoding="utf-8",
    )
    (novel_dir / "0003_Dusk.md").write_text(
        "---\n"
        "title: 'Chapter 3: Dusk'\n"
        "chapter_index: 3\n"
        f"story_name: {title!r}\n"
        f"author: {author!r}\n"
        f"language: {language!r}\n"
        "volume: 'Volume 2: Horizon'\n"
        "---\n\n"
        " Beyond the gate waited a brand new world.\n",
        encoding="utf-8",
    )

    inject_nav_and_index(
        novel_dir,
        title,
        metadata={"author": author, "language": language, "status": "completed", "source_url": "https://novel.example/book/1"},
    )
    return novel_dir


def test_normalize_argv_recognizes_export_convert_library() -> None:
    assert normalize_argv(["convert", "Book", "--to", "raw"]) == ["convert", "Book", "--to", "raw"]
    assert normalize_argv(["export", "Book", "--format", "epub"]) == ["export", "Book", "--format", "epub"]
    assert normalize_argv(["library"]) == ["library"]


@pytest.mark.asyncio
async def test_convert_story_offline_to_translate_and_raw(tmp_path: Path) -> None:
    """convert_story chuyển thư mục Obsidian sang translate và raw sạch frontmatter/nav/em-space."""
    src = _create_sample_obsidian_novel(tmp_path / "Starlight")

    res_tr = await convert_story(src, target_mode="translate")
    assert res_tr["status"] == "ok"
    assert res_tr["chapters_converted"] == 3
    tr_dir = Path(res_tr["output_dir"])
    assert tr_dir.name == "Starlight_translate"

    ch1_tr = (tr_dir / "0001.txt").read_text(encoding="utf-8")
    assert ch1_tr.startswith("Chapter 1: Dawn & Rise\n\n")
    assert " " not in ch1_tr
    assert "<!-- nav-bottom -->" not in ch1_tr
    assert "chapter_index:" not in ch1_tr
    assert "The first light broke over the silent peaks." in ch1_tr
    assert "[IMAGE: Mountain art]" in ch1_tr

    raw_dir = tmp_path / "custom_raw"
    res_raw = await convert_story(src, target_mode="raw", output_dir=raw_dir)
    assert res_raw["status"] == "ok"
    ch1_raw = (raw_dir / "0001.txt").read_text(encoding="utf-8")
    assert "[IMAGE:" not in ch1_raw
    assert "Mountain art" not in ch1_raw


def test_export_txt_single_chunk_and_by_volume(tmp_path: Path) -> None:
    """export_txt hỗ trợ gộp 1 file, chia --chunk và chia --by-volume."""
    src = _create_sample_obsidian_novel(tmp_path / "Starlight")

    # 1. Single merged file
    single = export_txt(src)
    assert single["status"] == "ok"
    assert len(single["files"]) == 1
    merged_text = Path(single["files"][0]).read_text(encoding="utf-8")
    assert "Starlight & Shadows" in merged_text
    assert "Author: Elena Vance" in merged_text
    assert "Chapter 1: Dawn & Rise" in merged_text
    assert "Chapter 3: Dusk" in merged_text
    assert "[IMAGE: Mountain art]" in merged_text

    # 2. Chunk size = 2 -> 2 file (0001-0002, 0003-0003)
    chunk_dir = tmp_path / "chunks"
    chunked = export_txt(src, output_path=chunk_dir, chunk_size=2, strip_images=True)
    assert len(chunked["files"]) == 2
    assert Path(chunked["files"][0]).name.endswith("_0001-0002.txt")
    assert Path(chunked["files"][1]).name.endswith("_0003-0003.txt")
    assert "[IMAGE:" not in Path(chunked["files"][0]).read_text(encoding="utf-8")

    # 3. By volume -> 2 file (Volume 1, Volume 2)
    vol_dir = tmp_path / "by_vol"
    by_vol = export_txt(src, output_path=vol_dir, by_volume=True)
    assert len(by_vol["files"]) == 2
    assert "Volume_1" in Path(by_vol["files"][0]).name
    assert "Volume_2" in Path(by_vol["files"][1]).name
    assert "Chapter 2: Midday" in Path(by_vol["files"][0]).read_text(encoding="utf-8")
    assert "Chapter 3: Dusk" in Path(by_vol["files"][1]).read_text(encoding="utf-8")


def test_export_epub_valid_structure_xml_images_and_volumes(tmp_path: Path) -> None:
    """export_epub sinh file EPUB3 chuẩn: mimetype không nén đầu tiên, XML hợp lệ, có bìa, ảnh & Volume TOC."""
    src = _create_sample_obsidian_novel(tmp_path / "Starlight")
    epub_path = tmp_path / "out" / "starlight.epub"

    res = export_epub(src, output_path=epub_path)
    assert res["status"] == "ok"
    assert res["chapters_exported"] == 3
    assert res["has_cover"] is True
    assert res["images_embedded"] == 2
    assert epub_path.is_file()

    with zipfile.ZipFile(epub_path, "r") as zf:
        infos = zf.infolist()
        # Chuẩn EPUB: mimetype là entry đầu tiên và không nén
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"

        names = set(zf.namelist())
        for req in (
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/toc.ncx",
            "OEBPS/style.css",
            "OEBPS/cover.xhtml",
            "OEBPS/ch_0001.xhtml",
            "OEBPS/ch_0002.xhtml",
            "OEBPS/ch_0003.xhtml",
            "OEBPS/images/cover.png",
            "OEBPS/images/ch_0001_0.jpg",
        ):
            assert req in names, f"Thiếu {req} trong EPUB"

        # Kiểm tra mọi file XML/XHTML đều well-formed
        for name in names:
            if name.endswith((".xml", ".opf", ".ncx", ".xhtml")):
                ET.fromstring(zf.read(name))

        nav_text = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "Volume 1: Awakening" in nav_text
        assert "Volume 2: Horizon" in nav_text

        ch1_xhtml = zf.read("OEBPS/ch_0001.xhtml").decode("utf-8")
        assert "<strong>first</strong>" in ch1_xhtml
        assert "<em>silent</em>" in ch1_xhtml
        assert "<table>" in ch1_xhtml
        assert "<blockquote>" in ch1_xhtml
        assert '<img src="images/ch_0001_0.jpg"' in ch1_xhtml


def test_build_library_index_and_idempotency(tmp_path: Path) -> None:
    """build_library_index tạo 0000_Library.md tổng hợp nhiều truyện, bỏ qua .obsidian và idempotent."""
    vault = tmp_path / "Vault" / "Novels"
    (vault / ".obsidian").mkdir(parents=True)
    _create_sample_obsidian_novel(vault / "Starlight_Shadows", title="Starlight & Shadows", author="Elena Vance")
    _create_sample_obsidian_novel(
        vault / "Dragon_Chronicle",
        title="Dragon Chronicle",
        author="Minh Nguyen",
        language="vi",
        with_cover=False,
    )

    count, updated = build_library_index(vault)
    assert count == 2
    assert updated is True

    lib_file = vault / LIBRARY_FILENAME
    assert lib_file.is_file()
    text = lib_file.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "type: novel-library" in text
    assert "novels: 2" in text
    assert "total_chapters: 6" in text
    assert "[Dragon Chronicle](<Dragon_Chronicle/0000_Index.md>)" in text
    assert "[Starlight & Shadows](<Starlight_Shadows/0000_Index.md>)" in text
    assert "Elena Vance" in text
    assert "Minh Nguyen" in text
    assert ".obsidian" not in text

    # Idempotent
    assert build_library_index(vault) == (2, False)


def test_cli_convert_export_library_zero_network(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Kiểm tra CLI `convert`, `export` (epub/txt) và `library` chạy 100% offline."""
    cfg = _setup_settings(tmp_path)
    vault = Path(cfg.paths.output_dir)
    book_dir = _create_sample_obsidian_novel(vault / "My_Book", title="My Book")

    with patch("gogetnovel.cli.DomainSessionPool", side_effect=AssertionError("offline command must not init pool")):
        # 1. convert --to translate --json
        rc_conv = main(["convert", str(book_dir), "--to", "translate", "--json"])
        assert rc_conv == 0
        conv_out = json.loads(capsys.readouterr().out)
        assert conv_out["chapters_converted"] == 3

        # 2. export --format epub --json
        epub_target = tmp_path / "book.epub"
        rc_epub = main(["export", str(book_dir), "--format", "epub", "-o", str(epub_target), "--json"])
        assert rc_epub == 0
        epub_out = json.loads(capsys.readouterr().out)
        assert epub_out["chapters_exported"] == 3
        assert epub_target.is_file()

        # 3. export --format txt --chunk & --by-volume cùng lúc -> lỗi 1
        rc_bad = main(["export", str(book_dir), "--format", "txt", "--chunk", "2", "--by-volume"])
        assert rc_bad == 1
        capsys.readouterr()

        # 4. library --json
        rc_lib = main(["library", "--json"])
        assert rc_lib == 0
        lib_out = json.loads(capsys.readouterr().out)
        assert lib_out["novels_count"] == 1
        assert Path(lib_out["library_file"]).is_file()
