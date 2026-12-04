"""Feature 125 — the pinellianovel.com (半夏小說) adapter.

Three traps on the chapter pages carry this module:

`TestIcons` — characters are replaced by `<i class="icon-N">` glyphs from an icon font. Dropping
the tag loses the character; the site's own table decodes it, and an unknown code is an error.

`TestOrientation` — the server sends `p.js-reversed-text` paragraphs reversed; `reader.js` flips
them but marks `is-text-ready` only a frame later. Raw and rendered markup must decode the same.

`TestPagination` — one chapter spans `<chapid>.html`, `<chapid>_2.html`, …; only 下一頁 links into
the same chapter are followed.

The browser is faked throughout — no test here launches Chrome or touches the network. Fixtures
are hand-built to the structure measured on the live site with invented text.
"""

from __future__ import annotations

import pytest

from noveltrans.browser import BrowserUnavailableError
from noveltrans.cf_browser import BrowserSessionError
from noveltrans.errors import ObfuscatedContentError, ScrapeError
from noveltrans.models import ChapterRef
from noveltrans.scrapers import ADAPTERS, adapter_for_url
from noveltrans.scrapers.base import HttpClient
from noveltrans.scrapers.pinellianovel import (
    ICON_MAP,
    ICON_MAP_URL,
    MAX_PAGES,
    ORIGIN,
    PinellianovelAdapter,
    UnknownIconError,
    book_id,
    chapter_url,
    latest_chapter_url,
    next_page_url,
    parse_chapter_list,
    parse_icon_map,
    parse_metadata,
    parse_page,
    read_url,
    toc_positions,
)
from tests.conftest import load_fixture

BOOK = "TeStBk1"
OTHER = "OtHeRb2"
N = 12
CHAPIDS = [f"cH{i:02d}xYz" for i in range(1, N + 1)]
READ_URL = f"{ORIGIN}/books/{BOOK}.html"


def ch_url(pos: int, page: int = 1) -> str:
    suffix = "" if page == 1 else f"_{page}"
    return f"{ORIGIN}/books/{BOOK}/{CHAPIDS[pos - 1]}{suffix}.html"


ALL_FORMS = (
    READ_URL,
    f"https://pinellianovel.com/books/{BOOK}.html",
    f"http://www.pinellianovel.com/books/{BOOK}.html",
    f"{ORIGIN}/books/{BOOK}",
    ch_url(3),
    ch_url(3, 2),
    f"https://pinellia.bestzhufu.com/books/{BOOK}/{CHAPIDS[0]}_2.html",
)


def fx(name: str) -> str:
    return load_fixture("pinellianovel", name)


# What chapter 1 must decode to, page by page (fixture text; icons 119 她, 116 光, 81 露, 12 女).
PAGE_1 = [
    "主角推開木門，屋裡一片安靜。-1",
    "“有人嗎？”他小聲問。-1",
    "她說：“這裡的光線不太好。”（1）",
    "小露點點頭，沒有說話。（1）",
    "“走吧，女孩們在等。”（1）",
    "窗外下起了雨。（1）",
]
PAGE_2 = [p.replace("-1", "-2").replace("（1）", "（2）") for p in PAGE_1]


class _FakeSession:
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


class _FakeClient(HttpClient):
    def __init__(self, script: str | Exception):
        super().__init__(delay_seconds=0)
        self.script = script
        self.requested: list[str] = []

    def get_html(self, url: str, **kwargs) -> str:
        self.requested.append(url)
        if isinstance(self.script, Exception):
            raise self.script
        return self.script


def make_adapter(client: HttpClient | None = None, **overrides: str):
    pages = {
        READ_URL: fx("index.html"),
        ch_url(1): fx("chapter_1.html"),
        ch_url(1, 2): fx("chapter_1_2.html"),
        # Chapter 1's last page links here (下一章); it must never be requested for chapter 1.
        ch_url(2): fx("chapter_2.html"),
    }
    pages.update(overrides)
    adapter = PinellianovelAdapter(client or HttpClient(delay_seconds=0))
    session = _FakeSession(pages)
    adapter._session = session
    return adapter, session


