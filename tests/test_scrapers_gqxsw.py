"""Tests for the gqxsw.com (光启小说网) adapter."""

from __future__ import annotations

import pytest

from noveltrans.errors import ScrapeError
from noveltrans.models import ChapterRef
from noveltrans.scrapers import ADAPTERS, adapter_for_url, supported_sites
from noveltrans.scrapers.base import HttpClient
from noveltrans.scrapers.gqxsw import (
    ORIGIN,
    GqxswAdapter,
    book_id,
    chapter_page_url,
    clean_paragraphs,
    list_url,
    next_href,
    page_heading,
    parse_book_toc,
    parse_metadata,
    parse_page_paragraphs,
    parse_toc_page,
    read_url,
    toc_pages,
)
from conftest import load_fixture

BID = "77"
BOOK_URL = f"{ORIGIN}/shu/{BID}/"
LIST_1 = f"{ORIGIN}/shu/{BID}/list_1.html"
LIST_2 = f"{ORIGIN}/shu/{BID}/list_2.html"
CH1 = f"{ORIGIN}/shu/{BID}/101.html"
CH1_2 = f"{ORIGIN}/shu/{BID}/101_1.html"
CH1_3 = f"{ORIGIN}/shu/{BID}/101_2.html"
CH2 = f"{ORIGIN}/shu/{BID}/102.html"

ALL_FORMS = (
    "https://www.gqxsw.com/shu/77/",
    "https://www.gqxsw.com/shu/77",
    "https://gqxsw.com/shu/77/",
    "http://www.gqxsw.com/shu/77/",
    "https://www.gqxsw.com/shu/77/list_3.html",
    "https://www.gqxsw.com/shu/77/101.html",
    "https://www.gqxsw.com/shu/77/101_2.html",
)


def fx(name: str) -> str:
    return load_fixture("gqxsw", name)


class FakeClient(HttpClient):
    def __init__(self, pages: dict[str, str]):
        super().__init__(delay_seconds=0)
        self.pages = pages
        self.requested: list[str] = []

    def get_html(self, url: str, **kwargs) -> str:
        self.requested.append(url)
        if url not in self.pages:
            raise ScrapeError("unexpected request", url)
        return self.pages[url]


def make(pages: dict[str, str]) -> tuple[GqxswAdapter, FakeClient]:
    client = FakeClient(pages)
    return GqxswAdapter(client), client


# ------------------------------------------------------------------------- urls


class TestUrls:
    @pytest.mark.parametrize("url", ALL_FORMS)
    def test_book_id_and_read_url_from_every_form(self, url):
        assert book_id(url) == BID
        assert read_url(url) == BOOK_URL

    @pytest.mark.parametrize(
        "url",
        ["", "https://www.gqxsw.com/", "https://www.gqxsw.com/ss/655/", "https://x.com/shu/77/"],
    )
    def test_book_id_rejects_other_urls(self, url):
        with pytest.raises(ScrapeError):
            book_id(url)

    def test_list_url(self):
        assert list_url(BID, 0) == BOOK_URL
        assert list_url(BID, 3) == f"{ORIGIN}/shu/{BID}/list_3.html"

    def test_chapter_page_url(self):
        assert chapter_page_url(CH1, 1) == CH1_2
        assert chapter_page_url(CH1, 2) == CH1_3
        with pytest.raises(ScrapeError):
            chapter_page_url(CH1_2, 2)

    def test_registered_and_matched(self):
        assert GqxswAdapter in ADAPTERS
        assert isinstance(adapter_for_url(CH1_3, HttpClient()), GqxswAdapter)
        assert adapter_for_url("https://www.gqxsw.com/fenlei/1_1.html", HttpClient()) is None
        assert any(s.name == "gqxsw" for s in supported_sites())


# --------------------------------------------------------------------- metadata


class TestMetadata:
    def test_og_metadata(self):
        meta = parse_metadata(fx("book.html"), CH1)
        assert meta.url == BOOK_URL
        assert meta.site == "gqxsw"
        assert meta.title == "测试书名"
        assert meta.author == "某作者"
        assert meta.description.startswith("一段简介。")
        assert meta.cover_url == f"{ORIGIN}/img/77.jpg"
        assert meta.source_lang == "zh"

    def test_fallbacks_drop_promo_line_and_placeholder_cover(self):
        meta = parse_metadata(fx("book_no_og.html"), BOOK_URL)
        assert meta.title == "测试书名"
        assert meta.author == "某作者"
        assert meta.description == "一段简介。"
        assert meta.cover_url == ""

    def test_missing_title_raises(self):
        with pytest.raises(ScrapeError):
            parse_metadata("<html><body></body></html>", BOOK_URL)


