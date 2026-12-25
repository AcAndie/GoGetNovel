# GoGetNovel

[English](README.md) | Tiếng Việt

[![CI](https://github.com/AcAndie/GoGetNovel/actions/workflows/ci.yml/badge.svg)](https://github.com/AcAndie/GoGetNovel/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Version 3.0.0](https://img.shields.io/badge/version-3.0.0-blue.svg)](docs/CHANGELOG.md)

**Công cụ cào & chuẩn hóa tiểu thuyết web theo mô hình Hybrid AI-Skill + Zero-API-Key CLI.**  
Dùng AI trong IDE/CLI để học cấu trúc site mới đúng 1 lần, sau đó cào hàng nghìn chương bằng Python thuần — **không cần LLM API key, không tốn token lúc chạy**.

---

## Vì sao chọn GoGetNovel?

Công cụ cào truyền thống thường hoặc hardcode selector rất dễ gãy, hoặc nhét thẳng lệnh gọi LLM API vào vòng lặp cào (chậm và tốn tiền). **GoGetNovel v3** tách bạch rõ khâu học và khâu chạy:

- **Không cần API key khi chạy:** AI trong IDE/CLI (Antigravity, Claude Code, Codex, Cursor…) đọc dữ liệu thăm dò rút gọn qua `.agents/skills/gogetnovel/SKILL.md` để viết `SiteAdapter` một lần. Quá trình cào hàng loạt chạy hoàn toàn bằng Python nội bộ.
- **Anti-Ban Safe-Probe:** Ưu tiên cache (`0` request nếu trùng cache), thử `curl_cffi` trước khi fallback tuần tự sang Playwright, delay ngẫu nhiên theo domain và dừng ngay (`Fail-Fast`) khi gặp `403`, `429`, Cloudflare challenge hoặc CAPTCHA.
- **Kiểm chứng hợp đồng Offline (`C1`–`C5`):** Chỉnh sửa adapter hoàn toàn offline trên cache đã lưu và kiểm tra trực tiếp bản preview Markdown trước khi test mạng thật 1 lần duy nhất.
- **Lọc watermark CSS & quảng cáo động:** Quét thẻ `<style>` để xóa phần tử ẩn (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, `speak:never`) kết hợp bộ lọc quảng cáo theo tần suất mà không xóa nhầm thoại/chuyển cảnh.
- **Cào bền bỉ & Resume an toàn:** Ghi tiến độ atomic (`progress/`), xử lý `Ctrl+C` sạch trên Windows/Unix, bảo vệ Story-ID / Index-page / trùng fingerprint và tự sửa `0000_Index.md`.
- **3 chế độ xuất sẵn sàng:** Markdown cho Obsidian (frontmatter, điều hướng, tải ảnh local), bản dịch sạch, hoặc text thô.

---

## Kiến trúc 2 giai đoạn

```mermaid
flowchart LR
  subgraph S1["Giai đoạn 1: Học site mới 1 lần (AI Skill)"]
    A["URL truyện mới"] --> B["gogetnovel probe (Cache-First, Anti-Ban)"]
    B --> C["Skeleton rút gọn + summary.json + XHR"]
    C --> D["AI viết SiteAdapter (~20-30 dòng)"]
    D --> E["gogetnovel verify (Offline C1-C5 + Preview)"]
  end

  subgraph S2["Giai đoạn 2: Cào tự động (0 AI / 0 API Key)"]
    E --> F["src/gogetnovel/sites/*.py"]
    F --> G["gogetnovel run (TOC-first / Next-link)"]
    G --> H["CSS Filter + AdsFilter + Resume Guards"]
    H --> I["Obsidian / Translate / Raw Output"]
  end
```

---

## Các site đã hỗ trợ sẵn

| Domain | Ngôn ngữ | Hỗ trợ TOC | Chiến lược tải |
|---|---|---|---|
| `royalroad.com` | `en` | Có | `curl_cffi` + fallback Playwright |
| `webnovel.com`, `m.webnovel.com` | `en` | Có | `curl_cffi` + fallback Playwright |
| `wuxiaworld.com` | `en` | Theo Next-link | `curl_cffi` + fallback Playwright |
| `novelfull.net` | `en` | Có | `curl_cffi` + fallback Playwright |
| `novelfire.net` | `en` | Có | `curl_cffi` + fallback Playwright |
| `fanfiction.net`, `m.fanfiction.net` | `en` | Có | `curl_cffi` + fallback Playwright |
| `ln.hako.vn`, `docln.net`, `docln.sbs` | `vi` | Có | Bắt buộc Playwright |

Xem danh sách adapter đã đăng ký bất cứ lúc nào:

```bash
gogetnovel sites
```

---

## Cài đặt & chạy nhanh

### 1. Cài đặt

```bash
python -m pip install -e ".[dev]"
# hoặc dùng uv:
# uv pip install -e ".[dev]"

python -m playwright install chromium
```

Sao chép file cấu hình mẫu (file `config.toml` đã được `.gitignore`):

```bash
# Windows (PowerShell / CMD)
copy config.toml.example config.toml

# Linux / macOS
cp config.toml.example config.toml
```

### 2. Chạy cào

```bash
# Cào toàn bộ URL đang mở trong Vault/_Scraper/links.md
gogetnovel run
# (hoặc gọn hơn: python main.py)

# Cào 1 URL đơn lẻ với khoảng chương TOC và chế độ translate
gogetnovel run "https://www.royalroad.com/fiction/55418/rock-falls-everyone-dies" \
  --from 1 --to 50 --output-mode translate

# Xem danh sách site hỗ trợ hoặc trạng thái tiến độ / lỗi gần nhất
gogetnovel sites
gogetnovel status
```

Bạn có thể nhấn `Ctrl+C` bất kỳ lúc nào — tiến độ được lưu atomic trong `progress/` và tự cào tiếp khi chạy lại. Với domain chưa có adapter, chương trình bỏ qua an toàn và in đúng lệnh `gogetnovel probe <url>` để bạn gọi AI thêm hỗ trợ.

---

## Chế độ xuất & mẫu kết quả

| Chế độ | Tên file | Định dạng | Ảnh |
|---|---|---|---|
| `obsidian` *(mặc định)* | `0042_Chapter_Title.md` | Markdown + YAML frontmatter + `0000_Index.md` + thanh điều hướng | Tải về `images/` |
| `translate` | `0042.txt` | Plain text, tiêu đề dòng 1, mỗi đoạn 1 dòng | `[IMAGE: alt]` |
| `raw` | `0042.txt` | Text thuần túy, không định dạng | Xóa hoàn toàn |

Cấu trúc thư mục mẫu ở chế độ `obsidian`:

```text
Vault/Novels/Rock_Falls_Everyone_Dies/
├── 0000_Index.md
├── 0001_Chapter_1_A_Rolling_Stone.md
├── 0002_Chapter_2.md
└── images/
```

Ví dụ YAML frontmatter:

```yaml
---
title: "Chapter 1: A Rolling Stone"
chapter_index: 1
source_url: "https://www.royalroad.com/fiction/..."
story_name: "Rock Falls, Everyone Dies"
author: "Author Name"
language: en
---
```

---

## Thêm site mới (Quy trình AI Skill)

Mở AI agent với file `.agents/skills/gogetnovel/SKILL.md` và đi theo 4 bước:

1. `gogetnovel probe "<url>" --json` — thu thập an toàn `summary.json`, `*_skeleton.html` rút gọn và `network_xhr.json` (nếu bật `--capture-xhr`) tại `data/probe/<domain>/`.
2. Tạo `src/gogetnovel/sites/<domain>.py` bằng `DeclarativeAdapter` (hoặc kế thừa `SiteAdapter` cho site API/phân trang).
3. `gogetnovel verify <domain> --json` — kiểm chứng hợp đồng `C1`–`C5` **100% offline** và kiểm tra các file mẫu trong `data/probe/<domain>/preview/*.md`.
4. `gogetnovel verify <domain> --live --chapters 2 --json` — kiểm chứng mạng thật đúng 1 lần (thêm `--freeze` nếu muốn lưu fixture test offline).

Ví dụ một adapter chuẩn (`src/gogetnovel/sites/royalroad.com.py`):

```python
from __future__ import annotations

from gogetnovel.sites.base import DeclarativeAdapter


class RoyalRoadAdapter(DeclarativeAdapter):
    domains = ("royalroad.com",)
    language = "en"
    chapter_url_pattern = r"/fiction/\d+/[^/]+/chapter/\d+"
    allow_slug_increment = False

    toc_title_selector = ".fic-title h1"
    toc_author_selector = ".fic-title h4 a"
    toc_cover_selector = ".cover-art-container img"
    toc_chapter_selector = "table#chapters tbody tr.chapter-row td:first-child a"

    content_selector = "div.chapter-inner.chapter-content"
    title_selector = ".fic-header h1"
    next_selector = "div.nav-buttons a.btn-primary:-soup-contains('Next')"
    remove_selectors = (".author-note-portlet", ".portlet.blog-post", ".nav-buttons")
```

---

## Bảng lệnh CLI

| Lệnh | Mô tả |
|---|---|
| `gogetnovel probe <url>` | Thăm dò an toàn (`--kind {auto,toc,chapter}`, `--chapters N`, `--refresh`, `--playwright`, `--capture-xhr`, `--json`) |
| `gogetnovel verify [target]` | Kiểm chứng `SiteAdapter` `C1`–`C5` & xuất preview (`--all`, `--chapters N`, `--live`, `--freeze`, `--min-chars N`, `--json`) |
| `gogetnovel run [input]` | Cào tự động từ `links.md` hoặc 1 URL (`--output-mode`, `--output-dir`, `--from N`, `--to N`, `--max-chapters N`, `--max-pw-instances N`, `--per-host-concurrency N`) |
| `gogetnovel update [target]` | Kiểm tra (`--check` / `gogetnovel check`) hoặc kéo chương mới cho các truyện đang theo dõi trong `progress/` (`--json`) |
| `gogetnovel repair <target>` | Tải bù ảnh lỗi (`--images`), phát hiện/cào bù chương khuyết (`--missing`) và chạy lại `AdsFilter` offline (`--reclean`, `--dry-run`, `--json`) |
| `gogetnovel reset [target]` | Xóa tiến độ của 1 truyện (hoặc `--all`; tùy chọn `--delete-output`, `--json`) |
| `gogetnovel convert <target>` | Chuyển đổi offline thư mục truyện Obsidian sang `translate` hoặc `raw` (`--to {translate,raw}`, `--output-dir`, `--json`) |
| `gogetnovel export <target>` | Đóng gói offline thành EPUB3 hoặc gộp/chia file TXT (`--format {epub,txt}`, `-o`, `--chunk N`, `--by-volume`, `--strip-images`, `--json`) |
| `gogetnovel library [dir]` | Tạo hoặc cập nhật trang tổng hợp `0000_Library.md` cho thư mục truyện Obsidian (`--json`) |
| `gogetnovel sites` | Liệt kê các `SiteAdapter` đã đăng ký (`--json`) |
| `gogetnovel status` | Tóm tắt adapter, tiến độ `progress/` và các dòng lỗi gần nhất trong `issues.md` (`--json`) |

---

## Phát triển & kiểm thử

Toàn bộ bộ test chạy 100% offline:

```bash
python -m pytest -q
python -m ruff check src tests tools
```

Tài liệu liên quan:
- Hướng dẫn dùng kết hợp Thủ công + AI: [docs/USER_GUIDE.md](docs/USER_GUIDE.md)
- Kiến trúc & quy tắc đóng góp: [AGENTS.md](AGENTS.md)
- Runbook AI Skill: [.agents/skills/gogetnovel/SKILL.md](.agents/skills/gogetnovel/SKILL.md)
- Nhật ký thay đổi: [docs/CHANGELOG.md](docs/CHANGELOG.md)

---

## Lưu ý sử dụng (Disclaimer)

Công cụ chỉ phục vụ **mục đích đọc cá nhân, lưu trữ và học tập**. Vui lòng tôn trọng Điều khoản sử dụng (ToS), bản quyền tác giả và giới hạn truy cập của từng trang web. Không sử dụng GoGetNovel để vượt paywall, giải/vượt CAPTCHA hay phát tán lại nội dung có bản quyền.

## Giấy phép

Phát hành theo [MIT License](LICENSE) — Copyright (c) 2026 **AcAndie**.
