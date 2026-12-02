"""Feature 124 — the "Trang được hỗ trợ" panel and the adapter data behind it."""

from __future__ import annotations

import re
from urllib.parse import urlparse

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication

from noveltrans.config import AppConfig
from noveltrans.gui import supported_sites as panel_module
from noveltrans.gui.supported_sites import URL_ROLE, SupportedSitesPanel
from noveltrans.gui.tab_scrape import ScrapeTab
from noveltrans.scrapers import ADAPTERS, supported_sites


def _bare_host(host: str) -> str:
    return re.sub(r"^(www|m)\.", "", host)


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda a: a.name)
def test_every_adapter_declares_a_home_page_and_group(adapter):
    assert adapter.home_url.startswith("https://")
    assert adapter.site_lang in {"zh", "vi"}


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda a: a.name)
def test_home_url_is_the_sites_own_domain(adapter):
    """Guards a copy-pasted home_url pointing at a neighbour's site."""
    domain = re.search(r"\(([^)]+)\)\s*$", adapter.display_name).group(1)
    assert _bare_host(urlparse(adapter.home_url).hostname) == _bare_host(domain)


def test_supported_sites_lists_every_adapter_chinese_first():
    sites = supported_sites()
    assert len(sites) == len(ADAPTERS)
    langs = [s.site_lang for s in sites]
    assert langs == sorted(langs, key={"zh": 0, "vi": 1}.get)
    assert "twxs" in {s.name for s in sites}


def test_panel_has_one_row_per_site_plus_group_headers(qapp):
    panel = SupportedSitesPanel()
    assert len(panel.site_items()) == len(ADAPTERS)
    assert panel.list.count() == len(ADAPTERS) + 2  # zh + vi headers


def test_clicking_a_site_opens_its_home_page(qapp, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(
        panel_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toString())
    )
    panel = SupportedSitesPanel()
    item = panel.site_items()[0]
    panel.list.itemClicked.emit(item)
    assert opened == [QUrl(item.data(URL_ROLE)).toString()]


def test_clicking_a_group_header_does_nothing(qapp, monkeypatch):
    opened: list = []
    monkeypatch.setattr(panel_module.QDesktopServices, "openUrl", opened.append)
    panel = SupportedSitesPanel()
    panel.list.itemClicked.emit(panel.list.item(0))  # the "Tiếng Trung" header
    assert opened == []


def test_copy_link_puts_the_home_url_on_the_clipboard(qapp):
    panel = SupportedSitesPanel()
    item = panel.site_items()[0]
    panel._copy_item(item)
    assert QGuiApplication.clipboard().text() == item.data(URL_ROLE)


def test_site_note_shows_in_the_tooltip(qapp):
    panel = SupportedSitesPanel()
    by_url = {i.data(URL_ROLE): i for i in panel.site_items()}
    assert "Cloudflare" in by_url["https://www.twxs.com.tw/"].toolTip()


def test_the_panel_sits_beside_the_info_box_without_making_it_taller(qapp):
    tab = ScrapeTab(AppConfig())
    tab.resize(900, 560)
    tab.show()
    qapp.processEvents()
    assert tab.sites_panel.isVisible()
    assert tab.sites_panel.height() <= tab.meta_box.height()
    assert tab.sites_panel.x() > tab.meta_box.x()
    tab.close()


def test_a_long_title_wraps_without_being_clipped(qapp):
    """QFormLayout ignores height-for-width from a nested layout; the title row is a widget."""
    tab = ScrapeTab(AppConfig())
    tab.resize(640, 560)
    tab.title_label.setText("鬥羅：我向武魂殿劇透了原著劇情" * 3)  # ~2 lines at 640px
    tab.show()
    qapp.processEvents()
    label = tab.title_label
    assert label.height() >= label.heightForWidth(label.width())
    tab.close()
