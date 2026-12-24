# GoGetNovel — Quy trình sử dụng (Thủ công + AI)

> Tài liệu bỏ túi để dùng **GoGetNovel v3** linh hoạt: tự chạy tay hằng ngày cho **0 tốn token**, và chỉ gọi AI đúng lúc khi gặp trang web mới hoặc cần sửa lỗi.

---

## 1. Nguyên tắc phối hợp (Tiết kiệm token nhất)

| Việc | Nên để ai làm? | Vì sao? |
|---|---|---|
| Cào truyện trên site **đã có adapter** | **Bạn tự chạy CLI** | Chỉ 1 lệnh, 0 token, nhanh |
| Quản lý danh sách link, đổi mode/thư mục xuất | **Bạn tự sửa file** | Mở `links.md` / `config.toml` chỉnh 5 giây |
| Học **site mới** (chưa có trong `sites/`) | **AI qua Skill** | Chỉ làm 1 lần cho mỗi domain, dùng lại mãi mãi |
| Sửa chương bị dính rác / mất chữ / đổi HTML | **AI qua Skill** | AI đọc cache `probe` rút gọn, không quét cả repo |

*(Nếu lười, bạn vẫn có thể nhắn thẳng link qua chat nhờ AI lo trọn gói — chỉ tốn thêm chút token so với tự gõ 1 lệnh.)*

---

## 2. Bản đồ file cần biết (Chỗ nào sửa cái gì?)

| Bạn muốn làm gì? | File / Thư mục | Cách sửa / Lưu ý |
|---|---|---|
| **Thêm / bớt link truyện cần cào** | `Vault/_Scraper/links.md` | Mỗi dòng 1 URL truyện. Thêm `# ` ở đầu dòng để tạm bỏ qua. |
| **Đổi chế độ xuất, thư mục lưu, tải ảnh** | `config.toml` | Chỉnh `[output]` (`mode`: `obsidian` / `translate` / `raw`, `dir`, `download_images`) và `[paths]`. Xem đầy đủ tùy chọn v3 tại `config.toml.example`. |
| **Đọc truyện đã cào** | `Vault/Novels/` | Mỗi truyện tự tạo 1 thư mục con. |
| **Xem lỗi khi truyện bị dừng** | `Vault/_Scraper/issues.md` | Lỗi mới nhất luôn nằm trên cùng. |
| **Xem / reset tiến độ cào dở (resume)** | `progress/` | Mỗi truyện có 1 thư mục chứa `state.json`. Bình thường không cần chạm vào; muốn ép cào lại từ đầu thì xóa thư mục truyện đó. |
| **Thêm câu quảng cáo muốn lọc cứng** | `data/ads_keywords.json` | Tùy chọn: thêm chuỗi quảng cáo lặp đi lặp lại. |
| **Code đọc từng trang web (SiteAdapter)** | `src/gogetnovel/sites/` | Mỗi domain 1 file `<domain>.py` — để AI tạo/sửa. |

---

## 3. Quy trình chạy thủ công (0 token)

Mở Terminal tại thư mục dự án `h:\Vibecode\GoGetNovel` (`python main.py` và `gogetnovel` tương đương nhau):

1. **Cập nhật link:** mở `Vault/_Scraper/links.md`, dán các URL cần cào (dòng bắt đầu bằng `# ` sẽ bị bỏ qua).
2. **Chạy cào:**
   ```powershell
   # Cào toàn bộ link đang mở trong Vault/_Scraper/links.md
   python main.py
   # hoặc: gogetnovel run

   # Cào lẻ 1 link (không cần sửa links.md), kèm định dạng & khoảng chương
   python main.py "https://www.royalroad.com/fiction/..." --output-mode translate --from 1 --to 50

   # Xem các trang web đã hỗ trợ sẵn
   python main.py sites

   # Xem nhanh tiến độ đang cào & lỗi gần nhất
   python main.py status
   ```
3. **Các cờ hay dùng thêm với `run`:**
   - `--output-mode obsidian|translate|raw` (ghi đè `config.toml`).
   - `--output-dir "D:\MyNovels"` (đổi nơi lưu).
   - `--max-chapters 100` (giới hạn số chương mỗi truyện trong phiên).
4. **Dừng an toàn:** bấm `Ctrl+C` bất cứ lúc nào — tiến độ tự lưu trong `progress/`, chạy lại sẽ tự cào tiếp.
5. **Khi gặp site chưa hỗ trợ (`AdapterMissingError`):** tool sẽ bỏ qua an toàn truyện đó và in ra dòng gợi ý dạng:
   ```text
   example.com -> gogetnovel probe https://example.com/...
   ```
   Copy dòng đó (hoặc URL truyện) gửi cho AI để thêm hỗ trợ.

---

## 4. Quy trình làm việc với AI (For AI & Mẫu prompt gọn)

### Điểm vào chuẩn cho AI (tiết kiệm token)
Khi nhờ AI thêm site mới hoặc sửa adapter, AI chỉ cần đọc `.agents/skills/gogetnovel/SKILL.md` (không cần quét toàn bộ mã nguồn dự án) và đi đúng luồng:

1. `gogetnovel sites --json` — Kiểm tra domain đã đăng ký chưa.
2. `gogetnovel probe "<url>" --json` — Thăm dò an toàn (Cache-First, Curl-Before-Playwright, có delay, Fail-Fast).
3. Viết hoặc sửa `src/gogetnovel/sites/<domain>.py` (dựa trên `summary.json`, `*_skeleton.html`, `network_xhr.json` trong `data/probe/<domain>/`).
4. `gogetnovel verify <domain> --json` — Kiểm chứng **100% offline** (`C1`–`C5`) và đọc trực tiếp file mẫu ở `data/probe/<domain>/preview/`.
5. `gogetnovel verify <domain> --live --chapters 2 --json` — Kiểm chứng mạng thật đúng 1 lần sau khi bản offline đã sạch.
6. Bàn giao lại cho người dùng file adapter và lệnh `run` để tự chạy về sau.

> **Quy tắc an toàn:** Nếu gặp `403`/`429`/Cloudflare Turnstile/CAPTCHA cứng, dừng ngay và báo lại cho người dùng — không spam retry, không cố vượt CAPTCHA.

### 4 mẫu prompt ngắn có thể copy gửi ngay

- **1. Học site mới:**
  > Đọc `.agents/skills/gogetnovel/SKILL.md` rồi thêm adapter cho site này: `<URL>`
- **2. Sửa lỗi dính rác / mất chữ / đổi giao diện:**
  > Đọc `.agents/skills/gogetnovel/SKILL.md`, sửa adapter `<domain>` vì chương bị `<mô tả lỗi: dính quảng cáo / mất đoạn / sai tiêu đề>`, rồi verify lại.
- **3. Nhờ AI cào trọn gói qua chat:**
  > Cào giúp tôi truyện `<URL>`, chế độ `<obsidian|translate|raw>`, chương `<1>` đến `<50>` (nếu site mới thì tự thêm adapter trước).
- **4. Kiểm tra tiến độ và lỗi:**
  > Chạy `gogetnovel status` và tóm tắt giúp tôi tiến độ cào cùng các lỗi gần nhất.
