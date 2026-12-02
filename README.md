# GoGetNovel — Hybrid AI-Skill + Automated Web Novel Scraper

> **GoGetNovel v3.0.0** kết hợp **AI Skill** (học cấu trúc site mới, soi preview, xử lý ca khó ngay trong IDE/CLI AI của bạn) với **chương trình Python thuần** (cào hàng nghìn chương tự động, né Cloudflare/Playwright, lọc rác, resume an toàn, **0 cần API key / 0 tốn token lúc cào**).

**Version**: v3.0.0
**Platform**: Windows 10/11 (chính), Linux/macOS (hỗ trợ)
**Runtime**: Python 3.11+

---

## Quy trình hoạt động 2 giai đoạn

### 1. Học site mới qua Skill (1 lần cho mỗi domain)
Mở AI (Antigravity, Claude Code, Codex…) có gắn skill `.agents/skills/gogetnovel/` và gửi URL truyện:
1. `gogetnovel collect <url> --samples 5 --json` — Python tự tải 5 chương mẫu, đo JS-heavy (`curl_cffi` vs `Playwright`), tìm ứng viên CSS và xuất `data/learn_cache/<domain>/bundle.json`.
2. Agent phân tích `bundle.json` → viết `draft_profile.json`.
3. `gogetnovel test <domain> --preview 2 --json` — Python kiểm chứng V1–V6 trong < 1s và xuất Markdown mẫu (`previews/01.md`, `02.md`) để Agent kiểm tra trực tiếp.
4. `gogetnovel save <domain> --json` — Lưu `SiteProfile` v3 vào `data/site_profiles.json`.

### 2. Cào tự động hoàn toàn (0 AI, 0 API key)
```bash
# Cào theo Vault/_Scraper/links.md (mặc định trong config.toml)
python main.py
# Hoặc:
gogetnovel run

# Cào 1 URL đơn lẻ với chế độ translate
gogetnovel run "https://example.com/story/ch-1" --output-mode translate

# Xem danh sách profile đã học / trạng thái hiện tại
gogetnovel profiles
gogetnovel status
```

Nếu gặp domain chưa có profile, chương trình bỏ qua an toàn và báo đúng lệnh `gogetnovel collect <url>` để bạn gọi Skill học trước.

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
| `gogetnovel collect <url>` | Thu thập mẫu (`--samples`, `--chapter1-url`, `--next-selector`, `--use-playwright`, `--json`) |
| `gogetnovel test <domain>` | Kiểm chứng V1–V6 & render preview (`--draft`, `--preview`, `--live`, `--json`) |
| `gogetnovel save <domain>` | Lưu profile đã kiểm chứng (`--draft`, `--force`, `--clean-cache`, `--json`) |
| `gogetnovel run [input]` | Cào tự động từ `links.md` hoặc 1 URL (`--output-mode`, `--output-dir`, `--max-pw-instances`, `--per-host-concurrency`, `--max-chapters`) |
| `gogetnovel profiles` | Liệt kê / xóa (`--delete <domain>`) profile trong `data/site_profiles.json` |
| `gogetnovel status` | Báo cáo nhanh profile, tiến độ `progress/` và `issues.md` |

Chi tiết kiến trúc & quy tắc phát triển: xem [AGENTS.md](AGENTS.md).
