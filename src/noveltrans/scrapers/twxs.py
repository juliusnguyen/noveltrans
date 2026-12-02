"""Adapter for 繁體小說 (twxs.com.tw).

Index page:   https://www.twxs.com.tw/<slug>/              — metadata AND the full TOC
Chapter page: https://www.twxs.com.tw/<slug>/read_<n>.html — n is the reading position

`<slug>` is `twxscom` + a pinyin rendering of the title + digits, e.g.
`twxscomDouLuo_WoXiangWuHunDianJuTouLiaoYuanZhuJuQing2503445867`. Every slug observed (13 of
13: the measured novel plus the 同類推薦 block) carries the `twxscom` prefix, and the URL
pattern is anchored on it. A novel without it would be reported as unsupported — loudly, not
silently half-scraped.

**One page is both the detail page and the complete table of contents**, so a full scan costs
ONE browser navigation; `fetch_metadata` and `fetch_chapter_list` share one cached fetch, as in
`ttks.py`.

**Every page comes through a browser.** Measured (changes/122-TWXS-SITE): a plain `curl` with a
desktop User-Agent gets HTTP 403 and a Cloudflare managed challenge ("Just a moment…").
`cf_browser.BrowserSession` (headed) clears it on the first navigation. **Do not parallelise
twxs** — N sessions is N Chromes against a CF-protected host.

`ttks.py` is the reference for transport, the position key and the contiguity proof. Two
things here are this site's own, and each is a trap:

**1. A decoy 最新章節 block precedes the real list.** The index page carries a first
`div.chapter-grid` (no id) with the 12 newest chapters **backwards**, then
`div.chapter-grid#chapter-main` with the full list ascending. Keyed by the position in each
href, the decoy's entries collide with the real ones and are dropped; `sorted` undoes any
order; the caller then proves the positions are exactly `1..N`.

**2. `read_<n>` is a reading position, not the 第N章 number.** Measured: `read_112` is an
author notice (請假) rather than a chapter, so `read_153` is 第152章. Positions are read only
off URLs, never off titles. The notice is **kept** in place as a short "chapter": dropping it
would either break the contiguity proof or renumber every later chapter, and `replace_toc`
preserves content by index, so a renumbering would misfile bodies on a later re-scan.
Filtering by title wording (第N章, 請假) is exactly the kind of rule bqg5/ttks rejected.

Things deliberately NOT here, each measured:

* **No promo filter.** Chapter bodies are `<p>`-only and clean in both samples measured.
  `translators/ads.py` remains the second net at translation time. Add a filter only with a
  fixture proving the advert.
* **No minimum-delay floor.** Only the app's configured delay applies, as with ttks.
* **The description is `og:description`, not `meta[name=description]`.** Backwards from ttks
  and on purpose: here the OG tag is the real synopsis, while the plain `description` meta is
  SEO boilerplate ("…繁體最新章節由網友上傳轉載…").
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from noveltrans.browser import BrowserUnavailableError
from noveltrans.cf_browser import BrowserSession, BrowserSessionError
from noveltrans.errors import ScrapeError
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.scrapers import register
from noveltrans.scrapers.base import SiteAdapter

# Fixed, never taken from the paste: pinning it is what folds `m.`, `amp.`, bare-host and
# http:// pastes onto ONE identity string (`Library.find_by_url` is exact equality, and
# `NovelMeta.source_host()` only strips `www.`).
ORIGIN = "https://www.twxs.com.tw"

_SLUG_CHARS = r"twxscom[A-Za-z0-9_-]+"
# Host-anchored: `read_url` mints a twxs identity out of whatever this returns.
_SLUG_RE = re.compile(rf"twxs\.com\.tw/({_SLUG_CHARS})")
# NOT host-anchored — the site writes its chapter hrefs relative. Group 1 excludes anchors to
# other novels (同類推薦); group 2 is the reading position the TOC turns on.
_CHAPTER_HREF_RE = re.compile(rf"/({_SLUG_CHARS})/read_(\d+)\.html")

_COLONS = ":："
_WS_RE = re.compile(r"\s+")

SEL_TOC_LINKS = "#chapter-main a[href]"
SEL_CONTENT = "article#content, article.reader-content, #content"
# Named per element, never a blanket <div> decompose (see ttks.py / twkan.py).
SEL_CHROME = "script, style, ins, iframe"


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _og(soup: BeautifulSoup, prop: str) -> str:
    """An OpenGraph value. This site writes `property=`; `name=` is accepted too."""
    el = soup.select_one(f"meta[property='{prop}']") or soup.select_one(f"meta[name='{prop}']")
    return (el.get("content") or "").strip() if el else ""


# --------------------------------------------------------------------------- urls


def slug(url: str) -> str:
    """The novel's slug, from any of the paste forms."""
    match = _SLUG_RE.search(url or "")
    if not match:
        raise ScrapeError("Could not extract novel slug from URL", url)
    return match.group(1)


