"""Feature 130 — the novels.com.tw (繁體小說) adapter.

Two traps on the chapter pages carry this module:

`TestPageJoin` — a chapter is split into `<chap>.html`, `<chap>_2.html`, … by length, so a page
can end mid-paragraph (mid-sentence). Whole paragraphs serialise as ` text\\n`; a cut shows as a
missing trailing newline or a missing leading space, and those fragments are glued back.

`TestWrapper` — page 1 opens with `"` / 【第N章 / title】 / ------, the last page closes with `"`.
Real text uses 【…】 too, so only the full shape is cut.

The browser is faked throughout — no test here launches Chrome or touches the network. Fixtures
are hand-built to the structure measured on the live site with invented text.
"""

from __future__ import annotations

import pytest

from noveltrans.browser import BrowserUnavailableError
from noveltrans.cf_browser import BrowserSessionError
from noveltrans.errors import RateLimitedError, ScrapeError
from noveltrans.models import ChapterRef
from noveltrans.scrapers import ADAPTERS, adapter_for_url
from noveltrans.scrapers.base import HttpClient
from noveltrans.scrapers.novelscomtw import (
    ORIGIN,
    Fragment,
    NovelscomtwAdapter,
    book_id,
    chapter_url,
    is_rate_limited,
    join_pages,
    latest_chapter_url,
    page_urls,
    parse_chapter_list,
    parse_metadata,
    parse_page,
    read_url,
)
from noveltrans.scrapers.twxs import TwxsAdapter
from tests.conftest import load_fixture

BID = "no" + "ab12" * 16
OTHER = "no" + "cd34" * 16
READ_URL = f"{ORIGIN}/novels/{BID}/"


def ch(n: int, page: int = 1) -> str:
    return chapter_url(BID, 100 + n, page)


def fx(name: str) -> str:
    return load_fixture("novelscomtw", name)


def ref(n: int) -> ChapterRef:
    return ChapterRef(index=n - 1, title=f"第{n}章 假標題{n}", url=ch(n))


ALL_FORMS = (
    READ_URL,
    f"{READ_URL}?aid=1154557",
    f"https://novels.com.tw/novels/{BID}/",
    f"http://www.novels.com.tw/novels/{BID}",
    ch(3),
    f"{ch(3)}?aid=7",
    ch(3, 2),
)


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


def make_adapter(**overrides: str):
    pages = {
        READ_URL: fx("index.html"),
        ch(1): fx("chapter_1.html"),
        ch(1, 2): fx("chapter_1_2.html"),
        ch(2): fx("chapter_2.html"),
        ch(2, 2): fx("chapter_2_2.html"),
        ch(2, 3): fx("chapter_2_3.html"),
        ch(3): fx("chapter_single.html"),
    }
    pages.update(overrides)
    adapter = NovelscomtwAdapter(HttpClient(delay_seconds=0))
    session = _FakeSession(pages)
    adapter._session = session
    return adapter, session


def capture_status(adapter) -> list[str]:
    messages: list[str] = []
    adapter.on_status = messages.append
    return messages


# ----------------------------------------------------------------------------- urls


class TestUrls:
    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_every_paste_form_is_one_novel(self, url):
        assert book_id(url) == BID
        assert read_url(url) == READ_URL

    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_the_registry_picks_this_adapter(self, url):
        assert isinstance(adapter_for_url(url, HttpClient(delay_seconds=0)), NovelscomtwAdapter)

    def test_twxs_keeps_its_own_urls(self):
        twxs = "https://www.twxs.com.tw/twxscomFake123/"
        assert isinstance(adapter_for_url(twxs, HttpClient(delay_seconds=0)), TwxsAdapter)
        assert not NovelscomtwAdapter.matches(twxs)

    @pytest.mark.parametrize(
        "url",
        ["https://www.novels.com.tw/nosort/3/1/", "https://www.novels.com.tw/author/x/"],
    )
    def test_other_pages_do_not_match(self, url):
        assert not NovelscomtwAdapter.matches(url)
        with pytest.raises(ScrapeError):
            book_id(url)

    def test_registered_once(self):
        assert ADAPTERS.count(NovelscomtwAdapter) == 1

    def test_chapter_url_pages(self):
        assert ch(1) == f"{ORIGIN}/novels/{BID}/101.html"
        assert ch(1, 3) == f"{ORIGIN}/novels/{BID}/101_3.html"


