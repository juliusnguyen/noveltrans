"""Adapter for 爱下电子书 (ixdzs8.com).

Novel page:   https://ixdzs8.com/read/<bid>/
Chapter page: https://ixdzs8.com/read/<bid>/p<n>.html
Full TOC:     POST /novel/clist/ {bid} -> JSON

Chapter pages sit behind a trivial JS challenge: the first response embeds a
token and reloads itself with ?challenge=<token>, which sets a session cookie.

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
# Pause before each cache-busted retry of an empty chapter page.
_EMPTY_RETRY_WAITS = (0.0, 3.0, 8.0)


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
        """GET a page, transparently solving the ?challenge= redirect.

        `params` go on every request, the challenge reload included.
        """
        params = dict(params or {})
        html = self.client.get_html(url, params=params or None)
        match = _CHALLENGE_RE.search(html)
        if match and "正在验证" in html:
            html = self.client.get_html(url, params={**params, "challenge": match.group(1)})
            if _CHALLENGE_RE.search(html) and "正在验证" in html:
                raise ScrapeError("Could not pass the site's browser verification", url)
        return html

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
