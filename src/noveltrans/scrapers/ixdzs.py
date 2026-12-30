"""Adapter for 爱下电子书 (ixdzs8.com).

Novel page:   https://ixdzs8.com/read/<bid>/
Chapter page: https://ixdzs8.com/read/<bid>/p<n>.html
Full TOC:     POST /novel/clist/ {bid} -> JSON

Chapter pages sit behind a trivial JS challenge: the first response embeds a
token and reloads itself with ?challenge=<token>, which sets a session cookie.
Since 2026-12 they also answer with a "Loading..." page whose script sets a `__cn_v`
cookie (client IP + two numbers in base 36, valid for a day) and reloads.

The origin intermittently answers a chapter with an empty 200 and the CDN caches it,
so the bare URL then stays empty (seen on /read/664508/p91, p943, p944). Any extra
query string bypasses that cache entry; a fresh one per try also dodges a busted URL
that itself got an empty response cached.
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from noveltrans.errors import RateLimitedError, ScrapeError
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.scrapers import register
from noveltrans.scrapers.base import Http2Client, HttpClient, SiteAdapter

_CHALLENGE_RE = re.compile(r'token = "([^"]+)"')
_COOKIE_CHECK_TITLE = "<title>Loading...</title>"
# The numbers and the IP in the script of the "Loading..." page.
_COOKIE_CHECK_RE = re.compile(
    r'\((\d+)\)\.toString\(36\)\s*\+\s*\((\d+)\)\.toString\(36\);\s*'
    r'document\.cookie\s*=\s*"__cn_v=([0-9A-Fa-f.:]+)"\s*\+\s*"_"\s*\+\s*s\b'
)
# The cookie check, the token challenge, then the page itself.
_MAX_PAGE_REQUESTS = 3
# Pause before each cache-busted retry of an empty chapter page.
_EMPTY_RETRY_WAITS = (0.0, 3.0, 8.0)


def _base36(n: int) -> str:
    """`n` as JavaScript's Number.toString(36) writes it (n >= 0)."""
    digits = ""
    while n:
        n, rest = divmod(n, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[rest] + digits
    return digits or "0"


@register
class IxdzsAdapter(SiteAdapter):
    name = "ixdzs"
    display_name = "爱下电子书 (ixdzs8.com)"
    home_url = "https://ixdzs8.com/"
    site_lang = "zh"
    url_patterns = [r"ixdzs\d*\.(?:com|tw)/read/\d+"]

    SEL_CONTENT = "article"

    def __init__(self, client: HttpClient):
        # The site blocks HTTP/1.1 clients (see Http2Client); keep the caller's settings.
        if not isinstance(client, Http2Client):
            client = Http2Client.wrap(client)
        super().__init__(client)

    def _get_html(self, url: str, params: dict[str, str] | None = None) -> str:
        """GET a page, transparently passing the site's two browser checks.

        They can come in either order. `params` go on every request, reloads included.
        """
        params = dict(params or {})
        for _ in range(_MAX_PAGE_REQUESTS):
            html = self.client.get_html(url, params=params or None)
            if _COOKIE_CHECK_TITLE in html and "document.cookie" in html:
                match = _COOKIE_CHECK_RE.search(html)
                if match is None:
                    raise ScrapeError(
                        "The site's browser check has changed — the ixdzs adapter needs an update",
                        url,
                    )
                first, second, ip = match.groups()
                self.client.set_cookie(
                    "__cn_v",
                    f"{ip}_{_base36(int(first))}{_base36(int(second))}",
                    domain=urlparse(url).hostname or "",
                )
                continue
            match = _CHALLENGE_RE.search(html)
            if match and "正在验证" in html:
                params["challenge"] = match.group(1)
                continue
            return html
        raise ScrapeError("Could not pass the site's browser verification", url)

    @staticmethod
    def _bid(url: str) -> str:
        match = re.search(r"/read/(\d+)", url)
        if not match:
            raise ScrapeError("Could not extract book id from URL", url)
        return match.group(1)

    def fetch_metadata(self, url: str) -> NovelMeta:
        soup = BeautifulSoup(self._get_html(url), "lxml")

        def og(prop: str) -> str:
            el = soup.select_one(f"meta[property='{prop}']")
            return (el.get("content") or "").strip() if el else ""

        title = og("og:novel:book_name") or og("og:title")
        if not title:
            raise ScrapeError("Novel title not found — page layout may have changed", url)
        return NovelMeta(
            url=url,
            site=self.name,
            title=title,
            author=og("og:novel:author"),
            description=og("og:description"),
            cover_url=og("og:image"),
        )

    def fetch_chapter_list(self, url: str) -> list[ChapterRef]:
        bid = self._bid(url)
        origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
        response = self.client.get_json_post(
            f"{origin}/novel/clist/",
            data={"bid": bid},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        if response.get("rs") != 200:
            raise ScrapeError(f"Chapter list API returned rs={response.get('rs')}", url)

        refs: list[ChapterRef] = []
        for item in response.get("data", []):
            if str(item.get("ctype")) == "1":  # volume/section header, not a chapter
                continue
            refs.append(
                ChapterRef(
                    index=len(refs),
                    title=item["title"],
                    url=f"{origin}/read/{bid}/p{item['ordernum']}.html",
                )
            )
        if not refs:
            raise ScrapeError("Chapter list is empty", url)
        return refs

    def fetch_chapter(self, ref: ChapterRef) -> str:
        html = self._get_html(ref.url)
        for wait in _EMPTY_RETRY_WAITS:
            if html.strip():
                break
            # Empty page cached for this exact URL: bust it with a fresh throwaway param.
            self._status(f"Trang chương rỗng — thử lại: {ref.title}")
            time.sleep(wait)
            html = self._get_html(ref.url, params={"_": str(time.time_ns())})
        if not html.strip():
            # Treated like throttling so the download worker waits and tries again
            # instead of failing the chapter outright.
            raise RateLimitedError("Server returned an empty chapter page", ref.url)
        soup = BeautifulSoup(html, "lxml")
        container = soup.select_one(self.SEL_CONTENT)
        if container is None:
            raise ScrapeError("Chapter content not found — page layout may have changed", ref.url)

        paragraphs = [p.get_text(strip=True) for p in container.select("p")]
        lines = [p for p in paragraphs if p]
        if lines and lines[0] == ref.title:
            lines = lines[1:]
        if not lines:
            raise ScrapeError("Chapter content is empty", ref.url)
        return "\n\n".join(lines)
