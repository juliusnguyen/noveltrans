"""The "Trang được hỗ trợ" panel beside "Thông tin truyện" (tab 1).

Lists every site the app can scrape, grouped Chinese / Vietnamese. Clicking a site opens its
home page in the browser, so the user can find a novel and paste its URL back into Quét. The
list is built from `scrapers.supported_sites()`, so a new adapter appears here on its own.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QBrush, QDesktopServices, QFont, QGuiApplication, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QSizePolicy,
    QVBoxLayout,
)

from noveltrans.scrapers import SupportedSite, supported_sites

GROUP_TITLES = {"zh": "Tiếng Trung (dịch sang Việt)", "vi": "Tiếng Việt"}
URL_ROLE = Qt.ItemDataRole.UserRole
PANEL_WIDTH = 260


class SupportedSitesPanel(QGroupBox):
    def __init__(self, sites: list[SupportedSite] | None = None, parent=None):
        super().__init__("Trang được hỗ trợ", parent)
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setFrameShape(QListWidget.Shape.NoFrame)
        self.list.setMouseTracking(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.list.itemClicked.connect(self._open_item)
        self.list.itemEntered.connect(self._update_cursor)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._show_menu)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(self.list)

        self.setFixedWidth(PANEL_WIDTH)
        # Ignored vertically: the panel takes the height the info box already has and
        # scrolls inside it, rather than making the box (and so the whole header) taller.
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Ignored)

        self._populate(supported_sites() if sites is None else sites)

    # -- building -----------------------------------------------------------------

    def _populate(self, sites: list[SupportedSite]) -> None:
        link = QBrush(self.palette().color(QPalette.ColorRole.Link))
        current_lang = None
        for site in sites:
            if site.site_lang != current_lang:
                current_lang = site.site_lang
                self.list.addItem(self._header(GROUP_TITLES.get(current_lang, current_lang)))
            item = QListWidgetItem(site.display_name)
            item.setData(URL_ROLE, site.home_url)
            item.setForeground(link)
            tooltip = site.home_url
            if site.site_note:
                tooltip += f"\n{site.site_note}"
            item.setToolTip(tooltip)
            self.list.addItem(item)

    @staticmethod
    def _header(text: str) -> QListWidgetItem:
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)  # not selectable; carries no URL, so inert
        font = QFont(item.font())
        font.setBold(True)
        item.setFont(font)
        return item

    # -- behaviour ----------------------------------------------------------------

    def site_items(self) -> list[QListWidgetItem]:
        """The clickable rows (group headers excluded)."""
        items = (self.list.item(i) for i in range(self.list.count()))
        return [item for item in items if item.data(URL_ROLE)]

    def _open_item(self, item: QListWidgetItem) -> None:
        url = item.data(URL_ROLE)
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def _copy_item(self, item: QListWidgetItem) -> None:
        url = item.data(URL_ROLE)
        if url:
            QGuiApplication.clipboard().setText(url)

    def _update_cursor(self, item: QListWidgetItem) -> None:
        shape = (
            Qt.CursorShape.PointingHandCursor if item.data(URL_ROLE) else Qt.CursorShape.ArrowCursor
        )
        self.list.viewport().setCursor(shape)

    def _show_menu(self, pos: QPoint) -> None:
        item = self.list.itemAt(pos)
        if item is None or not item.data(URL_ROLE):
            return
        menu = QMenu(self)
        menu.addAction("Mở trang", lambda: self._open_item(item))
        menu.addAction("Sao chép link", lambda: self._copy_item(item))
        menu.exec(self.list.viewport().mapToGlobal(pos))
