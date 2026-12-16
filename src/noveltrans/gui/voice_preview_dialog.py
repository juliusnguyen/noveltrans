"""Chọn giọng — every VieNeu voice with a ▶ Nghe button that plays its recorded demo (feature 136).

The voice combo on the Nghe audio tab shows one voice at a time, so it cannot carry a button
per voice. This dialog lists them all. Each ▶ plays the MP3 shipped in `tts/voice_demos/`:
no model load, no render, no network. A voice without a clip has its ▶ disabled.

“Chọn” returns the voice id; the tab stores it. The dialog writes nothing.
"""

from __future__ import annotations

from PySide6.QtCore import QUrl, Qt
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from noveltrans.tts import voice_demos

_COL_VOICE = 0
_COL_PLAY = 1
_PLAY_COLUMN_WIDTH = 130  # wide enough for "▶ Nghe" on every platform's button font
_ROW_HEIGHT = 36
# The app's global QPushButton padding (7px top and bottom) leaves ~5 px of a 19 px button for
# the text in a table cell, so the label is squeezed. The ▶ button sets its own padding.
_PLAY_BUTTON_STYLE = "QPushButton { padding: 2px 10px; }"


class VoicePreviewDialog(QDialog):
    def __init__(self, voices: list[tuple[str, str]], current: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Chọn giọng đọc")
        self.resize(640, 520)
        self.selected_voice: str = ""
        self._buttons: dict[str, QPushButton] = {}

        self.status = QLabel("")
        self.status.setWordWrap(True)

        self.table = QTableWidget(len(voices), 2)
        self.table.setHorizontalHeaderLabels(["Giọng", "Nghe thử"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(_COL_VOICE, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(_COL_PLAY, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(_COL_PLAY, _PLAY_COLUMN_WIDTH)
        self.table.verticalHeader().setDefaultSectionSize(_ROW_HEIGHT)
        self.table.doubleClicked.connect(lambda index: self._choose_row(index.row()))

        for row, (label, voice_id) in enumerate(voices):
            name = QTableWidgetItem(label)
            name.setData(Qt.ItemDataRole.UserRole, voice_id)
            self.table.setItem(row, _COL_VOICE, name)
            button = QPushButton("▶ Nghe")
            button.setMinimumWidth(_PLAY_COLUMN_WIDTH - 24)
            button.setFixedHeight(_ROW_HEIGHT - 8)
            button.setStyleSheet(_PLAY_BUTTON_STYLE)
            button.setEnabled(voice_demos.has_demo(voice_id))
            button.setToolTip(
                "Nghe giọng mẫu" if button.isEnabled() else "Chưa có file nghe thử cho giọng này."
            )
            button.clicked.connect(lambda _checked=False, v=voice_id: self._play(v))
            self.table.setCellWidget(row, _COL_PLAY, button)
            self._buttons[voice_id] = button
            if voice_id == current:
                self.table.selectRow(row)

        self.choose_button = QPushButton("Chọn giọng này")
        self.choose_button.setProperty("primary", True)
        self.choose_button.clicked.connect(self._choose_selected)
        self.close_button = QPushButton("Đóng")
        self.close_button.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.choose_button)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self.table, stretch=1)
        layout.addWidget(self.status)
        layout.addLayout(buttons)

        self._player = QMediaPlayer(self)
        self._output = QAudioOutput(self)
        self._player.setAudioOutput(self._output)

    # ------------------------------------------------------------------ preview

    def _play(self, voice_id: str) -> None:
        path = voice_demos.demo_path(voice_id)
        if not voice_demos.has_demo(voice_id):
            self.status.setText(f"Chưa có file nghe thử cho “{voice_id}”.")
            return
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(str(path)))
        self._player.play()
        self.status.setText(f"Đang phát: {voice_id}")

    # ------------------------------------------------------------------ choose / close

    def _choose_row(self, row: int) -> None:
        item = self.table.item(row, _COL_VOICE)
        if item is None:
            return
        self.selected_voice = item.data(Qt.ItemDataRole.UserRole)
        self.accept()

    def _choose_selected(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            self._choose_row(row)

    def reject(self) -> None:
        self._player.stop()
        super().reject()

    def accept(self) -> None:
        self._player.stop()
        super().accept()