# -------------------------------------------------------------------------- toc


class TestToc:
    def test_book_toc_skips_backwards_newest_block(self):
        entries = parse_book_toc(fx("book.html"), BID, BOOK_URL)
        assert len(entries) == 20
        assert entries[0] == ("第1章 标题1", f"{ORIGIN}/shu/{BID}/101.html")
        assert entries[-1][0] == "第20章 标题20"
        assert all("最新" not in t for t, _ in entries)

    def test_book_toc_without_divider_raises(self):
        markup = fx("book.html").replace("list_1.html", "elsewhere.html")
        with pytest.raises(ScrapeError):
            parse_book_toc(markup, BID, BOOK_URL)

    def test_toc_pages_and_selected(self):
        assert toc_pages(fx("list_1.html"), BID, LIST_1) == ([0, 1, 2], 1)
        assert toc_pages(fx("list_2.html"), BID, LIST_2) == ([0, 1, 2], 2)
        assert toc_pages(fx("list_fallback.html"), BID, LIST_1) == ([0, 1, 2], None)
        assert toc_pages(fx("list_small_fallback.html"), BID, LIST_1) == ([0], None)

    def test_toc_pages_gap_raises(self):
        markup = fx("list_1.html").replace("list_2.html", "list_5.html")
        with pytest.raises(ScrapeError):
            toc_pages(markup, BID, LIST_1)

    def test_toc_page_entries(self):
        entries = parse_toc_page(fx("list_2.html"), BID, LIST_2)
        assert [t for t, _ in entries] == ["第41章 再次", "第42章 次新", "第43章 最新"]

    def test_full_chapter_list(self):
        adapter, client = make(
            {BOOK_URL: fx("book.html"), LIST_1: fx("list_1.html"), LIST_2: fx("list_2.html")}
        )
        adapter.fetch_metadata(BOOK_URL)
        refs = adapter.fetch_chapter_list(CH1)
        assert [r.index for r in refs] == list(range(43))
        assert [r.title for r in refs] == [f"第{i}章 标题{i}" for i in range(1, 41)] + [
            "第41章 再次",
            "第42章 次新",
            "第43章 最新",
        ]
        # The book page is fetched once for metadata + TOC; list_1 is reused.
        assert client.requested == [BOOK_URL, LIST_1, LIST_2]

    def test_small_book_uses_book_page_only(self):
        adapter, client = make({BOOK_URL: fx("book.html"), LIST_1: fx("list_small_fallback.html")})
        refs = adapter.fetch_chapter_list(BOOK_URL)
        assert len(refs) == 20
        assert client.requested == [BOOK_URL, LIST_1]

    def test_silent_fallback_page_raises(self):
        adapter, _ = make(
            {BOOK_URL: fx("book.html"), LIST_1: fx("list_1.html"), LIST_2: fx("list_fallback.html")}
        )
        with pytest.raises(ScrapeError, match="sai trang mục lục 2"):
            adapter.fetch_chapter_list(BOOK_URL)

    def test_list_1_fallback_on_big_book_raises(self):
        adapter, _ = make({BOOK_URL: fx("book.html"), LIST_1: fx("list_fallback.html")})
        with pytest.raises(ScrapeError, match="sai trang mục lục 1"):
            adapter.fetch_chapter_list(BOOK_URL)

    def test_short_middle_page_raises(self):
        adapter, _ = make(
            {BOOK_URL: fx("book.html"), LIST_1: fx("list_1_short.html"), LIST_2: fx("list_2.html")}
        )
        with pytest.raises(ScrapeError, match="có 19 chương"):
            adapter.fetch_chapter_list(BOOK_URL)


# ---------------------------------------------------------------------- chapter


