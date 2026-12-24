# SiteAdapter Engineering Guide & Verification Contracts

## 1. File Naming & Auto-Discovery (`src/gogetnovel/sites/`)

- Store each adapter in a git-tracked module under `src/gogetnovel/sites/<domain>.py` (e.g., `royalroad.com.py`, `ln.hako.vn.py`).
- `SiteRegistry` (`src/gogetnovel/sites/registry.py`) natively loads filenames containing dots, and skips `__init__.py`, `base.py`, `registry.py`, and `_*.py`.
- Any subclass of `SiteAdapter` or `DeclarativeAdapter` defined in that module with a non-empty `domains: ClassVar[Sequence[str]]` is auto-discovered.
- Always list **normalized bare domains** in `domains` (lowercase, no scheme, no `www.`, no path, no port — e.g., `domains = ("example.com", "m.example.com")`).

---

## 2. Core Data Contracts (`gogetnovel.models` & `sites.base`)

```python
ChapterRef(url: str, title: str = "", index: int | None = None, volume: str | None = None)

BookInfo(
    title: str,
    chapters: list[ChapterRef] = [],
    author: str | None = None,
    language: str | None = None,
    source_url: str | None = None,
    cover_url: str | None = None,
    extra: dict[str, Any] = {},
)

ChapterData(
    title: str,
    body_markdown: str,
    url: str = "",
    next_url: str | None = None,
    images: list[ImageRef] = [],
    is_index_page: bool = False,
    extra: dict[str, Any] = {},
)

ImageRef(
    original_url: str,
    local_path: str | None = None,
    alt_text: str = "",
    position_marker: str = "",
    source_type: Literal["web", "epub"] = "web",
)
```

`Fetcher` protocol passed to `fetch_toc` / `fetch_chapter`:
- `await fetcher.get_html(url, *, referer=None, use_playwright=False) -> tuple[int, str]`
- `await fetcher.get_json(url, *, referer=None, use_playwright=False) -> tuple[int, Any]`
- `await fetcher.get_bytes(url, *, referer=None) -> tuple[int, bytes, str | None]`

---

## 3. Pattern A — `DeclarativeAdapter` (Default, ~15–30 lines)

Use `DeclarativeAdapter` whenever TOC and chapter pages can be parsed from static or Playwright-rendered HTML with CSS selectors.

### Available `ClassVar` Options & Defaults

| Category | Attribute | Default | Notes |
|---|---|---|---|
| Base | `domains` | `()` | Required non-empty tuple/list of bare domains. |
| Base | `requires_playwright` | `False` | Set `True` only when JS rendering / CF bypass is needed. |
| Base | `supports_toc` | `None` | Auto-enabled when `toc_chapter_selector` or `parse_toc`/`fetch_toc` is set. |
| Base | `language` | `None` | Written to `CleanedChapter.metadata["language"]` (e.g. `"en"`, `"vi"`). |
| Base | `ads_keywords` | `()` | Exact visible promo substrings to strip via `AdsFilter`. |
| Base | `chapter_url_pattern` | `None` | Regex matching chapter URLs so `to_toc_url()` knows TOC vs chapter URL. |
| TOC | `toc_title_selector` | `"h1"` | Falls back to `meta[property="og:title"]`, then `<title>`. |
| TOC | `toc_author_selector` | `None` | Falls back to `meta[name="author"]`. |
| TOC | `toc_cover_selector` | `None` | Supports `<img>`, `content`, `href`, or inner `<img>`. |
| TOC | `toc_chapter_selector` | `None` | CSS selector for chapter `<a>` or elements containing `<a href>`. |
| TOC | `toc_reverse` | `False` | Set `True` if TOC lists newest chapter first. |
| Chapter | `content_selector` | `None` | Tight prose wrapper selector; falls back to density heuristic if `None`. |
| Chapter | `title_selector` | `None` | Chapter heading selector. |
| Chapter | `next_selector` | `None` | Next-chapter link (or `<select>` when `nav_type = "dropdown"`). |
| Chapter | `remove_selectors` | `()` | Inner noise selectors removed safely via `prepare_soup` (`NAV-PROTECT`). |
| Chapter | `nav_type` | `"selector"` | `"selector"`, `"rel_next"`, `"anchor_text"`, `"slug_increment"`, `"fanfic"`, `"dropdown"`. |
| Chapter | `allow_slug_increment` | `True` | Set `False` on per-chapter-ID URLs (e.g. RoyalRoad). |
| Chapter | `formatting_rules` | `None` | Optional `FormattingRules` or `dict` passed to `MarkdownFormatter`. |

### Built-in Chapter Pipeline

`DeclarativeAdapter.parse_chapter()` runs:
`prepare_soup()` → `MarkdownFormatter(formatting_rules)` → `clean_extracted_content()` → `strip_nav_edges()` → `strip_duplicate_title_header()` → `find_next_url()`.

### Example (~20 lines)

```python
from __future__ import annotations

from gogetnovel.sites.base import DeclarativeAdapter


class ExampleNovelAdapter(DeclarativeAdapter):
    """SiteAdapter cho example-novel.org."""

    domains = ("example-novel.org",)
    language = "en"
    chapter_url_pattern = r"/chapter-\d+"

    toc_title_selector = "h1.book-title"
    toc_author_selector = ".book-author a"
    toc_chapter_selector = "ul.chapter-list li a"

    content_selector = "div.chapter-content"
    title_selector = "h1.chapter-title"
    next_selector = "a.next-chapter"
    remove_selectors = (".author-note", ".ads-box")
    allow_slug_increment = False
```

---

