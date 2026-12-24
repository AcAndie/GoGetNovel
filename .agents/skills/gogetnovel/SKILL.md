---
name: gogetnovel
description: >-
  Use this skill when the user wants to probe a web novel site, write or repair a
  SiteAdapter in src/gogetnovel/sites/, verify an adapter offline or live, check
  registered sites or scraping status/issues, or run GoGetNovel (probe, verify, run,
  sites, status) to download and normalize web novels into Obsidian Markdown,
  translation text, or raw text.
---

# GoGetNovel — SiteAdapter + AI Skill Scraper

GoGetNovel splits responsibilities cleanly with **zero LLM API keys inside Python**:
- **You (the AI Agent in IDE/CLI)** run safe probes, inspect compact probe artifacts (`summary.json`, `*_skeleton.html`, `network_xhr.json`), author or repair `src/gogetnovel/sites/<domain>.py`, verify contracts `C1`–`C5` offline, and inspect rendered Markdown previews.
- **The `gogetnovel` CLI** (`gogetnovel` / `python -m gogetnovel` / `python main.py`) executes Safe-Probe caching, offline/live contract verification, resume state (`progress/`), image downloading, and bulk chapter scraping via `ObsidianWriter`, `TranslationWriter`, or `RawWriter`.

> Before writing or editing any `SiteAdapter`, read [SiteAdapter Guide & Verification Contracts](./references/adapter-guide.md).

---

## Anti-Ban / Safe-Probe Protocol (Mandatory)

Follow all 5 rules strictly whenever probing or verifying a live site:

1. **Cache-First Probe (max 1 request/URL):**
   - `gogetnovel probe <url> --json` saves raw HTML, DOM skeletons, optional XHR JSON, and `summary.json` under `data/probe/<domain>/`.
   - Re-running `probe` on a cached URL returns `cache_hit: true` with `network_requests: 0`.
   - **Never** pass `--refresh` unless the user explicitly asks to re-fetch or the cached output is provably incomplete (e.g., an empty JS shell requiring `--playwright` or `--capture-xhr`).
2. **Curl-Before-Playwright (sequential, never dual-engine parallel):**
   - Default `probe` tries `curl_cffi` first (1 request) and only falls back sequentially to Playwright if `curl_cffi` hits `403`/Cloudflare challenge or visible text is `< 500` characters.
   - Only pass `--playwright` or `--capture-xhr` when `js_suspected: true`, an empty JS shell is detected, or JSON/XHR API endpoints are needed.
3. **Offline-First Verify (0 network requests while iterating):**
   - `gogetnovel verify <domain> --json` runs **100% offline** against `data/probe/<domain>/`.
   - Iterate on `src/gogetnovel/sites/<domain>.py` offline as many times as needed (`0` network requests).
   - **Always read `data/probe/<domain>/preview/0001.md` (and `0002.md`, ...)** directly to inspect Markdown quality before touching `--live`.
4. **Single Live Check & Hard Rate-Limit:**
   - Run `gogetnovel verify <domain> --live --chapters 2 --json` **at most once**, only after offline `verify` passes `C1`–`C5` and Markdown previews are clean.
   - Both `probe` and `verify --live` enforce `concurrency = 1`, random jitter delay (`>= 3–6s`; stricter domains use higher delays: RoyalRoad `6–14s`, ScribbleHub `4–10s`, Webnovel `3–7s`, 69shuba `12–25s`), and a natural `Referer` chain. Never run parallel probes or live verifies against the same domain.
5. **Fail-Fast on Blocks (`403` / `429` / Cloudflare Turnstile / CAPTCHA):**
   - If `status == "blocked"`, stop immediately — **never** retry blindly. Handle by `reason`:
     - `rate_limited` (`429`): stop and wait for cooldown before trying again.
     - `http_403` / `cloudflare_challenge`: retry **once** with `--playwright` only if the blocked attempt used `curl_cffi`; if still blocked, stop and report.
     - `captcha_or_turnstile` / `captcha_or_interstitial`: hard stop and report to the user — never attempt to solve or bypass a CAPTCHA or Turnstile gate.

---

## Workflow

### Step 1 — Check Registered Sites & Status (`sites`, `status`)

Check whether the target domain already has an adapter registered in `src/gogetnovel/sites/`:

```bash
gogetnovel sites --json
```

If the user is checking progress, why a novel stopped, or recent errors, inspect:

```bash
gogetnovel status --json
```

If the domain already has a working `SiteAdapter` and the user just wants to download chapters, skip directly to **Step 4 (`run`)**.

---

### Step 2 — Safe Probe (`probe`)

Probe a novel TOC URL or chapter URL safely (defaults: `--kind auto`, `--chapters 2`):