def capture_status(adapter) -> list[str]:
    messages: list[str] = []
    adapter.on_status = messages.append
    return messages


def ref(pos: int) -> ChapterRef:
    return ChapterRef(index=pos - 1, title=f"第{pos}章 假標題{pos}", url=ch_url(pos))


class TestUrlDerivation:
    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_every_paste_form_folds_to_one_identity(self, url):
        """`Library.find_by_url` is string equality — one novel must be one project."""
        assert book_id(url) == BOOK
        assert read_url(url) == READ_URL

    def test_a_foreign_url_is_refused(self):
        with pytest.raises(ScrapeError):
            book_id("https://www.twxs.com.tw/books/ABC.html")

    @pytest.mark.parametrize(
        "href",
        [
            f"/books/{BOOK}/{CHAPIDS[0]}.html",
            f"/books/{BOOK}/{CHAPIDS[0]}_2.html",
            f"https://pinellia.bestzhufu.com/books/{BOOK}/{CHAPIDS[0]}_3.html",
        ],
    )
    def test_chapter_hrefs_normalise_to_page_one_on_www(self, href):
        assert chapter_url(href) == ch_url(1)

    def test_a_book_href_is_not_a_chapter(self):
        assert chapter_url(f"/books/{BOOK}.html") is None


class TestRegistration:
    def test_registered(self):
        assert PinellianovelAdapter in ADAPTERS

    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_every_paste_form_routes_here(self, url):
        assert isinstance(adapter_for_url(url, HttpClient()), PinellianovelAdapter)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.pinellianovel.com/",
            "https://www.pinellianovel.com/sortlist/dushi/1.html",
            "https://www.pinellianovel.com/author/x/",
        ],
    )
    def test_non_book_pages_are_not_claimed(self, url):
        assert PinellianovelAdapter.matches(url) is False

    def test_no_other_adapter_claims_these_urls(self):
        for adapter_cls in ADAPTERS:
            if adapter_cls is PinellianovelAdapter:
                continue
            for url in ALL_FORMS:
                assert not adapter_cls.matches(url), (adapter_cls.name, url)


class TestMetadata:
    def test_fields(self):
        meta = parse_metadata(fx("index.html"), ch_url(3, 2), "pinellianovel")
        assert meta.url == READ_URL
        assert meta.site == "pinellianovel"
        assert meta.title == "假的小說"
        assert meta.author == "假名作者"
        assert meta.cover_url == f"https://imgs.pinellianovel.com/images/xx/{BOOK}/{BOOK}s.jpg"
        assert meta.source_lang == "zh"

    def test_the_synopsis_drops_the_site_appended_preview(self):
        description = parse_metadata(fx("index.html"), READ_URL, "x").description
        assert description == (
            "【測試+日常】\n\n主角在山村醒來，發現自己能聽見石頭說話。\n\n於是他決定去城裡看看。"
        )

    def test_the_seo_og_description_is_never_the_synopsis(self):
        description = parse_metadata(fx("index.html"), READ_URL, "x").description
        assert "已更新" not in description and "預覽" not in description

    def test_an_authors_own_separator_is_kept(self):
        """Cut only on evidence: the tail must be the OG preview."""
        description = parse_metadata(fx("index_author_separator.html"), READ_URL, "x").description
        assert description.endswith("作者自己寫的第二段，不是預覽。")
        assert "---------" in description

    def test_without_og_the_visible_book_box_is_used(self):
        meta = parse_metadata(fx("index_no_og.html"), READ_URL, "x")
        assert meta.title == "假的小說"
        assert meta.author == "假名作者"
        assert meta.cover_url.endswith(f"{BOOK}s.jpg")
        # No OG preview to prove the tail is the site's → kept rather than guessed away.
        assert "主角在山村醒來" in meta.description

    def test_no_title_is_an_error(self):
        markup = fx("index_no_og.html").replace('<h1 class="info-title"> 假的小說 </h1>', "")
        with pytest.raises(ScrapeError, match="title"):
            parse_metadata(markup, READ_URL, "x")