## 4. Pattern B — Custom `SiteAdapter` (Paginated TOC / JSON API / Complex DOM)

Subclass `SiteAdapter` directly when:
- The TOC spans multiple pages or requires an XHR/JSON API call.
- Chapter text is loaded from a JSON endpoint (`fetcher.get_json`) or requires custom decoding.
- `to_toc_url(url)` can derive the TOC URL from a chapter URL.

### Strict Sync vs Async Separation

- **Pure sync methods (`parse_toc`, `parse_chapter`, `is_chapter_url`, `to_toc_url`)**: zero network calls, zero file I/O — testable 100% offline.
- **Async methods (`fetch_toc`, `fetch_chapter`)**: fetch via `fetcher.get_html` / `fetcher.get_json`, offload heavy BeautifulSoup parsing via `await asyncio.to_thread(...)`, and never swallow `asyncio.CancelledError` (always `except asyncio.CancelledError: raise` before `except Exception`).

```python
from __future__ import annotations

import asyncio

from gogetnovel.models import BookInfo, ChapterData, ChapterRef
from gogetnovel.sites.base import Fetcher, SiteAdapter


class ApiNovelAdapter(SiteAdapter):
    """Adapter minh họa cho site dùng JSON API."""

    domains = ("api-novel.example",)
    language = "en"
    chapter_url_pattern = r"/chapters/\d+"

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        # Pure sync HTML parsing (offloaded via asyncio.to_thread by fetch_chapter)
        ...

    async def fetch_toc(
        self,
        url: str,
        fetcher: Fetcher,
        *,
        referer: str | None = None,
    ) -> BookInfo | None:
        toc_url = self.to_toc_url(url)
        if toc_url is None:
            return None
        status, payload = await fetcher.get_json(toc_url, referer=referer)
        if status >= 400 or not isinstance(payload, dict):
            return None
        chapters = [
            ChapterRef(url=item["url"], title=item["title"], index=idx)
            for idx, item in enumerate(payload.get("chapters", []), start=1)
        ]
        return BookInfo(title=payload.get("title", "Unknown Novel"), chapters=chapters, language=self.language)
```

*(Note: if overriding `fetch_chapter` or `fetch_toc` with BeautifulSoup inside a loop, wrap parsing in `await asyncio.to_thread(...)`.)*

---

## 5. Verification Contract Rules (`C1`–`C5`)

`gogetnovel verify <domain>` enforces all 5 checks in `src/gogetnovel/probe/verifier.py`:

| Check | Name | Requirement |
|---|---|---|
| **C1** | `adapter_loaded` | Adapter imports cleanly and resolves for the target domain. |
| **C2** | `toc_or_navigation` | If TOC supported: `BookInfo.title` is non-empty and `BookInfo.chapters` has `>= 1` valid `http(s)` URL with no duplicates. Otherwise: valid `next_url` (matching chapter 2 URL when `>= 2` chapters exist). |
| **C3** | `content_quality` | Every verified chapter has `>= min_chars` (default `300`) and zero leaked raw HTML/script tags (`<script>`, `<style>`, `<iframe>`, `<table>`, `<span>`, `<p>`, `<a>`, etc.; `<div align="center">` for images is allowed). |
| **C4** | `title_variance` | Every chapter title has length `3..200` chars; when `>= 2` chapters are verified, titles must vary (`>= 2` unique titles). |
| **C5** | `unique_fingerprints` | All verified chapters have distinct MD5-16 content fingerprints (guards against static/error wrapper selectors). |

---

## 6. Real-World Pitfalls & Mandatory Project Rules

1. **Tight Prose Wrapper vs Outer Container:**
   - Never select an outer wrapper containing headers, comments, vote widgets, or footers (e.g., on Webnovel pick `div.cha-words` or `div.cha-content`, never `div.cha-page`).
2. **Literal Selectors Only:**
   - Every CSS selector must exist verbatim in the probed HTML/skeletons. Never invent class names that do not appear in the DOM.
3. **Disable `slug_increment` on Non-Sequential Chapter IDs:**
   - On sites like RoyalRoad (`/fiction/<id>/<slug>/chapter/<chapter_id>/<ch_slug>`), set `allow_slug_increment = False` and use `"selector"`, `"anchor_text"`, or `"rel_next"`.
4. **`NAV-PROTECT` Ancestor Guard:**
   - Never place an ancestor of `content_selector`, `title_selector`, or `next_selector` inside `remove_selectors`. `:contains("text")` pseudo-selectors are supported by `prepare_soup()`.
5. **CSS-Hidden Watermarks & `ads_keywords`:**
   - `prepare_soup()` automatically scans `<style>` rules for `display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, `speak:never`, and 40+ char obfuscated classes before removing `<style>`.
   - Only add verbatim visible repeated promo strings to `ads_keywords` (never short generic dialogue).
6. **TOC Ordering & Chapter-URL Start Support:**
   - Set `toc_reverse = True` if the TOC lists newest chapters first.
   - Define `chapter_url_pattern` (and `to_toc_url()` when a chapter URL can map back to TOC) so both TOC URLs and chapter URLs work seamlessly.
7. **Coding Standards (`AGENTS.md`):**
   - Always include `from __future__ import annotations`, full type hints (`X | None`), and `encoding="utf-8"` for file I/O.
   - Use `logging` (never `print()` inside `src/gogetnovel/sites/`).
   - **Never** import LLM SDKs or read API keys in runtime Python code.
   - After freezing fixtures with `gogetnovel verify <domain> --live --chapters 2 --freeze`, add 100% offline unit tests in `tests/` reading from `tests/fixtures_local/sites/<domain>/`.
