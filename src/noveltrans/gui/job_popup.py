"""The panel that drops out of the menu-bar icon: one row per running job.

A frameless tool window rather than a tray `QMenu` of `QWidgetAction`s. On macOS
Qt renders a tray menu as a native NSMenu, and while that is open AppKit owns the run
loop — queued cross-thread signal delivery (exactly how `worker.progress` reaches the GUI
thread) is not reliably pumped there. The whole point of this panel is a progress bar that
*moves while it is open*, so a native menu is the wrong vehicle. Being an ordinary widget
also means it styles with the app's QSS and can be built and asserted in offscreen tests
with no system tray at all.

**Not `Qt::Popup`, and it dismisses itself** (changes/127-TRAY-POPUP-STAYS-OPEN). A Qt popup
closes the moment its app is not active, and a menu-bar click reaches an app that is NOT
active — it runs as an Accessory with no Dock tile. `activateWindow()` asks macOS to activate
the app, but asynchronously: measured, Qt closed the popup ~10 ms after showing it, before
`ApplicationActive` arrived — 10 of 10 times when another app held focus. In real use the
race was sometimes won, which is why the panel "sometimes" vanished and a few clicks got it
to stay. So it is a plain frameless, always-on-top tool window, and it closes when:

* it HAD been active and has lost activation (the user clicked elsewhere) — re-checked after
  `DISMISS_DELAY_MS`, because activation can blip off and straight back on while the app is
  still coming forward (measured once in ten);
* the menu-bar icon is clicked again (the tray toggles it), Esc is pressed, or one of its
  commands is chosen.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from noveltrans.gui.jobs import job_registry
from noveltrans.gui.widgets import PauseButton

POPUP_WIDTH = 320
# Grace before acting on a lost activation: long enough to ride out an off-and-on blip while
# macOS brings the app forward, short enough that clicking away still feels immediate.
DISMISS_DELAY_MS = 150
EMPTY_TEXT = "Không có tiến trình nào đang chạy."

# These drive a real Chrome window; pausing one parks a live Google session rather
# than just idling a thread, so the row says so.
BROWSER_KINDS = frozenset(
    {"Tải video lên", "Tải phụ đề lên", "Danh sách phát", "Đổi ảnh bìa"}
)
BROWSER_PAUSE_HINT = (
    "Tạm dừng sẽ để cửa sổ Chrome và phiên đăng nhập Google mở cho tới khi chạy tiếp."
)


def popup_at(anchor: QRect, screen: QRect, size) -> QPoint:
    """Top-left corner for a popup of `size` hanging under `anchor`, kept on `screen`.

    Pure geometry so it can be tested without a tray: the menu-bar rect sits at the top
    right on a wide screen, so an un-clamped popup would hang off the edge.
    """
    x = anchor.center().x() - size.width() // 2 if not anchor.isNull() else anchor.x()
    y = anchor.bottom() + 4
    x = max(screen.left(), min(x, screen.right() - size.width()))
    y = max(screen.top(), min(y, screen.bottom() - size.height()))
    return QPoint(x, y)


class JobRow(QWidget):
    """One job: label, progress bar, counter, and its pause toggle."""

    def __init__(self, job, registry=None, parent=None):
        super().__init__(parent)
        self.job_id = job.id
        self.registry = registry if registry is not None else job_registry

        self.title_label = QLabel()
        self.title_label.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        self.counter_label = QLabel()
        self.counter_label.setObjectName("jobCounter")
        self.pause_button = PauseButton(job.id, registry=self.registry)
        if job.kind in BROWSER_KINDS:
            self.pause_button.set_extra_hint(BROWSER_PAUSE_HINT)

        counter_row = QHBoxLayout()
        counter_row.setContentsMargins(0, 0, 0, 0)
        counter_row.addWidget(self.counter_label, stretch=1)
        counter_row.addWidget(self.pause_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)
        layout.addWidget(self.title_label)
        layout.addWidget(self.bar)
        layout.addLayout(counter_row)

        self.update_from(job)

    def update_from(self, job) -> None:
        self.title_label.setText(job.label)
        if job.total > 0:
            self.bar.setRange(0, job.total)
            self.bar.setValue(job.done)
            self.counter_label.setText(f"{job.done}/{job.total}")
        else:
            # No countable total yet (e.g. "Đang tải model VieNeu…") — a 0/0 bar reads as
            # stalled, so show motion and say what it is actually doing.
            self.bar.setRange(0, 0)
            self.counter_label.setText(job.message or "Đang chuẩn bị…")
        if job.paused:
            self.counter_label.setText(f"{self.counter_label.text()} · đã tạm dừng")


class JobPopup(QWidget):
    """The dropdown itself. Rebuilds rows from the registry; never holds a worker."""

    open_window = Signal()
    quit_app = Signal()

    def __init__(self, registry=None, parent=None):
        super().__init__(parent)
        self.registry = registry if registry is not None else job_registry
        self.setObjectName("jobPopup")
        # A tool window never auto-closes the way Qt.Popup does (see the module docstring).
        # It also takes no Dock/taskbar slot, and stays above the frontmost app's windows.
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        # On macOS a Qt.Tool window is an NSPanel with hidesOnDeactivate: AppKit would hide
        # it behind Qt's back (still `isVisible()`), on the very blips we mean to ignore.
        # We decide when it goes.
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow, True)
        self._was_active = False  # has been active since this show
        self._active = False
        self.hidden_at = 0.0  # monotonic time of the last hide, for the tray's toggle
        self.setFixedWidth(POPUP_WIDTH)
        self._rows: dict[int, JobRow] = {}

        self.empty_label = QLabel(EMPTY_TEXT)
        self.empty_label.setObjectName("jobEmpty")
        self.empty_label.setWordWrap(True)
        self.empty_label.setContentsMargins(12, 10, 12, 10)

        self.rows_box = QVBoxLayout()
        self.rows_box.setContentsMargins(0, 0, 0, 0)
        self.rows_box.setSpacing(0)

        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setObjectName("jobSeparator")

        self.open_button = QPushButton("Mở cửa sổ")
        self.open_button.setObjectName("jobCommand")
        self.open_button.clicked.connect(self._on_open)
        self.quit_button = QPushButton("Thoát")
        self.quit_button.setObjectName("jobCommand")
        self.quit_button.clicked.connect(self._on_quit)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 6)
        layout.setSpacing(2)
        layout.addWidget(self.empty_label)
        layout.addLayout(self.rows_box)
        layout.addWidget(separator)
        layout.addWidget(self.open_button)
        layout.addWidget(self.quit_button)

        self.registry.job_added.connect(self._on_added)
        self.registry.job_changed.connect(self._on_changed)
        self.registry.job_removed.connect(self._on_removed)
        self.refresh()

    # ------------------------------------------------------------------ rows

    def refresh(self) -> None:
        """Rebuild every row from the registry (used on construction and on show)."""
        for row in self._rows.values():
            self.rows_box.removeWidget(row)
            row.deleteLater()
        self._rows.clear()
        for job in self.registry.jobs():
            self._add_row(job)
        self._sync_empty()

    def _add_row(self, job) -> None:
        row = JobRow(job, registry=self.registry)
        self._rows[job.id] = row
        self.rows_box.addWidget(row)

    def _sync_empty(self) -> None:
        self.empty_label.setVisible(not self._rows)

    def _on_added(self, job) -> None:
        if job.id not in self._rows:
            self._add_row(job)
        self._sync_empty()

    def _on_changed(self, job) -> None:
        row = self._rows.get(job.id)
        if row is not None:
            row.update_from(job)  # in place — never rebuild, it would fight the cursor

    def _on_removed(self, job_id: int) -> None:
        row = self._rows.pop(job_id, None)
        if row is not None:
            self.rows_box.removeWidget(row)
            row.deleteLater()
        self._sync_empty()

    # -------------------------------------------------------------- commands

    def _on_open(self) -> None:
        self.hide()
        self.open_window.emit()

    def _on_quit(self) -> None:
        self.hide()
        self.quit_app.emit()

    def show_at(self, anchor: QRect, screen: QRect) -> None:
        self.refresh()
        self.adjustSize()
        self.move(popup_at(anchor, screen, self.size()))
        self._was_active = self._active = False
        self.show()
        self.raise_()
        self.activateWindow()  # asks macOS to bring the app forward; arrives asynchronously

    # ------------------------------------------------------------- dismissal

    def event(self, event) -> bool:
        kind = event.type()
        if kind == QEvent.Type.WindowActivate:
            self._was_active = self._active = True
        elif kind == QEvent.Type.WindowDeactivate:
            self._active = False
            if self._was_active:
                QTimer.singleShot(DISMISS_DELAY_MS, self._dismiss_if_inactive)
        elif kind == QEvent.Type.Hide:
            self.hidden_at = time.monotonic()
        return super().event(event)

    def _dismiss_if_inactive(self) -> None:
        # Our own flag, not isActiveWindow(): measured on macOS, a tool window with
        # WA_MacAlwaysShowToolWindow still reports itself active after the user has
        # switched to another app.
        if self.isVisible() and not self._active:
            self.hide()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)
