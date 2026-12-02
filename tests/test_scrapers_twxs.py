"""Feature 122 — the twxs.com.tw (繁體小說) adapter.

Two traps carry this module:

`test_the_latest_block_never_reaches_the_list` — the index page carries a decoy
`div.chapter-grid` holding the newest chapters **backwards**, before the real
`#chapter-main`. A flat scrape returns duplicates, last-chapter-first; the position key and the
contiguity proof are what keep them out.

`test_a_non_chapter_notice_entry_is_kept_in_place` — `read_<n>` is a reading position, not the
第N章 number (measured: read_112 is an author's 請假 notice, so read_153 = 第152章). The notice
stays in place; renumbering would shift every later index and misfile bodies on re-scan.

The browser is faked throughout — no test here launches Chrome or touches the network.

Fixtures are hand-built to the structure measured on the live site (OG via `property=`, an SEO
`meta[name=description]`, the backwards 最新章節 block, `#chapter-main`, a 同類推薦 block pointing
at another slug, the `<p>`-only `article#content`, prev/next nav outside it) with invented
filler text — no novel text lives in this repo.
"""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from noveltrans.browser import BrowserUnavailableError
from noveltrans.cf_browser import BrowserSessionError
from noveltrans.errors import ObfuscatedContentError, ScrapeError
from noveltrans.models import ChapterRef
from noveltrans.scrapers import ADAPTERS, adapter_for_url
from noveltrans.scrapers.base import HttpClient
from noveltrans.scrapers.twxs import (
    ORIGIN,
    TwxsAdapter,
    chapter_positions,
    chapter_url,
    latest_position,
    parse_chapter,
    parse_chapter_list,
    parse_metadata,
    read_url,
    slug,
)
from tests.conftest import load_fixture

SLUG = "twxscomCeShi_JiaXiaoShuo2501234567"
OTHER_SLUG = "twxscomLingYiBen_JiaShu2507654321"
N = 20  # positions in the fixture novel
NOTICE = 8  # position of the author's 請假 notice

READ_URL = f"{ORIGIN}/{SLUG}/"
ALL_FORMS = (
    READ_URL,
    f"https://twxs.com.tw/{SLUG}/",
    f"http://www.twxs.com.tw/{SLUG}/",
    f"https://m.twxs.com.tw/{SLUG}/",
    f"https://amp.twxs.com.tw/{SLUG}/",
    f"{ORIGIN}/{SLUG}",
    f"{ORIGIN}/{SLUG}/read_12.html",
)

TITLE = "假的小說"
AUTHOR = "假名作者"
COVER = "https://www.kanqizw.org/img/999999.jpg"
SYNOPSIS_MARKER = "主角在山村醒來"
SEO_MARKER = "網友上傳轉載"


def ch_title(position: int) -> str:
    if position == NOTICE:
        return "請假一天，明天補更"
    return f"第{position if position < NOTICE else position - 1}章 假標題{position}"


def ch_url(position: int) -> str:
    return f"{ORIGIN}/{SLUG}/read_{position}.html"


def fx(name: str) -> str:
    return load_fixture("twxs", name)


class _FakeSession:
    """Stands in for BrowserSession: serves fixtures by URL, records what was asked."""

    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.requested: list[str] = []
        self.closed = False

    def get_html(self, url: str) -> str:
        self.requested.append(url)
        if url not in self.pages:
            raise AssertionError(f"adapter fetched an unexpected URL: {url}")
        return self.pages[url]

    def close(self) -> None:
        self.closed = True


def make_adapter(**overrides: str) -> tuple[TwxsAdapter, _FakeSession]:
    pages = {
        READ_URL: fx("index.html"),
        ch_url(1): fx("chapter.html"),
        # Present but must NEVER be requested while fetching chapter 1 (its 下一章 target).
        ch_url(2): fx("chapter_title_echo.html"),
        ch_url(NOTICE): fx("chapter_notice.html"),
    }
    pages.update(overrides)
    adapter = TwxsAdapter(HttpClient(delay_seconds=0))
    session = _FakeSession(pages)
    adapter._session = session  # never launches a browser
    return adapter, session


def capture_status(adapter: TwxsAdapter) -> list[str]:
    messages: list[str] = []
    adapter.on_status = messages.append
    return messages


