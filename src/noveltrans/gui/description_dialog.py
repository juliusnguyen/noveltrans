"""Editing a novel's description (Tải truyện tab, "✏️ Sửa mô tả")."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
)

from noveltrans.models import NovelMeta


class DescriptionDialog(QDialog):
    """Edit the description. Once accepted, `changed()` says whether to save `value()`."""

    def __init__(self, meta: NovelMeta, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Sửa mô tả truyện")
        self.setMinimumSize(560, 380)
        self._current = meta.display_description
        self._default = meta.translated_description or meta.description

        self.edit = QPlainTextEdit()
        self.edit.setPlainText(self._default)
        # Read back through the editor, which normalises line ends and no-break spaces, so
        # text nobody touched compares equal.
        self._default_text = self._text()
        self.edit.setPlainText(meta.shown_description())
        self._initial_text = self._text()

        hint = QLabel(
            "Mô tả này được dùng nguyên văn khi xuất file, không được dịch tự động. "
            "Quét lại hoặc dịch lại truyện không làm mất nó."
        )
        hint.setProperty("muted", True)
        hint.setWordWrap(True)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.restore_button = self.buttons.addButton(
            "Khôi phục mô tả ban đầu", QDialogButtonBox.ButtonRole.ResetRole
        )
        self.restore_button.setToolTip("Điền lại mô tả đã dịch, hoặc mô tả gốc nếu chưa dịch.")
        self.restore_button.setAutoDefault(False)
        self.restore_button.clicked.connect(lambda: self.edit.setPlainText(self._default))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.edit, stretch=1)
        layout.addWidget(hint)
        layout.addWidget(self.buttons)

    def _text(self) -> str:
        return self.edit.toPlainText().strip()

    def value(self) -> str | None:
        """The description to store — None when it is just the default one, so that a later
        translation still shows up instead of being hidden behind an identical copy."""
        text = self._text()
        return None if text == self._default_text else text

    def changed(self) -> bool:
        if self._text() == self._initial_text and self._current is not None:
            return self.value() is None  # an override that says nothing the default doesn't
        return self.value() != self._current
