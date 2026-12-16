"""Nhân bản giọng nói — make a VieNeu voice clone from an audio sample (feature 139).

Pick a file (3–8 s of one person speaking), name the voice, confirm the right to use it,
and “Tạo giọng” runs `CloneVoiceWorker` off the GUI thread. On success the dialog
accepts with `created_voice_id`; the caller selects it and reloads its voice list.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from noveltrans.tts import custom_voices

AUDIO_FILTER = "Âm thanh / video (*.wav *.mp3 *.flac *.ogg *.m4a *.aac *.opus *.mp4 *.webm);;Tất cả (*)"
CONSENT_TEXT = "Tôi là chủ giọng nói này hoặc đã được người đó cho phép sử dụng."
GUIDE_TEXT = (
    "Chọn một đoạn 3–8 giây chỉ có một người nói rõ ràng, không nhạc nền, không tiếng vang. "
    f"Chỉ khoảng {custom_voices.REF_MAX_USED:.0f} giây đầu (sau khi bỏ khoảng lặng) được dùng; "
    "với file dài, chọn đoạn đẹp nhất bằng ô “Bắt đầu từ”. "
    "Không dùng giọng nhân bản để mạo danh người khác."
)


class VoiceCloneDialog(QDialog):
    def __init__(self, precision: str = "int8", device: str = "cpu", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Nhân bản giọng nói")
        self.resize(560, 360)
        self.precision = precision
        self.device = device
        self.created_voice_id: str = ""
        self._source: Path | None = None
        self._worker = None
        self._closing = False

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Ví dụ: Giọng anh Minh")
        self.name_edit.setMaxLength(custom_voices.NAME_MAX)
        self.name_edit.textChanged.connect(self._update_state)

        self.file_label = QLabel("Chưa chọn file")
        self.file_label.setWordWrap(True)
        self.file_button = QPushButton("Chọn file mẫu…")
        self.file_button.clicked.connect(self._pick_file)
        self.listen_button = QPushButton("▶ Nghe mẫu")
        self.listen_button.setEnabled(False)
        self.listen_button.clicked.connect(self._listen)
        file_row = QHBoxLayout()
        file_row.addWidget(self.file_label, stretch=1)
        file_row.addWidget(self.file_button)
        file_row.addWidget(self.listen_button)

        self.start_spin = QDoubleSpinBox()
        self.start_spin.setRange(0.0, 36000.0)
        self.start_spin.setDecimals(1)
        self.start_spin.setSingleStep(0.5)
        self.start_spin.setSuffix(" giây")
        self.start_spin.setToolTip("Lấy mẫu từ giây này của file (để chọn đoạn đẹp nhất).")

        self.denoise_check = QCheckBox("Khử ồn mẫu")
        self.denoise_check.setChecked(True)
        self.denoise_check.setToolTip("Lọc tiếng ồn nền trước khi trích đặc trưng giọng.")

        self.consent_check = QCheckBox(CONSENT_TEXT)
        self.consent_check.toggled.connect(self._update_state)

        guide = QLabel(GUIDE_TEXT)
        guide.setWordWrap(True)
        self.status = QLabel("")
        self.status.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Tên giọng:", self.name_edit)
        form.addRow("File mẫu:", file_row)
        form.addRow("Bắt đầu từ:", self.start_spin)
        form.addRow("", self.denoise_check)

        self.create_button = QPushButton("Tạo giọng")
        self.create_button.setProperty("primary", True)
        self.create_button.clicked.connect(self._create)
        self.close_button = QPushButton("Đóng")
        self.close_button.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.create_button)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(guide)
        layout.addLayout(form)
        layout.addWidget(self.consent_check)
        layout.addWidget(self.status)
        layout.addStretch(1)
        layout.addLayout(buttons)

        self._player = QMediaPlayer(self)
        self._output = QAudioOutput(self)
        self._player.setAudioOutput(self._output)
        self._update_state()

    # ------------------------------------------------------------------ inputs

    def set_source(self, path: Path) -> None:
        from noveltrans.tts.convert import probe_duration

        self._source = Path(path)
        seconds = probe_duration(self._source)
        length = f" — {seconds:.1f} giây" if seconds else ""
        self.file_label.setText(f"{self._source.name}{length}")
        if seconds:
            self.start_spin.setMaximum(max(0.0, seconds - custom_voices.REF_MIN_SECONDS))
        self.listen_button.setEnabled(True)
        self._update_state()

    def _pick_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Chọn file giọng mẫu", "", AUDIO_FILTER)
        if path:
            self.set_source(Path(path))

    def _listen(self) -> None:
        if self._source is None:
            return
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(str(self._source)))
        self._player.setPosition(int(self.start_spin.value() * 1000))
        self._player.play()

    def _name_error(self) -> str | None:
        return custom_voices.validate_name(self.name_edit.text())

    def _update_state(self) -> None:
        busy = self._worker is not None
        error = self._name_error() if self.name_edit.text().strip() else None
        if error and not busy:
            self.status.setText(error)
        elif not busy and self.status.text() and self.status.property("hint"):
            self.status.setText("")
        self.status.setProperty("hint", bool(error))
        ready = (
            not busy and self._source is not None and self.consent_check.isChecked()
            and self.name_edit.text().strip() != "" and error is None
        )
        self.create_button.setEnabled(ready)
        for widget in (self.name_edit, self.file_button, self.start_spin,
                       self.denoise_check, self.consent_check):
            widget.setEnabled(not busy)

    # ------------------------------------------------------------------ create

    def _create(self) -> None:
        from noveltrans.gui.workers import CloneVoiceWorker

        if self._source is None or self._name_error():
            return
        self._player.stop()
        self._worker = CloneVoiceWorker(
            self._source, self.name_edit.text().strip(), self.start_spin.value(),
            self.denoise_check.isChecked(), self.precision, self.device, parent=self,
        )
        self._worker.progress.connect(self.status.setText)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._update_state()
        self._worker.start()

    def _on_done(self, voice_id: str) -> None:
        self._worker = None
        self.created_voice_id = voice_id
        voice = custom_voices.get_custom_voice(voice_id)
        self.status.setText(f"Đã tạo {voice.label if voice else voice_id}.")
        self.accept()

    def _on_failed(self, message: str) -> None:
        self._worker = None
        if self._closing:
            super().reject()
            return
        self.status.setText(f"Không tạo được giọng: {message}")
        self._update_state()

    def reject(self) -> None:
        self._player.stop()
        if self._worker is not None:
            # never destroy a running thread: ask it to stop, close once it reports back
            self._closing = True
            self._worker.cancel()
            self.status.setText("Đang dừng…")
            self.close_button.setEnabled(False)
            return
        super().reject()

    def accept(self) -> None:
        self._player.stop()
        super().accept()