def read_url(url: str) -> str:
    """The canonical novel URL — the site's own `<link rel=canonical>`, always on www."""
    return f"{ORIGIN}/{slug(url)}/"


def chapter_url(url: str, position: int) -> str:
    """Chapter `position`'s URL. Only ever used to NORMALISE an href the TOC gave us."""
    return f"{ORIGIN}/{slug(url)}/read_{position}.html"


# ------------------------------------------------------------------------ parsing


def parse_metadata(markup: str, url: str, site: str) -> NovelMeta:
    """Read the index page's OpenGraph tags, falling back to the visible book box."""
    soup = BeautifulSoup(markup, "lxml")

    title = _og(soup, "og:novel:book_name")
    if not title:
        heading = soup.select_one("div.book-detail h1") or soup.select_one("h1")
        title = heading.get_text(strip=True) if heading else ""
    if not title:
        raise ScrapeError("Novel title not found — page layout may have changed", url)

    author = _og(soup, "og:novel:author") or _og(soup, "book:author")
    if not author:
        for row in soup.select("div.book-meta-item"):
            text = row.get_text(" ", strip=True)
            if text.startswith("作者"):
                author = re.split(f"[{_COLONS}]", text, maxsplit=1)[-1].strip()
                break

    return NovelMeta(
        url=read_url(url),
        site=site,
        title=title,
        author=author,
        description=parse_description(soup),
        # Stored as-is even though it lives on another host (www.kanqizw.org).
        cover_url=_og(soup, "og:image"),
        source_lang="zh",
    )


def parse_description(soup: BeautifulSoup) -> str:
    """`og:description` first — on this site it IS the synopsis. Never `meta[name=description]`,
    which is SEO boilerplate. Falls back to the visible `.book-intro`."""
    description = _og(soup, "og:description")
    if description:
        return description
    block = soup.select_one("div.book-intro")
    return _norm(block.get_text(" ")) if block is not None else ""


def latest_position(markup: str, novel_slug: str) -> int | None:
    """The position the page advertises as newest, read off `og:novel:latest_chapter_url`.

    Never off `og:novel:latest_chapter_name`: that is a title, and its 章 number drifts from
    the position (measured: read_153 = 第152章).
    """
    soup = BeautifulSoup(markup, "lxml")
    match = _CHAPTER_HREF_RE.search(_og(soup, "og:novel:latest_chapter_url"))
    if match is None or match.group(1) != novel_slug:
        return None
    return int(match.group(2))


def parse_chapter_list(markup: str, novel_slug: str, url: str) -> list[ChapterRef]:
    """Every chapter on the index page, in reading order, keyed by href position.

    Falls back to a flat anchor scrape if `#chapter-main` disappears — safe because the href
    filter and the caller's contiguity proof, not the selector, make the result trustworthy.
    """
    soup = BeautifulSoup(markup, "lxml")
    anchors = soup.select(SEL_TOC_LINKS) or soup.select("a[href]")

    by_position: dict[int, ChapterRef] = {}
    for anchor in anchors:
        match = _CHAPTER_HREF_RE.search(anchor.get("href") or "")
        if not match or match.group(1) != novel_slug:
            continue
        title = _norm(anchor.get_text()) or _norm(anchor.get("title") or "")
        if not title:
            continue
        position = int(match.group(2))
        by_position.setdefault(
            position, ChapterRef(index=0, title=title, url=chapter_url(url, position))
        )
    if not by_position:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)

    return [
        ChapterRef(index=i, title=ref.title, url=ref.url)
        for i, (_position, ref) in enumerate(sorted(by_position.items()))
    ]


def chapter_positions(refs: list[ChapterRef]) -> list[int]:
    """The reading position each ref points at, read back off its URL."""
    positions = []
    for ref in refs:
        match = _CHAPTER_HREF_RE.search(ref.url)
        if match:
            positions.append(int(match.group(2)))
    return positions