class TestChapterList:
    def test_reading_order_and_titles(self):
        refs = parse_chapter_list(fx("index.html"), BOOK, READ_URL)
        assert [r.index for r in refs] == list(range(N))
        assert [r.url for r in refs] == [ch_url(p) for p in range(1, N + 1)]
        assert refs[0].title == "第1章 假標題1"

    def test_the_latest_block_never_reaches_the_list(self):
        refs = parse_chapter_list(fx("index.html"), BOOK, READ_URL)
        assert len(refs) == N
        assert len({r.url for r in refs}) == N

    def test_a_descending_catalog_still_reads_in_order(self):
        """`info.js` may have re-sorted the DOM from a persisted localStorage setting."""
        asc = parse_chapter_list(fx("index.html"), BOOK, READ_URL)
        desc = parse_chapter_list(fx("index_desc.html"), BOOK, READ_URL)
        assert desc == asc

    def test_a_repeated_title_number_keeps_its_position(self):
        """Measured live: position 373 is titled 第372章 a second time."""
        refs = parse_chapter_list(fx("index.html"), BOOK, READ_URL)
        assert refs[8].title == "第8章 假標題9"
        assert refs[8].url == ch_url(9)

    def test_other_books_are_ignored(self):
        refs = parse_chapter_list(fx("index.html"), BOOK, READ_URL)
        assert all(OTHER not in r.url for r in refs)

    def test_items_without_a_number_are_an_error_not_a_guess(self):
        with pytest.raises(ScrapeError, match="Chapter list not found"):
            parse_chapter_list(fx("index_no_numbers.html"), BOOK, READ_URL)

    def test_positions(self):
        assert toc_positions(fx("index.html"), BOOK) == list(range(1, N + 1))
        assert 5 not in toc_positions(fx("index_gap.html"), BOOK)

    def test_latest_chapter_url(self):
        assert latest_chapter_url(fx("index.html"), BOOK) == ch_url(N)
        assert latest_chapter_url(fx("index_no_og.html"), BOOK) is None


class TestIcons:
    def test_icons_are_decoded(self):
        assert parse_page(fx("chapter_1.html"), ch_url(1)) == PAGE_1

    def test_no_icon_markup_or_private_use_glyph_survives(self):
        text = "".join(parse_page(fx("chapter_1.html"), ch_url(1)))
        assert "icon" not in text
        assert not any("" <= c <= "" for c in text)

    def test_an_unknown_code_is_an_error_not_a_dropped_character(self):
        with pytest.raises(UnknownIconError) as exc:
            parse_page(fx("chapter_unknown_icon.html"), ch_url(1))
        assert exc.value.codes == {999}
        assert "icon-999" in str(exc.value)

    def test_unknown_icon_is_not_the_obfuscation_repair_error(self):
        """ObfuscatedContentError offers the residual-character repair, which cannot help."""
        assert not issubclass(UnknownIconError, ObfuscatedContentError)
        assert issubclass(UnknownIconError, ScrapeError)

    def test_the_snapshot(self):
        assert len(ICON_MAP) == 195
        assert ICON_MAP[1] == "成"
        assert ICON_MAP[12] == "女"
        assert ICON_MAP[119] == "她"
        assert ICON_MAP[195] == "喘"

    def test_parse_icon_map_reads_the_site_asset_format(self):
        script = '(function(){window.ModernReaderIconMap={"01":"成","12":"女","196":"新"};})();'
        assert parse_icon_map(script) == {1: "成", 12: "女", 196: "新"}

    def test_parse_icon_map_rejects_junk(self):
        with pytest.raises(ScrapeError):
            parse_icon_map("<html>Just a moment...</html>")


class TestOrientation:
    def test_raw_server_markup_decodes_like_the_rendered_page(self):
        """The server reverses each js-reversed-text paragraph; reader.js flips it back."""
        assert parse_page(fx("chapter_1_raw.html"), ch_url(1)) == PAGE_1

    def test_rendered_text_without_the_ready_class_is_not_flipped(self):
        """`is-text-ready` arrives a frame after the flip — its absence proves nothing."""
        assert parse_page(fx("chapter_1_ready_none.html"), ch_url(1)) == PAGE_1

    def test_an_undecidable_page_is_an_error(self):
        with pytest.raises(ScrapeError, match="chiều đọc"):
            parse_page(fx("chapter_tie.html"), ch_url(1))

    def test_the_report_button_never_reaches_the_text(self):
        assert "回報" not in "".join(parse_page(fx("chapter_1.html"), ch_url(1)))