# ------------------------------------------------------------------------- metadata


class TestMetadata:
    def test_fields(self):
        meta = parse_metadata(fx("index.html"), f"{READ_URL}?aid=9", "novelscomtw")
        assert meta.url == READ_URL
        assert meta.title == "假的小說"
        assert meta.author == "假名作者"
        assert meta.source_lang == "zh"
        assert meta.site == "novelscomtw"

    def test_literal_backslash_n_becomes_line_breaks(self):
        meta = parse_metadata(fx("index.html"), READ_URL, "novelscomtw")
        assert meta.description == "這是一段假的簡介\n第二行，有全形空格。\n第三行。"
        assert "\\" not in meta.description

    def test_the_placeholder_cover_is_no_cover(self):
        assert parse_metadata(fx("index.html"), READ_URL, "x").cover_url == ""

    def test_without_og_the_page_box_is_read(self):
        meta = parse_metadata(fx("index_no_og.html"), READ_URL, "x")
        assert meta.title == "假的小說"
        assert meta.author == "假名作者"
        assert meta.cover_url == f"{ORIGIN}/files/cover/fake.jpg"

    def test_a_missing_title_is_an_error(self):
        markup = fx("index_no_og.html").replace("<h1>假的小說</h1>", "")
        with pytest.raises(ScrapeError, match="title"):
            parse_metadata(markup, READ_URL, "x")


# ------------------------------------------------------------------------------ toc


class TestChapterList:
    def test_full_list_in_order(self):
        refs = parse_chapter_list(fx("index.html"), BID, READ_URL)
        assert [r.title for r in refs] == [f"第{n}章 假標題{n}" for n in range(1, 6)]
        assert [r.url for r in refs] == [ch(n) for n in range(1, 6)]
        assert [r.index for r in refs] == list(range(5))

    def test_the_backwards_recent_block_never_leaks_in(self):
        refs = parse_chapter_list(fx("index.html"), BID, READ_URL)
        assert refs[0].url == ch(1)  # the recent block starts at chapter 5

    def test_aid_is_dropped_other_novels_and_duplicates_skipped(self):
        refs = parse_chapter_list(fx("index.html"), BID, READ_URL)
        assert all("aid" not in r.url and OTHER not in r.url for r in refs)
        assert len({r.url for r in refs}) == len(refs) == 5

    def test_out_of_order_numbers_are_an_error(self):
        with pytest.raises(ScrapeError, match="tăng dần"):
            parse_chapter_list(fx("index_unordered.html"), BID, READ_URL)

    def test_a_missing_catalog_is_an_error_not_a_page_scrape(self):
        with pytest.raises(ScrapeError, match="Chapter list"):
            parse_chapter_list(fx("index_no_catalog.html"), BID, READ_URL)

    def test_latest(self):
        assert latest_chapter_url(fx("index.html"), BID) == ch(5)
        assert latest_chapter_url(fx("index.html"), OTHER) is None


# ------------------------------------------------------------------------- chapters


