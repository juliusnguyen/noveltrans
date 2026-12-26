"""The cover framing dialog (feature 145), offscreen Qt."""

from __future__ import annotations

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest

from noveltrans.gui.epub_cover_dialog import EpubCoverDialog


@pytest.fixture
def dialog(qapp):
    return EpubCoverDialog(Image.new("RGB", (2400, 1200)))


def _drag(label, dx, dy):
    start = QPoint(160, 240)
    QTest.mousePress(label, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(label, start + QPoint(dx, dy))
    QTest.mouseRelease(label, Qt.MouseButton.LeftButton, pos=start + QPoint(dx, dy))


def _wheel(label, delta):
    label.wheelEvent(QWheelEvent(
        QPointF(10, 10), QPointF(10, 10), QPoint(), QPoint(0, delta),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    ))


def test_the_picture_follows_the_hand(dialog):
    _drag(dialog.crop_label, 64, 50)
    # 2400x1200 fills 320x480 as 960x480: 640 px of slack across, none down.
    assert dialog.focus == pytest.approx((0.4, 0.5), abs=0.01)


def test_moving_without_pressing_does_nothing(dialog):
    QTest.mouseMove(dialog.crop_label, QPoint(20, 20))
    assert dialog.focus == (0.5, 0.5)


def test_wheel_and_slider_zoom_within_limits(dialog):
    _wheel(dialog.crop_label, 120)
    assert dialog.zoom == pytest.approx(1.1)
    assert dialog.zoom_label.text() == "110%"
    dialog.zoom_slider.setValue(9999)
    assert dialog.zoom == 3.0
    for _ in range(40):
        _wheel(dialog.crop_label, -120)
    assert dialog.zoom == 1.0


def test_centre_resets_and_saved_framing_is_restored(qapp):
    dialog = EpubCoverDialog(Image.new("RGB", (2400, 1200)), [0.2, 0.9], 2.0)
    assert (dialog.focus, dialog.zoom) == ((0.2, 0.9), 2.0)
    dialog.center_button.click()
    assert (dialog.focus, dialog.zoom) == ((0.5, 0.5), 1.0)
    dialog.crop_label.set_framing((0.1, 0.5), 1.0)  # zoom already 100%
    dialog.center_button.click()
    assert dialog.focus == (0.5, 0.5)


def test_a_soft_cover_is_flagged(dialog):
    assert dialog.warning_label.text() == ""  # 800 px wide
    dialog.zoom_slider.setValue(200)  # 400 px
    assert "mờ" in dialog.warning_label.text()
