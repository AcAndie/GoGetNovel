from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from gogetnovel.models import StoryState
from gogetnovel.storage import (
    ProgressStore,
    async_atomic_write_json,
    async_atomic_write_text,
    atomic_write_json,
    atomic_write_text,
    default_story_output_dir,
    make_story_key,
    resolve_story_output_dir,
)

# ── Test Atomic Write ─────────────────────────────────────────────────────────

def test_atomic_write_sync(tmp_path: Path) -> None:
    """Kiểm tra ghi text và JSON đồng bộ bằng atomic write."""
    text_file = tmp_path / "hello.txt"
    atomic_write_text(text_file, "Xin chào thế giới")
    assert text_file.exists()
    assert text_file.read_text(encoding="utf-8").strip() == "Xin chào thế giới"

    json_file = tmp_path / "data.json"
    atomic_write_json(json_file, {"key": "giá trị", "number": 42})
    assert json_file.exists()
    loaded = json.loads(json_file.read_text(encoding="utf-8"))
    assert loaded["key"] == "giá trị"
    assert loaded["number"] == 42


def test_atomic_write_cleans_tmp_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Khi xảy ra lỗi trong lúc ghi, file .tmp phải được xóa sạch."""
    target_file = tmp_path / "corrupt.txt"
    tmp_file = target_file.with_suffix(target_file.suffix + ".tmp")

    def _mock_replace(src: Path, dst: Path) -> None:
        raise OSError("Mô phỏng lỗi khi replace")

    monkeypatch.setattr("os.replace", _mock_replace)

    with pytest.raises(OSError, match="Mô phỏng lỗi khi replace"):
        atomic_write_text(target_file, "Dữ liệu lỗi")

    assert not target_file.exists()
    assert not tmp_file.exists(), "File .tmp phải được dọn dẹp sau khi gặp lỗi"


async def test_async_atomic_write(tmp_path: Path) -> None:
    """Kiểm tra ghi text và JSON bất đồng bộ."""
    text_file = tmp_path / "async_hello.txt"
    await async_atomic_write_text(text_file, "Async content")
    assert text_file.read_text(encoding="utf-8").strip() == "Async content"

    json_file = tmp_path / "async_data.json"
    await async_atomic_write_json(json_file, {"async": True})
    loaded = json.loads(json_file.read_text(encoding="utf-8"))
    assert loaded["async"] is True


async def test_async_atomic_write_cleans_tmp_on_cancellation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Khi task async bị cancel giữa chừng, file .tmp phải được xóa và raise CancelledError."""
    target_file = tmp_path / "cancel_target.txt"
    tmp_file = target_file.with_suffix(target_file.suffix + ".tmp")

    def _slow_write(p: Path, c: str) -> None:
        # Tạo file .tmp rồi raise CancelledError giả lập ngắt task
        tmp_file.write_text("Dở dang...", encoding="utf-8")
        raise asyncio.CancelledError()

    monkeypatch.setattr("gogetnovel.storage.atomic_write_text", _slow_write)

    with pytest.raises(asyncio.CancelledError):
        await async_atomic_write_text(target_file, "Dữ liệu mới")

    assert not target_file.exists()
    assert not tmp_file.exists(), "File .tmp phải được dọn sạch khi bị CancelledError"


# ── Test ProgressStore ────────────────────────────────────────────────────────

async def test_progress_store_save_load_seen(tmp_path: Path) -> None:
    """Kiểm tra lưu StoryState và ghi seen.jsonl trong ProgressStore."""
    store = ProgressStore(base_dir=tmp_path)
    story_key = "test_story_novel"

    state = StoryState(
        story_key=story_key,
        start_url="https://site.com/ch/1",
        current_url="https://site.com/ch/5",
        chapter_count=5,
    )
    await store.save_state(state)

    loaded = await store.load_state(story_key)
    assert loaded is not None
    assert loaded.chapter_count == 5
    assert loaded.current_url == "https://site.com/ch/5"

    # Ghi nhận seen
    await store.record_seen(story_key, "https://site.com/ch/1", fingerprint="fp1", chapter_num=1)
    await store.record_seen(story_key, "https://site.com/ch/2", fingerprint="fp2", chapter_num=2)

    seen_urls, seen_fps = await store.load_seen(story_key)
    assert seen_urls == {"https://site.com/ch/1", "https://site.com/ch/2"}
    assert seen_fps == {"fp1", "fp2"}


