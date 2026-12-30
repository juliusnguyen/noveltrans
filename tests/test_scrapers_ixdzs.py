import json

import httpx
import pytest

from noveltrans.errors import RateLimitedError, ScrapeError
from noveltrans.models import ChapterRef
from noveltrans.scrapers import adapter_for_url
from noveltrans.scrapers.base import Http2Client, HttpClient
from noveltrans.scrapers import ixdzs
from noveltrans.scrapers.ixdzs import IxdzsAdapter

from conftest import load_fixture

NOVEL_URL = "https://ixdzs8.com/read/620438/"
CLIST_URL = "https://ixdzs8.com/novel/clist/"
CHAPTER_URL = "https://ixdzs8.com/read/620438/p1.html"
CHAPTER_TITLE = "第1章 穿进兽世即将分娩，却掉进雄性洞中"
CHALLENGE_TOKEN = (
    "MTc4MzE2NzU0NzpmY2EzZGZjY2U3OWExYWMyODg4NjY4"
    "YjNhODBmYWFlN2UxMGNhMDg1YWNjNDJhYTIzY2Q2OWIzZTc5OWEyMzQ4"
)


def html(name: str) -> httpx.Response:
    return httpx.Response(
        200, content=load_fixture("ixdzs", name).encode("utf-8"),
        headers={"content-type": "text/html; charset=utf-8"},
    )


@pytest.fixture(autouse=True)
def no_empty_retry_waits(monkeypatch):
    monkeypatch.setattr(ixdzs, "_EMPTY_RETRY_WAITS", (0.0, 0.0, 0.0))


def make_adapter(handler) -> IxdzsAdapter:
    """An adapter whose HTTP goes to `handler` (httpx MockTransport), never the network."""
    client = Http2Client(delay_seconds=0, transport=httpx.MockTransport(handler))
    return IxdzsAdapter(client)


class TestRegistry:
    def test_matches(self):
        assert IxdzsAdapter.matches(NOVEL_URL)
        assert IxdzsAdapter.matches("https://ixdzs.tw/read/1/")
        assert not IxdzsAdapter.matches("https://ixdzs8.com/hot/")

    def test_adapter_for_url_wraps_the_caller_client_in_http2(self):
        adapter = adapter_for_url(NOVEL_URL, HttpClient(delay_seconds=0))
        assert isinstance(adapter, IxdzsAdapter)
        assert isinstance(adapter.client, Http2Client)


class TestMetadata:
    def test_fetch_metadata(self):
        make = lambda req: html("novel.html")  # noqa: E731
        meta = make_adapter(make).fetch_metadata(NOVEL_URL)
        assert meta.title == "丑雌一胎七崽？兽夫们跪求复合"
        assert meta.author == "金顶顶"
        assert meta.description.startswith("沈月穿成了")
        assert meta.site == "ixdzs"


class TestChapterList:
    def test_fetch_chapter_list(self):
        def handler(request):
            assert request.method == "POST" and str(request.url) == CLIST_URL
            assert request.content == b"bid=620438"
            return httpx.Response(200, json=json.loads(load_fixture("ixdzs", "clist.json")))

        refs = make_adapter(handler).fetch_chapter_list(NOVEL_URL)
        assert len(refs) >= 400
        assert refs[0].title == CHAPTER_TITLE
        assert refs[0].url == CHAPTER_URL
        # indices are contiguous even if the site interleaves volume headers
        assert [r.index for r in refs] == list(range(len(refs)))


class TestChapterContent:
    def test_fetch_chapter_solves_challenge(self):
        # 1st GET -> JS challenge page; 2nd GET (?challenge=token) -> real page
        def handler(request):
            assert str(request.url).startswith(CHAPTER_URL)
            if request.url.params.get("challenge") == CHALLENGE_TOKEN:
                return html("chapter.html")
            assert "challenge" not in request.url.params
            return html("challenge.html")

        ref = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)
        text = make_adapter(handler).fetch_chapter(ref)
        assert text.startswith("沈月刚穿进兽世大陆")
        assert CHAPTER_TITLE not in text
        assert len(text) > 1000

    def test_fetch_chapter_direct(self):
        # cookie already set -> no challenge round-trip
        ref = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)
        text = make_adapter(lambda req: html("chapter.html")).fetch_chapter(ref)
        assert text.startswith("沈月刚穿进兽世大陆")

    def test_empty_page_is_retried_with_a_cache_buster(self):
        # The CDN can cache an empty 200 for the bare URL; any query string bypasses it.
        seen = []

        def handler(request):
            seen.append(request.url)
            if "_" in request.url.params:
                return html("chapter.html")
            return httpx.Response(200, content=b"", headers={"content-type": "text/html"})

        ref = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)
        text = make_adapter(handler).fetch_chapter(ref)
        assert text.startswith("沈月刚穿进兽世大陆")
        assert len(seen) == 2
        assert "_" not in seen[0].params

    def test_cache_buster_survives_the_challenge(self):
        def handler(request):
            params = request.url.params
            if "_" not in params:
                return httpx.Response(200, content=b"  \n", headers={"content-type": "text/html"})
            if params.get("challenge") == CHALLENGE_TOKEN:
                return html("chapter.html")
            return html("challenge.html")

        ref = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)
        assert make_adapter(handler).fetch_chapter(ref).startswith("沈月刚穿进兽世大陆")

    def test_retries_with_a_fresh_buster_until_the_page_has_content(self):
        # The origin can serve empty pages for a while, and the CDN caches each busted URL
        # too — so every retry needs a new buster value.
        busters = []

        def handler(request):
            if "_" not in request.url.params:
                return httpx.Response(200, content=b"")
            busters.append(request.url.params["_"])
            if len(busters) < 3:
                return httpx.Response(200, content=b"")
            return html("chapter.html")

        ref = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)
        assert make_adapter(handler).fetch_chapter(ref).startswith("沈月刚穿进兽世大陆")
        assert len(busters) == 3 and len(set(busters)) == 3

    def test_still_empty_page_is_reported_as_rate_limited(self):
        # Lets the download worker wait and retry rather than fail the chapter.
        seen = []

        def empty(request):
            seen.append(request.url)
            return httpx.Response(200, content=b"")

        ref = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)
        with pytest.raises(RateLimitedError, match="empty chapter page"):
            make_adapter(empty).fetch_chapter(ref)
        assert len(seen) == 1 + len(ixdzs._EMPTY_RETRY_WAITS)