def body_of(fixture: str, title: str = "第1章 假標題1") -> str:
    return parse_chapter(fx(fixture), title, ch_url(1))


class TestUrlDerivation:
    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_slug_from_every_paste_form(self, url):
        assert slug(url) == SLUG

    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_every_paste_form_folds_to_one_identity(self, url):
        """`Library.find_by_url` is string equality — one novel must be one project."""
        assert read_url(url) == READ_URL

    def test_a_slug_with_digits_after_the_prefix(self):
        assert slug(f"{ORIGIN}/twxscom80NianDai_JinLiFuQi2503637981/") == (
            "twxscom80NianDai_JinLiFuQi2503637981"
        )

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "not a url",
            f"{ORIGIN}/",
            f"{ORIGIN}/category/qita.html",
            f"{ORIGIN}/user/mark/add.html?novelid=1234567",
            f"{ORIGIN}/sitemap/pc/index.xml",
            f"https://example.com/{SLUG}/",
        ],
    )
    def test_slug_raises_on_a_non_novel_url(self, url):
        with pytest.raises(ScrapeError):
            slug(url)

    def test_chapter_url_is_built_from_the_position(self):
        assert chapter_url(f"https://m.twxs.com.tw/{SLUG}/", 7) == ch_url(7)


class TestMetadata:
    def test_reads_the_opengraph_block(self):
        meta = parse_metadata(fx("index.html"), READ_URL, "twxs")
        assert meta.title == TITLE
        assert meta.author == AUTHOR
        assert meta.cover_url == COVER
        assert meta.site == "twxs"
        assert meta.source_lang == "zh"

    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_url_is_always_canonical(self, url):
        assert parse_metadata(fx("index.html"), url, "twxs").url == READ_URL

    def test_description_is_og_not_the_seo_meta(self):
        """Backwards from ttks: here og:description is the synopsis and the plain
        `description` meta is boilerplate."""
        description = parse_metadata(fx("index.html"), READ_URL, "twxs").description
        assert SYNOPSIS_MARKER in description
        assert SEO_MARKER not in description

    def test_falls_back_to_the_visible_book_box(self):
        meta = parse_metadata(fx("index_no_og.html"), READ_URL, "twxs")
        assert meta.title == TITLE
        assert meta.author == AUTHOR
        assert SYNOPSIS_MARKER in meta.description
        assert SEO_MARKER not in meta.description
        assert "\n" not in meta.description

    def test_raises_when_no_title_anywhere(self):
        with pytest.raises(ScrapeError, match="title"):
            parse_metadata(fx("index_no_title.html"), READ_URL, "twxs")

    def test_cover_url_is_stored_unmodified(self):
        """The cover lives on another host; it is stored as given."""
        assert parse_metadata(fx("index.html"), READ_URL, "twxs").cover_url == COVER