def parse_chapter(markup: str, title: str, url: str) -> str:
    """The chapter body as paragraphs separated by blank lines."""
    soup = BeautifulSoup(markup, "lxml")
    container = soup.select_one(SEL_CONTENT)
    if container is None:
        raise ScrapeError("Chapter content not found — page layout may have changed", url)

    for junk in container.select(SEL_CHROME):
        junk.decompose()

    def lines_of(block) -> list[str]:
        return [line.strip() for line in block.get_text("\n").split("\n") if line.strip()]

    paragraphs = container.find_all("p")
    if paragraphs:
        blocks = [joined for p in paragraphs if (joined := "\n".join(lines_of(p)))]
    else:
        blocks = lines_of(container)

    # The <h1> sits outside the article; this only fires if the body repeats it. At most one.
    if blocks and _norm(blocks[0]) == _norm(title):
        blocks = blocks[1:]

    if not blocks:
        raise ScrapeError("Chapter content is empty", url)
    return "\n\n".join(blocks)


# ------------------------------------------------------------------------ adapter


@register
class TwxsAdapter(SiteAdapter):
    """繁體小說. Fetches through a browser; everything above this line does the parsing."""

    name = "twxs"
    display_name = "繁體小說 (twxs.com.tw)"
    home_url = "https://www.twxs.com.tw/"
    site_lang = "zh"
    site_note = "Có kiểm tra Cloudflare — app tự mở Chrome khi tải"
    # Host- and slug-prefix-anchored, escaped dots: first match wins in ADAPTERS, so a loose
    # pattern steals other sites' URLs. Covers www/m/amp/bare host, index and chapter pages.
    url_patterns = [rf"twxs\.com\.tw/{_SLUG_CHARS}"]
    content_is_translated = False

    def __init__(self, client, *, headless: bool = False):
        super().__init__(client)
        self._headless = headless
        self._session: BrowserSession | None = None
        # Per-instance: a module-level cache would answer one novel with another's page.
        self._index: tuple[str, str] | None = None  # (slug, markup)

    # -- fetching: the only part that touches a browser ---------------------------

    def _get_html(self, url: str) -> str:
        """The single seam between this adapter and the browser."""
        if self._session is None:
            self._status(
                "🌐 Đang mở trình duyệt để vượt kiểm tra Cloudflare của twxs — giữ cửa sổ mở…"
            )
            self._session = BrowserSession(
                headless=self._headless,
                delay_seconds=self.client.delay_seconds,
            )
        try:
            return self._session.get_html(url)
        except BrowserUnavailableError as exc:
            raise ScrapeError(
                "Cần trình duyệt để đọc twxs (trang này có kiểm tra Cloudflare). "
                "Cài Google Chrome, hoặc chạy:  pip install 'noveltrans[browser]' "
                "&& playwright install chromium",
                url,
            ) from exc
        except BrowserSessionError as exc:
            raise ScrapeError(
                "Không đọc được trang twxs — trình duyệt bị đóng hoặc không vượt "
                f"được kiểm tra Cloudflare. Thử tải lại. ({exc})",
                url,
            ) from exc

    def close(self) -> None:
        """Release the browser. Idempotent; never raises."""
        if self._session is not None:
            self._session.close()
            self._session = None

    def _index_page(self, url: str) -> str:
        """The index page, fetched at most once per slug."""
        novel_slug = slug(url)
        if self._index is not None and self._index[0] == novel_slug:
            return self._index[1]
        markup = self._get_html(read_url(url))
        self._index = (novel_slug, markup)
        return markup

    # -- SiteAdapter ---------------------------------------------------------------

    def fetch_metadata(self, url: str) -> NovelMeta:
        return parse_metadata(self._index_page(url), url, self.name)

    def fetch_chapter_list(self, url: str) -> list[ChapterRef]:
        """The full TOC — one navigation, shared with `fetch_metadata`."""
        markup = self._index_page(url)
        novel_slug = slug(url)
        refs = parse_chapter_list(markup, novel_slug, url)

        positions = chapter_positions(refs)
        if positions != list(range(1, len(positions) + 1)):
            raise ScrapeError(
                f"Danh sách chương của twxs không liền mạch từ chương 1 "
                f"({len(positions)} mục, cao nhất {max(positions) if positions else 0}). "
                "Thử quét lại sau.",
                read_url(url),
            )

        # A report, never a gate: the site says its own TOC is cached and may lag, and a
        # stated number never gets to refuse a provably-contiguous list.
        latest = latest_position(markup, novel_slug)
        if latest is not None and len(refs) < latest:
            self._status(f"⚠️ twxs trả về {len(refs)}/{latest} chương. Quét lại sau để lấy đủ.")
        return refs

    def fetch_chapter(self, ref: ChapterRef) -> str:
        """One page, one chapter. Prev/next links are never followed."""
        return parse_chapter(self._get_html(ref.url), ref.title, ref.url)
