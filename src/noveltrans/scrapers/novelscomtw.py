"""Adapter for 繁體小說 (novels.com.tw) — not to be confused with twxs.com.tw, same Chinese name.

Index page:   https://www.novels.com.tw/novels/<id>/                — metadata AND the full TOC
Chapter page: https://www.novels.com.tw/novels/<id>/<chap>.html     — page 1 of the chapter
Sub-page:     https://www.novels.com.tw/novels/<id>/<chap>_<n>.html — page n

`<id>` is `no` + 64 hex digits (12 of 12 observed). Pastes from the site's listings carry a
`?aid=N` referral parameter; the page is the same without it and it is dropped.

**Every page comes through a browser.** Measured (changes/130-NOVELS-COM-TW-SITE): plain `curl`
gets HTTP 403 and a Cloudflare managed challenge; `cf_browser.BrowserSession` (headed) clears it.
**Do not parallelise** — N sessions is N Chromes against a CF-protected host.

The index page is one navigation for both metadata and the TOC (as in `twxs.py`). The TOC is
`#catalog div.chapters`, ascending; a decoy `#info div.recent` block lists the 12 newest
chapters backwards and is never read. There is no position attribute, so the order is the DOM
order — proven, not assumed: the chapter numbers in the hrefs must strictly increase (they did
on 3 of 3 books measured, 307 / 1903 / 1584 entries), otherwise the scan fails loudly.

Two traps, both on the chapter pages:

**1. A chapter is split into pages mid-paragraph — often mid-sentence.** The site takes the
chapter as one raw string and chops it by length. A whole paragraph is `<p> text\n</p>`; the
fragment ending a page lacks the trailing `\n`, the fragment starting the next lacks the leading
space (measured: `…麵熟…` | `…”`, `來` | `玩的嘛。”`). Joining pages paragraph-by-paragraph would
cut a sentence in two, so the edge fragments are glued back together. `#pageselect` on page 1
lists every page of the chapter; it is read and checked for contiguity rather than following
`#next_url`, whose `href` the site's own comment says ad scripts rewrite.

**2. A wrapper inside the body.** Page 1 opens with `<p>"</p>`, `<p>【第N章</p>`,
`<p>title】</p>`, `<p>------…</p>`; the last page closes with `<p>"</p>`. Real text also uses
`【…】` (chapter 1 opens with four `【…】` messages), so the header is cut only when the whole
shape matches: an opening `"`, then a `【` paragraph, a `】` paragraph, and a dash rule.

Things deliberately NOT here: no promo filter (bodies are `<p>`-only and clean in every page
measured); no cover from `.novel_info_main img` when it is the site's `nocover.jpg` placeholder
(3 of 3 books).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from noveltrans.browser import BrowserUnavailableError
from noveltrans.cf_browser import BrowserSession, BrowserSessionError
from noveltrans.errors import RateLimitedError, ScrapeError
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.scrapers import register
from noveltrans.scrapers.base import SiteAdapter

# Fixed, never taken from the paste: it folds bare-host and http:// pastes onto ONE identity.
ORIGIN = "https://www.novels.com.tw"

_ID = r"no[0-9a-f]{16,}"
# Host-anchored: `read_url` mints an identity out of whatever this returns.
_ID_RE = re.compile(rf"novels\.com\.tw/novels/({_ID})")
# NOT host-anchored — hrefs are relative. Groups: novel id, chapter number, page (None = 1).
_CHAPTER_HREF_RE = re.compile(rf"/novels/({_ID})/(\d+)(?:_(\d+))?\.html")
# `（1 / 3）` at the end of the chapter page's <h1>.
_H1_PAGES_RE = re.compile(r"[（(]\s*(\d+)\s*/\s*(\d+)\s*[)）]\s*$")
_RULE_RE = re.compile(r"^[-—─=_]{6,}$")
# The site writes line breaks in the synopsis as the literal characters `\n` (doubly escaped).
_LITERAL_NEWLINE_RE = re.compile(r"\\+n")

# Cloudflare's "Access denied … Error 1015 — You are being rate limited" page. Measured live
# after ~25 quick navigations at a 1 s delay; it lifts on its own after a wait.
_RATE_LIMIT_RE = re.compile(r"errorCode:\s*1015\b|Error\s*1015\b|You are being rate limited")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)

MAX_PAGES = 50
_PLACEHOLDER_COVER = "nocover"
_HEADER_SCAN = 5  # wrapper header: `"`, 【第N章, title】, rule — allow one extra title line

SEL_TOC_LINKS = "#catalog div.chapters a[href]"
SEL_CONTENT = "article#article, article.content"

_COLONS = ":："
_WS_RE = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _og(soup: BeautifulSoup, prop: str) -> str:
    el = soup.select_one(f"meta[property='{prop}']") or soup.select_one(f"meta[name='{prop}']")
    return (el.get("content") or "").strip() if el else ""


# --------------------------------------------------------------------------- urls


def book_id(url: str) -> str:
    """The novel's id, from any of the paste forms."""
    match = _ID_RE.search(url or "")
    if not match:
        raise ScrapeError("Could not extract novel id from URL", url)
    return match.group(1)


