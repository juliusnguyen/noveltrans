"""Scraper registry: map a novel URL to its SiteAdapter."""

from __future__ import annotations

from dataclasses import dataclass

from noveltrans.scrapers.base import HttpClient, SiteAdapter

# Adapter classes register here; order matters only for overlapping patterns.
ADAPTERS: list[type[SiteAdapter]] = []


def register(adapter_cls: type[SiteAdapter]) -> type[SiteAdapter]:
    ADAPTERS.append(adapter_cls)
    return adapter_cls


def adapter_for_url(url: str, client: HttpClient) -> SiteAdapter | None:
    for adapter_cls in ADAPTERS:
        if adapter_cls.matches(url):
            return adapter_cls(client)
    return None


@dataclass(frozen=True)
class SupportedSite:
    """One row of the "Trang được hỗ trợ" panel."""

    name: str
    display_name: str
    home_url: str
    site_lang: str  # "zh" | "vi"
    site_note: str = ""


# Group order in the panel: Chinese sources (the app's main job) first.
_LANG_ORDER = {"zh": 0, "vi": 1}


def supported_sites() -> list[SupportedSite]:
    """Every registered adapter, for display. Derived from ADAPTERS so a new adapter
    shows up in the GUI without touching it."""
    sites = [
        SupportedSite(a.name, a.display_name, a.home_url, a.site_lang, a.site_note)
        for a in ADAPTERS
    ]
    return sorted(
        sites, key=lambda s: (_LANG_ORDER.get(s.site_lang, 99), s.display_name.casefold())
    )


def _import_adapters() -> None:
    """Import all adapter modules so their @register decorators run."""
    from noveltrans.scrapers import (  # noqa: F401
        bookqq,
        bqg5,
        giatocvuongtai,
        gqxsw,
        ixdzs,
        medoctruyen,
        metruyenchu,
        novel543,
        novel85,
        novelscomtw,
        pinellianovel,
        shuba69,
        sto9,
        tieuthuyetmang,
        timotxt,
        ttks,
        twkan,
        twxs,
        webtruyendich,
        xbanxia,
        xszj,
    )


_import_adapters()
