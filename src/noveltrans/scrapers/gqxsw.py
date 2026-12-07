"""Adapter for 光启小说网 (gqxsw.com).

Book page:    https://www.gqxsw.com/shu/<bid>/              — metadata + chapters 1–20
TOC pages:    https://www.gqxsw.com/shu/<bid>/list_<k>.html — 20 chapters each, k = 1..N
Chapter page: https://www.gqxsw.com/shu/<bid>/<cid>.html    — sub-page 1
Sub-page:     https://www.gqxsw.com/shu/<bid>/<cid>_<k>.html — k = 1, 2, … (sub-page k+1)

Plain HTTP (`HttpClient`): no Cloudflare, no cookies. Simplified Chinese. `gqxsw.com`
without `www` redirects to `www.`, so every URL form folds to `https://www.gqxsw.com`.

Site-specific traps handled here:

* **The book page's chapter list opens with the 12 newest chapters, backwards**, then a
  `list_1.html` divider anchor (`…全部章节目录`), then chapters 1–20. Only entries after the
  divider are read.
* **Out-of-range `list_<k>.html` silently returns page 0 (chapters 1–20) with HTTP 200.**
  Pages are taken from the `<select>` on `list_1` and every fetched page must show itself as
  the selected `<option>`; each non-last page must hold exactly 20 entries.
* **Chapter ids are not monotonic in reading order**, so order comes from the DOM only.
* **Chapters span several sub-pages with no stated total.** `本章未完…` shows on every
  sub-page, the last one too. The walk follows the `下一页` link only while it points at the
  expected `<cid>_<k>.html`, and checks the `（第K页）` suffix of each sub-page's `<h1>`.
* **Paragraphs are base64** (`document.writeln(qsbs.bb('…'))`, plain base64 → UTF-8 `<p>`).
* **The chapter title is injected as a paragraph**, also mid-text on later sub-pages, in
  decorated forms (`第2章误~闯~天~家~`, `第126章早晚要接受！`); dropped when its word
  characters equal the `<h1>` title's (also with a `《书名》` prefix). Lines copied from the
  site's upstream source (`正在手打中，请稍等片刻…`, `…全文字更新，牢记网址:…`) are dropped.
* **Punctuation is split off into its own paragraphs** — a lone `】` (sometimes across a
  sub-page boundary), and `呀！！！！` arriving as `呀！` + three `！` lines. Paragraphs made only
  of closing brackets / sentence punctuation are glued back onto the previous one.
"""

from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from noveltrans.errors import ScrapeError
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.scrapers import register
from noveltrans.scrapers.base import SiteAdapter

ORIGIN = "https://www.gqxsw.com"

_BID_RE = re.compile(r"(?:^|//)(?:www\.)?gqxsw\.com/shu/(\d+)(?:/|$)")
_CHAPTER_HREF_RE = re.compile(r"^/shu/(\d+)/(\d+)\.html$")
_CHAPTER_URL_RE = re.compile(r"(?:^|//)(?:www\.)?gqxsw\.com/shu/(\d+)/(\d+)(?:_(\d+))?\.html$")
_LIST_HREF_RE = re.compile(r"^/shu/(\d+)/list_(\d+)\.html$")
_BB_RE = re.compile(r"""qsbs\.bb\(\s*['"]([^'"]*)['"]\s*\)""")
_SUB_PAGE_SUFFIX_RE = re.compile(r"[(（]\s*第\s*(\d+)\s*页\s*[)）]\s*$")
_WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
_NON_WORD_RE = re.compile(r"[\W_]+")
_PUNCT_ONLY_RE = re.compile(r"^[】」』”’）)》〉！？!?。，、…~～]+$")
_INTRO_PROMO_RE = re.compile(r"^《.+》是.+精心创作的.*小说。?$")
_BOOK_PREFIX_RE = re.compile(r"^《[^》]*》")
# Lines carried over from the site's upstream source: a "being typed" placeholder and
# another site's "remember our address" plug, seen at the end of chapters.
_PROMO_MARKERS = ("正在手打中", "牢记网址", "全文字更新")
_MAX_PROMO_LEN = 120

TOC_PAGE_SIZE = 20
_MAX_TOC_PAGES = 500
_MAX_SUB_PAGES = 30
_PLACEHOLDER_COVERS = ("/52mb/xin/book.jpg",)

SEL_TOC_DL = "#list dl"
SEL_TOC_PAGE_LINKS = "#list #content_1 a[href]"
SEL_TOC_OPTIONS = "#list select option[value]"
SEL_HEADING = "h1.bookname"
SEL_CONTENT = "#booktxt"
SEL_NEXT = ".bottem2 a.next"


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip()