def read_url(url: str) -> str:
    """The canonical novel URL: www, https, trailing slash, no `?aid=`."""
    return f"{ORIGIN}/novels/{book_id(url)}/"


def chapter_url(novel_id: str, chapter: int, page: int = 1) -> str:
    suffix = "" if page == 1 else f"_{page}"
    return f"{ORIGIN}/novels/{novel_id}/{chapter}{suffix}.html"


def is_rate_limited(markup: str) -> bool:
    """Cloudflare's 1015 page. Gated on its <title>, so novel text that happens to say
    "rate limited" is never mistaken for it."""
    title = _TITLE_RE.search(markup)
    return bool(title and "Cloudflare" in title.group(1) and _RATE_LIMIT_RE.search(markup))


def _parse_chapter_href(href: str) -> tuple[str, int, int] | None:
    """(novel id, chapter number, page) of a chapter href, or None."""
    match = _CHAPTER_HREF_RE.search(href or "")
    if match is None:
        return None
    return match.group(1), int(match.group(2)), int(match.group(3) or 1)


# ------------------------------------------------------------------------ metadata


def parse_metadata(markup: str, url: str, site: str) -> NovelMeta:
    soup = BeautifulSoup(markup, "lxml")

    title = _og(soup, "og:novel:book_name")
    if not title:
        heading = soup.select_one(".novel_info_title h1") or soup.select_one("h1")
        title = _norm(heading.get_text()) if heading else ""
    if not title:
        raise ScrapeError("Novel title not found — page layout may have changed", url)

    author = _og(soup, "og:novel:author")
    if not author:
        byline = soup.select_one(".novel_info_title i")
        if byline is not None:
            text = _norm(byline.get_text())
            if text.startswith("作者"):
                author = re.split(f"[{_COLONS}]", text, maxsplit=1)[-1].strip()

    return NovelMeta(
        url=read_url(url),
        site=site,
        title=title,
        author=author,
        description=parse_description(soup),
        cover_url=parse_cover(soup),
        source_lang="zh",
    )


def _clean_synopsis(text: str) -> str:
    text = _LITERAL_NEWLINE_RE.sub("\n", text)
    lines = [line.strip().strip("　").strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def parse_description(soup: BeautifulSoup) -> str:
    """`#info .intro` — the full synopsis. `og:description` is truncated, so it is only a
    fallback."""
    block = soup.select_one("#info .intro") or soup.select_one(".intro")
    if block is not None:
        text = _clean_synopsis(block.get_text("\n"))
        if text:
            return text
    return _clean_synopsis(_og(soup, "og:description"))


def parse_cover(soup: BeautifulSoup) -> str:
    """A real cover, or "" — the site's `nocover.jpg` placeholder is not a cover."""
    for candidate in (_og(soup, "og:image"), _img_src(soup)):
        if candidate and _PLACEHOLDER_COVER not in candidate:
            return urljoin(ORIGIN + "/", candidate)
    return ""


def _img_src(soup: BeautifulSoup) -> str:
    img = soup.select_one(".novel_info_main img")
    if img is None:
        return ""
    return (img.get("data-original") or img.get("src") or "").strip()


def latest_chapter_url(markup: str, novel_id: str) -> str | None:
    """The chapter the page advertises as newest (`og:novel:lastest_chapter_url`, sic)."""
    soup = BeautifulSoup(markup, "lxml")
    href = _og(soup, "og:novel:lastest_chapter_url") or _og(soup, "og:novel:latest_chapter_url")
    parsed = _parse_chapter_href(href)
    if parsed is None or parsed[0] != novel_id:
        return None
    return chapter_url(novel_id, parsed[1])


# ----------------------------------------------------------------------------- toc


def parse_chapter_list(markup: str, novel_id: str, url: str) -> list[ChapterRef]:
    """The full TOC in DOM order, proven ascending by chapter number.

    No fallback to a page-wide anchor scrape: the backwards 最新章節 block would leak in.
    """
    soup = BeautifulSoup(markup, "lxml")
    anchors = soup.select(SEL_TOC_LINKS)
    if not anchors:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)

    seen: set[int] = set()
    numbers: list[int] = []
    refs: list[ChapterRef] = []
    for anchor in anchors:
        parsed = _parse_chapter_href(anchor.get("href") or "")
        if parsed is None or parsed[0] != novel_id or parsed[2] != 1:
            continue
        number = parsed[1]
        if number in seen:
            continue
        title = _norm(anchor.get_text())
        if not title:
            continue
        seen.add(number)
        numbers.append(number)
        refs.append(ChapterRef(index=len(refs), title=title, url=chapter_url(novel_id, number)))

    if not refs:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)
    if any(b <= a for a, b in zip(numbers, numbers[1:])):
        raise ScrapeError(
            "Danh sách chương của novels.com.tw không theo thứ tự tăng dần — "
            "trang có thể đã đổi bố cục. Thử quét lại sau.",
            url,
        )
    return refs