class TestChapterList:
    def test_the_latest_block_never_reaches_the_list(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert len(refs) == N
        assert len({r.url for r in refs}) == N

    def test_the_list_comes_out_ascending(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert chapter_positions(refs) == list(range(1, N + 1))

    def test_index_is_dense_and_positional(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert [r.index for r in refs] == list(range(N))

    def test_positions_come_from_the_url_not_the_title(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert refs[-1].title == ch_title(N)
        assert refs[-1].title.startswith(f"第{N - 1}章")  # the drift is real
        assert refs[-1].url == ch_url(N)

    def test_a_non_chapter_notice_entry_is_kept_in_place(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert refs[NOTICE - 1].title == ch_title(NOTICE)
        assert refs[NOTICE - 1].url == ch_url(NOTICE)
        assert refs[NOTICE].url == ch_url(NOTICE + 1)

    def test_a_foreign_novels_anchor_is_not_a_chapter(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert all(OTHER_SLUG not in r.url for r in refs)

    def test_the_flat_fallback_comes_out_ascending(self):
        refs = parse_chapter_list(fx("index_no_main.html"), SLUG, READ_URL)
        assert chapter_positions(refs) == list(range(1, N + 1))

    def test_raises_when_there_is_no_list(self):
        with pytest.raises(ScrapeError, match="Chapter list not found"):
            parse_chapter_list(fx("index_no_chapters.html"), SLUG, READ_URL)

    def test_urls_are_absolute_on_www(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, f"https://m.twxs.com.tw/{SLUG}/")
        assert all(r.url.startswith(f"{ORIGIN}/{SLUG}/read_") for r in refs)

    def test_every_ref_is_titled(self):
        refs = parse_chapter_list(fx("index.html"), SLUG, READ_URL)
        assert all(r.title for r in refs)


class TestLatestPosition:
    def test_read_off_the_url_not_the_name(self):
        assert latest_position(fx("index.html"), SLUG) == N

    def test_a_foreign_slug_is_not_this_novels_length(self):
        assert latest_position(fx("index.html"), OTHER_SLUG) is None

    def test_none_when_the_page_does_not_say(self):
        assert latest_position(fx("index_no_og.html"), SLUG) is None


class TestContiguityGuard:
    def test_a_gap_raises(self):
        adapter, _ = make_adapter(**{READ_URL: fx("index_gap.html")})
        with pytest.raises(ScrapeError, match="không liền mạch"):
            adapter.fetch_chapter_list(READ_URL)

    def test_only_the_latest_block_raises(self):
        adapter, _ = make_adapter(**{READ_URL: fx("index_only_recent.html")})
        with pytest.raises(ScrapeError, match="không liền mạch"):
            adapter.fetch_chapter_list(READ_URL)

    def test_a_complete_list_is_not_reported_as_short(self):
        adapter, _ = make_adapter()
        messages = capture_status(adapter)
        assert len(adapter.fetch_chapter_list(READ_URL)) == N
        assert not any("⚠️" in m for m in messages)

    def test_a_short_but_contiguous_list_is_kept_and_reported(self):
        """The site caches its TOC: a short prefix is safe to keep, but never silently."""
        adapter, _ = make_adapter(**{READ_URL: index_cut_to(15)})
        messages = capture_status(adapter)
        refs = adapter.fetch_chapter_list(READ_URL)
        assert len(refs) == 15
        assert any(f"15/{N}" in m for m in messages)

    def test_a_list_longer_than_the_advertised_latest_is_not_refused(self):
        markup = fx("index.html").replace(
            f'content="{ORIGIN}/{SLUG}/read_{N}.html"', f'content="{ORIGIN}/{SLUG}/read_5.html"'
        )
        adapter, _ = make_adapter(**{READ_URL: markup})
        messages = capture_status(adapter)
        assert len(adapter.fetch_chapter_list(READ_URL)) == N
        assert not any("⚠️" in m for m in messages)

    def test_the_advertised_latest_url_is_never_fetched(self):
        adapter, session = make_adapter()
        adapter.fetch_chapter_list(READ_URL)
        assert ch_url(N) not in session.requested


def index_cut_to(keep: int) -> str:
    """index.html with only positions 1..keep anywhere on the page (og tags untouched)."""
    soup = BeautifulSoup(fx("index.html"), "lxml")
    for anchor in soup.select("a[href]"):
        href = anchor.get("href") or ""
        if f"/{SLUG}/read_" in href:
            position = int(href.rsplit("_", 1)[1].split(".")[0])
            if position > keep:
                anchor.decompose()
    return str(soup)


class TestChapterContent:
    def test_paragraphs_are_separated_by_blank_lines(self):
        text = body_of("chapter.html")
        assert text.split("\n\n")[0] == "林某是被疼醒的。"
        assert len(text.split("\n\n")) == 8

    def test_no_leading_or_trailing_blank(self):
        text = body_of("chapter.html")
        assert text == text.strip()

    @pytest.mark.parametrize("junk", ["上一章", "下一章", "目錄", "報錯", "加入書籤", "首頁"])
    def test_navigation_and_breadcrumb_never_leak(self, junk):
        assert junk not in body_of("chapter.html")

    def test_scripts_inside_the_article_are_dropped(self):
        assert "假廣告腳本" not in body_of("chapter.html")

    def test_a_title_echo_is_dropped(self):
        text = body_of("chapter_title_echo.html")
        assert not text.startswith("第1章")
        assert text.startswith("林某是被疼醒的。")

    def test_a_non_matching_title_never_strips_the_first_line(self):
        text = body_of("chapter_title_echo.html", title="完全不同的標題")
        assert text.startswith("第1章 假標題1")

    def test_the_bare_text_fallback_reads_a_p_less_body(self):
        text = body_of("chapter_no_p.html")
        assert text.split("\n\n") == [
            "林某是被疼醒的。",
            "後腦勺像被磚頭拍了一下。",
            "“這是哪裡？”他問道。",
        ]

    def test_raises_when_the_body_is_empty(self):
        with pytest.raises(ScrapeError, match="empty"):
            body_of("chapter_empty.html")

    def test_empty_content_is_not_reported_as_obfuscated(self):
        with pytest.raises(ScrapeError) as exc:
            body_of("chapter_empty.html")
        assert not isinstance(exc.value, ObfuscatedContentError)

    def test_raises_when_there_is_no_article(self):
        with pytest.raises(ScrapeError, match="not found"):
            parse_chapter("<html><body><p>x</p></body></html>", "t", ch_url(1))

    def test_the_notice_page_parses_like_any_chapter(self):
        text = parse_chapter(fx("chapter_notice.html"), ch_title(NOTICE), ch_url(NOTICE))
        assert text == "今天身體不適，請假一天。\n\n明天補更兩章，抱歉。"


class TestRegistry:
    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_matches_every_paste_form(self, url):
        assert TwxsAdapter.matches(url)

    @pytest.mark.parametrize(
        "url",
        [
            f"{ORIGIN}/",
            f"{ORIGIN}/category/qita.html",
            f"{ORIGIN}/rank.html",
            f"{ORIGIN}/user/mark/add.html?novelid=1234567",
            f"{ORIGIN}/sitemap/pc/index.xml",
            "https://www.kanqizw.org/img/999999.jpg",
            f"https://www.twxs.com/{SLUG}/",  # missing .tw
            f"https://www.twxsXcom.tw/{SLUG}/",  # unescaped-dot trap
        ],
    )
    def test_rejects_non_novel_urls(self, url):
        assert not TwxsAdapter.matches(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://twkan.com/book/114283.html",
            "https://twkan.com/txt/114283/9527",
            "https://ttks.tw/novel/chapters/daqiandingliutaohunfumaye/index.html",
            "https://www.novel543.com/0802691255",
            "https://www.timotxt.com/2608569069/",
            "https://sto9.com/book/13908/index.html",
            "https://www.69shuba.com/book/59024/",
            "https://m.bqg5.com/4_4217/",
        ],
    )
    def test_does_not_steal_a_neighbours_urls(self, url):
        assert not TwxsAdapter.matches(url)
        adapter = adapter_for_url(url, HttpClient(delay_seconds=0))
        assert adapter is not None and not isinstance(adapter, TwxsAdapter)

    def test_adapter_for_url_routes_twxs_to_this_adapter(self):
        adapter = adapter_for_url(READ_URL, HttpClient(delay_seconds=0))
        assert isinstance(adapter, TwxsAdapter)

    def test_the_adapter_is_registered(self):
        """Catches a forgotten `_import_adapters()` edit."""
        assert TwxsAdapter in ADAPTERS

    def test_content_is_not_pre_translated(self):
        assert TwxsAdapter.content_is_translated is False


class TestAdapterWiring:
    def test_a_full_scan_costs_exactly_one_navigation(self):
        adapter, session = make_adapter()
        adapter.fetch_metadata(READ_URL)
        adapter.fetch_chapter_list(READ_URL)
        assert session.requested == [READ_URL]

    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_metadata_from_any_paste_form_hits_the_www_index(self, url):
        adapter, session = make_adapter()
        assert adapter.fetch_metadata(url).title == TITLE
        assert session.requested == [READ_URL]

    def test_a_chapter_fetches_exactly_one_page_and_never_follows_next(self):
        adapter, session = make_adapter()
        adapter.fetch_chapter(ChapterRef(index=0, title=ch_title(1), url=ch_url(1)))
        assert session.requested == [ch_url(1)]


class TestBrowserPath:
    def test_constructing_never_launches_a_browser(self):
        assert TwxsAdapter(HttpClient(delay_seconds=0))._session is None

    def test_close_is_safe_before_any_fetch(self):
        TwxsAdapter(HttpClient(delay_seconds=0)).close()

    def test_close_releases_the_session_and_is_idempotent(self):
        adapter, session = make_adapter()
        adapter.close()
        adapter.close()
        assert session.closed
        assert adapter._session is None

    def test_one_session_is_reused_across_chapters(self):
        adapter, session = make_adapter()
        adapter.fetch_chapter(ChapterRef(index=0, title=ch_title(1), url=ch_url(1)))
        adapter.fetch_chapter(ChapterRef(index=7, title=ch_title(NOTICE), url=ch_url(NOTICE)))
        assert adapter._session is session

    def test_the_user_is_warned_before_chrome_appears(self, monkeypatch):
        adapter = TwxsAdapter(HttpClient(delay_seconds=0))
        messages = capture_status(adapter)
        monkeypatch.setattr(
            "noveltrans.scrapers.twxs.BrowserSession",
            lambda **kw: _FakeSession({READ_URL: fx("index.html")}),
        )
        adapter._get_html(READ_URL)
        assert any("Cloudflare" in m for m in messages)

    def test_the_configured_delay_is_passed_through(self, monkeypatch):
        seen: dict = {}

        def record(**kwargs):
            seen.update(kwargs)
            return _FakeSession({READ_URL: fx("index.html")})

        monkeypatch.setattr("noveltrans.scrapers.twxs.BrowserSession", record)
        TwxsAdapter(HttpClient(delay_seconds=2.5))._get_html(READ_URL)
        assert seen["delay_seconds"] == 2.5
        assert seen["headless"] is False

    def test_a_missing_browser_says_how_to_install_one(self, monkeypatch):
        adapter, session = make_adapter()

        def boom(_url):
            raise BrowserUnavailableError("no playwright")

        monkeypatch.setattr(session, "get_html", boom)
        with pytest.raises(ScrapeError) as exc:
            adapter.fetch_metadata(READ_URL)
        assert "Chrome" in str(exc.value) and "playwright install" in str(exc.value)

    def test_a_dead_session_says_to_retry(self, monkeypatch):
        adapter, session = make_adapter()

        def boom(_url):
            raise BrowserSessionError("window closed")

        monkeypatch.setattr(session, "get_html", boom)
        with pytest.raises(ScrapeError, match="Thử tải lại"):
            adapter.fetch_metadata(READ_URL)


# Deselected by default (`addopts = "-m 'not live'"`). Drift detector; launches a real Chrome:
# `pytest -m live tests/test_scrapers_twxs.py`.
LIVE_URL = f"{ORIGIN}/twxscomDouLuo_WoXiangWuHunDianJuTouLiaoYuanZhuJuQing2503445867/"


@pytest.mark.live
class TestLive:
    @pytest.fixture(scope="class")
    def adapter(self):
        adapter = TwxsAdapter(HttpClient(delay_seconds=1.5))
        try:
            yield adapter
        finally:
            adapter.close()

    @pytest.fixture(scope="class")
    def refs(self, adapter):
        return adapter.fetch_chapter_list(LIVE_URL)

    def test_metadata(self, adapter):
        meta = adapter.fetch_metadata(LIVE_URL)
        assert meta.title and meta.author
        assert meta.source_lang == "zh"
        assert meta.url == LIVE_URL
        assert SEO_MARKER not in meta.description

    def test_the_chapter_list_is_complete_and_contiguous(self, refs):
        assert len(refs) >= 153
        assert chapter_positions(refs) == list(range(1, len(refs) + 1))
        assert len({r.url for r in refs}) == len(refs)

    def test_the_advertised_latest_position_matches_the_list_length(self, adapter, refs):
        """Report-only in the adapter; if the site's cache turns this red, drop the assert."""
        markup = adapter._index_page(LIVE_URL)
        assert latest_position(markup, slug(LIVE_URL)) == len(refs)

    def test_the_notice_entry_is_still_in_place(self, refs):
        assert "請假" in refs[111].title

    def test_a_chapter_comes_back_whole_without_navigation(self, adapter, refs):
        text = adapter.fetch_chapter(refs[0])
        assert len(text) > 1000
        for junk in ("上一章", "下一章", "目錄", "報錯"):
            assert junk not in text

    def test_a_short_consecutive_walk_survives_the_default_delay(self, adapter, refs):
        for ref in refs[:10]:
            assert len(adapter.fetch_chapter(ref)) > 500
