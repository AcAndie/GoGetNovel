"""
tests/test_golden_web.py — Kiểm tra pipeline trích xuất (prepare_soup, extract_content,
extract_title, cleaner, find_next_url) của gogetnovel so với golden baselines v1 (fixtures_local/web).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import (
    assert_json_extract_match,
)
from gogetnovel.extract.content import extract_content
from gogetnovel.extract.nav import find_next_url
from gogetnovel.extract.title import extract_title
from gogetnovel.html.cleaner import (
    clean_extracted_content,
    strip_duplicate_title_header,
    strip_nav_edges,
)
from gogetnovel.html.filter import prepare_soup

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_LOCAL_ROOT = PROJECT_ROOT / "tests" / "fixtures_local"
GOLDEN_LOCAL_ROOT = PROJECT_ROOT / "tests" / "golden_local"

_LEGACY_SITE_NOISE_SELECTORS: dict[str, list[str]] = {
    "royalroad.com": [
        ".author-note-portlet",
        ".portlet.blog-post",
    ],
    "webnovel.com": [
        ".cha-hd",
        ".cha-header",
        ".cha-foot",
        ".cha-page-ft",
        ".cha-info",
        ".cha-bts",
        ".cha-loader",
        ".cha-modal",
        ".j_bottom_comment_area",
        ".j_bottom_comments",
        ".j_bottom",
        ".j_chapter_end",
        ".j_power_rank_wrap",
        ".j_trigger_power_modal",
        ".j_unlock_batch_modal",
        ".j_unlock_batch_gear_wrap",
        ".para-comment",
        ".para-comment_num",
        ".j_para_comment_count",
        ".j_open_para_comment",
        ".g_ad",
        "anno > sup",
    ],
}


def _legacy_fixture_profile(domain: str, raw_profile: dict[str, Any]) -> dict[str, Any]:
    """Chuyển đổi profile trong meta.json sang dict cấu hình kèm noise selector riêng của từng site."""
    p = dict(raw_profile)
    p["profile_version"] = 3
    if "formatting_rules" not in p or not isinstance(p["formatting_rules"], dict):
        p["formatting_rules"] = {}

    canonical = domain.lower().removeprefix("www.")
    extra_noise = _LEGACY_SITE_NOISE_SELECTORS.get(canonical, [])
    existing_noise = list(p.get("remove_selectors") or [])
    p["remove_selectors"] = list(dict.fromkeys([*existing_noise, *extra_noise]))
    return p


def _get_web_stories() -> list[tuple[str, str]]:
    web_dir = FIXTURES_LOCAL_ROOT / "web"
    if not web_dir.exists():
        return []
    stories = []
    for domain_dir in sorted(web_dir.iterdir()):
        if not domain_dir.is_dir():
            continue
        for story_dir in sorted(domain_dir.iterdir()):
            if (story_dir / "meta.json").exists():
                stories.append((domain_dir.name, story_dir.name))
    return stories


_WEB_STORIES = _get_web_stories()


def _extract_web_record(html: str, url: str, profile: dict[str, Any] | None) -> dict[str, Any]:
    """Chạy tổ hợp các hàm trích xuất Core trên một trang HTML để đối chiếu golden."""
    p = profile or {}
    soup = prepare_soup(
        html,
        remove_selectors=list(p.get("remove_selectors") or []),
        content_selector=p.get("content_selector"),
        title_selector=p.get("title_selector"),
        next_selector=p.get("next_selector"),
    )
    raw_content, _, _, selector_used = extract_content(soup, url, profile)
    content_md: str | None = None
    if raw_content:
        cleaned = clean_extracted_content(raw_content)
        stripped = strip_nav_edges(cleaned)
        content_md = stripped if (stripped and len(stripped.strip()) >= 100) else cleaned

    title, _ = extract_title(soup, url, profile)
    if content_md and title:
        content_md = strip_duplicate_title_header(content_md, title)

    next_url, nav_method = find_next_url(soup, url, profile)
    return {
        "url": url,
        "title": title or "Unknown Title",
        "content": content_md or "",
        "next_url": next_url,
        "nav_method": nav_method if (next_url and nav_method != "none") else "",
        "selector_used": selector_used,
    }


@pytest.mark.skipif(not _WEB_STORIES, reason="Không tìm thấy tests/fixtures_local/web")
@pytest.mark.parametrize("domain, story", _WEB_STORIES)
def test_golden_web_extract(domain: str, story: str, update_golden: bool) -> None:
    """Chạy pipeline trích xuất trên toàn bộ fixtures web và so sánh với golden v1."""
    fixture_story_dir = FIXTURES_LOCAL_ROOT / "web" / domain / story
    golden_story_dir = GOLDEN_LOCAL_ROOT / "web" / domain / story

    assert fixture_story_dir.exists(), f"Thiếu fixture web: {fixture_story_dir}"
    if not update_golden:
        assert golden_story_dir.exists(), f"Thiếu golden web: {golden_story_dir}"

    with open(fixture_story_dir / "meta.json", encoding="utf-8") as f:
        meta: dict[str, Any] = json.load(f)

    raw_profile = meta.get("profile", {})
    profile_v3 = _legacy_fixture_profile(domain, raw_profile) if raw_profile else None
    chapters = meta.get("chapters", [])
    assert chapters, f"meta.json không có chapters: {fixture_story_dir}"

    for ch in chapters:
        file_name = ch["file"]
        html_path = fixture_story_dir / file_name
        golden_json_path = golden_story_dir / (Path(file_name).stem + ".json")

        assert html_path.exists(), f"Thiếu file HTML: {html_path}"
        if not update_golden:
            assert golden_json_path.exists(), f"Thiếu file golden JSON: {golden_json_path}"

        html = html_path.read_text(encoding="utf-8")
        url = ch["url"]

        actual_record = _extract_web_record(html, url, profile_v3)

        if update_golden:
            golden_json_path.parent.mkdir(parents=True, exist_ok=True)
            golden_json_path.write_text(
                json.dumps(actual_record, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            continue

        with open(golden_json_path, encoding="utf-8") as f:
            expected_record: dict[str, Any] = json.load(f)

        assert_json_extract_match(
            actual_record,
            expected_record,
            min_content_ratio=0.99,
            context=f"{domain}/{story}/{file_name}",
        )