# ------------------------------------------------------------------------ chapters


@dataclass(frozen=True)
class Fragment:
    """One `<p>` of a chapter page.

    `open_start` / `open_end`: the page cut fell inside this paragraph at that edge — a whole
    paragraph is serialised as ` text\\n`.
    """

    text: str
    open_start: bool
    open_end: bool


def _content(soup: BeautifulSoup, url: str):
    container = soup.select_one(SEL_CONTENT)
    if container is None:
        raise ScrapeError("Chapter content not found — page layout may have changed", url)
    return container


def parse_page(markup: str, url: str) -> list[Fragment]:
    """Every paragraph on one chapter page, raw edges recorded."""
    soup = BeautifulSoup(markup, "lxml")
    container = _content(soup, url)
    for junk in container.select("script, style, ins, iframe"):
        junk.decompose()

    fragments = []
    paragraphs = container.find_all("p")
    if not paragraphs:
        # No <p> at all: treat the text as whole paragraphs, one per line.
        return [
            Fragment(line.strip(), False, False)
            for line in container.get_text("\n").split("\n")
            if line.strip()
        ]
    for p in paragraphs:
        raw = p.get_text()
        text = "\n".join(line.strip() for line in raw.split("\n") if line.strip())
        if not text:
            continue
        fragments.append(
            Fragment(
                text=text,
                open_start=not raw[:1].isspace(),
                open_end=not raw.endswith("\n"),
            )
        )
    return fragments


def page_urls(markup: str, url: str) -> list[str]:
    """Every page of the chapter `url` belongs to, from `#pageselect`, proven contiguous.

    No selector → a one-page chapter, unless the <h1> says otherwise.
    """
    parsed = _parse_chapter_href(url)
    if parsed is None:
        raise ScrapeError("Not a chapter URL", url)
    novel_id, chapter, _page = parsed

    soup = BeautifulSoup(markup, "lxml")
    options = soup.select("#pageselect option[value]")
    pages: list[int] = []
    for option in options:
        hit = _parse_chapter_href(option["value"])
        if hit is None or hit[0] != novel_id or hit[1] != chapter:
            raise ScrapeError(
                f"Danh sách trang của chương có liên kết lạ: {option['value']!r}", url
            )
        pages.append(hit[2])
    if not pages:
        pages = [1]
    if pages != list(range(1, len(pages) + 1)):
        raise ScrapeError(f"Danh sách trang của chương không liền mạch: {pages}", url)
    if len(pages) > MAX_PAGES:
        raise ScrapeError(f"Chương có hơn {MAX_PAGES} trang — dừng lại", url)

    heading = soup.select_one("h1")
    stated = _H1_PAGES_RE.search(heading.get_text(strip=True)) if heading else None
    if stated is not None and int(stated.group(2)) != len(pages):
        raise ScrapeError(
            f"Tiêu đề chương báo {stated.group(2)} trang nhưng danh sách có {len(pages)}", url
        )
    return [chapter_url(novel_id, chapter, n) for n in pages]


def _strip_wrapper(blocks: list[str]) -> list[str]:
    """Remove the `"` / 【第N章 … title】 / ------ shell around the chapter body."""
    blocks = list(blocks)
    opened = bool(blocks) and blocks[0] == '"'
    if opened:
        blocks = blocks[1:]
    if blocks and blocks[-1] == '"':
        blocks = blocks[:-1]
    # The header only ever follows the opening quote; without it a leading 【…】 is real text.
    if opened and blocks and blocks[0].startswith("【"):
        for k in range(1, min(_HEADER_SCAN, len(blocks))):
            if _RULE_RE.match(blocks[k]) and blocks[k - 1].endswith("】"):
                blocks = blocks[k + 1 :]
                break
    return blocks