class TestChapterParsing:
    def test_page_heading(self):
        assert page_heading(fx("chapter_101.html"), CH1) == ("第1章 标题1", 1)
        assert page_heading(fx("chapter_101_2.html"), CH1_3) == ("第1章 标题1", 3)
        with pytest.raises(ScrapeError):
            page_heading("<html></html>", CH1)

    def test_next_href(self):
        assert next_href(fx("chapter_101.html")) == f"/shu/{BID}/101_1.html"
        assert next_href(fx("chapter_102.html")) == f"/shu/{BID}/"

    def test_paragraphs_decoded_and_notice_skipped(self):
        lines = parse_page_paragraphs(fx("chapter_101.html"), CH1)
        assert lines[1] == "“开门！”"
        assert all("本章未完" not in line for line in lines)

    def test_bad_base64_raises(self):
        with pytest.raises(ScrapeError, match="decode"):
            parse_page_paragraphs(fx("chapter_bad_base64.html"), CH1)

    def test_clean_drops_decorated_titles_and_glues_punctuation(self):
        lines = [
            "第1章标题1",
            "甲",
            "第1章标~题~1~",
            "乙！",
            "！",
            "！",
            "【丙",
            "】",
            "第1章标题1！",
        ]
        assert clean_paragraphs(lines, "第1章 标题1") == ["甲", "乙！！！", "【丙】"]

    def test_clean_drops_book_prefixed_title_and_upstream_promo(self):
        lines = [
            "甲",
            "《测试书名》第1章误入庙",
            "正在手打中，请稍等片刻，内容更新后，请重新刷新页面，即可获取最新更新！",
            "《测试书名》某文学全文字更新，牢记网址:abc",
        ]
        assert clean_paragraphs(lines, "第1章 误入庙") == ["甲"]

    def test_clean_keeps_long_story_line_mentioning_marker(self):
        line = "他说正在手打中" + "。" * 200
        assert clean_paragraphs([line], "第1章 无") == [line]

    def test_clean_keeps_leading_punctuation_line(self):
        assert clean_paragraphs(["！", "甲"], "第9章 无") == ["！", "甲"]


class TestFetchChapter:
    def test_multi_page_chapter(self):
        adapter, client = make(
            {
                CH1: fx("chapter_101.html"),
                CH1_2: fx("chapter_101_1.html"),
                CH1_3: fx("chapter_101_2.html"),
            }
        )
        text = adapter.fetch_chapter(ChapterRef(index=0, title="第1章 标题1", url=CH1))
        assert text.split("\n\n") == [
            "“开门！”",
            "她推门进去。",
            "系统：【加载中……加载成功！】",
            "众人：！！",
            "第二页第一段。",
            "第二页第二段。",
            "猫说：【好啊】",
            "最后一段。",
        ]
        # Stops when 下一页 points at the next chapter: never requests 102.html.
        assert client.requested == [CH1, CH1_2, CH1_3]

    def test_single_page_chapter(self):
        adapter, client = make({CH2: fx("chapter_102.html")})
        text = adapter.fetch_chapter(ChapterRef(index=1, title="第2章 标题2", url=CH2))
        assert text == "单页章节正文。\n\n全文完。"
        assert client.requested == [CH2]

    def test_wrong_sub_page_raises(self):
        adapter, _ = make({CH1: fx("chapter_101.html"), CH1_2: fx("chapter_101_1_wrong.html")})
        with pytest.raises(ScrapeError, match="sai trang 2"):
            adapter.fetch_chapter(ChapterRef(index=0, title="第1章 标题1", url=CH1))

    def test_empty_chapter_raises(self):
        url = f"{ORIGIN}/shu/{BID}/103.html"
        adapter, _ = make({url: fx("chapter_empty.html")})
        with pytest.raises(ScrapeError, match="empty"):
            adapter.fetch_chapter(ChapterRef(index=2, title="第3章 标题3", url=url))

    def test_sub_page_url_as_ref_raises(self):
        adapter, _ = make({CH1_2: fx("chapter_101_1.html")})
        with pytest.raises(ScrapeError):
            adapter.fetch_chapter(ChapterRef(index=0, title="x", url=CH1_2))


# ------------------------------------------------------------------------- live


@pytest.mark.live
class TestLive:
    def test_live_book_toc_and_chapter(self):
        adapter = GqxswAdapter(HttpClient(delay_seconds=1.0))
        url = "https://www.gqxsw.com/shu/33/"
        meta = adapter.fetch_metadata(url)
        assert meta.title and meta.author
        refs = adapter.fetch_chapter_list(url)
        assert len(refs) >= 126
        assert refs[0].title.startswith("第1章")
        text = adapter.fetch_chapter(refs[0])
        paragraphs = text.split("\n\n")
        assert len(paragraphs) > 50
        assert not any(p.startswith("第1章") for p in paragraphs)
        assert "！" not in paragraphs and "】" not in paragraphs
