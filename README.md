# GoGetNovel — Hybrid AI-Skill + SiteAdapter Web Novel Scraper

> **GoGetNovel v3.0.0** kết hợp **AI Skill** (thăm dò an toàn, viết/sửa `SiteAdapter` trong `src/gogetnovel/sites/`, soi preview Markdown ngay trong IDE/CLI AI của bạn) với **chương trình Python thuần** (cào hàng nghìn chương tự động theo TOC-first hoặc Next-link, né Cloudflare/Playwright, lọc rác, resume an toàn, **0 cần API key / 0 tốn token lúc cào**).

**Version**: v3.0.0
**Platform**: Windows 10/11 (chính), Linux/macOS (hỗ trợ)
**Runtime**: Python 3.11+

---

## Quy trình hoạt động 2 giai đoạn

### 1. Học & kiểm chứng site mới qua Skill (1 lần cho mỗi domain)
Mở AI (Antigravity, Claude Code, Codex…) có gắn skill `.agents/skills/gogetnovel/` và gửi URL truyện:
1. `gogetnovel sites --json` — Kiểm tra domain đã có `SiteAdapter` hay chưa.
2. `gogetnovel probe "<url>" --json` — Thăm dò theo **Anti-Ban Protocol** (Cache-First `0` request nếu đã cache, Curl-Before-Playwright tuần tự, delay 3–6s+, Fail-Fast khi bị chặn), xuất `summary.json`, `*_skeleton.html` và `network_xhr.json` (nếu bật `--capture-xhr`) tại `data/probe/<domain>/`.
3. Agent đọc dữ liệu probe → viết `src/gogetnovel/sites/<domain>.py` (`DeclarativeAdapter` ~20 dòng hoặc `SiteAdapter` cho site phức tạp).
4. `gogetnovel verify <domain> --json` — Kiểm chứng **100% offline** bộ hợp đồng `C1`–`C5` và xuất Markdown mẫu vào `data/probe/<domain>/preview/` để Agent đọc kiểm tra trực tiếp.
5. `gogetnovel verify <domain> --live --chapters 2 --json` — Kiểm chứng thực tế 1 lần duy nhất sau khi bản offline đã sạch (kèm `--freeze` nếu muốn lưu fixture offline vào `tests/fixtures_local/sites/<domain>/`).

### 2. Cào tự động hoàn toàn (0 AI, 0 API key)
```bash
# Cào theo Vault/_Scraper/links.md (mặc định trong config.toml)
python main.py
# Hoặc:
gogetnovel run

# Cào 1 URL đơn lẻ với chế độ translate và khoảng chương TOC-first
gogetnovel run "https://example.com/story" --from 1 --to 50 --output-mode translate

# Xem danh sách SiteAdapter đã đăng ký / trạng thái tiến độ hiện tại
gogetnovel sites
gogetnovel status
```

Nếu gặp domain chưa có `SiteAdapter`, chương trình bỏ qua an toàn (`AdapterMissingError`) và báo đúng lệnh `gogetnovel probe <url>` để bạn gọi Skill thêm adapter trước.

---

## Cài đặt nhanh

```bash
python -m pip install -e .[dev]
python -m playwright install chromium
copy config.toml.example config.toml
```

---

## 3 Output Modes (`--output-mode`)

| Mode | Filename | Format | Image |
|---|---|---|---|
| `obsidian` (mặc định) | `0042_Ten_Chuong.md` | Markdown + YAML frontmatter + `0000_Index.md` + thanh điều hướng | Tải về `images/` |
| `translate` | `0042.txt` | Plain text, tiêu đề dòng 1, mỗi đoạn một dòng | `[IMAGE: alt]` |
| `raw` | `0042.txt` | Text thuần túy, không định dạng | Xóa hoàn toàn |

---

## CLI Reference

| Lệnh | Mô tả |
|---|---|
| `gogetnovel probe <url>` | Thăm dò an toàn (`--kind {auto,toc,chapter}`, `--chapters N`, `--refresh`, `--playwright`, `--capture-xhr`, `--json`) |
| `gogetnovel verify <target>` | Kiểm chứng `SiteAdapter` `C1`–`C5` & render preview (`--chapters N`, `--live`, `--freeze`, `--min-chars N`, `--json`) |
| `gogetnovel run [input]` | Cào tự động từ `links.md` hoặc 1 URL (`--output-mode`, `--output-dir`, `--from N`, `--to N`, `--max-chapters N`, `--max-pw-instances N`, `--per-host-concurrency N`) |
| `gogetnovel sites` | Liệt kê các `SiteAdapter` đã đăng ký trong `src/gogetnovel/sites/` (`--json`) |
| `gogetnovel status` | Báo cáo nhanh `SiteAdapter`, tiến độ `progress/` và `issues.md` (`--json`) |

Chi tiết kiến trúc & quy tắc phát triển: xem [AGENTS.md](AGENTS.md).