def join_pages(pages: list[list[Fragment]], title: str, url: str) -> str:
    """Pages joined into one body. Only a paragraph cut by a page boundary is glued back."""
    blocks: list[str] = []
    for i, page in enumerate(pages):
        fragments = list(page)
        cut = i > 0 and bool(pages[i - 1]) and pages[i - 1][-1].open_end
        if blocks and fragments and (cut or (i > 0 and fragments[0].open_start)):
            blocks[-1] += fragments[0].text
            fragments = fragments[1:]
        blocks.extend(f.text for f in fragments)

    blocks = _strip_wrapper(blocks)
    if blocks and _norm(blocks[0]) == _norm(title):
        blocks = blocks[1:]
    if not blocks:
        raise ScrapeError("Chapter content is empty", url)
    return "\n\n".join(blocks)


# ------------------------------------------------------------------------ adapter


@register
class NovelscomtwAdapter(SiteAdapter):
    """繁體小說 (novels.com.tw). Fetches through a browser; the functions above parse."""

    name = "novelscomtw"
    display_name = "繁體小說 (novels.com.tw)"
    home_url = "https://www.novels.com.tw/"
    site_lang = "zh"
    site_note = "Có kiểm tra Cloudflare — app tự mở Chrome khi tải"
    # Host- and id-anchored with escaped dots, so twxs.com.tw (same Chinese name) never matches.
    url_patterns = [rf"novels\.com\.tw/novels/{_ID}"]
    content_is_translated = False

    def __init__(self, client, *, headless: bool = False):
        super().__init__(client)
        self._headless = headless
        self._session: BrowserSession | None = None
        self._index: tuple[str, str] | None = None  # (novel id, markup)

    # -- fetching ------------------------------------------------------------------

    def _get_html(self, url: str) -> str:
        """The single seam between this adapter and the browser."""
        if self._session is None:
            self._status(
                "🌐 Đang mở trình duyệt để vượt kiểm tra Cloudflare của novels.com.tw — "
                "giữ cửa sổ mở…"
            )
            self._session = BrowserSession(
                headless=self._headless,
                delay_seconds=self.client.delay_seconds,
            )
        try:
            markup = self._session.get_html(url)
        except BrowserUnavailableError as exc:
            raise ScrapeError(
                "Cần trình duyệt để đọc novels.com.tw (trang này có kiểm tra Cloudflare). "
                "Cài Google Chrome, hoặc chạy:  pip install 'noveltrans[browser]' "
                "&& playwright install chromium",
                url,
            ) from exc
        except BrowserSessionError as exc:
            raise ScrapeError(
                "Không đọc được trang novels.com.tw — trình duyệt bị đóng hoặc không vượt "
                f"được kiểm tra Cloudflare. Thử tải lại. ({exc})",
                url,
            ) from exc
        # Raised as RateLimitedError so the download worker waits and retries the chapter.
        if is_rate_limited(markup):
            raise RateLimitedError(
                "novels.com.tw tạm chặn vì đọc quá nhanh (Cloudflare 1015) — chờ rồi thử lại",
                url,
            )
        return markup

    def close(self) -> None:
        """Release the browser. Idempotent; never raises."""
        if self._session is not None:
            self._session.close()
            self._session = None

    def _index_page(self, url: str) -> str:
        novel_id = book_id(url)
        if self._index is not None and self._index[0] == novel_id:
            return self._index[1]
        markup = self._get_html(read_url(url))
        self._index = (novel_id, markup)
        return markup

    # -- SiteAdapter ---------------------------------------------------------------

    def fetch_metadata(self, url: str) -> NovelMeta:
        return parse_metadata(self._index_page(url), url, self.name)

    def fetch_chapter_list(self, url: str) -> list[ChapterRef]:
        markup = self._index_page(url)
        novel_id = book_id(url)
        refs = parse_chapter_list(markup, novel_id, read_url(url))

        # A report, never a gate.
        latest = latest_chapter_url(markup, novel_id)
        if latest is not None and latest not in {ref.url for ref in refs}:
            self._status(
                f"⚠️ novels.com.tw: chương mới nhất site báo chưa có trong mục lục "
                f"({len(refs)} chương). Quét lại sau để lấy đủ."
            )
        return refs

    def fetch_chapter(self, ref: ChapterRef) -> str:
        """Page 1, then every other page `#pageselect` lists, in order."""
        first = self._get_html(ref.url)
        urls = page_urls(first, ref.url)
        pages = [parse_page(first, ref.url)]
        for url in urls[1:]:
            pages.append(parse_page(self._get_html(url), url))
        return join_pages(pages, ref.title, ref.url)