```bash
gogetnovel probe "<url>" --json
```

Optional flags when needed:
- `--kind {auto,toc,chapter}`: force page classification when auto-detection guesses wrong.
- `--chapters N`: max sample chapters to fetch alongside TOC/first page (default: `2`; pass `0` to fetch only `<url>`).
- `--playwright`: force Playwright instead of trying `curl_cffi` first.
- `--capture-xhr`: capture XHR/Fetch JSON responses via Playwright into `network_xhr.json` (truncated to `<= 2KB` per snippet).
- `--refresh`: bypass local cache under `data/probe/<domain>/` and re-fetch from network.

Inspect the JSON output:
1. **`status == "blocked"`**: obey **Anti-Ban Rule 5** immediately; inspect `blocked_at`, `status_code`, `reason`, and `suggestion`.
2. **`status == "ok"`**:
   - Read `data/probe/<domain>/summary.json` first (`toc`, `chapters`, `content_blocks`, `hidden_css_rules`, `detected_next_url`, `requires_playwright`, `js_suspected`, `xhr_endpoints`).
   - Read the compressed skeletons (`toc_skeleton.html`, `ch01_skeleton.html`, `ch02_skeleton.html`) and `network_xhr.json` (if captured).
   - Only open `*_raw.html` files when the skeleton hides critical detail (e.g., inline `<style>` rules, JS payloads, or ambiguous wrappers).
   - If `js_suspected: true` or content/TOC came back empty, re-probe **once** with `--refresh --playwright` (or `--refresh --capture-xhr` for SPA/JSON APIs).

---

### Step 3 — Write Adapter & Verify (`src/gogetnovel/sites/<domain>.py` + `verify`)

Read [references/adapter-guide.md](./references/adapter-guide.md), then create or repair `src/gogetnovel/sites/<domain>.py`:
- Use `DeclarativeAdapter` (~15–30 lines) for standard HTML sites.
- Subclass `SiteAdapter` for paginated TOCs, JSON/XHR APIs, or custom URL/DOM normalization.

#### 3a. Offline Verify & Preview Inspection (0 network requests)

Run offline contract verification against `data/probe/<domain>/`:

```bash
gogetnovel verify <domain> --json
```

*(Defaults: offline mode, `--chapters 3` when offline, `--min-chars 300`.)*

Verify **both**:
1. All contract checks `C1`–`C5` in JSON pass (`passed == true`, exit code `0`).
2. **Read every generated preview file** under `data/probe/<domain>/preview/` (`0001.md`, `0002.md`, ...) directly:
   - Check YAML frontmatter (`story_name`, `author`, `language` when available from TOC).
   - Confirm clean chapter title, complete prose, intact formatting/images, and zero UI/comment/ad/watermark leftovers.

Loop editing `src/gogetnovel/sites/<domain>.py` and re-running offline `gogetnovel verify <domain> --json` until `C1`–`C5` pass and previews are clean.

#### 3b. Single Live Verify (and optional `--freeze`)

Run **at most once** after Step 3a is 100% clean:

```bash
gogetnovel verify <domain> --live --chapters 2 --json
```

- `--live` accepts up to `3` chapters (default `2`), runs sequentially with delay + `Referer`, and fails fast on blocks.
- Add `--freeze` to save the verified HTML files into `tests/fixtures_local/sites/<domain>/` (`meta.json`, `toc.html`, `ch01.html`, ...) for offline `pytest` unit tests.
- Re-check `passed == true` and inspect the updated `data/probe/<domain>/preview/*.md` files.

---

### Step 4 — Run Automated Scraping (`run`)

Run bulk scraping (zero AI, zero tokens) on a single URL or the configured `links.md`:

```bash
gogetnovel run "<url_or_links_file>" --output-mode obsidian
```

Supported `run` arguments and flags:
- `[input]`: optional single novel URL or path to `links.md`/`.txt` (defaults to `paths.links_file` in `config.toml`; `run` is also the default subcommand when omitted).
- `--output-mode {obsidian,translate,raw}`: output format (`obsidian` default, `translate`, or `raw`).
- `--output-dir DIR`: override output directory from `config.toml`.
- `--from N` / `--to N`: 1-based chapter range (`>= 1`, `from <= to`) for TOC-first scraping / session range limits.
- `--max-chapters N`: max chapters per novel in this run.
- `--max-pw-instances N`: max concurrent Playwright instances (default: `2`).
- `--per-host-concurrency N`: max concurrent requests per domain (default: `3`).

When finished, report back to the user in Vietnamese with a concise summary: the adapter file path (`src/gogetnovel/sites/<domain>.py`), `C1`–`C5` & preview verification results, and the exact command for future automated runs.
