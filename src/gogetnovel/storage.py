"""storage.py — Lưu trữ nguyên tử và quản lý ProgressStore cho GoGetNovel v3.

Quy tắc:
  - Ghi file quan trọng (progress, chapter) bằng atomic write: ghi .tmp -> os.replace.
  - Khi bị cancel (CancelledError) hoặc gặp lỗi: tự động xóa file .tmp để không để lại rác.
  - ProgressStore: lưu trữ tiến độ mỗi truyện theo cấu trúc:
        progress/<story_key>/state.json (StoryState nhỏ gọn)
        progress/<story_key>/seen.jsonl (append-only các chương đã cào)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gogetnovel.models import StoryState
from gogetnovel.settings import get_settings

logger = logging.getLogger(__name__)


# ── Story Key & Output Dir Helpers ────────────────────────────────────────────

def default_story_output_dir(url: str, base_output_dir: Path | str | None = None) -> str:
    """Tạo đường dẫn thư mục output mặc định từ URL theo chuẩn v1 (<base>/<domain>_<slug>)."""
    base = str(base_output_dir) if base_output_dir is not None else get_settings().paths.output_dir
    p = urlparse(url)
    domain = p.netloc.lower().replace("www.", "").replace(".", "_").replace(":", "_")
    parts = [seg for seg in p.path.strip("/").split("/") if seg][:2]
    slug = "_".join(parts) if parts else "unknown"
    return os.path.join(base, f"{domain}_{slug}")


def make_story_key(url: str, base_output_dir: Path | str | None = None) -> str:
    """Sinh story_key duy nhất dạng <domain>_<slug>_<hash> tương thích ngược 100% với v1."""
    out_dir = default_story_output_dir(url, base_output_dir)
    p = urlparse(url)
    domain = p.netloc.lower().replace(".", "_").replace(":", "_")
    dir_hash = hashlib.md5(out_dir.encode("utf-8")).hexdigest()[:8]
    base_slug = Path(out_dir).name
    return f"{domain}_{base_slug}_{dir_hash}"


def resolve_story_output_dir(
    state: StoryState,
    base_output_dir: Path | str | None = None,
) -> Path:
    """Xác định thư mục output cho truyện, ưu tiên giữ nguyên thư mục đã có để resume viết tiếp."""
    if state.output_dir_final:
        return Path(state.output_dir_final)

    base = str(base_output_dir) if base_output_dir is not None else get_settings().paths.output_dir
    if state.story_name_clean:
        from gogetnovel.writers.obsidian import slugify_filename

        story_slug = slugify_filename(state.story_name_clean, max_len=80)
        resolved = os.path.join(base, story_slug)
        state.output_dir_final = resolved
        return Path(resolved)

    return Path(default_story_output_dir(state.start_url, base))


# ── Atomic Write Helpers ──────────────────────────────────────────────────────

def atomic_write_text(path: Path | str, content: str) -> None:
    """Ghi nội dung text xuống disk bằng atomic write (.tmp -> os.replace).

    Nếu bị ngắt quãng hoặc có lỗi, file .tmp sẽ được dọn dẹp ngay lập tức.
    """
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")

    try:
        tmp_path.write_text(content, encoding="utf-8", newline="\n")
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(path: Path | str, data: Any, *, indent: int = 2) -> None:
    """Ghi dữ liệu JSON xuống disk bằng atomic write."""
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, text)


async def async_atomic_write_text(path: Path | str, content: str) -> None:
    """Phiên bản async của atomic_write_text (chạy qua to_thread)."""
    try:
        await asyncio.to_thread(atomic_write_text, path, content)
    except asyncio.CancelledError:
        # Đảm bảo dọn file .tmp nếu coroutine bị cancel giữa chừng
        tmp = Path(path).with_suffix(Path(path).suffix + ".tmp")
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


async def async_atomic_write_json(path: Path | str, data: Any, *, indent: int = 2) -> None:
    """Phiên bản async của atomic_write_json."""
    try:
        await asyncio.to_thread(atomic_write_json, path, data, indent=indent)
    except asyncio.CancelledError:
        tmp = Path(path).with_suffix(Path(path).suffix + ".tmp")
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


# ── ProgressStore (Khung kiến trúc mới v2) ────────────────────────────────────

class ProgressStore:
    """Lưu trữ tiến độ cào mỗi truyện: state.json + seen.jsonl (append-only).

    Cấu trúc:
        progress/<story_key>/state.json
        progress/<story_key>/seen.jsonl
    """

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = (
            Path(base_dir) if base_dir else Path(get_settings().paths.progress_dir)
        )
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, story_key: str) -> asyncio.Lock:
        if story_key not in self._locks:
            self._locks[story_key] = asyncio.Lock()
        return self._locks[story_key]

    def get_story_dir(self, story_key: str) -> Path:
        """Thư mục lưu trữ tiến độ của story_key."""
        return self.base_dir / story_key

    def get_state_path(self, story_key: str) -> Path:
        return self.get_story_dir(story_key) / "state.json"

    def get_seen_path(self, story_key: str) -> Path:
        return self.get_story_dir(story_key) / "seen.jsonl"

    async def load_state(self, story_key: str) -> StoryState | None:
        """Nạp StoryState từ progress/<story_key>/state.json."""
        async with self._get_lock(story_key):
            state_file = self.get_state_path(story_key)
            if not state_file.exists():
                return None
            try:
                text = await asyncio.to_thread(state_file.read_text, encoding="utf-8")
                data = json.loads(text)
                if isinstance(data, dict):
                    data.pop("all_visited_urls", None)
                    data.pop("fingerprints", None)
                return StoryState.model_validate(data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Không thể đọc state.json cho %s: %s", story_key, e)
                return None

    async def load_or_create(
        self,
        start_url: str,
        *,
        story_key: str | None = None,
        base_output_dir: Path | str | None = None,
    ) -> StoryState:
        """Nạp StoryState hiện có hoặc khởi tạo mới cho start_url."""
        key = story_key or make_story_key(start_url, base_output_dir)
        existing = await self.load_state(key)
        if existing is not None:
            if not existing.start_url:
                existing.start_url = start_url
            return existing
        return StoryState(story_key=key, start_url=start_url)

    async def save_state(self, state: StoryState) -> None:
        """Lưu StoryState nguyên tử xuống state.json (không bao giờ lưu danh sách URL/fingerprint)."""
        async with self._get_lock(state.story_key):
            state_file = self.get_state_path(state.story_key)
            state_file.parent.mkdir(parents=True, exist_ok=True)
            dumped = state.model_dump()
            dumped.pop("all_visited_urls", None)
            dumped.pop("fingerprints", None)
            await async_atomic_write_json(state_file, dumped)

    async def clear(self, story_key: str) -> None:
        """Xóa tiến độ của một story_key (dùng khi học lại hoặc reset truyện)."""
        async with self._get_lock(story_key):
            for path in (self.get_state_path(story_key), self.get_seen_path(story_key)):
                if path.exists():
                    try:
                        await asyncio.to_thread(path.unlink)
                    except OSError as e:
                        logger.warning("Không thể xóa %s: %s", path, e)

    async def remove_story(self, story_key: str) -> bool:
        """Xóa toàn bộ tiến độ và thư mục progress/<story_key>/."""
        await self.clear(story_key)
        story_dir = self.get_story_dir(story_key)
        if not story_dir.exists():
            return False
        try:
            await asyncio.to_thread(story_dir.rmdir)
        except OSError:
            pass
        return True

    async def list_states(self) -> list[StoryState]:
        """Liệt kê toàn bộ StoryState hiện có trong progress/, sắp xếp theo story_key."""
        if not self.base_dir.is_dir():
            return []

        entries = sorted(
            (e for e in self.base_dir.iterdir() if e.is_dir() and (e / "state.json").is_file()),
            key=lambda p: p.name,
        )
        states: list[StoryState] = []
        for entry in entries:
            st = await self.load_state(entry.name)
            if st is not None:
                states.append(st)
        return states

    async def find_states(self, query: str) -> list[StoryState]:
        """Tìm StoryState theo số thứ tự 1-based (từ `status`), story_key, URL hoặc chuỗi con tiêu đề."""
        q = (query or "").strip()
        if not q:
            return []

        all_states = await self.list_states()
        if not all_states:
            return []

        if q.isdigit():
            idx = int(q)
            if 1 <= idx <= len(all_states):
                return [all_states[idx - 1]]
            return []

        q_norm = q.rstrip("/").lower()
        # Ưu tiên khớp chính xác story_key hoặc start_url
        exact = [
            st
            for st in all_states
            if st.story_key.lower() == q_norm or (st.start_url or "").rstrip("/").lower() == q_norm
        ]
        if exact:
            return exact

        # Fallback: khớp chuỗi con không phân biệt hoa thường trên title / key / url / tên thư mục
        matches: list[StoryState] = []
        for st in all_states:
            haystacks = [
                st.story_key,
                st.start_url or "",
                st.story_title or "",
                st.story_name_clean or "",
                Path(st.output_dir_final).name if st.output_dir_final else "",
            ]
            if any(q_norm in h.lower() for h in haystacks if h):
                matches.append(st)
        return matches

    async def record_seen(
        self,
        story_key: str,
        url: str,
        fingerprint: str | None = None,
        chapter_num: int = 0,
    ) -> None:
        """Ghi nhận một URL/chương đã xử lý vào seen.jsonl (append-only)."""
        async with self._get_lock(story_key):
            seen_file = self.get_seen_path(story_key)
            seen_file.parent.mkdir(parents=True, exist_ok=True)

            record = {
                "url": url,
                "fp": fingerprint,
                "ch": chapter_num,
                "ts": datetime.now(UTC).isoformat(),
            }
            line = json.dumps(record, ensure_ascii=False) + "\n"

            def _append() -> None:
                with open(seen_file, "a", encoding="utf-8", newline="\n") as f:
                    f.write(line)

            await asyncio.to_thread(_append)

    async def load_seen(self, story_key: str) -> tuple[set[str], set[str]]:
        """Tải đồng thời tập hợp (seen_urls, seen_fingerprints) chỉ trong 1 lần đọc seen.jsonl."""
        seen_file = self.get_seen_path(story_key)
        if not seen_file.exists():
            return set(), set()

        def _read() -> tuple[set[str], set[str]]:
            urls: set[str] = set()
            fps: set[str] = set()
            try:
                with open(seen_file, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                            u = item.get("url")
                            if u:
                                urls.add(str(u))
                            fp = item.get("fp")
                            if fp:
                                fps.add(str(fp))
                        except json.JSONDecodeError:
                            pass
            except OSError as e:
                logger.warning("Lỗi khi đọc %s: %s", seen_file, e)
            return urls, fps

        return await asyncio.to_thread(_read)