class TestPageUrls:
    def test_every_page_from_the_selector(self):
        assert page_urls(fx("chapter_2.html"), ch(2)) == [ch(2), ch(2, 2), ch(2, 3)]

    def test_no_selector_is_one_page(self):
        assert page_urls(fx("chapter_single.html"), ch(3)) == [ch(3)]

    def test_a_gap_is_an_error(self):
        with pytest.raises(ScrapeError, match="liền mạch"):
            page_urls(fx("chapter_gap.html"), ch(1))

    def test_a_page_of_another_chapter_is_an_error(self):
        with pytest.raises(ScrapeError, match="liên kết lạ"):
            page_urls(fx("chapter_foreign_page.html"), ch(1))

    def test_the_heading_count_must_agree(self):
        with pytest.raises(ScrapeError, match="3 trang"):
            page_urls(fx("chapter_h1_mismatch.html"), ch(1))

    def test_the_ad_rewritten_next_link_is_never_used(self):
        # Fixture `#next_url[href]` points at an ad host; only #pageselect drives paging.
        assert all("ads.example" not in u for u in page_urls(fx("chapter_2.html"), ch(2)))


class TestPageJoin:
    def test_edges_are_recorded(self):
        page = parse_page(fx("chapter_2_2.html"), ch(2, 2))
        assert page[0] == Fragment("…”", open_start=True, open_end=False)
        assert page[1] == Fragment("他笑了笑。", open_start=False, open_end=False)

    def test_a_cut_paragraph_is_glued_back(self):
        pages = [
            parse_page(fx(f), ch(2))
            for f in ("chapter_2.html", "chapter_2_2.html", "chapter_2_3.html")
        ]
        body = join_pages(pages, "第2章 假標題2", ch(2)).split("\n\n")
        assert body == [
            "第一段完整。",
            "她看著他，“你怎麼又來……”",  # cut shown on both edges
            "他笑了笑。",
            "“好了好了，都別害羞。來玩的嘛。”",  # cut shown only by the next page's start
            "故事結束。",
        ]

    def test_whole_paragraphs_at_a_page_edge_stay_apart(self):
        pages = [parse_page(fx(f), ch(1)) for f in ("chapter_1.html", "chapter_1_2.html")]
        body = join_pages(pages, "第1章 假標題1", ch(1)).split("\n\n")
        assert "“有人嗎？”他小聲問。" in body and "沒有人回答。" in body

    def test_a_cut_signalled_only_by_the_end_edge_is_glued(self):
        pages = [[Fragment("前半", False, True)], [Fragment("後半", False, False)]]
        assert join_pages(pages, "t", ch(1)) == "前半後半"

    def test_paragraphs_on_one_page_are_never_glued(self):
        pages = [[Fragment("甲", False, True), Fragment("乙", True, False)]]
        assert join_pages(pages, "t", ch(1)) == "甲\n\n乙"


class TestWrapper:
    def test_the_shell_is_cut_and_real_brackets_kept(self):
        pages = [parse_page(fx(f), ch(1)) for f in ("chapter_1.html", "chapter_1_2.html")]
        body = join_pages(pages, "第1章 假標題1", ch(1))
        assert body.split("\n\n") == [
            "【這是真的訊息，不是標題。】",
            "主角推開木門，屋裡一片安靜。",
            "“有人嗎？”他小聲問。",
            "沒有人回答。",
            "窗外下起了雨。",
        ]

    def test_without_the_opening_quote_a_bracket_header_is_text(self):
        body = join_pages(
            [parse_page(fx("chapter_no_wrapper.html"), ch(4))], "第4章 假標題4", ch(4)
        )
        assert body.startswith("【系統提示】")

    def test_an_empty_chapter_is_an_error(self):
        with pytest.raises(ScrapeError, match="empty"):
            join_pages([parse_page(fx("chapter_empty.html"), ch(5))], "第5章 假標題5", ch(5))

    def test_missing_article_is_an_error(self):
        with pytest.raises(ScrapeError, match="content not found"):
            parse_page("<html><body><p>x</p></body></html>", ch(1))


# -------------------------------------------------------------------------- adapter


