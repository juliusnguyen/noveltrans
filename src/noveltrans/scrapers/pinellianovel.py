"""Adapter for 半夏小說 (pinellianovel.com).

Index page:   https://www.pinellianovel.com/books/<id>.html                 — metadata AND full TOC
Chapter page: https://www.pinellianovel.com/books/<id>/<chapid>.html        — page 1
              https://www.pinellianovel.com/books/<id>/<chapid>_<n>.html    — page n (n ≥ 2)

`<id>` is a short opaque code (`HHiurWh`); `<chapid>` is another (`jo4s2fZK`) and carries **no**
reading position. Order comes only from the TOC's `data-chapter-number`.

**Every page comes through a browser.** Measured (changes/125-PINELLIANOVEL-SITE): plain HTTP
gets 403 and a Cloudflare managed challenge; `cf_browser.BrowserSession` (headed) clears it.
**Do not parallelise.** Static assets (`/static/…`) are NOT challenged, which is what lets the
icon map below be refreshed over plain HTTP.

The index page is easy (one navigation for metadata + the whole TOC, cached per book id). The
chapter pages carry three traps, each measured:

**1. Characters replaced by an icon font.** Inside the body some characters (女, 她, 光, 露…) are
`<i class="icon-N"></i>`, drawn from the `Stncs0M9d` font. Dropping the `<i>` silently loses
the character. The site publishes its own decoding table at `ICON_MAP_URL`
(`window.ModernReaderIconMap`, used by its 简体 mode). `ICON_MAP` is a snapshot of it; an icon
missing from the snapshot triggers ONE live refresh, and an icon missing from both is an error —
never a silently dropped character.

**2. Paragraphs served reversed.** The server sends every `p.js-reversed-text` reversed
character-by-character (each `<i>` counting as one unit). `reader.js` flips them on
DOMContentLoaded and only marks them `is-text-ready` in a later animation frame — measured:
the same kind of page came back both with and without the class while the text was already the
right way round. So the class proves "flipped" when present, but its absence proves nothing; the
page's orientation is decided by a punctuation vote (`_orientation`).

**3. Chapters are split into pages.** `#next_url` reads 下一頁 and points at `<chapid>_<n+1>.html`
while pages remain, then 下一章/沒有了. Every measured chapter had 2 pages, so a download costs
two navigations per chapter. The footer links use the reader mirror `pinellia.bestzhufu.com`;
every href is rebuilt on `ORIGIN`.

Things deliberately NOT here:

* **No promo filter.** The bodies measured carry nothing but the story and the author's own
  【求追讀】 lines. `translators/ads.py` is the second net.
* **No `og:description`.** It is SEO text plus a preview of the newest chapter. The synopsis is
  `#infoIntroContent`, minus the `---------` + preview tail the site appends to it.
* **No trust in TOC DOM order.** `info.js` re-sorts the catalog descending from a localStorage
  setting, and the browser profile is persistent.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from noveltrans.browser import BrowserUnavailableError
from noveltrans.cf_browser import BrowserSession, BrowserSessionError
from noveltrans.errors import ScrapeError
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.scrapers import register
from noveltrans.scrapers.base import SiteAdapter

# Fixed, never taken from the paste: folds bare-host, http:// and mirror pastes onto ONE identity
# string (`Library.find_by_url` is exact equality).
ORIGIN = "https://www.pinellianovel.com"
ICON_MAP_URL = f"{ORIGIN}/static/modern/js/reader-icon-map.js"

_HOSTS = r"(?:pinellianovel\.com|pinellia\.bestzhufu\.com)"
_ID = r"[A-Za-z0-9]+"
_BOOK_RE = re.compile(rf"{_HOSTS}/books/({_ID})")
# Not host-anchored: TOC hrefs are relative. Group 3 is the page number of a split chapter.
_CHAPTER_HREF_RE = re.compile(rf"/books/({_ID})/({_ID})(?:_(\d+))?\.html")
_ICON_CLASS_RE = re.compile(r"^icon-(\d+)$")
_MAP_JSON_RE = re.compile(r"ModernReaderIconMap\s*=\s*(\{.*?\})", re.S)
_SEPARATOR_RE = re.compile(r"^[-─—=＝*＊_]{3,}$")
_WS_RE = re.compile(r"\s+")
_COLONS = ":："

# Snapshot of ICON_MAP_URL (v=20260813a), taken 2026-12-05: entry i (1-based) is icon-<i>.
# 01–86 are simplified forms, 87+ traditional — kept exactly as the site maps them.
_ICON_SNAPSHOT = (
    "成阴唇淫洞根经交叫媒媚女肉乳物性穴血欲嘴虐童茎舔棍蜜兽液肏喉鸡巴奸尻慰熟殖潮感肛酥胸插验龟蒂射精"
    "颜缩爆菊幼恋伦轮缝密处肥操臀膜跨蹂躏洛鸦妓楼凤胴戳奶逼诱蒲荡骚偷露裸漏御嫩惑陰莖獸雞龜陽顏縮戀屍"
    "姦亂術輪遺縫處躪鴉鳳侶誘蕩騷禦屄屌脫扒光膚裙她撫美豐腴揉撩粉腿胯禁摸享受褲襠內具亢奮伸入貼緊股動"
    "情擠身壓羞澀嬌顫勃褻瀆衣硬癢體碰觸色痞器官渴望粗摩擦挺呻吟豊絲襪肌捏搓柔軟隱祕毛少溝汁愛透濕滑抽"
    "饑餓喘"
)
ICON_MAP: dict[int, str] = {i: ch for i, ch in enumerate(_ICON_SNAPSHOT, start=1)}

# Orientation vote. A forward Chinese paragraph ends on closing punctuation or opens on an
# opening mark; a reversed one does the opposite.
_CLOSERS = set("。！？!?”」』）)》】’…：:，,；;、~～")
_OPENERS = set("“「『（(《【‘")

# Hard stop for a split chapter; every measured chapter had 2 pages.
MAX_PAGES = 50

SEL_CONTENT = "article#article, article.reader-content"
SEL_TOC_ITEMS = (
    "#catalogGroups div.info-chapter[data-chapter-number], div.info-chapter[data-chapter-number]"
)


class UnknownIconError(ScrapeError):
    """The body uses an icon code the decoding table does not know."""

    def __init__(self, codes: set[int], url: str):
        self.codes = codes
        listed = ", ".join(f"icon-{c:02d}" for c in sorted(codes))
        super().__init__(f"Ký tự bị che không giải mã được ({listed})", url)


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _og(soup: BeautifulSoup, prop: str) -> str:
    el = soup.select_one(f"meta[property='{prop}']") or soup.select_one(f"meta[name='{prop}']")
    return (el.get("content") or "").strip() if el else ""


# --------------------------------------------------------------------------- urls


def book_id(url: str) -> str:
    """The novel's id, from any paste form (index, chapter, chapter page, mirror)."""
    match = _BOOK_RE.search(url or "")
    if not match:
        raise ScrapeError("Could not extract novel id from URL", url)
    return match.group(1)


