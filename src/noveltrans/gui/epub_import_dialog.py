"""Confirm what an EPUB file holds before it becomes a novel in the library.

The parser guesses which pages are front matter; this list is where a wrong guess is put
right, so nothing it left unselected is hidden.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
)

from noveltrans.epub_import import EpubBook
from noveltrans.gui.local_novel_dialog import SOURCE_LANGS
from noveltrans.models import LOCAL_SITE, NovelMeta

_MAX_WARNINGS = 5


class EpubImportDialog(QDialog):
    """`meta()` and `chapters()` are valid once accepted."""

    def __init__(self, book: EpubBook, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Thêm truyện từ EPUB")
        self.setMinimumSize(560, 560)
        self._book = book

        self.title_edit = QLineEdit(book.title)
        self.title_edit.setPlaceholderText("Bắt buộc")
        self.author_edit = QLineEdit(book.author)
        self.desc_edit = QPlainTextEdit(book.description)
        self.desc_edit.setFixedHeight(90)
        self.lang_combo = QComboBox()
        for label, code in SOURCE_LANGS:
            self.lang_combo.addItem(label, code)
        self.lang_combo.setCurrentIndex(max(0, self.lang_combo.findData(book.source_lang)))
        self.lang_combo.setToolTip("Ngôn ngữ của nội dung trong file EPUB.")

        form = QFormLayout()
        form.addRow("Tên truyện:", self.title_edit)
        form.addRow("Tác giả:", self.author_edit)
        form.addRow("Mô tả:", self.desc_edit)
        form.addRow("Ngôn ngữ gốc:", self.lang_combo)

        self.chapter_list = QListWidget()
        self.chapter_list.setUniformItemSizes(True)
        for chapter in book.chapters:
            label = f"{chapter.title}  —  {len(chapter.text)} chữ"
            if chapter.note:
                label += f"  ({chapter.note})"
            item = QListWidgetItem(label)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if chapter.selected else Qt.CheckState.Unchecked
            )
            self.chapter_list.addItem(item)
        self.count_label = QLabel("")

        self.warning_label = QLabel("")
        self.warning_label.setWordWrap(True)
        # Text from the file (paths, titles) must never be read as markup.
        self.warning_label.setTextFormat(Qt.TextFormat.PlainText)
        lines = [f"⚠️ {w}" for w in book.warnings[:_MAX_WARNINGS]]
        if len(book.warnings) > _MAX_WARNINGS:
            lines.append(f"… và {len(book.warnings) - _MAX_WARNINGS} cảnh báo khác.")
        self.warning_label.setText("\n".join(lines))
        self.warning_label.setVisible(bool(lines))

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.title_edit.textChanged.connect(self._sync)
        self.chapter_list.itemChanged.connect(self._sync)
        self._sync()

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(QLabel("Bỏ chọn những mục không phải chương truyện:"))
        layout.addWidget(self.chapter_list, stretch=1)
        layout.addWidget(self.warning_label)
        layout.addWidget(self.count_label)
        layout.addWidget(self.buttons)

    def _sync(self, *_args) -> None:
        count = len(self.chapters())
        self.count_label.setText(f"Sẽ thêm {count} chương." if count else "Chưa chọn chương nào.")
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(count > 0 and bool(self.title_edit.text().strip()))

    def chapters(self) -> list[tuple[str, str]]:
        """The ticked `(title, text)` chapters, in reading order."""
        chapters = self._book.chapters
        return [(chapters[row].title, chapters[row].text) for row in self.chosen()]

    def chosen(self) -> list[int]:
        """Positions in `book.chapters` of the ticked ones."""
        return [
            row
            for row in range(self.chapter_list.count())
            if self.chapter_list.item(row).checkState() == Qt.CheckState.Checked
        ]

    def meta(self, url: str) -> NovelMeta:
        return NovelMeta(
            url=url,
            site=LOCAL_SITE,
            title=self.title_edit.text().strip(),
            author=self.author_edit.text().strip(),
            description=self.desc_edit.toPlainText().strip(),
            source_lang=self.lang_combo.currentData(),
        )