def _word_key(text: str) -> str:
    """Word characters only — `第2章误~闯~天~家~` and `第2章 误闯天家` share a key."""
    return _NON_WORD_RE.sub("", text or "")


# --------------------------------------------------------------------------- urls


def book_id(url: str) -> str:
    """Numeric book id from any gqxsw book, TOC, chapter or sub-page URL."""
    match = _BID_RE.search(url or "")
    if not match:
        raise ScrapeError("Could not extract book id from URL", url)
    return match.group(1)


def read_url(url: str) -> str:
    """Canonical book URL (`https://www.gqxsw.com/shu/<bid>/`)."""
    return f"{ORIGIN}/shu/{book_id(url)}/"


def list_url(bid: str, page: int) -> str:
    """TOC page URL; page 0 is the book page itself."""
    return f"{ORIGIN}/shu/{bid}/" if page == 0 else f"{ORIGIN}/shu/{bid}/list_{page}.html"


def chapter_page_url(chapter_url: str, k: int) -> str:
    """`<cid>_<k>.html` (sub-page k+1) from a chapter's page-1 URL."""
    match = _CHAPTER_URL_RE.search(chapter_url or "")
    if match is None or match.group(3):
        raise ScrapeError("Not a chapter page-1 URL", chapter_url)
    return f"{ORIGIN}/shu/{match.group(1)}/{match.group(2)}_{k}.html"


def _path(href: str) -> str:
    """Path of a same-site href (absolute or root-relative); '' for anything else."""
    href = (href or "").strip()
    if not href:
        return ""
    parts = urlsplit(urljoin(ORIGIN + "/", href))
    if parts.netloc not in ("www.gqxsw.com", "gqxsw.com"):
        return ""
    return parts.path


# ------------------------------------------------------------------------ metadata


def parse_metadata(markup: str, url: str, site: str = "gqxsw") -> NovelMeta:
    soup = BeautifulSoup(markup, "lxml")

    def og(prop: str) -> str:
        el = soup.select_one(f"meta[property='{prop}']")
        return (el.get("content") or "").strip() if el else ""

    title = og("og:novel:book_name") or og("og:title")
    if not title:
        heading = soup.select_one("#info h1")
        title = _norm(heading.get_text()) if heading else ""
    if not title:
        raise ScrapeError("Novel title not found — page layout may have changed", url)

    author = og("og:novel:author")
    if not author:
        for p in soup.select("#info p"):
            text = _norm(p.get_text())
            if text.startswith("作者"):
                author = re.split("[:：]", text, maxsplit=1)[-1].strip()
                break

    description = og("og:description")
    if not description:
        intro = soup.select_one("#intro")
        if intro is not None:
            lines = [
                line
                for line in (_norm(x) for x in intro.get_text("\n").split("\n"))
                if line and not _INTRO_PROMO_RE.match(line)
            ]
            description = "\n".join(lines)

    cover = og("og:image")
    if not cover:
        img = soup.select_one("#fmimg img")
        if img is not None:
            cover = (img.get("data-original") or img.get("src") or "").strip()
    if cover:
        cover = urljoin(ORIGIN + "/", cover)
        if urlsplit(cover).path in _PLACEHOLDER_COVERS:
            cover = ""

    return NovelMeta(
        url=read_url(url),
        site=site,
        title=title,
        author=author,
        description=description,
        cover_url=cover,
        source_lang="zh",
    )


# ----------------------------------------------------------------------------- toc


def _chapter_entry(anchor: Tag, bid: str) -> tuple[str, str] | None:
    match = _CHAPTER_HREF_RE.match(_path(anchor.get("href")))
    if not match or match.group(1) != bid:
        return None
    title = _norm(anchor.get_text())
    if not title:
        return None
    return title, f"{ORIGIN}/shu/{bid}/{match.group(2)}.html"


def parse_book_toc(markup: str, bid: str, url: str) -> list[tuple[str, str]]:
    """Chapters 1–20 from the book page: anchors after the `list_*` divider only.

    The anchors before the divider are the newest chapters in reverse order."""
    soup = BeautifulSoup(markup, "lxml")
    dl = soup.select_one(SEL_TOC_DL)
    if dl is None:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)

    entries: list[tuple[str, str]] = []
    past_divider = False
    for anchor in dl.find_all("a", href=True):
        if not past_divider:
            past_divider = bool(_LIST_HREF_RE.match(_path(anchor.get("href"))))
            continue
        entry = _chapter_entry(anchor, bid)
        if entry is not None:
            entries.append(entry)

    if not past_divider:
        raise ScrapeError("Chapter list divider not found — page layout may have changed", url)
    if not entries:
        raise ScrapeError("Chapter list is empty", url)
    return entries


