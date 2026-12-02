# 📖 GoGetNovel v3 — Hướng Dẫn Trong Vault

> Bạn đang đứng trong **Vault** — nơi đọc truyện Markdown. Code và bộ Skill nằm ở thư mục cha (`GoGetNovel/`).

---

## 🧠 Quy trình 2 bước: Học qua Skill → Cào tự động

1. **Học site mới (1 lần cho mỗi domain):**
   Mở AI IDE/CLI gắn Skill `.agents/skills/gogetnovel/` và gửi link truyện để AI tự chạy:
   - `gogetnovel collect <url>` → thu thập mẫu & tạo `bundle.json`
   - AI phân tích DOM & viết `draft_profile.json`
   - `gogetnovel test <domain> --preview 2` → kiểm chứng V1–V6 & soi trước Markdown
   - `gogetnovel save <domain>` → lưu vào `data/site_profiles.json`
2. **Cào tự động hoàn toàn (0 AI, 0 API key):**
   - Thêm URL vào [links.md](links.md) (mỗi dòng 1 URL, comment bằng `#`, `!relearn <domain>` để xóa profile cũ).
   - Chạy trong thư mục gốc dự án:
     ```powershell
     python main.py
     # Hoặc:
     gogetnovel run
     ```

---

## 📁 Bố cục thư mục

```text
Vault/
├── Novels/              ← Truyện đã cào (mỗi truyện 1 thư mục + 0000_Index.md)
└── _Scraper/
    ├── links.md         ← Danh sách URL truyện
    ├── issues.md        ← Nhật ký sự cố (mới nhất ở trên)
    └── README.md        ← Hướng dẫn này
```

---

## 🎛️ Mẹo nhanh

- **Chỉ chạy 1 URL với mode khác:** `gogetnovel run "<url>" --output-mode translate` (`obsidian` | `translate` | `raw`).
- **Xem các site đã học:** `gogetnovel profiles`.
- **Xem trạng thái tiến độ & lỗi:** `gogetnovel status`.
- **Dừng giữa chừng:** Bấm `Ctrl+C` 1 lần — tiến độ tự lưu an toàn, lần sau chạy lại tự tiếp tục.
- **Ẩn YAML Properties trong Obsidian:** *Settings → Editor → Properties in document → Hidden*.
