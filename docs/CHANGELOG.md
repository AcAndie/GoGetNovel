# Changelog

All notable changes to GoGetNovel (formerly Cào Text). Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versioning per [Semantic Versioning](https://semver.org/).

---

## [3.0.0] — 2026-12-02

Rebuilt GoGetNovel around the **Core Engine + Python `SiteAdapter` + Anti-Ban AI Skill** architecture with zero LLM API keys inside Python runtime.

### Added
- **Site Adapter Layer (`src/gogetnovel/sites/`)** — Introduced `Fetcher` protocol (`PoolFetcher`), `SiteAdapter`, `DeclarativeAdapter`, and auto-discovering `SiteRegistry` (`sites/<domain>.py`, supporting dotted filenames) along with `ChapterRef`, `BookInfo`, and `ChapterData` models.
- **Anti-Ban Safe-Probe & Verification (`src/gogetnovel/probe/`)** — Added `probe_site` (Cache-First `0` requests on hit, Curl-Before-Playwright sequential fetch, `concurrency=1`, `>= 3–6s` jitter delay + natural `Referer`, Fail-Fast on `403`/`429`/CF Turnstile/CAPTCHA, `<= 2KB` XHR JSON capture via `PlaywrightPool.fetch_with_xhr`) and `verify_adapter` (100% offline `C1`–`C5` contract verification + Obsidian preview rendering, optional single `--live` check, and `--freeze` offline test fixtures).
- **TOC-First Scraping & Range Controls (`web/session.py`, `cli.py`)** — Upgraded `ScrapeSession` to prioritize `fetch_toc()` with `--from`/`--to` chapter ranges, diff-based new chapter resume, and next-link fallback while preserving all 5 safety invariants.
- **New CLI & AI Skill** — Replaced legacy CLI commands with `probe`, `verify`, `run` (`--from`/`--to`), `sites`, and `status`; rewrote `.agents/skills/gogetnovel/` (`SKILL.md` and `references/adapter-guide.md`) around the Anti-Ban Safe-Probe protocol.

### Fixed
- **IssueReporter wiring & Obsidian metadata (`web/runner.py`, `web/session.py`)** — Instantiated per-story `IssueReporter` writing real scraping failures to `Vault/_Scraper/issues.md`, passed `story_name`/`author`/`language` into `CleanedChapter.metadata`, and updated default log headers from `Cào Text` to `GoGetNovel`.

### Removed
- Removed legacy JSON `SiteProfile` flow (`src/gogetnovel/learn/`, `SiteProfile`, `ProfileStore`, `LearningSettings`, `ProfileMissingError`, `apply_relearn`, `tests/test_learn_*.py`, and `.agents/skills/gogetnovel/references/profile-guide.md`).
- Separated site-specific noise selectors (FanFiction.net, RoyalRoad, Webnovel) out of global `KNOWN_NOISE_SELECTORS` in `html/filter.py` while keeping all universal CSS/visibility/obfuscation/NAV-PROTECT rules.

---

## [2.0.0] — 2026-11-18

Selective architectural rewrite into a clean, modular, 100% offline-tested package (`src/cao_text/`), eliminating ~15,000 lines of legacy v1 code while preserving all battle-tested domain heuristics and solving long-standing backlog issues.

### Added
- **Clean Package Architecture (`src/cao_text/`)** — Replaced `requirements.txt` with `pyproject.toml` (`pip install -e .[dev]`). Separated pure synchronous extraction (`extract/page.py::process_page`) from network (`net/`), AI (`ai/`), storage (`storage.py`), and CLI (`cli.py`).
- **New AI Layer (`cao_text/ai/`)** — `LLMProvider` protocol with Pydantic v2 structured output (`schemas.py`), `GeminiProvider` (multi-key round-robin pool, 60s rate-limit cooldown, token-bucket rate limiter with cancel rollback, automatic fallback from `gemini-3.8-flash` to `gemini-2.5-flash`), DOM skeleton compression (`skeleton.py`), and `FakeProvider` for 100% offline testing.
- **Code-Verified Site Learning (`cao_text/learn/`)** — Reduced learning phase from 8+ AI calls to **1–3 AI calls**: heuristic candidate discovery (`candidates.py`) → AI analysis → 6-rule deterministic verification `V1–V6` (`verify.py`) → targeted AI repair loop (up to 2 retries) → `SiteProfile` v3 persistence.
- **New Progress Store (`progress/<story_key>/`)** — Split progress into compact `state.json` and append-only `seen.jsonl` (`{url, fp, ch}`), eliminating $O(N^2)$ full-list rewrites on every chapter; automatic migration from v1 `.json` progress files with `.v1.json` backup.
- **Unified File Flow (`cao_text/files/flow.py`)** — Merged EPUB and TXT pipelines into `run_file_flow(spec)`, sharing `apply_image_stage`, `AdsFilter`, writer factory, and navigation injection.
- **Comprehensive Offline Test Suite (`tests/`)** — 285 unit, integration, and golden regression tests covering HTML filtering, extraction, learning, scrape session guards, EPUB/TXT flows, and CLI.

### Fixed
- **Large EPUB (>300 docs) token exhaustion & chapter bunching (§7.3)** — `files/epub_plan.py` prioritizes deterministic TOC + divider merging; when AI is needed, AI returns general rules (`EpubRulesOutput`: regex/keywords) instead of enumerating every document ID, verified against median chapter length (`<= 5x`). Successfully splits 1,600+ chapter EPUBs without bunching.
- **AdsFilter false-positive dialogue deletion on large novels (§7.3)** — Scaled auto-learn threshold dynamically to `max(10, ceil(0.03 * total_chapters))` and added `is_likely_dialogue_or_scene_break` guard to protect short dialogue lines (`"Hàn Tuyệt nói:"`, lines ending with `:`, starting with quotes/dashes, or `< 25` chars).
- **RoyalRoad `<style>`-hidden anti-piracy watermarks (§7.5)** — `html/filter.py` parses `<style>` blocks before removal to strip elements matching classes/IDs with `display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, or `speak:never`.
- **Webnovel UI noise & overly broad selector (§7.4)** — Added Webnovel UI selectors (`.cha-hd`, `.cha-foot`, `.para-comment`, `.j_bottom_comment_area`, `anno > sup`...) to `KNOWN_NOISE_SELECTORS` and penalized outer page wrappers (`div.cha-page`) in candidate scoring & verification V2 in favor of `div.cha-words`.
- **Restored `txt_cases.json` (§7.7)** — Bundled inside `src/cao_text/files/txt_cases.json` with strict UTF-8 error reporting and 3-segment mid-file AI regex verification.

### Removed
- Removed all legacy v1 modules (`src/ai`, `src/core`, `src/ingest`, `src/learning`, `src/pipeline`, `src/utils`, `src/writers`, `src/tools`, `src/config.py`), `requirements.txt`, `tools/make_golden_v1.py`, and `tests/test_golden_v1.py`.

---

## [1.2.1] — 2026-05-19 → 2026-11-09

AI hallucination hardening, Ctrl+C resilience, and scrape loop / navigation termination fixes.

### Added
- **Auto-discover content selector** (`src/learning/phase.py:_discover_content_selector`) — Fallback khi calibration M0 fail: quét HTML tìm `<div/section/article/main>` có ≥2 text-bearing children, xếp hạng theo `(hit_count, avg_len)`.
- **Startup index auto-heal** (`main.py:_heal_missing_indexes`) — Tự tạo lại `0000_Index.md` cho các thư mục truyện có chương `.md` nhưng bị thiếu index (do Ctrl+C giữa chừng).
- **AI prompt anti-hallucination constraints** (`src/ai/prompts.py`, `src/ai/agents.py`) — Bắt buộc trường `evidence_title/content/next` trích dẫn 50–150 ký tự HTML thực tế; gộp cờ `suspected_js_render` vào `requires_playwright`.

### Fixed
- **Restore `MAX_EMPTY_STREAK` guard** (`src/core/scraper.py:_run_scrape_loop`, `bad058c`) — Khôi phục bộ đếm `empty_streak` dừng cào sau `MAX_EMPTY_STREAK` (5) chương rỗng liên tiếp, reset về 0 khi có chương hợp lệ.
- **RoyalRoad `slug_increment` infinite loop fix** (`src/pipeline/navigator.py`, `src/core/navigator.py`, `bad058c`) — Chặn đoán URL chương kế bằng `slug_increment` khi URL có dạng `/chapter/<id>/<slug>` (ID riêng mỗi chương), dừng chuẩn xác `🏁 Hết truyện` ở chương cuối.
- **`TITLE_FALLBACK` false-positive & `nav_method` log** (`src/core/scraper.py`, `b74eabf`) — Kiểm tra `ctx.block_results.get("title:url_slug")` trước khi báo `TITLE_FALLBACK` và ghi nhận đúng `ctx.nav_method` vào log tiến độ.
- **DensityHeuristic prefer wrapper over leaf** (`src/pipeline/extractor.py:_score_element`) — Cộng wrapper bonus 1.5x khi text ≥1000c + ≥5 đoạn văn để không chọn nhầm 1 thẻ `<p>` lẻ.
- **Ctrl+C cleanup order** (`src/core/scraper.py:run_novel_task`) — Chạy `nav_injector` tạo `0000_Index.md` trước `finalize_ads` và `pm.flush` trong khối `finally`.
- **Naming merge fail-loud guard** (`src/core/scraper.py:_setup_story`) — Kiểm tra `story_name_clean`/`output_dir_final` đã lưu xuống đĩa sau khi merge naming.
- **Index link `[ ]` escape** (`src/writers/nav_injector.py:_md_link`) — Escape `\[`, `\]`, `\\` trong tên chương và bọc URL bằng `<...>`.

### Changed
- Đồng bộ `VERSION = "1.2.1"` trong `src/config.py` và khôi phục `data/baselines/.gitkeep` (`bad058c`).
- Đưa `lxml`, `playwright`, `playwright-stealth` thành dependencies chính thức trong `requirements.txt`; cập nhật `.gitignore` bỏ qua toàn bộ `Vault/.obsidian/`.

---

## [1.2.0] — 2026-05-19

### Added
- **DomainSessionPool per-host concurrency cap** (`c54ed58`) — Giới hạn mặc định `asyncio.Semaphore(PER_HOST_MAX_CONCURRENCY=3)` trên mỗi domain cho cả `fetch()` và `fetch_bytes()`, cấu hình qua `PER_HOST_MAX_CONCURRENCY` hoặc `--per-host-concurrency N` (`Decision #57`).

### Changed
- Rà soát `docs/V1_1_BACKLOG.md` §7: chuyển các giả thuyết tối ưu chưa có số đo thực tế xuống §7.99; xoá thông tin username Windows khỏi các tài liệu (`7ec1413`).

---

## [1.1.1] — 2026-05-19

- **Batch fix 6 lỗi thực tế** (`f9d90bc`, `b4944d2`, `820f432`):
  - EPUB không có TOC tự động fallback sang bộ tách chương theo regex TXT (`b4944d2`).
  - `ApiKeyPool` bỏ qua thời gian chờ backoff nếu trong pool còn key khác sẵn sàng (`820f432`).
  - Kiểm tra chương mới cho các truyện đã `completed=True` (Branch 136).

---

## [1.1.0] — 2026-05-18

### Added
- **In-repo Obsidian Vault layout** (`0e7b6f9`) — Chuyển đầu ra vào `Vault/Novels/` và hộp thư đầu vào tại `Vault/_Scraper/{links.md, issues.md, epub_inbox/}`.
- **Webnovel.com fast-path chapter 1** (`8fb7c31`) — Tự động chọn chương 1 trên `webnovel.com` bằng cách sort chapter ID nhỏ nhất từ trang mục lục (không tốn AI call).
- **Multi-key Gemini pool** (`2d36253`) — `ApiKeyPool` đọc `GEMINI_API_KEY` + `GEMINI_API_KEY_\d+`, xoay vòng round-robin kèm cooldown 60s khi gặp lỗi `429`/`503`.
- **Post-learning Calibration Phase** (`7aa8f57`, `a769ec8`) — Hậu kiểm 3 chiều (`content_selector`, `title_selector`, `remove_selectors`) trên 5 chương mẫu sau Master Synthesis.

### Fixed
- **Markdown escape** (`748c58c`) — Escape ký tự `*` và `` ` `` nguyên bản trong văn bản HTML để chuỗi `*****` không làm hỏng định dạng in nghiêng/đậm của Obsidian.
- **ConnectError retry** (`987ca86`) — Mở rộng nhận diện lỗi mạng tạm thời (`ConnectError`, `ConnectTimeout`) để tự động retry.
- **EPUB divider merge** (`70e4386`) — Gộp các trang ngăn cách Part/Level/Book/Volume vào chương liền sau trong `src/ingest/epub_structure.py`.
- **`--output-dir` CLI cho Web** (`5588e33`) — Truyền `run_config.output_dir` vào `_output_dir()` và `_progress_path()` trong `main.py`.

---

## [1.0.1] — [1.0.28] — 2026-05-17 → 2026-05-18 (Consolidated Summary)

Chuỗi bản vá liên tục ngay sau khi phát hành `v1.0.0`, giải quyết các vấn đề thực tế trên RoyalRoad, ScribbleHub, FanFiction.Net và EPUB:

- **v1.0.18–v1.0.28**: Chống watermark RoyalRoad & khoảng trắng braille `U+2800`; sửa chọn nhầm Story ID và `h2.comments-title` trên ScribbleHub; bảo vệ `inject_nav_and_index` bằng `asyncio.shield` khi Ctrl+C; làm sạch hậu tố tên trang trên tiêu đề chương.
- **v1.0.17**: Sửa lỗi chương EPUB bị cắt cụt ở ~8KB do rơi vào `AIExtract` (`snippet(8000)`) — chuyển sang đọc thẳng toàn bộ `<body>` bằng `MarkdownFormatter`.
- **v1.0.14–v1.0.16**: Xây dựng `src/ingest/epub_structure.py` (Tier 1 rule-based + Tier 2 AI analyzer có cache `data/epub_analyses.json`), gộp Front/Back Matter vào `0000_Front_Matter.md`, lọc bỏ trang quảng cáo sách khác (`SKIP_KEYWORDS`), và sửa lỗi gộp nhiều thẻ `<body>` làm rỗng nội dung.
- **v1.0.13**: Sửa 3 lỗi EPUB: (1) `_title_from_url` từ chối đường dẫn file Windows không có scheme `http/https`, (2) giữ nguyên dòng trống `\n\n` giữa các đoạn văn trong `_strip_unicode_blank_lines`, (3) thêm `OPS/` + `posixpath.normpath` + basename fallback cho `EpubImageExtractor`.
- **v1.0.11–v1.0.12**: Tạo `src/writers/nav_injector.py` sinh mục lục `0000_Index.md` và thanh điều hướng `[← Prev] | [🏠 Index] | [Next →]` ở đầu/cuối mỗi chương; tự gom bảng chỉ số LitRPG thành callout `> [!info]+ Status` và sửa lỗi bold `**X: **Y`.
- **v1.0.6–v1.0.10**: Chuyển toàn bộ mã nguồn vào `src/`, tài liệu nội bộ vào `docs/`; thêm cấu hình `config.toml`; thêm cơ chế quét tự động thư mục `epub_inbox` kèm lưu vết SHA256 trong `data/processed_epubs.json`; sửa lỗi crash dây chuyền trong `html_filter.py` bằng helper `_is_alive(el)`.
- **v1.0.1–v1.0.5**: Thêm Phase 0 `url_classifier.py` tự động chuyển URL trang mục lục về chương 1; thêm Layer 1b (`_strip_obfuscated_class_elements`) và Layer 1c (`_strip_invisible_elements`) trong `html_filter.py`; chặn `SelectorTitleBlock` chọn nhầm các thẻ danh sách (`<select>`, `<nav>`, `<ul>`, `<table>`).

---

## [1.0.0] — 2026-05-17

Phiên bản hoàn chỉnh đầu tiên hỗ trợ 3 nguồn đầu vào (`web`, `epub`, `txt`) × 3 chế độ đầu ra (`obsidian`, `translate`, `raw`):
- **Phase 0 (Foundation)**: Tạo `tools/snapshot_baseline.py`, `--bulk-relearn`, xoá ~780 LOC dead code (`learning/optimizer.py`, `learning/migrator.py`, `StepConfig`).
- **Phase 1 (Output Mode Abstraction)**: Tạo `RunConfig`, `CleanedChapter`, `ImageRef`, `FormattingRules`, `ChapterWriter` ABC và `ObsidianWriter`.
- **Phase 2 (Image Support)**: Tạo `resolve_image_url`, `ImageFetchStrategy` (`WebImageFetcher`), mở rộng `MarkdownFormatter` cho thẻ `<img>` và bước `_apply_image_stage` theo từng output mode.
- **Phase 3 (EPUB Adapter)**: Tạo `ingest/router.py`, `ingest/epub.py`, `EpubImageExtractor`, `core/orchestrator.py::run_epub_flow` và namespace `epub:{slug}` cho `AdsFilter`.
- **Phase 4 (Translation + Raw Writers)**: Tạo `TranslationWriter`, `RawWriter` và `writers/factory.py::build_writer()`.
- **Phase 5 (TXT Adapter)**: Tạo `data/txt_cases.json`, `ingest/txt.py` (regex VN+EN + AI fallback kèm verify 3 đoạn giữa file) và `run_txt_flow`.
- **Phase 6 (Final Cleanup + Docs)**: Thực hiện Batch C safe subset (`docs/AUDIT_PHASE6.md`) và hoàn thiện bộ tài liệu `README.md`, `TROUBLESHOOTING.md`, `V1_1_BACKLOG.md`.