def read_url(url: str) -> str:
    """The canonical novel URL — the site's own `<link rel=canonical>`, always on www."""
    return f"{ORIGIN}/books/{book_id(url)}.html"


def chapter_url(href: str) -> str | None:
    """Page 1 of the chapter `href` points at, on ORIGIN; None if it is not a chapter link."""
    match = _CHAPTER_HREF_RE.search(href or "")
    if not match:
        return None
    return f"{ORIGIN}/books/{match.group(1)}/{match.group(2)}.html"


# ------------------------------------------------------------------------ parsing


def parse_metadata(markup: str, url: str, site: str) -> NovelMeta:
    soup = BeautifulSoup(markup, "lxml")

    title = _og(soup, "og:novel:book_name")
    if not title:
        heading = soup.select_one("h1.info-title") or soup.select_one("h1")
        title = _norm(heading.get_text()) if heading else ""
    if not title:
        raise ScrapeError("Novel title not found — page layout may have changed", url)

    author = _og(soup, "og:novel:author")
    if not author:
        for row in soup.select("div.info-meta__row"):
            text = row.get_text(" ", strip=True)
            if text.startswith("作者"):
                author = re.split(f"[{_COLONS}]", text, maxsplit=1)[-1].strip()
                break

    cover = _og(soup, "og:image")
    if not cover:
        img = soup.select_one("img.info-cover__img")
        cover = (img.get("src") or "").strip() if img else ""

    return NovelMeta(
        url=read_url(url),
        site=site,
        title=title,
        author=author,
        description=parse_description(soup),
        cover_url=cover,
        source_lang="zh",
    )


