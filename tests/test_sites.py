"""Unit tests offline cho models SiteAdapter và tầng gogetnovel.sites."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gogetnovel.models import BookInfo, ChapterData, ChapterRef, ImageRef
from gogetnovel.net.http import HttpError
from gogetnovel.sites import (
    AdapterMissingError,
    DeclarativeAdapter,
    Fetcher,
    SiteAdapter,
    SiteRegistry,
)

# ── Fake Fetcher Helper (100% Offline) ────────────────────────────────────────

class _FakeFetcher:
    def __init__(
        self,
        *,
        html_map: dict[str, tuple[int, str]] | None = None,
        json_map: dict[str, tuple[int, Any]] | None = None,
        bytes_map: dict[str, tuple[int, bytes, str | None]] | None = None,
    ) -> None:
        self.html_map = html_map or {}
        self.json_map = json_map or {}
        self.bytes_map = bytes_map or {}
        self.calls: list[tuple[str, str, bool]] = []

    async def get_html(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, str]:
        self.calls.append(("html", url, use_playwright))
        return self.html_map.get(url, (404, ""))

    async def get_json(
        self,
        url: str,
        *,
        referer: str | None = None,
        use_playwright: bool = False,
    ) -> tuple[int, Any]:
        self.calls.append(("json", url, use_playwright))
        return self.json_map.get(url, (404, {}))

    async def get_bytes(
        self,
        url: str,
        *,
        referer: str | None = None,
    ) -> tuple[int, bytes, str | None]:
        self.calls.append(("bytes", url, False))
        return self.bytes_map.get(url, (404, b"", None))


# ── Sample Declarative Adapters ───────────────────────────────────────────────

class _DemoNovelAdapter(DeclarativeAdapter):
    domains = ("demo.example", "www.demo.example")
    language = "en"
    toc_title_selector = "h1.novel-title"
    toc_author_selector = ".author-name"
    toc_cover_selector = "img.cover"
    toc_chapter_selector = "ul.chapters li a"
    content_selector = "div.chapter-body"
    title_selector = "h1.chap-title"
    next_selector = "a.next-chap"
    remove_selectors = (".ads-box", ".author-promo")


class _ReverseTocAdapter(_DemoNovelAdapter):
    toc_reverse = True


class _NoSlugIncrementAdapter(_DemoNovelAdapter):
    allow_slug_increment = False
    next_selector = "a.non-existent"


# ── Tests: Data Contracts in models.py ────────────────────────────────────────

def test_site_adapter_models_defaults_and_fields() -> None:
    ref = ChapterRef(url="https://demo.example/ch/1", title="Chapter 1", index=1, volume="Vol 1")
    book = BookInfo(
        title="Epic Tale",
        chapters=[ref],
        author="Alice",
        language="en",
        source_url="https://demo.example/book/1",
        cover_url="https://demo.example/cover.jpg",
    )
    img = ImageRef(original_url="https://demo.example/map.png", alt_text="Map", position_marker="IMG_PLACEHOLDER_0")
    chap = ChapterData(
        title="Chapter 1",
        body_markdown="Hello world.",
        url="https://demo.example/ch/1",
        next_url="https://demo.example/ch/2",
        images=[img],
    )

    assert book.chapters[0].volume == "Vol 1"
    assert book.extra == {}
    assert chap.is_index_page is False
    assert chap.images[0].alt_text == "Map"


# ── Tests: DeclarativeAdapter.parse_toc ───────────────────────────────────────

def test_declarative_parse_toc_dedup_metadata_and_order() -> None:
    toc_html = """
    <html>
      <head><title>Epic Tale | Royal Road</title></head>
      <body>
        <h1 class="novel-title">Epic Tale | Royal Road</h1>
        <span class="author-name">Jane Doe</span>
        <img class="cover" data-src="/assets/cover.webp" />
        <ul class="chapters">
          <li><a href="/book/1/chapter-1#top">Chapter 1: Start</a></li>
          <li><a href="/book/1/chapter-1">Chapter 1 Duplicate</a></li>
          <li><a href="#ignore">Anchor</a></li>
          <li><a href="javascript:void(0)">JS</a></li>
          <li><a href="/book/1/chapter-2">Chapter 2: Journey</a></li>
        </ul>
      </body>
    </html>
    """
    adapter = _DemoNovelAdapter()
    book = adapter.parse_toc(toc_html, "https://demo.example/book/1")

    assert book is not None
    assert book.title == "Epic Tale"
    assert book.author == "Jane Doe"
    assert book.language == "en"
    assert book.cover_url == "https://demo.example/assets/cover.webp"
    assert [c.url for c in book.chapters] == [
        "https://demo.example/book/1/chapter-1",
        "https://demo.example/book/1/chapter-2",
    ]
    assert [c.index for c in book.chapters] == [1, 2]
    assert book.chapters[0].title == "Chapter 1: Start"


def test_declarative_parse_toc_reverse_reindexes() -> None:
    toc_html = """
    <html><body>
      <h1 class="novel-title">Reversed Novel</h1>
      <ul class="chapters">
        <li><a href="/ch/3">Chapter 3</a></li>
        <li><a href="/ch/2">Chapter 2</a></li>
        <li><a href="/ch/1">Chapter 1</a></li>
      </ul>
    </body></html>
    """
    book = _ReverseTocAdapter().parse_toc(toc_html, "https://demo.example/novel")
    assert book is not None
    assert [c.title for c in book.chapters] == ["Chapter 1", "Chapter 2", "Chapter 3"]
    assert [c.index for c in book.chapters] == [1, 2, 3]


def test_declarative_parse_toc_returns_none_when_unconfigured_or_empty() -> None:
    class _NoTocAdapter(DeclarativeAdapter):
        domains = ("notoc.example",)
        content_selector = "div.content"

    assert _NoTocAdapter.has_toc_support() is False
    assert _NoTocAdapter().parse_toc("<html><body><a href='/c1'>1</a></body></html>", "https://notoc.example/") is None
    assert _DemoNovelAdapter().parse_toc("<html><body>No chapters</body></html>", "https://demo.example/") is None


# ── Tests: DeclarativeAdapter.parse_chapter & Core Invariants ─────────────────

def test_declarative_parse_chapter_cleans_watermark_preserves_obfuscated_p_and_nav_protect() -> None:
    obf_class = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1"
    html = f"""
    <html>
      <head>
        <style>
          .secret-wm {{ display: none; }}
          .tiny-wm {{ font-size: 0; }}
        </style>
      </head>
      <body>
        <div class="ads-box">
          <div class="wrapper-kept">
            <h1 class="chap-title">Chapter 1: Awakening</h1>
            <div class="chapter-body">
              <p>Chapter 1: Awakening</p>
              <p class="{obf_class}">First real paragraph of sufficient prose length so it is definitely kept in output.</p>
              <span class="secret-wm">Stolen from demo site watermark</span>
              <span class="tiny-wm">Hidden font-size 0 watermark</span>
              <div class="author-promo">Buy me coffee!</div>
              <p>Second paragraph continues the story smoothly with vivid details and natural pacing across the scene.</p>
              <img src="/img/scene1.png" alt="Scene One" />
            </div>
            <a class="next-chap" href="/novel/chapter-2">Next Chapter</a>
          </div>
        </div>
      </body>
    </html>
    """
    adapter = _DemoNovelAdapter()
    chap = adapter.parse_chapter(html, "https://demo.example/novel/chapter-1")

    assert chap.title == "Chapter 1: Awakening"
    assert chap.next_url == "https://demo.example/novel/chapter-2"
    assert chap.is_index_page is False
    assert "First real paragraph" in chap.body_markdown
    assert "Second paragraph" in chap.body_markdown
    assert "Stolen from demo site" not in chap.body_markdown
    assert "Hidden font-size 0" not in chap.body_markdown
    assert "Buy me coffee" not in chap.body_markdown
    # Bất biến: không lặp lại tiêu đề chương ở đầu nội dung
    assert not chap.body_markdown.startswith("Chapter 1: Awakening")
    assert len(chap.images) == 1
    assert chap.images[0].original_url == "https://demo.example/img/scene1.png"
    assert "IMG_PLACEHOLDER_0" in chap.body_markdown


def test_declarative_parse_chapter_does_not_fallback_when_selector_missing() -> None:
    # Khi chương bị khóa và content_selector không có trong DOM, cấm fallback sang density heuristic
    locked_html = """
    <html>
      <body>
        <h1 class="chap-title">Chapter 99: Locked</h1>
        <div class="locked-notice">Please unlock this chapter.</div>
        <div class="comments">
          <p>Reader comment one that is long enough to look like prose to a naive heuristic extractor.</p>
          <p>Reader comment two discussing the plot in great detail across many words and sentences.</p>
          <p>Reader comment three complaining about the cliffhanger ending of the previous chapter.</p>
          <p>Reader comment four praising the worldbuilding and character progression so far.</p>
          <p>Reader comment five hoping the author updates twice tomorrow morning.</p>
        </div>
      </body>
    </html>
    """
    chap = _DemoNovelAdapter().parse_chapter(locked_html, "https://demo.example/novel/chapter-99")
    assert chap.body_markdown == ""
    assert chap.extra["content_method"] == "none"


def test_declarative_respects_allow_slug_increment_false() -> None:
    html = """
    <html><body>
      <h1 class="chap-title">Chapter 5</h1>
      <div class="chapter-body"><p>Enough prose text to pass the minimum length validation checks cleanly.</p></div>
    </body></html>
    """
    chap = _NoSlugIncrementAdapter().parse_chapter(html, "https://demo.example/novel/chapter-5")
    assert chap.next_url is None
    assert chap.extra["nav_method"] == "none"


def test_declarative_toc_volumes_and_cover_extraction() -> None:
    """DeclarativeAdapter hỗ trợ bóc Volume, cover dạng background-image và fallback og:image."""

    class _VolumeBgAdapter(DeclarativeAdapter):
        domains = ("vol.example",)
        language = "vi"
        toc_title_selector = "h1.name"
        toc_cover_selector = ".cover-box"
        toc_volume_selector = "section.volume-list"
        toc_volume_title_selector = ".vol-title"
        toc_chapter_selector = "ul.chaps li a"
        content_selector = "div.content"

    toc_html = """
    <html><body>
      <h1 class="name">Light Novel Đa Tập</h1>
      <div class="cover-box" style="background-image: url('/covers/s1.jpg')"></div>
      <section class="volume-list">
        <header><span class="vol-title">Volume 1 - Khởi đầu</span></header>
        <ul class="chaps">
          <li><a href="/c1">Chương 1</a></li>
          <li><a href="/c2">Chương 2</a></li>
        </ul>
      </section>
      <section class="volume-list">
        <header><span class="vol-title">Volume 2 - Tiếp nối</span></header>
        <ul class="chaps">
          <li><a href="/c3">Chương 3</a></li>
        </ul>
      </section>
    </body></html>
    """
    book = _VolumeBgAdapter().parse_toc(toc_html, "https://vol.example/book/1")
    assert book is not None
    assert book.cover_url == "https://vol.example/covers/s1.jpg"
    assert [c.volume for c in book.chapters] == [
        "Volume 1 - Khởi đầu",
        "Volume 1 - Khởi đầu",
        "Volume 2 - Tiếp nối",
    ]

    # Fallback og:image khi không khai báo toc_cover_selector
    class _OgCoverAdapter(DeclarativeAdapter):
        domains = ("og.example",)
        toc_title_selector = "h1"
        toc_chapter_selector = "ul a"
        content_selector = "div.content"

    og_html = (
        '<html><head><meta property="og:image" content="https://cdn.og.example/cover.webp"></head>'
        '<body><h1>OG Book</h1><ul><li><a href="/ch1">Ch 1</a></li></ul></body></html>'
    )
    book_og = _OgCoverAdapter().parse_toc(og_html, "https://og.example/book/1")
    assert book_og is not None
    assert book_og.cover_url == "https://cdn.og.example/cover.webp"


# ── Tests: Custom SiteAdapter & Async Fetch ───────────────────────────────────

class _JsonApiAdapter(SiteAdapter):
    domains = ("api.novel.test",)
    supports_toc = True

    async def fetch_toc(
        self,
        url: str,
        fetcher: Fetcher,
        *,
        referer: str | None = None,
    ) -> BookInfo | None:
        status, data = await fetcher.get_json("https://api.novel.test/v1/book", referer=referer)
        assert status == 200
        return BookInfo(
            title=data["title"],
            chapters=[ChapterRef(url=c["url"], title=c["name"], index=i + 1) for i, c in enumerate(data["items"])],
        )

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        return ChapterData(title="API Chap", body_markdown=html.strip(), url=url)


async def test_custom_adapter_uses_get_json_and_zero_network_when_toc_skipped() -> None:
    fetcher = _FakeFetcher(
        json_map={
            "https://api.novel.test/v1/book": (
                200,
                {"title": "JSON Novel", "items": [{"url": "https://api.novel.test/ch/1", "name": "Ch 1"}]},
            )
        },
        html_map={
            "https://api.novel.test/ch/1": (200, "Custom body text."),
        },
    )
    assert isinstance(fetcher, Fetcher)

    api_adapter = _JsonApiAdapter()
    book = await api_adapter.fetch_toc("https://api.novel.test/book/1", fetcher)
    assert book is not None
    assert book.title == "JSON Novel"
    assert book.chapters[0].url == "https://api.novel.test/ch/1"

    # Truyền URL chương vào DeclarativeAdapter -> to_toc_url trả None -> 0 request mạng
    demo_fetcher = _FakeFetcher()
    demo_adapter = _DemoNovelAdapter()
    toc_res = await demo_adapter.fetch_toc("https://demo.example/book/1/chapter-1", demo_fetcher)
    assert toc_res is None
    assert demo_fetcher.calls == []

    # Adapter không hỗ trợ TOC -> 0 request mạng
    class _NextOnlyAdapter(SiteAdapter):
        domains = ("nextonly.test",)

        def parse_chapter(self, html: str, url: str) -> ChapterData:
            return ChapterData(title="Only", body_markdown=html, url=url)

    assert await _NextOnlyAdapter().fetch_toc("https://nextonly.test/book", demo_fetcher) is None
    assert demo_fetcher.calls == []


async def test_fetch_toc_http_error_and_fetch_chapter_404() -> None:
    fetcher = _FakeFetcher(html_map={"https://demo.example/book/1": (404, "Not Found")})
    adapter = _DemoNovelAdapter()

    with pytest.raises(HttpError, match="HTTP 404"):
        await adapter.fetch_toc("https://demo.example/book/1", fetcher)

    chap = await adapter.fetch_chapter("https://demo.example/novel/chapter-999", fetcher)
    assert chap.body_markdown == ""
    assert chap.extra["status_code"] == 404


# ── Tests: SiteRegistry & Auto-Discovery ──────────────────────────────────────

def test_registry_autodiscovery_supports_dotted_filenames_and_normalization(tmp_path: Path) -> None:
    (tmp_path / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "_ignored.py").write_text("BROKEN = (", encoding="utf-8")

    (tmp_path / "royalroad_com.py").write_text(
        """
