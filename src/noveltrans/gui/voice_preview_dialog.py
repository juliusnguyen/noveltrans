"""Chọn giọng — every VieNeu voice with a ▶ Nghe button that plays its recorded demo (feature 136).

The voice combo on the Nghe audio tab shows one voice at a time, so it cannot carry a button
per voice. This dialog lists them all. Each ▶ plays the MP3 shipped in `tts/voice_demos/`:
no model load, no render, no network. A voice without a clip has its ▶ disabled.

“Chọn” returns the voice id; the tab stores it. Voice clones (feature 139) are listed
after the presets, play their own demo, and can be made, renamed and deleted here;
`voices_changed` tells the tab to reload its voice list afterwards.
"""

from __future__ import annotations

from PySide6.QtCore import QUrl, Qt
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QDialog,
    QInputDialog,
    QMessageBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from noveltrans.tts import custom_voices, voice_demos

_COL_VOICE = 0
_COL_PLAY = 1
_PLAY_COLUMN_WIDTH = 130  # wide enough for "▶ Nghe" on every platform's button font
_ROW_HEIGHT = 36
# The app's global QPushButton padding (7px top and bottom) leaves ~5 px of a 19 px button for
# the text in a table cell, so the label is squeezed. The ▶ button sets its own padding.
_PLAY_BUTTON_STYLE = "QPushButton { padding: 2px 10px; }"


class VoicePreviewDialog(QDialog):
    def __init__(self, voices: list[tuple[str, str]], current: str, parent=None, *,
                 precision: str = "int8", device: str = "cpu"):
        super().__init__(parent)
        self.setWindowTitle("Chọn giọng đọc")
        self.resize(680, 560)
        self.selected_voice: str = ""
        self.voices_changed = False
        self.precision = precision
        self.device = device
        self._presets = [(label, vid) for label, vid in voices if not custom_voices.is_clone_id(vid)]
        self._buttons: dict[str, QPushButton] = {}

        self.status = QLabel("")
        self.status.setWordWrap(True)

        self.table = QTableWidget(0, 2)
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
        self.table.itemSelectionChanged.connect(self._update_clone_buttons)

        self.clone_button = QPushButton("🎙 Nhân bản giọng mới…")
        self.clone_button.setToolTip("Tạo một giọng đọc mới từ vài giây ghi âm giọng nói.")
        self.clone_button.clicked.connect(self._new_clone)
        self.rename_button = QPushButton("Đổi tên…")
        self.rename_button.clicked.connect(self._rename_clone)
        self.delete_button = QPushButton("Xoá")
        self.delete_button.clicked.connect(self._delete_clone)
        self.choose_button = QPushButton("Chọn giọng này")
        self.choose_button.setProperty("primary", True)
        self.choose_button.clicked.connect(self._choose_selected)
        self.close_button = QPushButton("Đóng")
        self.close_button.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(self.clone_button)
        buttons.addWidget(self.rename_button)
        buttons.addWidget(self.delete_button)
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
        self._fill(current)

    def _voices(self) -> list[tuple[str, str]]:
        try:
            clones = custom_voices.voice_entries()
        except Exception:  # noqa: BLE001
            clones = []
        return self._presets + clones

    def _fill(self, current: str) -> None:
        """(Re)build the rows: the presets, then the voice clones."""
        voices = self._voices()
        self.table.setRowCount(len(voices))
        self._buttons.clear()
        for row, (label, voice_id) in enumerate(voices):
            name = QTableWidgetItem(label)
            name.setData(Qt.ItemDataRole.UserRole, voice_id)
            self.table.setItem(row, _COL_VOICE, name)
            button = QPushButton("▶ Nghe")
            button.setMinimumWidth(_PLAY_COLUMN_WIDTH - 24)
            button.setFixedHeight(_ROW_HEIGHT - 8)
            button.setStyleSheet(_PLAY_BUTTON_STYLE)
            button.setEnabled(voice_demos.demo_for(voice_id) is not None)
            button.setToolTip(
                "Nghe giọng mẫu" if button.isEnabled() else "Chưa có file nghe thử cho giọng này."
            )
            button.clicked.connect(lambda _checked=False, v=voice_id: self._play(v))
            self.table.setCellWidget(row, _COL_PLAY, button)
            self._buttons[voice_id] = button
            if voice_id == current:
                self.table.selectRow(row)
        self._update_clone_buttons()

    def _selected_voice_id(self) -> str:
        row = self.table.currentRow()
        item = self.table.item(row, _COL_VOICE) if row >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else ""

    def _update_clone_buttons(self) -> None:
        is_clone = custom_voices.is_clone_id(self._selected_voice_id())
        self.rename_button.setEnabled(is_clone)
        self.delete_button.setEnabled(is_clone)

    # ------------------------------------------------------------------ preview

    def _play(self, voice_id: str) -> None:
        path = voice_demos.demo_for(voice_id)
        if path is None:
            self.status.setText(f"Chưa có file nghe thử cho “{voice_id}”.")
            return
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(str(path)))
        self._player.play()
        clone = custom_voices.get_custom_voice(voice_id)
        self.status.setText(f"Đang phát: {clone.name if clone else voice_id}")

    # ------------------------------------------------------------------ voice clones

    def _new_clone(self) -> None:
        from noveltrans.gui.voice_clone_dialog import VoiceCloneDialog

        self._player.stop()
        dialog = VoiceCloneDialog(self.precision, self.device, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.created_voice_id:
            self.voices_changed = True
            self._fill(dialog.created_voice_id)
            self.status.setText("Đã tạo giọng mới — bấm ▶ Nghe để nghe thử.")

    def _rename_clone(self) -> None:
        voice = custom_voices.get_custom_voice(self._selected_voice_id())
        if voice is None:
            return
        name, ok = QInputDialog.getText(self, "Đổi tên giọng", "Tên mới:", text=voice.name)
        if not ok or name.strip() == voice.name:
            return
        try:
            custom_voices.rename_custom_voice(voice.id, name)
        except Exception as exc:  # noqa: BLE001 — TtsError carries the Vietnamese message
            self.status.setText(str(exc))
            return
        self.voices_changed = True
        self._fill(voice.id)

    def _delete_clone(self) -> None:
        voice = custom_voices.get_custom_voice(self._selected_voice_id())
        if voice is None:
            return
        answer = QMessageBox.question(
            self, "Xoá giọng nhân bản",
            f"Xoá giọng “{voice.name}”?\n\nAudio đã tạo bằng giọng này vẫn giữ nguyên; "
            "chỉ không tạo thêm được bằng giọng này nữa.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._player.stop()
        try:
            custom_voices.delete_custom_voice(voice.id)
        except Exception as exc:  # noqa: BLE001
            self.status.setText(f"Không xoá được: {exc}")
            return
        self.voices_changed = True
        self._fill("")
        self.status.setText(f"Đã xoá giọng “{voice.name}”.")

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
