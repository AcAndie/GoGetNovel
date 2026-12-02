---
name: gogetnovel
description: >-
  Use this skill when the user wants to learn or repair a web novel site's scraping
  profile, check saved site profiles or scraping progress/issues, or run GoGetNovel
  to download and normalize web novels into Obsidian Markdown, translation text, or raw text.
---

# GoGetNovel — Hybrid AI-Skill + Automated Scraper

GoGetNovel splits work cleanly:
- **You (the Agent)** handle one-time site structure analysis, profile debugging, and quality inspection.
- **The `gogetnovel` CLI** handles network fetching (Cloudflare/Playwright), DOM extraction, V1–V6 validation, resume state, image downloading, and bulk chapter scraping with zero LLM token cost.

> Before writing `draft_profile.json`, read [SiteProfile Schema & Pitfalls](./references/profile-guide.md).

---

## Workflow

### Step 0 — Check Existing Profiles & Status

Always check whether the target domain already has a usable v3 profile before learning it:

```bash
gogetnovel profiles --json
```

If the user is asking about progress, errors, or why a story stopped, also inspect:

```bash
gogetnovel status --json
```

If the domain already has a usable profile and the user just wants to scrape, skip to **Step 5**.

---

### Step 1 — Collect Sample Pages (`collect`)

Run `collect` on the novel URL (chapter URL or table-of-contents URL):

```bash
gogetnovel collect "<url>" --samples 5 --json
```

Read the returned JSON and inspect `status`:

1. **`status == "needs_chapter1"`**:
   - The URL is an index/TOC page whose Chapter 1 link was ambiguous.
   - Inspect `index_links` (and `index_skeleton` if needed) inside `data/learn_cache/<domain>/bundle.json`.
   - Pick the Chapter 1 URL and re-run:
     ```bash
     gogetnovel collect "<url>" --chapter1-url "<chapter1_url>" --samples 5 --json
     ```
2. **`status == "partial_samples"`** (fewer than 3 samples collected):
   - Heuristic navigation failed after sample 1 or 2.
   - Read `data/learn_cache/<domain>/bundle.json` (`skeletons` or raw `samples/01.html`), identify the Next-chapter CSS selector, and re-run:
     ```bash
     gogetnovel collect "<url>" --next-selector "<next_css>" --samples 5 --json
     ```
   - If the page looks empty/JS-rendered in `samples/01.html`, retry with `--use-playwright`.
3. **`status == "ready"`**:
   - Proceed to Step 2.

---

### Step 2 — Analyze `bundle.json` & Write `draft_profile.json`

Read `data/learn_cache/<domain>/bundle.json`. Focus on:
- `candidates` (`content_candidates`, `title_candidates`, `next_candidates`, `best_guess`)
- `skeletons` (compressed DOM of samples 1 and 2)
- `repeated_lines` and `raw_titles`
- `requires_playwright`

Only open raw HTML files under `data/learn_cache/<domain>/samples/` if `skeletons` hides critical detail (e.g., inline `<style>` watermark rules, complex dropdown/JS navigation, or ambiguous wrappers).

Write a `SiteProfile` v3 JSON file to `data/learn_cache/<domain>/draft_profile.json` (see [references/profile-guide.md](./references/profile-guide.md) for all fields and rules).

---

### Step 3 — Verify & Inspect Previews (`test`, 1–2 Rounds)

Run offline verification (V1–V6) and generate Markdown previews:

```bash
gogetnovel test <domain> --draft data/learn_cache/<domain>/draft_profile.json --preview 2 --json
```

Do **both**:
1. Check every rule `V1`–`V6` in the JSON output (`passed` must be `true`, exit code `0`).
2. **Read the generated files** `data/learn_cache/<domain>/previews/01.md` and `02.md` directly. Verify there are no UI leftovers (comments, votes, author boxes, hidden watermarks), no missing paragraphs, clean chapter titles, and valid `next` URLs.

If anything fails or looks dirty, refine `draft_profile.json` (`content_selector`, `remove_selectors`, `ads_keywords_learned`, `next_selector`, `title_selector`, `formatting_rules`) and re-run `test`.

*(Optional final check)* When V1–V6 pass and previews look clean, you may run a 2-chapter isolated live check (writes only into `data/learn_cache/<domain>/live_test/`, never touching `Vault/`):

```bash
gogetnovel test <domain> --draft data/learn_cache/<domain>/draft_profile.json --live 2 --json
```

---

### Step 4 — Save Verified Profile (`save`)

Once V1–V6 pass and the Markdown previews are clean, persist the profile:

```bash
gogetnovel save <domain> --draft data/learn_cache/<domain>/draft_profile.json --json
```

*(Pass `--clean-cache` if you want to remove `data/learn_cache/<domain>/` right after saving.)*

---

### Step 5 — Run Automated Scraping (`run`)

Run automatically (zero AI, zero tokens) on a single URL or the configured `links.md`:

```bash
gogetnovel run "<url_or_links_file>" --output-mode obsidian
```

Or hand back to the user in Vietnamese with a concise summary: what profile was saved, what the preview looked like, and the exact command for future automatic runs (`python main.py` or `gogetnovel run`).
