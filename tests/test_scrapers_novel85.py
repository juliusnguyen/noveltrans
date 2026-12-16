"""Tests for the 85novel.com (85小說網) adapter."""

from __future__ import annotations

import re

import pytest

from noveltrans.errors import ScrapeError
from noveltrans.models import ChapterRef
from noveltrans.scrapers import ADAPTERS, adapter_for_url, supported_sites
from noveltrans.scrapers.base import HttpClient
from noveltrans.scrapers.novel85 import (
    ORIGIN,
    Novel85Adapter,
    api_groups,
    book_id,
    chapter_url,
    has_chapter_api,
    merge_api_chapters,
    parse_book_toc,
    parse_chapter,
    parse_metadata,
    read_url,
    restore_blocks,
    restore_split,
    xsrf_token,
)
from conftest import load_fixture

SMALL = f"{ORIGIN}/book/111.html"
LARGE = f"{ORIGIN}/book/222.html"
TOKEN = "2|aa11bb22|0123456789abcdef0123456789abcdef|1797000000"
ENDPOINT = f"{LARGE}?_xsrf={TOKEN}"

ALL_FORMS = (
    "https://www.85novel.com/book/111.html",
    "https://85novel.com/book/111.html",
    "http://www.85novel.com/book/111.html",
    "https://www.85novel.com/book/111/907.html",
    "https://www.85novel.com/book/111/",
    "www.85novel.com/book/111.html",
)


def fx(name: str) -> str:
    return load_fixture("novel85", name)


def reading_order(n: int) -> str:
    return "\n\n".join(f"第{i}段。" for i in range(1, n + 1))


class FakeClient(HttpClient):
    def __init__(self, pages: dict[str, str], posts: dict[str, list] | None = None):
        super().__init__(delay_seconds=0)
        self.pages = pages
        self.posts = posts or {}  # url -> answers, consumed in order
        self.requested: list[str] = []
        self.posted: list[tuple[str, dict]] = []

    def get_html(self, url: str, **kwargs) -> str:
        self.requested.append(url)
        if url not in self.pages:
            raise ScrapeError("unexpected request", url)
        return self.pages[url]

    def get_json_post(self, url: str, **kwargs) -> dict:
        self.posted.append((url, kwargs.get("json")))
        answers = self.posts.get(url)
        if not answers:
            raise ScrapeError("unexpected post", url)
        return answers.pop(0)


def make(pages, posts=None) -> tuple[Novel85Adapter, FakeClient]:
    client = FakeClient(pages, posts)
    return Novel85Adapter(client), client


def item(cid: int, n: int, cached: bool = True) -> dict:
    return {
        "ChapterName": f"第{n}章 標題{n}",
        "IsCached": cached,
        "ChapterUrl": f"222/{cid}.html",
        "ChapterID": cid,
    }


def ok(result: dict) -> dict:
    return {"code": 0, "result": result}


# ------------------------------------------------------------------------- urls


class TestUrls:
    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_book_id_and_read_url_from_every_form(self, url):
        assert book_id(url) == "111"
        assert read_url(url) == SMALL

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "https://www.85novel.com/",
            "https://www.85novel.com/list/2/",
            "https://x.com/book/111.html",
            "https://www.85novel.com/book/abc.html",
        ],
    )
    def test_book_id_rejects_other_urls(self, url):
        with pytest.raises(ScrapeError):
            book_id(url)

    def test_chapter_url(self):
        assert chapter_url("111/907.html", "111") == f"{ORIGIN}/book/111/907.html"
        assert chapter_url("/book/111/907.html", "111") == f"{ORIGIN}/book/111/907.html"
        assert chapter_url("222/907.html", "111") is None
        assert chapter_url("/book/555.html", "111") is None
        assert chapter_url("https://evil.com/book/111/907.html", "111") is None
        assert chapter_url("", "111") is None

    def test_registered_and_matched(self):
        assert Novel85Adapter in ADAPTERS
        assert isinstance(adapter_for_url(ALL_FORMS[3], HttpClient()), Novel85Adapter)
        assert adapter_for_url("https://www.85novel.com/top/index", HttpClient()) is None
        assert any(s.name == "85novel" for s in supported_sites())

    def test_delay_floor_never_lowers_a_slower_setting(self):
        assert Novel85Adapter(HttpClient(delay_seconds=0.5)).client.delay_seconds == 2.0
        assert Novel85Adapter(HttpClient(delay_seconds=5.0)).client.delay_seconds == 5.0


