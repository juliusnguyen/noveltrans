"""Adapter for 85小說網 (85novel.com).

Book page:    https://www.85novel.com/book/<bid>.html        — metadata (+ full TOC if ≤ 200)
Chapter page: https://www.85novel.com/book/<bid>/<cid>.html
Chapter API:  POST https://www.85novel.com/book/<bid>.html?_xsrf=<token>  (JSON body)

Plain HTTP (`HttpClient`): no Cloudflare, no login. Traditional Chinese. `85novel.com`
without `www` and `http://` redirect to `https://www.`, so every URL form folds to ORIGIN.

Site-specific traps handled here:

* **Paragraphs are served scrambled.** `div[data-chapter-content]` carries
  `data-content-order-mode` (0–3) and `data-content-order-strategy` (`split` | `reverse`); the
  site's `common.js` (`restoreChapterContent` / `restoreSplitChapterItems`) puts them back in
  the browser. `restore_blocks` is a line-for-line port — read it next to the JS, not on its own.
* **The TOC has two shapes.** Up to 200 chapters the book page lists them all, **newest
  first** (the 升序/降序 button only reverses the DOM client-side). Past 200 it shows the 12
  newest and the browser loads the rest from a JSON API in groups of 200.
* **That API's `slice` is buggy**: the site asks for `[1,200]`, `[201,400]`, … `[k,N]` but the
  server answers `chapters[a-1 : a-1+b]`, so groups overlap and run long. Fetching the site's
  own groups and keeping each ChapterID the first time it is seen gives exactly N chapters, in
  order. A slice end past N is refused (`code: -1, 参数错误`). The union must come out at
  exactly N or the scan fails — a short list is never saved.
* **Chapter ids are not monotonic** in reading order; order comes from the list only.
* **Chapter titles are not in the chapter HTML** (the page fills `<h3>` from the API), so the
  TOC title is the title.
* **New chapters can be empty**: entries the site has not fetched yet (`IsCached: false`,
  greyed in the list) serve a page with no content blocks. That is an error for that chapter
  ("try again later"), never an empty chapter.
* **Aggressive rate limiting.** A burst (~13 requests in ~10 s) earns `403 CC deny`, then
  `403 IP deny` on every page for a long while. The client's delay gets a floor here, and a
  refusal is re-raised with an explanation instead of a bare 403.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from noveltrans.errors import ScrapeError
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.scrapers import register
from noveltrans.scrapers.base import SiteAdapter

ORIGIN = "https://www.85novel.com"
_HOSTS = ("www.85novel.com", "85novel.com")

_BID_RE = re.compile(r"(?:^|//)(?:www\.)?85novel\.com/book/(\d+)(?:\.html|/|$)")
_CHAPTER_PATH_RE = re.compile(r"^/book/(\d+)/(\d+)\.html$")
_TOKEN_RE = re.compile(r"""Login\(\s*\d+\s*,\s*['"]([^'"]+)['"]""")
_WS_RE = re.compile(r"[ \t 　]+")

# The browser's own group size for the chapter API (common.js: `end += 200`).
API_GROUP = 200
_MAX_GROUPS = 200  # 40 000 chapters: a refusal ceiling, not a guess
_PLACEHOLDER_COVERS = ("/img/nocover.jpg",)

# Floor under the app's configured delay. The default (1.5 s) has not tripped the CC guard in a
# chapter walk; bursts did. `max()`, never assignment: a slower user setting is kept.
_MIN_DELAY_SECONDS = 2.0

SEL_TITLE = ".hero h1"
SEL_SYNOPSIS = ".hero .overscroll-contain p"
SEL_COVER = ".hero img"
SEL_CONTENT = "[data-chapter-content]"

_BLOCKED_HINT = (
    "85novel từ chối truy cập (HTTP 403). Site này tạm chặn IP khoảng 30–40 phút khi bị đọc quá "
    "nhanh — chờ một lúc rồi thử lại, đừng hạ độ trễ và đừng tải song song nhiều truyện "
    "từ 85novel."
)


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip()


# --------------------------------------------------------------------------- urls


def book_id(url: str) -> str:
    """Numeric book id from any 85novel book or chapter URL."""
    match = _BID_RE.search(url or "")
    if not match:
        raise ScrapeError("Could not extract book id from URL", url)
    return match.group(1)


def read_url(url: str) -> str:
    """Canonical book URL (`https://www.85novel.com/book/<bid>.html`)."""
    return f"{ORIGIN}/book/{book_id(url)}.html"


def chapter_url(href: str, bid: str) -> str | None:
    """Absolute chapter URL for a list href (`<bid>/<cid>.html`, relative to `/book/`).

    None for anything that is not a chapter of this book."""
    href = (href or "").strip()
    if not href:
        return None
    parts = urlsplit(urljoin(ORIGIN + "/book/", href))
    if parts.netloc not in _HOSTS:
        return None
    match = _CHAPTER_PATH_RE.match(parts.path)
    if not match or match.group(1) != bid:
        return None
    return f"{ORIGIN}{parts.path}"


# ------------------------------------------------------------------------ metadata


def parse_metadata(markup: str, url: str, site: str = "85novel") -> NovelMeta:
    soup = BeautifulSoup(markup, "lxml")

    heading = soup.select_one(SEL_TITLE)
    title = _norm(heading.get_text()) if heading else ""
    if not title:
        raise ScrapeError("Novel title not found — page layout may have changed", url)

    author = ""
    byline = heading.find_next_sibling("span") if heading else None
    if byline is not None:
        for em in byline.find_all("em"):  # `<em>著</em>`
            em.decompose()
        author = _norm(byline.get_text())

    description = "\n".join(
        line for line in (_norm(p.get_text()) for p in soup.select(SEL_SYNOPSIS)) if line
    )

    cover = ""
    img = soup.select_one(SEL_COVER)
    if img is not None:
        cover = (img.get("src") or "").strip()
    if not cover:
        og = soup.select_one("meta[property='og:image']")
        # Served malformed: `https:https://www.85novel.com/cover/<bid>.jpg`.
        cover = re.sub(r"^(?:https?:)+(?=//)", "", (og.get("content") or "").strip()) if og else ""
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


def has_chapter_api(markup: str) -> bool:
    """True when the book page loads its list from the API (more than 200 chapters)."""
    # The `<select @change="getChapters(…)">` group picker. Alpine's `@change` is not a name
    # CSS selectors can address, hence the scan.
    return any(
        "getChapters" in str(value)
        for select in BeautifulSoup(markup, "lxml").find_all("select")
        for value in select.attrs.values()
    )


def parse_book_toc(markup: str, bid: str, url: str) -> list[tuple[str, str]]:
    """(title, url) of every chapter on a ≤ 200-chapter book page, in reading order.

    The page lists them newest first, so the DOM order is reversed."""
    soup = BeautifulSoup(markup, "lxml")
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for anchor in soup.select("ul li a[href]"):
        target = chapter_url(anchor.get("href"), bid)
        if target is None:
            continue
        title = _norm(anchor.get_text())
        if not title:
            continue
        if target in seen:
            raise ScrapeError("Mục lục 85novel bị trùng chương — thử quét lại sau.", target)
        seen.add(target)
        entries.append((title, target))
    if not entries:
        raise ScrapeError("Chapter list not found — page layout may have changed", url)
    entries.reverse()
    return entries


def xsrf_token(markup: str, url: str) -> str:
    """The `_xsrf` token the page hands its scripts (`Login(0, '<token>', '/')`)."""
    match = _TOKEN_RE.search(markup or "")
    if not match:
        raise ScrapeError("85novel page token not found — page layout may have changed", url)
    return match.group(1)


def api_groups(total: int) -> list[list[int]]:
    """The `slice` values the browser sends, built exactly as common.js builds them."""
    if total <= 0:
        return []
    groups: list[list[int]] = []
    start, end = 1, API_GROUP
    while end < total:
        groups.append([start, end])
        start = end + 1
        end += API_GROUP
    groups.append([start, total])
    return groups


def api_result(payload: object, url: str) -> dict:
    """`payload.result` of a successful API answer; ScrapeError otherwise."""
    if not isinstance(payload, dict) or payload.get("code") != 0:
        message = payload.get("message") if isinstance(payload, dict) else None
        raise ScrapeError(f"85novel API từ chối yêu cầu ({message or payload!r})", url)
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ScrapeError("85novel API trả về dữ liệu lạ — page layout may have changed", url)
    return result


def merge_api_chapters(
    groups: list[list[dict]], bid: str, total: int, url: str
) -> list[tuple[str, str]]:
    """Union of the API groups by ChapterID, first sighting wins; must come to `total`."""
    entries: list[tuple[str, str]] = []
    seen: set[object] = set()
    for chapters in groups:
        for item in chapters:
            if not isinstance(item, dict):
                continue
            key = item.get("ChapterID")
            if key is None or key in seen:
                continue
            target = chapter_url(str(item.get("ChapterUrl") or ""), bid)
            title = _norm(str(item.get("ChapterName") or ""))
            if target is None or not title:
                raise ScrapeError(f"85novel API trả về chương lạ: {item!r}", url)
            seen.add(key)
            entries.append((title, target))
    if len(entries) != total:
        raise ScrapeError(
            f"Mục lục 85novel có {len(entries)} chương, site báo {total}. Thử quét lại sau.",
            url,
        )
    if len({u for _t, u in entries}) != len(entries):
        raise ScrapeError("Mục lục 85novel bị trùng chương — thử quét lại sau.", url)
    return entries


# ------------------------------------------------------------------------- chapter


def restore_split(items: list, mode: int) -> list:
    """Port of common.js `restoreSplitChapterItems`."""
    grouped = list(items)
    if mode in (1, 2):
        grouped.reverse()
    even_first = mode in (1, 3)
    first_count = (len(grouped) + 1) // 2 if even_first else len(grouped) // 2
    first, second = grouped[:first_count], grouped[first_count:]
    even, odd = (first, second) if even_first else (second, first)
    restored = []
    for index in range(max(len(even), len(odd))):
        if index < len(even):
            restored.append(even[index])
        if index < len(odd):
            restored.append(odd[index])
    return restored


def restore_blocks(blocks: list[list[str]], mode: int, strategy: str) -> list[list[str]]:
    """Port of common.js `restoreChapterContent`: per-block paragraph order, then block order."""
    out: list[list[str]] = []
    for paragraphs in blocks:
        paragraphs = list(paragraphs)
        if strategy == "split":
            paragraphs = restore_split(paragraphs, mode)
        elif mode in (1, 2):
            paragraphs.reverse()
        out.append(paragraphs)
    reverse_blocks = mode in (1, 2) if strategy == "split" else mode in (1, 3)
    if reverse_blocks and len(out) > 1:
        out.reverse()
    return out


def parse_chapter(markup: str, url: str) -> str:
    """Chapter body as plain text (paragraphs separated by blank lines), in reading order."""
    soup = BeautifulSoup(markup, "lxml")
    content = soup.select_one(SEL_CONTENT)
    if content is None:
        raise ScrapeError("Chapter content not found — page layout may have changed", url)

    blocks = [
        [p.get_text(strip=True) for p in child.find_all("p")]
        for child in content.children
        if isinstance(child, Tag) and child.has_attr("data-chapter-content-block")
    ]

    if content.get("data-content-restored") != "true":
        mode_text = (content.get("data-content-order-mode") or "").strip()
        strategy = (content.get("data-content-order-strategy") or "").strip()
        if mode_text not in ("0", "1", "2", "3") or strategy not in ("split", "reverse"):
            raise ScrapeError(
                f"Unknown 85novel paragraph order (mode={mode_text!r}, strategy={strategy!r}) "
                "— page layout may have changed",
                url,
            )
        blocks = restore_blocks(blocks, int(mode_text), strategy)

    body = "\n\n".join(line for block in blocks for line in block if line).strip()
    if not body:
        raise ScrapeError(
            "Chương này 85novel chưa có nội dung (chương mới, site chưa lấy về) — thử tải lại sau.",
            url,
        )
    return body


# ------------------------------------------------------------------------- adapter


@register
class Novel85Adapter(SiteAdapter):
    name = "85novel"
    display_name = "85小說網 (85novel.com)"
    home_url = "https://www.85novel.com/"
    site_lang = "zh"
    site_note = "Tiếng Trung phồn thể; site chặn IP tạm thời nếu đọc quá nhanh."
    url_patterns = [r"85novel\.com/book/\d+"]
    content_is_translated = False

    def __init__(self, client):
        super().__init__(client)
        # The client is created per adapter by the workers, so raising its delay touches
        # no other site.
        client.delay_seconds = max(client.delay_seconds, _MIN_DELAY_SECONDS)
        self._book: tuple[str, str] | None = None

    # -- transport: every request goes through these two, for the 403 explanation --------

    def _get_html(self, url: str) -> str:
        try:
            return self.client.get_html(url)
        except ScrapeError as exc:
            raise self._explain(exc, url) from exc

    def _post_api(self, url: str, body: dict) -> dict:
        try:
            payload = self.client.get_json_post(url, json=body, headers={"Referer": url})
        except ScrapeError as exc:
            raise self._explain(exc, url) from exc
        return api_result(payload, url)

    @staticmethod
    def _explain(exc: ScrapeError, url: str) -> ScrapeError:
        if "403" in str(exc):
            return ScrapeError(_BLOCKED_HINT, url)
        return exc

    def _book_page(self, url: str) -> str:
        bid = book_id(url)
        if self._book is not None and self._book[0] == bid:
            return self._book[1]
        markup = self._get_html(read_url(url))
        self._book = (bid, markup)
        return markup

    # -- SiteAdapter -----------------------------------------------------------------------

    def fetch_metadata(self, url: str) -> NovelMeta:
        return parse_metadata(self._book_page(url), url, self.name)

    def fetch_chapter_list(self, url: str) -> list[ChapterRef]:
        bid = book_id(url)
        book = read_url(url)
        markup = self._book_page(url)

        if has_chapter_api(markup):
            entries = self._api_chapters(markup, bid, book)
        else:
            entries = parse_book_toc(markup, bid, book)

        return [
            ChapterRef(index=i, title=title, url=target)
            for i, (title, target) in enumerate(entries)
        ]

    def _api_chapters(self, markup: str, bid: str, book: str) -> list[tuple[str, str]]:
        endpoint = f"{book}?_xsrf={xsrf_token(markup, book)}"
        total = self._post_api(endpoint, {"action": "auth"}).get("chapters")
        if not isinstance(total, int) or total <= 0:
            raise ScrapeError(f"85novel không cho biết số chương ({total!r})", book)
        groups = api_groups(total)
        if len(groups) > _MAX_GROUPS:
            raise ScrapeError(f"85novel báo {total} chương — quá nhiều, nghi lỗi", book)

        fetched: list[list[dict]] = []
        for i, group in enumerate(groups, 1):
            self._status(f"Đang đọc mục lục 85novel ({i}/{len(groups)})…")
            chapters = self._post_api(endpoint, {"action": "chapters", "slice": group}).get(
                "chapters"
            )
            if not isinstance(chapters, list):
                raise ScrapeError("85novel API không trả về danh sách chương", book)
            fetched.append(chapters)
        return merge_api_chapters(fetched, bid, total, book)

    def fetch_chapter(self, ref: ChapterRef) -> str:
        return parse_chapter(self._get_html(ref.url), ref.url)