class TestAdapter:
    def test_index_is_fetched_once_for_a_scan(self):
        adapter, session = make_adapter()
        adapter.fetch_metadata(f"{READ_URL}?aid=1")
        adapter.fetch_chapter_list(ch(2))
        assert session.requested == [READ_URL]

    def test_a_chapter_fetches_its_pages_in_order_and_nothing_else(self):
        adapter, session = make_adapter()
        text = adapter.fetch_chapter(ref(2))
        assert session.requested == [ch(2), ch(2, 2), ch(2, 3)]
        assert "來玩的嘛" in text

    def test_a_single_page_chapter(self):
        adapter, session = make_adapter()
        assert adapter.fetch_chapter(ref(3)) == "唯一一頁。"
        assert session.requested == [ch(3)]

    def test_latest_missing_from_toc_warns_but_returns(self):
        adapter, _ = make_adapter(**{READ_URL: fx("index_latest_missing.html")})
        messages = capture_status(adapter)
        assert len(adapter.fetch_chapter_list(READ_URL)) == 5
        assert any("⚠️" in m for m in messages)

    def test_no_warning_when_complete(self):
        adapter, _ = make_adapter()
        messages = capture_status(adapter)
        adapter.fetch_chapter_list(READ_URL)
        assert not any("⚠️" in m for m in messages)

    def test_cloudflare_1015_is_a_retryable_rate_limit(self):
        adapter, _ = make_adapter(**{ch(2, 2): fx("rate_limited.html")})
        with pytest.raises(RateLimitedError, match="1015"):
            adapter.fetch_chapter(ref(2))

    def test_rate_limit_detection_needs_the_cloudflare_page(self):
        assert is_rate_limited(fx("rate_limited.html"))
        for name in ("index.html", "chapter_1.html", "chapter_2_3.html"):
            assert not is_rate_limited(fx(name))
        text = fx("chapter_single.html").replace("唯一一頁。", "You are being rate limited 1015")
        assert not is_rate_limited(text)

    def test_close_is_idempotent(self):
        adapter, session = make_adapter()
        adapter.close()
        adapter.close()
        assert session.closed and adapter._session is None

    def test_the_user_is_warned_before_chrome_appears(self, monkeypatch):
        adapter = NovelscomtwAdapter(HttpClient(delay_seconds=0))
        messages = capture_status(adapter)
        monkeypatch.setattr(
            "noveltrans.scrapers.novelscomtw.BrowserSession",
            lambda **kw: _FakeSession({READ_URL: fx("index.html")}),
        )
        adapter._get_html(READ_URL)
        assert any("Cloudflare" in m for m in messages)

    def test_the_configured_delay_is_passed_through(self, monkeypatch):
        seen: dict = {}

        def record(**kwargs):
            seen.update(kwargs)
            return _FakeSession({READ_URL: fx("index.html")})

        monkeypatch.setattr("noveltrans.scrapers.novelscomtw.BrowserSession", record)
        NovelscomtwAdapter(HttpClient(delay_seconds=2.5))._get_html(READ_URL)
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
# `pytest -m live tests/test_scrapers_novelscomtw.py`.
LIVE_ID = "nofa3bea3183bb5139392f10bbc668ca170680adc2c2405e872a4a0c01a2b84aea"
LIVE_URL = f"{ORIGIN}/novels/{LIVE_ID}/?aid=1154557"


@pytest.mark.live
class TestLive:
    @pytest.fixture(scope="class")
    def adapter(self):
        adapter = NovelscomtwAdapter(HttpClient(delay_seconds=1.5))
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
        assert meta.url == f"{ORIGIN}/novels/{LIVE_ID}/"
        assert "\\n" not in meta.description and "\n" in meta.description

    def test_the_chapter_list_is_complete(self, refs):
        assert len(refs) >= 307
        assert refs[0].title.startswith("第1章")
        assert len({r.url for r in refs}) == len(refs)

    def test_a_chapter_spans_its_pages_without_the_shell(self, adapter, refs):
        text = adapter.fetch_chapter(refs[0])
        assert len(text) > 1500
        assert not text.startswith('"') and not text.endswith('"')
        assert "【第1章" not in text and "-----" not in text
        assert text.startswith("【霍小姐")  # real 【…】 text survives
        assert "沈念直接坐起身" in text  # page 2 reached