# --------------------------------------------------------------------- metadata


class TestMetadata:
    def test_dom_metadata(self):
        meta = parse_metadata(fx("book_small.html"), ALL_FORMS[3])
        assert meta.url == SMALL
        assert meta.site == "85novel"
        assert meta.title == "測試之書"  # the <h1>, not og:title's "… 85小说网"
        assert meta.author == "某作者"  # `<em>著</em>` dropped
        assert meta.description == "【標籤 一 二】\n第一行簡介。\n第二行簡介。"
        assert meta.cover_url == f"{ORIGIN}/cover/111.jpg"
        assert meta.source_lang == "zh"

    def test_malformed_og_image_repaired_when_no_img(self):
        meta = parse_metadata(fx("book_no_img.html"), SMALL)
        assert meta.cover_url == f"{ORIGIN}/cover/111.jpg"

    def test_missing_title_is_an_error(self):
        with pytest.raises(ScrapeError):
            parse_metadata("<html><body><h1>x</h1></body></html>", SMALL)


# ----------------------------------------------------------------------------- toc


class TestToc:
    def test_small_book_list_is_reversed_into_reading_order(self):
        entries = parse_book_toc(fx("book_small.html"), "111", SMALL)
        assert entries == [
            ("第1章 一", f"{ORIGIN}/book/111/907.html"),
            ("第2章 二", f"{ORIGIN}/book/111/901.html"),
            ("第3章 三", f"{ORIGIN}/book/111/903.html"),  # greyed (uncached) still listed
        ]

    def test_other_books_and_latest_link_are_not_chapters(self):
        urls = [u for _t, u in parse_book_toc(fx("book_small.html"), "111", SMALL)]
        assert f"{ORIGIN}/book/555.html" not in urls
        assert len(urls) == 3

    def test_empty_list_is_an_error(self):
        with pytest.raises(ScrapeError):
            parse_book_toc(fx("chapter_split_0.html"), "111", SMALL)

    def test_api_detection(self):
        assert not has_chapter_api(fx("book_small.html"))
        assert has_chapter_api(fx("book_large.html"))

    def test_token(self):
        assert xsrf_token(fx("book_large.html"), LARGE) == TOKEN
        with pytest.raises(ScrapeError):
            xsrf_token("<html></html>", LARGE)

    def test_api_groups_match_the_browser(self):
        assert api_groups(144) == [[1, 144]]
        assert api_groups(200) == [[1, 200]]
        assert api_groups(201) == [[1, 200], [201, 201]]
        assert api_groups(757) == [[1, 200], [201, 400], [401, 600], [601, 757]]
        assert api_groups(0) == []

    def test_merge_keeps_first_sighting_and_checks_the_count(self):
        # The live server answers slice [a, b] with chapters[a-1 : a-1+b]: overlapping groups.
        everything = [item(900 + n, n) for n in range(1, 8)]
        groups = [everything[0:3], everything[3:7], everything[5:7]]
        entries = merge_api_chapters(groups, "222", 7, LARGE)
        assert [t for t, _u in entries] == [f"第{n}章 標題{n}" for n in range(1, 8)]
        assert entries[0][1] == f"{ORIGIN}/book/222/901.html"
        with pytest.raises(ScrapeError, match="site báo 8"):
            merge_api_chapters(groups, "222", 8, LARGE)

    def test_merge_rejects_foreign_chapters(self):
        bad = dict(item(1, 1), ChapterUrl="999/1.html")
        with pytest.raises(ScrapeError):
            merge_api_chapters([[bad]], "222", 1, LARGE)

    def test_small_book_needs_one_request(self):
        adapter, client = make({SMALL: fx("book_small.html")})
        meta = adapter.fetch_metadata(SMALL)
        refs = adapter.fetch_chapter_list(ALL_FORMS[1])
        assert meta.title == "測試之書"
        assert [r.index for r in refs] == [0, 1, 2]
        assert refs[0] == ChapterRef(index=0, title="第1章 一", url=f"{ORIGIN}/book/111/907.html")
        assert client.requested == [SMALL]
        assert client.posted == []

    def test_large_book_reads_the_api_with_the_browser_groups(self):
        everything = [item(5000 + n, n, cached=n < 440) for n in range(1, 451)]
        posts = {
            ENDPOINT: [
                ok({"chapters": 450, "nID": 222}),
                ok({"code": 1, "chapters": everything[0:200]}),
                ok({"code": 1, "chapters": everything[200:600]}),  # overlapping, as live
                ok({"code": 1, "chapters": everything[400:850]}),
            ]
        }
        adapter, client = make({LARGE: fx("book_large.html")}, posts)
        refs = adapter.fetch_chapter_list(LARGE)
        assert len(refs) == 450
        assert refs[0].title == "第1章 標題1"
        assert refs[-1].title == "第450章 標題450"
        assert refs[-1].url == f"{ORIGIN}/book/222/5450.html"
        assert [body for _u, body in client.posted] == [
            {"action": "auth"},
            {"action": "chapters", "slice": [1, 200]},
            {"action": "chapters", "slice": [201, 400]},
            {"action": "chapters", "slice": [401, 450]},
        ]

    def test_api_refusal_is_an_error(self):
        posts = {ENDPOINT: [ok({"chapters": 5}), {"code": -1, "message": "参数错误", "result": {}}]}
        adapter, _client = make({LARGE: fx("book_large.html")}, posts)
        with pytest.raises(ScrapeError, match="参数错误"):
            adapter.fetch_chapter_list(LARGE)

    def test_missing_count_is_an_error(self):
        adapter, _client = make({LARGE: fx("book_large.html")}, {ENDPOINT: [ok({})]})
        with pytest.raises(ScrapeError):
            adapter.fetch_chapter_list(LARGE)

    def test_short_api_list_is_an_error(self):
        posts = {ENDPOINT: [ok({"chapters": 3}), ok({"chapters": [item(1, 1), item(2, 2)]})]}
        adapter, _client = make({LARGE: fx("book_large.html")}, posts)
        with pytest.raises(ScrapeError, match="Thử quét lại"):
            adapter.fetch_chapter_list(LARGE)