class TestPagination:
    def test_next_page_of_the_same_chapter(self):
        assert next_page_url(fx("chapter_1.html"), ch_url(1)) == ch_url(1, 2)

    def test_next_chapter_is_not_a_next_page(self):
        assert next_page_url(fx("chapter_1_2.html"), ch_url(1, 2)) is None
        assert next_page_url(fx("chapter_last.html"), ch_url(N)) is None

    def test_a_mirror_only_link_is_normalised_to_www(self):
        markup = fx("chapter_1.html").replace(
            f'href="{ch_url(1, 2)}" id="next_url"', f'href="{READ_URL}" id="next_url"'
        )
        assert next_page_url(markup, ch_url(1)) == ch_url(1, 2)

    def test_fetch_chapter_joins_every_page_and_stops(self):
        adapter, session = make_adapter()
        text = adapter.fetch_chapter(ref(1))
        assert text == "\n\n".join(PAGE_1 + PAGE_2)
        assert session.requested == [ch_url(1), ch_url(1, 2)]

    def test_a_single_page_chapter(self):
        adapter, session = make_adapter()
        assert adapter.fetch_chapter(ref(2))
        assert session.requested == [ch_url(2)]

    def test_a_runaway_chapter_stops_at_the_cap(self):
        class Endless(_FakeSession):
            def get_html(self, url):
                self.requested.append(url)
                page = int(url.rsplit("_", 1)[1][:-5]) if "_" in url.rsplit("/", 1)[1] else 1
                return fx("chapter_1.html").replace(ch_url(1, 2), ch_url(1, page + 1))

        adapter = PinellianovelAdapter(HttpClient(delay_seconds=0))
        adapter._session = Endless({})
        with pytest.raises(ScrapeError, match=str(MAX_PAGES)):
            adapter.fetch_chapter(ref(1))
        assert len(adapter._session.requested) == MAX_PAGES

    def test_an_empty_chapter_is_an_error(self):
        adapter, _ = make_adapter(**{ch_url(1): fx("chapter_empty.html")})
        with pytest.raises(ScrapeError, match="empty"):
            adapter.fetch_chapter(ref(1))