def parse_description(soup: BeautifulSoup) -> str:
    """The `#infoIntroContent` paragraphs, minus the newest-chapter preview the site appends.

    The site closes every synopsis with a `---------` line and a preview of the latest chapter;
    the same preview sits in `og:description`. The tail is cut only on that evidence, so an
    author's own separator followed by real synopsis text is kept.
    """
    block = soup.select_one("#infoIntroContent") or soup.select_one(".info-intro__content")
    if block is None:
        return ""
    paragraphs = [t for p in block.find_all("p") if (t := _norm(p.get_text(" ")))]
    if not paragraphs:
        return _norm(block.get_text(" "))

    og = _WS_RE.sub("", _og(soup, "og:description"))
    for i in range(len(paragraphs) - 1, -1, -1):
        if not _SEPARATOR_RE.match(paragraphs[i]):
            continue
        tail = [_WS_RE.sub("", p).rstrip("…. ") for p in paragraphs[i + 1 :]]
        if og and tail and all(t and t in og for t in tail):
            paragraphs = paragraphs[:i]
        break
    return "\n\n".join(paragraphs)


def _toc_entries(markup: str, novel_id: str) -> dict[int, ChapterRef]:
    """{data-chapter-number: ref (index unset)} for this novel's TOC items."""
    soup = BeautifulSoup(markup, "lxml")
    by_position: dict[int, ChapterRef] = {}
    for item in soup.select(SEL_TOC_ITEMS):
        number = (item.get("data-chapter-number") or "").strip()
        anchor = item.find("a", href=True)
        if not number.isdigit() or anchor is None:
            continue
        match = _CHAPTER_HREF_RE.search(anchor["href"])
        if not match or match.group(1) != novel_id:
            continue
        title = _norm(anchor.get_text()) or _norm(anchor.get("title") or "")
        if title:
            by_position.setdefault(
                int(number), ChapterRef(index=0, title=title, url=chapter_url(anchor["href"]))
            )
    return by_position


def parse_chapter_list(markup: str, novel_id: str, url: str) -> list[ChapterRef]:
    """Every chapter, in reading order, keyed by the TOC's `data-chapter-number`.

    The 最新章節 block (newest first, no number attribute) never qualifies. DOM order is never
    used: `info.js` may have re-sorted the catalog descending.
    """
    by_position = _toc_entries(markup, novel_id)
    if not by_position:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)
    return [
        ChapterRef(index=i, title=ref.title, url=ref.url)
        for i, (_position, ref) in enumerate(sorted(by_position.items()))
    ]


def toc_positions(markup: str, novel_id: str) -> list[int]:
    """The sorted positions `parse_chapter_list` keyed on — what the contiguity proof checks."""
    return sorted(_toc_entries(markup, novel_id))


def latest_chapter_url(markup: str, novel_id: str) -> str | None:
    """The chapter the page advertises as newest (`og:novel:lastest_chapter_url`, sic)."""
    soup = BeautifulSoup(markup, "lxml")
    for prop in ("og:novel:lastest_chapter_url", "og:novel:latest_chapter_url"):
        href = _og(soup, prop)
        match = _CHAPTER_HREF_RE.search(href)
        if match and match.group(1) == novel_id:
            return chapter_url(href)
    return None


def parse_icon_map(script: str) -> dict[int, str]:
    """`window.ModernReaderIconMap={"01":"成",…}` → {1: "成", …}."""
    match = _MAP_JSON_RE.search(script or "")
    if not match:
        raise ScrapeError("Icon map not found in script", ICON_MAP_URL)
    pairs = re.findall(r'"(\d+)"\s*:\s*"(.)"', match.group(1))
    if not pairs:
        raise ScrapeError("Icon map is empty", ICON_MAP_URL)
    return {int(code): char for code, char in pairs}


