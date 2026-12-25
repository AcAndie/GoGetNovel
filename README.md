# GoGetNovel

English | [Tiếng Việt](README.vi.md)

[![CI](https://github.com/AcAndie/GoGetNovel/actions/workflows/ci.yml/badge.svg)](https://github.com/AcAndie/GoGetNovel/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Version 3.0.0](https://img.shields.io/badge/version-3.0.0-blue.svg)](docs/CHANGELOG.md)

**Hybrid AI-Skill + Zero-API-Key Web Novel Scraper.**  
Teach GoGetNovel a new site once using your IDE/CLI coding agent, then scrape thousands of chapters with pure Python — **no LLM API keys, no runtime token burn**.

---

## Why GoGetNovel?

Traditional scrapers either ship brittle hardcoded selectors or embed LLM API calls inside every scrape loop (slow, expensive, fragile). **GoGetNovel v3** splits learning from execution:

- **Zero API keys in runtime:** Your IDE/CLI AI agent (Antigravity, Claude Code, Codex, Cursor…) reads compact probe artifacts via `.agents/skills/gogetnovel/SKILL.md` to author a small `SiteAdapter` once. Bulk scraping runs 100% locally in Python.
- **Anti-Ban Safe-Probe:** Cache-first (`0` requests on cache hit), sequential `curl_cffi`-before-Playwright fallback, per-domain jitter delays, and fail-fast handling on `403`, `429`, Cloudflare challenges, or CAPTCHA gates.
- **Offline Contract Verification (`C1`–`C5`):** Iterate on adapters completely offline against cached probe snapshots and inspect rendered Markdown previews before doing a single live check.
- **Watermark & Ad Cleaning:** Parses inline `<style>` rules to strip CSS-hidden watermarks (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, `speak:never`) plus dynamic frequency-based ad filtering without deleting legitimate dialogue.
- **Resilient Bulk Scraping:** Atomic progress tracking (`progress/`), safe `Ctrl+C` resume on Windows/Unix, Story-ID / Index-page / duplicate-fingerprint guards, and automatic `0000_Index.md` healing.
- **3 Ready-to-Use Output Modes:** Obsidian Markdown (with frontmatter, nav links, local images), clean translation text, or raw plain text.

---

## Two-Stage Architecture

```mermaid
flowchart LR
  subgraph S1["Stage 1: Learn New Site Once (AI Skill)"]
    A["New Novel URL"] --> B["gogetnovel probe (Cache-First, Anti-Ban)"]
    B --> C["Compact Skeleton + summary.json + XHR"]
    C --> D["AI Agent writes SiteAdapter (~20-30 lines)"]
    D --> E["gogetnovel verify (Offline C1-C5 + Preview)"]
  end

  subgraph S2["Stage 2: Automated Scraping (0 AI / 0 API Key)"]
    E --> F["src/gogetnovel/sites/*.py"]
    F --> G["gogetnovel run (TOC-first / Next-link)"]
    G --> H["CSS Filter + AdsFilter + Resume Guards"]
    H --> I["Obsidian / Translate / Raw Output"]
  end
```

---

## Built-in Site Adapters

| Domain | Language | TOC Support | Fetch Strategy |
|---|---|---|---|
| `royalroad.com` | `en` | Yes | `curl_cffi` + Playwright fallback |
| `webnovel.com`, `m.webnovel.com` | `en` | Yes | `curl_cffi` + Playwright fallback |
| `wuxiaworld.com` | `en` | Next-link | `curl_cffi` + Playwright fallback |
| `novelfull.net` | `en` | Yes | `curl_cffi` + Playwright fallback |
| `novelfire.net` | `en` | Yes | `curl_cffi` + Playwright fallback |
| `fanfiction.net`, `m.fanfiction.net` | `en` | Yes | `curl_cffi` + Playwright fallback |
| `ln.hako.vn`, `docln.net`, `docln.sbs` | `vi` | Yes | Playwright required |

List registered adapters at any time with:

```bash
gogetnovel sites
```

---

## Quick Start

### 1. Install

```bash
python -m pip install -e ".[dev]"
# or with uv:
# uv pip install -e ".[dev]"

python -m playwright install chromium
```

Copy the example configuration (gitignored):

```bash
# Windows (PowerShell / CMD)
copy config.toml.example config.toml

# Linux / macOS
cp config.toml.example config.toml
```

### 2. Scrape

```bash
# Scrape all active URLs from Vault/_Scraper/links.md
gogetnovel run
# (or simply: python main.py)

# Scrape a single novel with TOC range and translation format
gogetnovel run "https://www.royalroad.com/fiction/55418/rock-falls-everyone-dies" \
  --from 1 --to 50 --output-mode translate

# Check registered adapters or current progress / recent issues
gogetnovel sites
gogetnovel status
```

Press `Ctrl+C` at any time — progress is saved atomically under `progress/` and resumes automatically on the next run. If a URL belongs to an unsupported domain, GoGetNovel skips it safely and prints the exact `gogetnovel probe <url>` command to run.

---

## Output Modes & Sample Output

| Mode | Filename | Format | Images |
|---|---|---|---|
| `obsidian` *(default)* | `0042_Chapter_Title.md` | Markdown + YAML frontmatter + `0000_Index.md` + nav footer | Downloaded to `images/` |
| `translate` | `0042.txt` | Plain text, title on line 1, one paragraph per line | `[IMAGE: alt]` |
| `raw` | `0042.txt` | Plain text only, no formatting | Removed |

Example Obsidian output structure:

```text
Vault/Novels/Rock_Falls_Everyone_Dies/
├── 0000_Index.md
├── 0001_Chapter_1_A_Rolling_Stone.md
├── 0002_Chapter_2.md
└── images/
```

Sample chapter frontmatter:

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

## Adding a New Site (AI Skill Workflow)

Point your AI coding agent at `.agents/skills/gogetnovel/SKILL.md` and follow the 4-step loop:

1. `gogetnovel probe "<url>" --json` — safely capture `summary.json`, compressed `*_skeleton.html`, and optional `network_xhr.json` under `data/probe/<domain>/`.
2. Create `src/gogetnovel/sites/<domain>.py` using `DeclarativeAdapter` (or subclass `SiteAdapter` for API/paginated sites).
3. `gogetnovel verify <domain> --json` — run contract checks `C1`–`C5` **100% offline** and inspect `data/probe/<domain>/preview/*.md`.
4. `gogetnovel verify <domain> --live --chapters 2 --json` — run a single live check (add `--freeze` to save local test fixtures).

A standard HTML site adapter looks like this (`src/gogetnovel/sites/royalroad.com.py`):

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

## CLI Reference

| Command | Description |
|---|---|
| `gogetnovel probe <url>` | Safe probe (`--kind {auto,toc,chapter}`, `--chapters N`, `--refresh`, `--playwright`, `--capture-xhr`, `--json`) |
| `gogetnovel verify [target]` | Verify `SiteAdapter` contracts `C1`–`C5` & render previews (`--all`, `--chapters N`, `--live`, `--freeze`, `--min-chars N`, `--json`) |
| `gogetnovel run [input]` | Bulk scrape from `links.md` or a single URL (`--output-mode`, `--output-dir`, `--from N`, `--to N`, `--max-chapters N`, `--max-pw-instances N`, `--per-host-concurrency N`) |
| `gogetnovel update [target]` | Check (`--check` / `gogetnovel check`) or pull new chapters for tracked stories in `progress/` (`--json`) |
| `gogetnovel repair <target>` | Retry `failed_images` (`--images`), detect/backfill missing chapter gaps (`--missing`), and re-run offline `AdsFilter` (`--reclean`, `--dry-run`, `--json`) |
| `gogetnovel reset [target]` | Remove progress for a tracked story (or `--all`; optional `--delete-output`, `--json`) |
| `gogetnovel convert <target>` | Convert a local Obsidian novel folder offline to `translate` or `raw` (`--to {translate,raw}`, `--output-dir`, `--json`) |
| `gogetnovel export <target>` | Package a local novel offline as EPUB3 or merged/chunked TXT (`--format {epub,txt}`, `-o`, `--chunk N`, `--by-volume`, `--strip-images`, `--json`) |
| `gogetnovel library [dir]` | Build or update `0000_Library.md` overview for an Obsidian novels directory (`--json`) |
| `gogetnovel sites` | List registered `SiteAdapter` modules (`--json`) |
| `gogetnovel status` | Summarize adapters, `progress/` state, and recent `issues.md` entries (`--json`) |

---

## Development & Tests

All tests run 100% offline:

```bash
python -m pytest -q
python -m ruff check src tests tools
```

Documentation:
- Manual + AI workflow guide (Vietnamese): [docs/USER_GUIDE.md](docs/USER_GUIDE.md)
- Architecture & contributor rules (Vietnamese): [AGENTS.md](AGENTS.md)
- AI Skill runbook: [.agents/skills/gogetnovel/SKILL.md](.agents/skills/gogetnovel/SKILL.md)
- Changelog: [docs/CHANGELOG.md](docs/CHANGELOG.md)

---

## Disclaimer

This tool is intended strictly for **personal reading, archiving, and educational use**. Please respect each website's Terms of Service, copyright laws, and rate limits. Do not use GoGetNovel to bypass paywalls, solve/circumvent CAPTCHAs, or redistribute copyrighted content.

## License

Released under the [MIT License](LICENSE) — Copyright (c) 2026 **AcAndie**.