class TestAdapter:
    def test_one_navigation_serves_metadata_and_toc(self):
        adapter, session = make_adapter()
        adapter.fetch_metadata(ch_url(4))
        refs = adapter.fetch_chapter_list(READ_URL)
        assert len(refs) == N
        assert session.requested == [READ_URL]

    def test_a_gap_is_refused(self):
        adapter, _ = make_adapter(**{READ_URL: fx("index_gap.html")})
        with pytest.raises(ScrapeError, match="không liền mạch"):
            adapter.fetch_chapter_list(READ_URL)

    def test_a_lagging_toc_is_reported_not_refused(self):
        markup = fx("index.html").replace(f"{CHAPIDS[-1]}.html", "NotInToc.html", 1)
        adapter, _ = make_adapter(**{READ_URL: markup})
        messages = capture_status(adapter)
        assert len(adapter.fetch_chapter_list(READ_URL)) == N
        assert any("⚠️" in m for m in messages)

    def test_an_up_to_date_toc_is_silent(self):
        adapter, _ = make_adapter()
        messages = capture_status(adapter)
        adapter.fetch_chapter_list(READ_URL)
        assert not any("⚠️" in m for m in messages)

    def test_an_unknown_icon_refreshes_the_map_once(self):
        client = _FakeClient('window.ModernReaderIconMap={"999":"新"};')
        adapter, _ = make_adapter(client, **{ch_url(1): fx("chapter_unknown_icon.html")})
        text = adapter.fetch_chapter(ref(1))
        assert "她說新好" in text
        assert client.requested == [ICON_MAP_URL]
        adapter.fetch_chapter(ref(1))
        assert client.requested == [ICON_MAP_URL]  # merged map reused, no second fetch

    def test_an_icon_unknown_to_the_live_map_too_is_an_error(self):
        client = _FakeClient('window.ModernReaderIconMap={"01":"成"};')
        adapter, _ = make_adapter(client, **{ch_url(1): fx("chapter_unknown_icon.html")})
        with pytest.raises(UnknownIconError):
            adapter.fetch_chapter(ref(1))
        with pytest.raises(UnknownIconError):
            adapter.fetch_chapter(ref(1))
        assert client.requested == [ICON_MAP_URL]

    def test_a_failed_map_refresh_is_a_scrape_error(self):
        client = _FakeClient(ScrapeError("boom", ICON_MAP_URL))
        adapter, _ = make_adapter(client, **{ch_url(1): fx("chapter_unknown_icon.html")})
        with pytest.raises(ScrapeError, match="bảng giải mã"):
            adapter.fetch_chapter(ref(1))

    def test_known_icons_never_touch_the_network(self):
        client = _FakeClient(AssertionError("no fetch expected"))
        adapter, _ = make_adapter(client)
        adapter.fetch_chapter(ref(1))
        assert client.requested == []

    def test_close_is_idempotent(self):
        adapter, session = make_adapter()
        adapter.close()
        adapter.close()
        assert session.closed
        assert adapter._session is None

    def test_the_user_is_warned_before_chrome_appears(self, monkeypatch):
        adapter = PinellianovelAdapter(HttpClient(delay_seconds=0))
        messages = capture_status(adapter)
        monkeypatch.setattr(
            "noveltrans.scrapers.pinellianovel.BrowserSession",
            lambda **kw: _FakeSession({READ_URL: fx("index.html")}),
        )
        adapter._get_html(READ_URL)
        assert any("Cloudflare" in m for m in messages)

    def test_the_configured_delay_is_passed_through(self, monkeypatch):
        seen: dict = {}

        def record(**kwargs):
            seen.update(kwargs)
            return _FakeSession({READ_URL: fx("index.html")})

        monkeypatch.setattr("noveltrans.scrapers.pinellianovel.BrowserSession", record)
        PinellianovelAdapter(HttpClient(delay_seconds=2.5))._get_html(READ_URL)
        assert seen == {"headless": False, "delay_seconds": 2.5}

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
# `pytest -m live tests/test_scrapers_pinellianovel.py`.
LIVE_URL = f"{ORIGIN}/books/HHiurWh.html"


@pytest.mark.live
class TestLive:
    @pytest.fixture(scope="class")
    def adapter(self):
        adapter = PinellianovelAdapter(HttpClient(delay_seconds=1.5))
        try:
            yield adapter
        finally:
            adapter.close()

    @pytest.fixture(scope="class")
    def refs(self, adapter):
        return adapter.fetch_chapter_list(LIVE_URL)

    def test_metadata(self, adapter):
        meta = adapter.fetch_metadata(LIVE_URL)
        assert meta.title and meta.author and meta.cover_url
        assert meta.url == LIVE_URL
        assert "已更新" not in meta.description
        assert not meta.description.rstrip().endswith("…")

    def test_the_chapter_list_is_complete_and_contiguous(self, adapter, refs):
        assert len(refs) >= 399
        assert toc_positions(adapter._index_page(LIVE_URL), "HHiurWh") == list(
            range(1, len(refs) + 1)
        )
        assert len({r.url for r in refs}) == len(refs)

    def test_the_snapshot_still_matches_the_live_map(self, adapter):
        live = parse_icon_map(adapter.client.get_html(ICON_MAP_URL))
        assert {k: v for k, v in live.items() if k in ICON_MAP} == ICON_MAP

    def test_a_chapter_spans_its_pages_and_decodes_cleanly(self, adapter, refs):
        text = adapter.fetch_chapter(refs[0])
        assert len(text) > 2000
        assert "女神" in text  # an icon-decoded word on chapter 1
        assert not any("" <= c <= "" for c in text)
        for junk in ("下一頁", "下一章", "回報", "書頁"):
            assert junk not in text