def _page_number(value: str, bid: str) -> int | None:
    path = _path(value)
    if path == f"/shu/{bid}/":
        return 0
    match = _LIST_HREF_RE.match(path)
    if match and match.group(1) == bid:
        return int(match.group(2))
    return None


def toc_pages(markup: str, bid: str, url: str) -> tuple[list[int], int | None]:
    """(All TOC page numbers in the `<select>`, the selected page) of a `list_*` page.

    Page 0 is the book page. Raises unless the pages run 0..N without gaps."""
    soup = BeautifulSoup(markup, "lxml")
    pages: list[int] = []
    selected: int | None = None
    for option in soup.select(SEL_TOC_OPTIONS):
        page = _page_number(option.get("value") or "", bid)
        if page is None:
            continue
        if page not in pages:
            pages.append(page)
        if option.has_attr("selected") and selected is None:
            selected = page
    if not pages:
        raise ScrapeError("TOC page selector not found — page layout may have changed", url)
    if pages != list(range(len(pages))) or len(pages) > _MAX_TOC_PAGES:
        raise ScrapeError(
            f"Danh sách trang mục lục của gqxsw không liền mạch ({pages}). Thử quét lại sau.",
            url,
        )
    return pages, selected


def parse_toc_page(markup: str, bid: str, url: str) -> list[tuple[str, str]]:
    """Entries of one `list_<k>.html` page."""
    soup = BeautifulSoup(markup, "lxml")
    entries = [
        entry
        for anchor in soup.select(SEL_TOC_PAGE_LINKS)
        if (entry := _chapter_entry(anchor, bid)) is not None
    ]
    if not entries:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)
    return entries


# ------------------------------------------------------------------------- chapter


def page_heading(markup: str, url: str) -> tuple[str, int]:
    """(Chapter title without the sub-page suffix, sub-page number) from `<h1>`."""
    soup = BeautifulSoup(markup, "lxml")
    heading = soup.select_one(SEL_HEADING)
    if heading is None:
        raise ScrapeError("Chapter heading not found — page layout may have changed", url)
    text = _norm(heading.get_text())
    match = _SUB_PAGE_SUFFIX_RE.search(text)
    if match is None:
        return text, 1
    return text[: match.start()].strip(), int(match.group(1))


def next_href(markup: str) -> str:
    """Path of the bottom `下一页` link ('' when absent)."""
    soup = BeautifulSoup(markup, "lxml")
    link = soup.select_one(SEL_NEXT)
    return _path(link.get("href")) if link is not None else ""


def _decode(encoded: str, url: str) -> str:
    try:
        return base64.b64decode(re.sub(r"\s+", "", encoded), validate=True).decode("utf-8")
    except (binascii.Error, ValueError) as exc:
        raise ScrapeError(f"Could not decode chapter paragraph: {exc}", url) from exc


def _texts(fragment: str) -> list[str]:
    soup = BeautifulSoup(fragment, "lxml")
    paragraphs = soup.find_all("p")
    if paragraphs:
        return [p.get_text(strip=True) for p in paragraphs]
    return [soup.get_text(strip=True)]


def parse_page_paragraphs(markup: str, url: str) -> list[str]:
    """Raw paragraphs of one sub-page, in DOM order (base64 scripts decoded)."""
    soup = BeautifulSoup(markup, "lxml")
    container = soup.select_one(SEL_CONTENT)
    if container is None:
        raise ScrapeError("Chapter content not found — page layout may have changed", url)

    lines: list[str] = []
    for child in container.children:
        if not isinstance(child, Tag):
            continue
        if child.name == "script":
            for encoded in _BB_RE.findall(child.string or child.get_text() or ""):
                lines.extend(_texts(_decode(encoded, url)))
        elif child.name == "p" and "text-danger" not in (child.get("class") or []):
            lines.append(child.get_text(strip=True))
    return [line for line in lines if line]


def _is_junk(line: str, title_key: str) -> bool:
    """An injected title (`第2章误~闯~天~家~`, `《书名》第1章…`) or an upstream promo line."""
    if title_key and _word_key(_BOOK_PREFIX_RE.sub("", line)) == title_key:
        return True
    return len(line) <= _MAX_PROMO_LEN and any(m in line for m in _PROMO_MARKERS)