def _icon_code(tag: Tag) -> int | None:
    for cls in tag.get("class") or []:
        match = _ICON_CLASS_RE.match(cls)
        if match:
            return int(match.group(1))
    return None


def _paragraph_text(p: Tag, icon_map: dict[int, str], unknown: set[int]) -> str:
    """The paragraph with every icon decoded. Unknown codes are collected, never dropped."""
    out: list[str] = []
    for node in p.descendants:
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            if not isinstance(node.parent, Tag) or _icon_code(node.parent) is None:
                out.append(str(node))
        elif isinstance(node, Tag):
            code = _icon_code(node)
            if code is not None:
                if code in icon_map:
                    out.append(icon_map[code])
                else:
                    unknown.add(code)
            elif node.name == "br":
                out.append("\n")
    return "".join(out)


def _orientation(texts: list[str], url: str) -> bool:
    """True if these paragraphs read backwards. Raises if the vote cannot decide."""
    forward = backward = 0
    for text in texts:
        if not text:
            continue
        if text[-1] in _CLOSERS or text[0] in _OPENERS:
            forward += 1
        if text[0] in _CLOSERS or text[-1] in _OPENERS:
            backward += 1
    if forward == backward:
        raise ScrapeError(
            "Không xác định được chiều đọc của đoạn văn (site đảo chữ để chống sao chép)", url
        )
    return backward > forward


def parse_page(markup: str, url: str, icon_map: dict[int, str] | None = None) -> list[str]:
    """One chapter page's paragraphs, decoded and the right way round."""
    icon_map = ICON_MAP if icon_map is None else icon_map
    soup = BeautifulSoup(markup, "lxml")
    container = soup.select_one(SEL_CONTENT)
    if container is None:
        raise ScrapeError("Chapter content not found — page layout may have changed", url)

    unknown: set[int] = set()
    entries: list[tuple[str, bool, bool]] = []  # (text, reversed-class, ready-class)
    for p in container.find_all("p"):
        classes = set(p.get("class") or [])
        text = _paragraph_text(p, icon_map, unknown).strip()
        entries.append((text, "js-reversed-text" in classes, "is-text-ready" in classes))
    if unknown:
        raise UnknownIconError(unknown, url)

    flagged = [(text, ready) for text, rev, ready in entries if rev and text]
    flip = False
    if flagged and not all(ready for _text, ready in flagged):
        flip = _orientation([text for text, _ready in flagged], url)

    paragraphs = []
    for text, rev, _ready in entries:
        if flip and rev:
            text = text[::-1]
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if lines:
            paragraphs.append("\n".join(lines))
    return paragraphs


def next_page_url(markup: str, current_url: str) -> str | None:
    """The next page of the SAME chapter, or None when the chapter ends here.

    Only a link to `<chapid>_<n+1>.html` counts — 下一章 / 沒有了 point elsewhere.
    """
    current = _CHAPTER_HREF_RE.search(current_url)
    if current is None:
        return None
    page = int(current.group(3) or 1)
    soup = BeautifulSoup(markup, "lxml")
    for anchor in soup.select("#next_url[href], a.reader-nav-link[href]"):
        match = _CHAPTER_HREF_RE.search(anchor["href"])
        if (
            match
            and match.group(1) == current.group(1)
            and match.group(2) == current.group(2)
            and int(match.group(3) or 1) == page + 1
        ):
            return f"{ORIGIN}/books/{match.group(1)}/{match.group(2)}_{page + 1}.html"
    return None


def join_chapter(pages: list[list[str]], title: str, url: str) -> str:
    """Pages' paragraphs joined into one body; a leading echo of the title is dropped."""
    blocks = [block for page in pages for block in page]
    if blocks and _norm(blocks[0]) == _norm(title):
        blocks = blocks[1:]
    if not blocks:
        raise ScrapeError("Chapter content is empty", url)
    return "\n\n".join(blocks)


# ------------------------------------------------------------------------ adapter