async def test_progress_store_full_lifecycle(tmp_path: Path) -> None:
    """Kiểm tra make_story_key, state.json không lưu mảng URL, load_or_create, clear và resolve_story_output_dir."""
    progress_dir = tmp_path / "progress"
    store = ProgressStore(base_dir=progress_dir)

    # 1. make_story_key: URL index và URL chương của cùng 1 truyện phải sinh cùng story_key
    rr_index = "https://www.royalroad.com/fiction/55418/rock-falls-everyone-dies"
    rr_ch1 = "https://www.royalroad.com/fiction/55418/rock-falls-everyone-dies/chapter/1083016/chapter-1"
    assert make_story_key(rr_index, "Vault/Novels") == make_story_key(rr_ch1, "Vault/Novels")

    wn_index = "https://www.webnovel.com/book/30780541908206305"
    wn_ch1 = "https://www.webnovel.com/book/30780541908206305/82625129275771249"
    assert make_story_key(wn_index, "Vault/Novels") == make_story_key(wn_ch1, "Vault/Novels")

    # 2. Khởi tạo, lưu và nạp lại qua load_or_create
    state = await store.load_or_create(wn_index, base_output_dir="Vault/Novels")
    assert state.chapter_count == 0
    state.chapter_count = 2
    state.story_name_clean = "Zero Fate Against the World (New Version)"
    state.output_dir_final = "Vault/Novels\\Zero_Fate_Against_the_World_(New_Version)"
    await store.save_state(state)
    await store.record_seen(state.story_key, wn_ch1, fingerprint="12dab5c025c43a72", chapter_num=1)

    reloaded = await store.load_or_create(wn_index, base_output_dir="Vault/Novels")
    assert reloaded.chapter_count == 2
    assert reloaded.output_dir_final == "Vault/Novels\\Zero_Fate_Against_the_World_(New_Version)"

    # Giữ nguyên thư mục output đã có để resume viết tiếp đúng chỗ
    resolved_dir = resolve_story_output_dir(reloaded, base_output_dir="Vault/Novels")
    assert resolved_dir == Path("Vault/Novels\\Zero_Fate_Against_the_World_(New_Version)")

    # Kiểm tra state.json trên đĩa KHÔNG chứa all_visited_urls hay fingerprints
    raw_state_on_disk = json.loads(store.get_state_path(reloaded.story_key).read_text(encoding="utf-8"))
    assert "all_visited_urls" not in raw_state_on_disk
    assert "fingerprints" not in raw_state_on_disk

    # Kiểm tra load_seen trả về cả (urls, fps) trong 1 lần đọc
    urls, fps = await store.load_seen(reloaded.story_key)
    assert urls == {wn_ch1}
    assert fps == {"12dab5c025c43a72"}

    # 3. Kiểm tra clear() xóa sạch state.json và seen.jsonl
    await store.clear(reloaded.story_key)
    assert not store.get_state_path(reloaded.story_key).exists()
    assert not store.get_seen_path(reloaded.story_key).exists()

    # 4. Kiểm tra resolve_story_output_dir cho truyện mới chưa có output_dir_final
    fresh_state = await store.load_or_create("https://example.com/novel/my-story", base_output_dir="Vault/Novels")
    assert fresh_state.chapter_count == 0
    assert resolve_story_output_dir(fresh_state, "Vault/Novels") == Path(
        default_story_output_dir("https://example.com/novel/my-story", "Vault/Novels")
    )
    fresh_state.story_name_clean = "My Awesome Story: Rise!"
    named_dir = resolve_story_output_dir(fresh_state, "Vault/Novels")
    assert named_dir.name == "My_Awesome_Story_Rise!"
    assert fresh_state.output_dir_final is not None
