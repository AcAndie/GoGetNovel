# AGENTS.md — Hướng dẫn cho AI làm việc trên GoGetNovel

> **Đây là file hướng dẫn duy nhất của dự án.** Mọi AI (Antigravity, Claude Code, Codex, Cursor…) PHẢI đọc file này trước khi sửa code.

---

## 0. Behavioral Guidelines

Behavioral guidelines to reduce common LLM coding mistakes. Merge with project-specific instructions as needed.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

### 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

### 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

### 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

### 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.

---

## 1. Dự án là gì

| | |
|---|---|
| **Tên** | **GoGetNovel v3.0.0** — Công cụ cào & chuẩn hóa tiểu thuyết web theo mô hình **Skill + Chương trình** |
| **Owner** | Một người, dùng cá nhân. **Luôn giao tiếp bằng tiếng Việt**, ngắn gọn, dễ hiểu |
| **Nền tảng** | Windows 10/11 (chính), Python 3.11+, `asyncio` |
| **Triết lý** | **Không dùng LLM API key bên trong code Python.** Việc học site mới, sửa profile, soi preview do AI từ IDE/CLI đảm nhiệm qua `.agents/skills/gogetnovel/SKILL.md`. Vòng lặp cào hàng nghìn chương chạy bằng Python CLI thuần. |

**3 chế độ output (`--output-mode`):**
- `obsidian` (mặc định): `0042_Ten_Chuong.md` + YAML frontmatter, `0000_Index.md`, nav footer, tải ảnh về `images/`.
- `translate`: `0042.txt`, tiêu đề dòng 1, mỗi đoạn một dòng, ảnh thành `[IMAGE: alt]`.
- `raw`: `0042.txt` chỉ text, xóa ảnh.

**Dữ liệu người dùng (KHÔNG tự ý xóa/sửa khi không được phép):**
- `Vault/Novels/`, `Vault/_Scraper/links.md`, `Vault/_Scraper/issues.md`
- `data/site_profiles.json`, `data/ads_keywords.json`, `progress/`
- `config.toml` (gitignored)

---

## 2. Kiến trúc `src/gogetnovel/`

```text
.agents/skills/gogetnovel/
  SKILL.md                     # Runbook cho AI CLI/IDE: collect -> test -> save -> run
  references/profile-guide.md  # Schema SiteProfile v3 + quy tắc V1–V6 + bẫy thực tế
src/gogetnovel/
  __init__.py                  # __version__ = "3.0.0"
  __main__.py                  # python -m gogetnovel
  cli.py                       # Subcommands: collect, test, save, run, profiles, status
  settings.py                  # Settings: CLI > os.environ > config.toml > defaults (0 API key)
  log.py                       # Console logging + IssueReporter (newest on top)
  models.py                    # SiteProfile v3, PageClassification, StoryState, RunConfig, CleanedChapter, ImageRef
  storage.py                   # atomic_write_text/json, ProfileStore, ProgressStore
  net/                         # http.py (curl_cffi + CF detect), browser.py (PlaywrightPool)
  html/                        # filter.py (CSS hidden watermark), formatter.py, cleaner.py, ads.py (rule-based)
  extract/                     # content.py, title.py, nav.py, validate.py, page.py (hàm thuần)
  learn/                       # collect.py, skeleton.py, candidates.py, verify.py (V1–V6), test_runner.py
  web/                         # start.py (heuristic + Webnovel fast-path), session.py (guards), runner.py (ProfileMissingError)
  images/                      # stage.py, web.py, base.py
  writers/                     # obsidian.py, translation.py, raw.py, nav_injector.py, factory.py
```

---

## 3. Quy tắc làm việc bắt buộc

### 3.1 Luôn luôn
- Giao tiếp tiếng Việt, ngắn gọn, kèm link `file://`.
- `from __future__ import annotations`, type hints đầy đủ (`X | None`), `encoding="utf-8"` khi đọc/ghi file.
- Ghi file quan trọng bằng `atomic_write_text` / `atomic_write_json`.
- I/O mạng dùng `async/await`; parse HTML nặng (BeautifulSoup) qua `asyncio.to_thread` trong vòng lặp async.
- Dùng `logging` (không dùng `print` ngoài `cli.py`).

### 3.2 Không bao giờ
- Thêm lại SDK AI (`google-genai`, `openai`, `anthropic`...) hay đọc API key vào runtime `src/gogetnovel/`.
- Nuốt `asyncio.CancelledError` (`except asyncio.CancelledError: raise` trước `except Exception`).
- Gọi mạng thật trong `pytest` (toàn bộ test phải chạy offline 100%).
- Tự ý xóa/sửa `Vault/`, `config.toml`, hoặc cập nhật golden test mà không hỏi user.

### 3.3 Kiểm tra sau mỗi thay đổi
```powershell
python -m pytest -q
python -m ruff check src tests
```

---

## 4. Các bất biến kỹ thuật cần bảo vệ

1. **Guards vòng lặp cào (`web/session.py`):** `MAX_EMPTY_STREAK=5`, `MAX_CONSECUTIVE_ERRORS=5`, `MAX_CONSECUTIVE_TIMEOUTS=3`, chặn `slug_increment` khi URL có chapter ID riêng (RoyalRoad) hoặc khi trùng fingerprint, `Story-ID guard`, `Index page guard`, HTTP 429 không coi là hết truyện, chỉ ghi fingerprint/tăng `chapter_count` **sau khi** ghi file thành công.
2. **HTML & CSS (`html/filter.py`):** Luôn quét `<style>` tìm selector ẩn (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, `speak:never`) để xóa phần tử watermark trước khi bỏ thẻ `<style>`; bảo vệ tổ tiên selector (NAV-PROTECT); không xóa `<p>` theo class ngẫu nhiên.
3. **AdsFilter (`html/ads.py`):** Ngưỡng tự động `max(10, ceil(0.03 * total_chapters))`; không tự xóa dòng thoại/chuyển cảnh ngắn (`is_likely_dialogue_or_scene_break`) trừ khi có dấu hiệu URL/watermark.
4. **Hàm thuần (`extract/page.py`):** `process_page()` không được gọi mạng, không ghi file, không side effect.
5. **Ctrl+C trên Windows:** Lưu tiến độ trong `asyncio.shield`, đóng pool có timeout, lọc lỗi pipe/transport khi thoát, tự heal `0000_Index.md` khi khởi động lại.
