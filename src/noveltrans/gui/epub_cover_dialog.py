"""Framing the EPUB cover: drag the picture inside a 2:3 frame, wheel or slider to zoom.

Everything here works on a scaled-down copy; nothing is written to disk. The caller reads
`focus` and `zoom` once the dialog is accepted.
"""

from __future__ import annotations

from PIL import Image
from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
)

from noveltrans.epub_cover import MIN_SHARP_WIDTH, crop_width
from noveltrans.gui.preview_photo_pan import _pil_to_pixmap
from noveltrans.tts.player_skin import (
    DEFAULT_PHOTO_FOCUS,
    DEFAULT_PHOTO_ZOOM,
    MAX_PHOTO_ZOOM,
    MIN_PHOTO_ZOOM,
    _cover_fit,
    clamp_photo_focus,
    clamp_photo_zoom,
    pan_photo_focus,
)

FRAME_SIZE = (320, 480)
_WHEEL_STEP = 10  # percent per notch


class CoverCropLabel(QLabel):
    """Shows exactly what the cover will contain; drag to move the picture."""

    zoom_step = Signal(int)  # +1 / -1 per wheel notch

    def __init__(self, source: Image.Image, focus, zoom, parent=None):
        super().__init__(parent)
        self.setFixedSize(*FRAME_SIZE)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Kéo ảnh để chọn vùng làm bìa · lăn chuột để phóng to/thu nhỏ.")
        self.focus = clamp_photo_focus(focus)
        self.zoom = clamp_photo_zoom(zoom)
        self._press: QPointF | None = None
        self._press_focus = self.focus
        # No more pixels than the frame can show at full zoom, so dragging stays smooth.
        w, h = FRAME_SIZE
        scale = max(w / source.width, h / source.height) * MAX_PHOTO_ZOOM
        if scale < 1.0:
            source = source.resize(
                (max(1, round(source.width * scale)), max(1, round(source.height * scale))),
                Image.Resampling.LANCZOS,
            )
        self._source = source
        self._repaint()

    def set_framing(self, focus, zoom) -> None:
        self.focus = clamp_photo_focus(focus)
        self.zoom = clamp_photo_zoom(zoom)
        self._repaint()

    def _repaint(self) -> None:
        self.setPixmap(
            _pil_to_pixmap(_cover_fit(self._source, *FRAME_SIZE, focus=self.focus, zoom=self.zoom))
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position()
            self._press_focus = self.focus
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:
        if self._press is None:
            return
        moved = event.position() - self._press
        self.focus = pan_photo_focus(
            self._source.size, FRAME_SIZE, self._press_focus, self.zoom, moved.x(), moved.y()
        )
        self._repaint()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        # Not mid-drag: the drag is measured from the zoom it started at.
        if delta and self._press is None:
            self.zoom_step.emit(1 if delta > 0 else -1)
        event.accept()


class EpubCoverDialog(QDialog):
    def __init__(
        self,
        source: Image.Image,
        focus=DEFAULT_PHOTO_FOCUS,
        zoom=DEFAULT_PHOTO_ZOOM,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Ảnh bìa EPUB")
        self._size = source.size
        self.crop_label = CoverCropLabel(source, focus, zoom)
        self.crop_label.zoom_step.connect(
            lambda step: self.zoom_slider.setValue(self.zoom_slider.value() + step * _WHEEL_STEP)
        )

        self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.zoom_slider.setRange(round(MIN_PHOTO_ZOOM * 100), round(MAX_PHOTO_ZOOM * 100))
        self.zoom_slider.setValue(round(self.crop_label.zoom * 100))
        self.zoom_slider.valueChanged.connect(self._on_zoom)
        self.zoom_label = QLabel()
        self.zoom_label.setMinimumWidth(44)
        self.center_button = QPushButton("Căn giữa")
        self.center_button.setToolTip("Đưa ảnh về giữa khung, phóng 100%.")
        self.center_button.setAutoDefault(False)
        self.center_button.clicked.connect(self._center)
        zoom_row = QHBoxLayout()
        zoom_row.addWidget(QLabel("Phóng to:"))
        zoom_row.addWidget(self.zoom_slider, stretch=1)
        zoom_row.addWidget(self.zoom_label)
        zoom_row.addWidget(self.center_button)

        hint = QLabel("Kéo ảnh để chọn vùng làm bìa, lăn chuột để phóng to.")
        hint.setProperty("muted", True)
        hint.setWordWrap(True)
        self.warning_label = QLabel("")  # always laid out, so the dialog doesn't jump
        self.warning_label.setWordWrap(True)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.crop_label, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(hint)
        layout.addLayout(zoom_row)
        layout.addWidget(self.warning_label)
        layout.addWidget(self.buttons)
        self._sync_labels()

    @property
    def focus(self) -> tuple[float, float]:
        return self.crop_label.focus

    @property
    def zoom(self) -> float:
        return self.crop_label.zoom

    def _on_zoom(self, percent: int) -> None:
        self.crop_label.set_framing(self.crop_label.focus, percent / 100)
        self._sync_labels()

    def _center(self) -> None:
        self.zoom_slider.setValue(round(DEFAULT_PHOTO_ZOOM * 100))
        self.crop_label.set_framing(DEFAULT_PHOTO_FOCUS, DEFAULT_PHOTO_ZOOM)

    def _sync_labels(self) -> None:
        self.zoom_label.setText(f"{self.zoom_slider.value()}%")
        soft = crop_width(self._size, self.zoom) < MIN_SHARP_WIDTH
        self.warning_label.setText("⚠️ Ảnh nhỏ, bìa có thể bị mờ." if soft else "")