def clean_paragraphs(lines: list[str], title: str) -> list[str]:
    """Drop injected titles and promo lines; glue punctuation-only lines onto the line above."""
    key = _word_key(title)
    out: list[str] = []
    for line in lines:
        if _is_junk(line, key):
            continue
        if out and _PUNCT_ONLY_RE.match(line):
            out[-1] += line
            continue
        out.append(line)
    return out


# ------------------------------------------------------------------------- adapter


@register
class GqxswAdapter(SiteAdapter):
    name = "gqxsw"
    display_name = "光启小说网 (gqxsw.com)"
    home_url = "https://www.gqxsw.com/"
    site_lang = "zh"
    url_patterns = [r"gqxsw\.com/shu/\d+"]
    content_is_translated = False

    def __init__(self, client):
        super().__init__(client)
        self._book: tuple[str, str] | None = None

    def _book_page(self, url: str) -> str:
        bid = book_id(url)
        if self._book is not None and self._book[0] == bid:
            return self._book[1]
        markup = self.client.get_html(read_url(url))
        self._book = (bid, markup)
        return markup

    def fetch_metadata(self, url: str) -> NovelMeta:
        return parse_metadata(self._book_page(url), url, self.name)

    def fetch_chapter_list(self, url: str) -> list[ChapterRef]:
        bid = book_id(url)
        entries = parse_book_toc(self._book_page(url), bid, read_url(url))

        # list_1 always answers; for a book with ≤20 chapters it falls back to page 0.
        first_url = list_url(bid, 1)
        first_markup = self.client.get_html(first_url)
        pages, selected = toc_pages(first_markup, bid, first_url)
        if len(pages) > 1:
            if selected != 1:
                raise ScrapeError("gqxsw trả về sai trang mục lục 1 — thử quét lại sau.", first_url)
            if len(entries) != TOC_PAGE_SIZE:
                raise ScrapeError(
                    f"Trang mục lục đầu của gqxsw có {len(entries)} chương, cần "
                    f"{TOC_PAGE_SIZE}. Thử quét lại sau.",
                    read_url(url),
                )

        for page in pages[1:]:
            page_url = list_url(bid, page)
            markup = first_markup if page == 1 else self.client.get_html(page_url)
            if page != 1 and toc_pages(markup, bid, page_url)[1] != page:
                raise ScrapeError(
                    f"gqxsw trả về sai trang mục lục {page} — thử quét lại sau.", page_url
                )
            page_entries = parse_toc_page(markup, bid, page_url)
            if page != pages[-1] and len(page_entries) != TOC_PAGE_SIZE:
                raise ScrapeError(
                    f"Trang mục lục {page} của gqxsw có {len(page_entries)} chương, cần "
                    f"{TOC_PAGE_SIZE}. Thử quét lại sau.",
                    page_url,
                )
            entries.extend(page_entries)

        seen: set[str] = set()
        refs: list[ChapterRef] = []
        for title, chapter_url in entries:
            if chapter_url in seen:
                raise ScrapeError("Mục lục gqxsw bị trùng chương — thử quét lại sau.", chapter_url)
            seen.add(chapter_url)
            refs.append(ChapterRef(index=len(refs), title=title, url=chapter_url))
        return refs

    def fetch_chapter(self, ref: ChapterRef) -> str:
        markup = self.client.get_html(ref.url)
        title, number = page_heading(markup, ref.url)
        if number != 1:
            raise ScrapeError("Not a chapter page-1 URL", ref.url)
        lines = parse_page_paragraphs(markup, ref.url)

        for k in range(1, _MAX_SUB_PAGES + 1):
            expected = chapter_page_url(ref.url, k)
            if next_href(markup) != urlsplit(expected).path:
                break
            markup = self.client.get_html(expected)
            sub_title, number = page_heading(markup, expected)
            if number != k + 1 or _word_key(sub_title) != _word_key(title):
                raise ScrapeError(
                    f"gqxsw trả về sai trang {k + 1} của chương — thử tải lại chương này.",
                    expected,
                )
            lines.extend(parse_page_paragraphs(markup, expected))
        else:
            raise ScrapeError(f"Chương có hơn {_MAX_SUB_PAGES} trang con", ref.url)

        body = "\n\n".join(clean_paragraphs(lines, title)).strip()
        if not body:
            raise ScrapeError("Chapter content is empty", ref.url)
        return body