# ------------------------------------------------------------------------- chapter


class TestRestore:
    # Expected values produced by running the site's own `restoreSplitChapterItems`
    # (common.js) under node on [0..n-1] — an oracle independent of the port.
    @pytest.mark.parametrize(
        ("mode", "n", "expected"),
        [
            (0, 7, [3, 0, 4, 1, 5, 2, 6]),
            (1, 7, [6, 2, 5, 1, 4, 0, 3]),
            (2, 7, [3, 6, 2, 5, 1, 4, 0]),
            (3, 7, [0, 4, 1, 5, 2, 6, 3]),
            (0, 6, [3, 0, 4, 1, 5, 2]),
            (1, 6, [5, 2, 4, 1, 3, 0]),
            (2, 6, [2, 5, 1, 4, 0, 3]),
            (3, 6, [0, 3, 1, 4, 2, 5]),
            (0, 1, [0]),
            (2, 2, [0, 1]),
            (1, 0, []),
        ],
    )
    def test_split_matches_the_site_js(self, mode, n, expected):
        assert restore_split(list(range(n)), mode) == expected

    @pytest.mark.parametrize(
        ("mode", "strategy", "expected"),
        [
            (0, "split", [["a1", "a0"], ["b0"]]),
            (2, "split", [["b0"], ["a0", "a1"]]),  # blocks reversed for split 1/2
            (3, "split", [["a0", "a1"], ["b0"]]),
            (0, "reverse", [["a0", "a1"], ["b0"]]),
            (1, "reverse", [["b0"], ["a1", "a0"]]),  # reversed paragraphs and blocks
            (2, "reverse", [["a1", "a0"], ["b0"]]),
            (3, "reverse", [["b0"], ["a0", "a1"]]),  # blocks only
        ],
    )
    def test_block_order(self, mode, strategy, expected):
        assert restore_blocks([["a0", "a1"], ["b0"]], mode, strategy) == expected