from __future__ import annotations
from gogetnovel.sites.base import DeclarativeAdapter

class RoyalRoadAdapter(DeclarativeAdapter):
    domains = ("royalroad.com",)
    language = "en"
    toc_chapter_selector = "table#chapters a"
    content_selector = "div.chapter-content"
""",
        encoding="utf-8",
    )

    (tmp_path / "ln.hako.vn.py").write_text(
        """
from __future__ import annotations
from gogetnovel.models import ChapterData
from gogetnovel.sites.base import SiteAdapter

class HakoAdapter(SiteAdapter):
    domains = ("ln.hako.vn", "docln.net")
    language = "vi"
    requires_playwright = True

    def parse_chapter(self, html: str, url: str) -> ChapterData:
        return ChapterData(title="Hako", body_markdown=html, url=url)
""",
        encoding="utf-8",
    )

    registry = SiteRegistry(package_dir=tmp_path, package_name="fake.sites")

    rr = registry.get("https://www.royalroad.com:443/fiction/55418/rock-falls")
    assert isinstance(rr, DeclarativeAdapter)
    assert rr.language == "en"

    hako = registry.get("https://docln.net/truyen/139")
    assert hako.requires_playwright is True
    assert hako.language == "vi"

    assert registry.find("https://unknown.example/story") is None
    with pytest.raises(AdapterMissingError) as exc_info:
        registry.get("https://www.unknown.example/story/1")
    assert exc_info.value.domain == "unknown.example"
    assert "gogetnovel probe" in str(exc_info.value)

    listed = registry.list_adapters()
    assert len(listed) == 2
    assert listed[0]["domains"] == ["docln.net", "ln.hako.vn"]
    assert listed[0]["supports_toc"] is False
    assert listed[1]["domains"] == ["royalroad.com"]
    assert listed[1]["supports_toc"] is True