@register
class PinellianovelAdapter(SiteAdapter):
    """半夏小說. Fetches through a browser; everything above this line does the parsing."""

    name = "pinellianovel"
    display_name = "半夏小說 (pinellianovel.com)"
    home_url = "https://www.pinellianovel.com/"
    site_lang = "zh"
    site_note = "Có kiểm tra Cloudflare — app tự mở Chrome khi tải"
    url_patterns = [rf"{_HOSTS}/books/{_ID}"]
    content_is_translated = False

    def __init__(self, client, *, headless: bool = False):
        super().__init__(client)
        self._headless = headless
        self._session: BrowserSession | None = None
        self._index: tuple[str, str] | None = None  # (book id, markup)
        self._icon_map: dict[int, str] = dict(ICON_MAP)
        self._icon_map_refreshed = False

    # -- fetching ------------------------------------------------------------------

    def _get_html(self, url: str) -> str:
        """The single seam between this adapter and the browser."""
        if self._session is None:
            self._status(
                "🌐 Đang mở trình duyệt để vượt kiểm tra Cloudflare của pinellianovel — "
                "giữ cửa sổ mở…"
            )
            self._session = BrowserSession(
                headless=self._headless,
                delay_seconds=self.client.delay_seconds,
            )
        try:
            return self._session.get_html(url)
        except BrowserUnavailableError as exc:
            raise ScrapeError(
                "Cần trình duyệt để đọc pinellianovel (trang này có kiểm tra Cloudflare). "
                "Cài Google Chrome, hoặc chạy:  pip install 'noveltrans[browser]' "
                "&& playwright install chromium",
                url,
            ) from exc
        except BrowserSessionError as exc:
            raise ScrapeError(
                "Không đọc được trang pinellianovel — trình duyệt bị đóng hoặc không vượt "
                f"được kiểm tra Cloudflare. Thử tải lại. ({exc})",
                url,
            ) from exc

    def close(self) -> None:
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

    def _refresh_icon_map(self, url: str) -> None:
        """Merge the site's live table into ours — at most once per adapter."""
        self._icon_map_refreshed = True
        self._status("🔤 Gặp ký tự bị che mới — đang tải bảng giải mã của pinellianovel…")
        try:
            live = parse_icon_map(self.client.get_html(ICON_MAP_URL))
        except ScrapeError as exc:
            raise ScrapeError(f"Không tải được bảng giải mã ký tự ({exc})", url) from exc
        self._icon_map.update(live)

    def _parse_page(self, markup: str, url: str) -> list[str]:
        try:
            return parse_page(markup, url, self._icon_map)
        except UnknownIconError:
            if self._icon_map_refreshed:
                raise
            self._refresh_icon_map(url)
            return parse_page(markup, url, self._icon_map)

    # -- SiteAdapter ---------------------------------------------------------------

    def fetch_metadata(self, url: str) -> NovelMeta:
        return parse_metadata(self._index_page(url), url, self.name)

    def fetch_chapter_list(self, url: str) -> list[ChapterRef]:
        markup = self._index_page(url)
        novel_id = book_id(url)
        refs = parse_chapter_list(markup, novel_id, url)

        positions = toc_positions(markup, novel_id)
        if positions != list(range(1, len(positions) + 1)):
            raise ScrapeError(
                f"Danh sách chương của pinellianovel không liền mạch từ chương 1 "
                f"({len(positions)} mục, cao nhất {max(positions) if positions else 0}). "
                "Thử quét lại sau.",
                read_url(url),
            )

        # A report, never a gate.
        latest = latest_chapter_url(markup, novel_id)
        if latest is not None and latest not in {ref.url for ref in refs}:
            self._status(
                f"⚠️ pinellianovel: chương mới nhất site báo chưa có trong mục lục "
                f"({len(refs)} chương). Quét lại sau để lấy đủ."
            )
        return refs

    def fetch_chapter(self, ref: ChapterRef) -> str:
        """Every page of one chapter, following only 下一頁 links into the same chapter."""
        pages: list[list[str]] = []
        url: str | None = ref.url
        # No loop guard needed: `next_page_url` only accepts page n+1, so pages strictly climb.
        while url is not None:
            if len(pages) >= MAX_PAGES:
                raise ScrapeError(f"Chương có hơn {MAX_PAGES} trang — dừng lại", ref.url)
            markup = self._get_html(url)
            pages.append(self._parse_page(markup, url))
            url = next_page_url(markup, url)
        return join_chapter(pages, ref.title, ref.url)