class TestChapter:
    @pytest.mark.parametrize("mode", [0, 1, 2, 3])
    def test_split_pages_restore_to_reading_order(self, mode):
        assert parse_chapter(fx(f"chapter_split_{mode}.html"), "u") == reading_order(18)

    @pytest.mark.parametrize("mode", [0, 1, 2, 3])
    def test_reverse_pages_restore_to_reading_order(self, mode):
        assert parse_chapter(fx(f"chapter_reverse_{mode}.html"), "u") == reading_order(7)

    @pytest.mark.parametrize("name", ["chapter_split_0.html", "chapter_split_2.html"])
    def test_fixture_really_is_scrambled(self, name):
        raw = re.findall(r"第\d+段。", fx(name).split("data-chapter-content", 1)[1])
        assert sorted(raw) == sorted(reading_order(18).split("\n\n"))
        assert "\n\n".join(raw) != reading_order(18)

    def test_already_restored_page_is_taken_as_is(self):
        assert parse_chapter(fx("chapter_restored.html"), "u") == reading_order(5)

    def test_ad_paragraphs_are_not_text(self):
        assert "廣告" not in parse_chapter(fx("chapter_split_1.html"), "u")

    def test_uncached_chapter_is_an_error_not_empty(self):
        with pytest.raises(ScrapeError, match="chưa có nội dung"):
            parse_chapter(fx("chapter_empty.html"), "u")

    def test_unknown_order_is_a_layout_error(self):
        with pytest.raises(ScrapeError, match="mode='7'"):
            parse_chapter(fx("chapter_bad_mode.html"), "u")

    def test_missing_container_is_a_layout_error(self):
        with pytest.raises(ScrapeError, match="layout"):
            parse_chapter(fx("book_small.html"), "u")

    def test_fetch_chapter(self):
        url = f"{ORIGIN}/book/111/907.html"
        adapter, client = make({url: fx("chapter_split_3.html")})
        assert adapter.fetch_chapter(ChapterRef(0, "第1章 一", url)) == reading_order(18)
        assert client.requested == [url]

    def test_403_is_explained(self):
        class Blocked(FakeClient):
            def get_html(self, url, **kwargs):
                raise ScrapeError("Request failed after 3 tries: 403 Client Error", url)

        adapter = Novel85Adapter(Blocked({}))
        with pytest.raises(ScrapeError, match="tạm chặn IP"):
            adapter.fetch_chapter(ChapterRef(0, "x", f"{ORIGIN}/book/111/907.html"))


@pytest.mark.live
class TestLive:
    def test_live_small_book(self):
        adapter = Novel85Adapter(HttpClient(delay_seconds=2.0))
        url = "https://www.85novel.com/book/3840586.html"
        meta = adapter.fetch_metadata(url)
        assert meta.title and meta.author
        refs = adapter.fetch_chapter_list(url)
        assert len(refs) >= 144
        assert refs[0].title.startswith("第1章")
        paragraphs = adapter.fetch_chapter(refs[0]).split("\n\n")
        assert len(paragraphs) > 50