COOKIE = "__cn_v=203.0.113.7_v2q9x7"


class TestCookieCheck:
    """The "Loading..." page: its script sets `__cn_v` and reloads."""

    REF = ChapterRef(index=0, title=CHAPTER_TITLE, url=CHAPTER_URL)

    def test_sets_the_cookie_once_and_keeps_it(self):
        cookies = []

        def handler(request):
            cookies.append(request.headers.get("cookie"))
            return html("chapter.html" if cookies[-1] == COOKIE else "cookie_check.html")

        adapter = make_adapter(handler)
        assert adapter.fetch_chapter(self.REF).startswith("沈月刚穿进兽世大陆")
        assert cookies == [None, COOKIE]
        adapter.fetch_chapter(self.REF)
        assert cookies == [None, COOKIE, COOKIE]

    @pytest.mark.parametrize("cookie_first", [True, False])
    def test_passes_both_checks_in_either_order(self, cookie_first):
        seen = []

        def handler(request):
            seen.append(request.url)
            pending = []
            if request.headers.get("cookie") != COOKIE:
                pending.append("cookie_check.html")
            if request.url.params.get("challenge") != CHALLENGE_TOKEN:
                pending.append("challenge.html")
            if not pending:
                return html("chapter.html")
            return html(pending[0 if cookie_first else -1])

        text = make_adapter(handler).fetch_chapter(self.REF)
        assert text.startswith("沈月刚穿进兽世大陆")
        assert len(seen) == 3

    def test_keeps_the_cache_buster(self):
        busters = []

        def handler(request):
            buster = request.url.params.get("_")
            if buster is None:
                return httpx.Response(200, content=b"")
            busters.append(buster)
            return html("chapter.html" if request.headers.get("cookie") else "cookie_check.html")

        make_adapter(handler).fetch_chapter(self.REF)
        assert len(busters) == 2 and busters[0] == busters[1]

    def test_gives_up_when_the_cookie_is_not_accepted(self):
        seen = []

        def handler(request):
            seen.append(request.url)
            return html("cookie_check.html")

        with pytest.raises(ScrapeError, match="browser verification") as err:
            make_adapter(handler).fetch_chapter(self.REF)
        # waiting would not help, so it must not be taken for throttling
        assert not isinstance(err.value, RateLimitedError)
        assert "layout" not in str(err.value)
        assert len(seen) == 3

    def test_a_changed_script_is_named_as_such(self):
        seen = []
        page = load_fixture("ixdzs", "cookie_check.html").replace("toString(36)", "toString(16)")

        def handler(request):
            seen.append(request.url)
            return httpx.Response(200, text=page)

        with pytest.raises(ScrapeError, match="browser check has changed"):
            make_adapter(handler).fetch_chapter(self.REF)
        assert len(seen) == 1

    def test_new_numbers_replace_the_old_cookie(self):
        wanted, page = COOKIE, load_fixture("ixdzs", "cookie_check.html")
        cookies = []

        def handler(request):
            cookies.append(request.headers.get("cookie"))
            if cookies[-1] == wanted:
                return html("chapter.html")
            return httpx.Response(200, text=page)

        adapter = make_adapter(handler)
        adapter.fetch_chapter(self.REF)
        wanted, page = "__cn_v=203.0.113.7_100", page.replace("1449873", "36").replace("1195", "0")
        adapter.fetch_chapter(self.REF)
        assert cookies == [None, COOKIE, COOKIE, wanted]

    @pytest.mark.parametrize(
        "n, text", [(0, "0"), (35, "z"), (36, "10"), (1449873, "v2q9"), (1195, "x7")]
    )
    def test_base36_matches_javascript(self, n, text):
        assert ixdzs._base36(n) == text


class TestHttp2Client:
    def test_sends_the_source_clients_headers_and_cookie(self):
        source = HttpClient(delay_seconds=0, cookies="a=1")
        seen = {}

        def handler(request):
            seen["ua"] = request.headers.get("user-agent")
            seen["cookie"] = request.headers.get("cookie")
            return html("novel.html")

        client = Http2Client.wrap(source)
        client._http = httpx.Client(http2=True, transport=httpx.MockTransport(handler))
        client.get_html(NOVEL_URL)
        assert seen["ua"] == source._session.headers["User-Agent"]
        assert seen["cookie"] == "a=1"

    def test_a_block_becomes_a_scrape_error(self):
        client = Http2Client(
            delay_seconds=0, max_retries=1,
            transport=httpx.MockTransport(lambda req: httpx.Response(403)),
        )
        with pytest.raises(ScrapeError, match="403"):
            client.get_html(NOVEL_URL)
