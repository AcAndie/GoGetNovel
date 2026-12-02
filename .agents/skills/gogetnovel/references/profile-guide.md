# SiteProfile v3 Schema & Scraping Pitfalls

## `SiteProfile` JSON Schema (`draft_profile.json`)

```json
{
  "domain": "example.com",
  "profile_version": 3,
  "confidence": 0.95,
  "content_selector": "div.chapter-content",
  "title_selector": "h1.chapter-title",
  "next_selector": "a.next-chapter",
  "remove_selectors": [
    ".author-note",
    ".ads-banner"
  ],
  "nav_type": "selector",
  "chapter_url_pattern": "/chapter-\\d+",
  "requires_playwright": false,
  "download_images": false,
  "image_selector": null,
  "ads_keywords_learned": [
    "read latest chapters at example.com"
  ],
  "formatting_rules": {
    "tables": false,
    "math_support": false,
    "bold_italic": true,
    "hr_dividers": true,
    "image_alt_strategy": "skip",
    "system_box": { "found": false, "selectors": [] },
    "hidden_text": { "found": false, "selectors": [] },
    "author_note": { "found": false, "selectors": [] }
  },
  "notes": "Short note about quirks on this site"
}
```

### Allowed `nav_type` Values
- `"selector"` — Follow `next_selector` (`<a href=...>`).
- `"rel_next"` — Follow `<link rel="next">` or `<a rel="next">`.
- `"anchor_text"` — Match links whose text is `"Next"`, `"Next Chapter"`, `"Chương sau"`, etc.
- `"slug_increment"` — Increment the trailing chapter number in the URL.
- `"fanfic"` — Fanfiction.net `/s/<id>/<chapter>/` pattern.
- `"dropdown"` — Next option in a `<select>` chapter dropdown (requires `next_selector` pointing to the `<select>` element).

---

## Verification Rules (V1–V6)

`gogetnovel test` enforces all 6 checks on the cached samples:

| Rule | Severity | Requirement |
|---|---|---|
| **V1** | Hard fail | `content_selector` matches in 100% of samples. |
| **V2** | Hard fail | Extracted text >= 300 chars and >= 60% of page text; link density <= 30%; must NOT contain UI/comment wrappers (e.g. `#comments`, `.cha-hd`, `.cha-foot`, `.j_bottom_comment_area`, `header`, `footer`, `nav`). |
| **V3** | Hard fail (if `title_selector` set) | Title found in >= 80% of samples and varies across chapters (not a static site name/logo). |
| **V4** | Hard fail | Next navigation resolves to the actual next sample URL for >= 75% of transitions. |
| **V5** | Hard fail | `remove_selectors` removes <= 20% of `content_selector` text (guards against wiping the story). |
| **V6** | Warning | Every item in `ads_keywords_learned` must appear verbatim in >= 2 samples (prevents hallucinated phrases). |

---

## Real-World Pitfalls & Rules of Thumb

1. **Tight Prose Wrapper vs. Outer Page Wrapper:**
   - Never pick an outer container that wraps headers, comments, power-ranking widgets, or vote buttons (e.g. Webnovel's `div.cha-page` fails V2; pick `div.cha-words` or `div.cha-content`).
2. **Literal Selectors Only:**
   - Every CSS selector must exist verbatim in the HTML (`candidates` only proposes selectors verified on the DOM). Do not guess Tailwind or semantic names that are not in the HTML.
3. **Avoid `slug_increment` on Per-Chapter-ID URLs:**
   - Sites like RoyalRoad (`/fiction/<id>/<slug>/chapter/<chapter_id>/<ch_slug>`) use non-sequential chapter IDs. Always use `"selector"` or `"anchor_text"` or `"rel_next"`, never `"slug_increment"`, or the scraper will loop at the final chapter.
4. **NAV-PROTECT Ancestor Rule:**
   - Never put an ancestor of `content_selector`, `title_selector`, or `next_selector` inside `remove_selectors`.
5. **CSS-Hidden Watermarks:**
   - GoGetNovel automatically strips elements hidden via `<style>` rules (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, `speak:never`) before extracting Markdown. Only add `ads_keywords_learned` for visible, verbatim repeated promotional lines that appear in >= 2 samples.
6. **`remove_selectors` Safety:**
   - Keep `remove_selectors` focused on small inner noise blocks (`.author-note`, `.ads-box`, `.para-comment`) inside `content_selector`. Always re-check `previews/01.md` to confirm zero story paragraphs were lost.
