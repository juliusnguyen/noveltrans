"""A row of widgets that wraps onto the next line instead of running off to the right.

The video tab's toolbars carry a dozen controls; in a fixed-width horizontal row the
ones at the end were only reachable by scrolling sideways. Flow layout (the standard Qt
pattern) places them left to right and starts a new line when the next one would not fit.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QLayout


class FlowLayout(QLayout):
    def __init__(self, parent=None, spacing: int = 6):
        super().__init__(parent)
        self._items: list = []
        self._spacing = spacing

    def addItem(self, item) -> None:  # noqa: N802 — Qt's name
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._layout(rect, test_only=False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _layout(self, rect: QRect, *, test_only: bool) -> int:
        """Place the items line by line; each line's items are centred vertically on it
        (as QHBoxLayout does), so a short label sits level with a tall combo box."""
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        lines: list[list] = []
        current: list = []
        used = 0
        for item in self._items:
            hint = item.sizeHint()
            step = hint.width() + (self._spacing if current else 0)
            if current and used + step > area.width():
                lines.append(current)
                current, used, step = [], 0, hint.width()
            current.append((item, hint))
            used += step
        if current:
            lines.append(current)

        y = area.y()
        for line in lines:
            line_height = max(hint.height() for _item, hint in line)
            x = area.x()
            for item, hint in line:
                if not test_only:
                    top = y + (line_height - hint.height()) // 2
                    item.setGeometry(QRect(QPoint(x, top), hint))
                x += hint.width() + self._spacing
            y += line_height + self._spacing
        bottom = y - self._spacing if lines else area.y()
        return bottom - rect.y() + margins.bottom()
