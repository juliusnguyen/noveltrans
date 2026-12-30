"""Pick which chapters of a re-read EPUB to add to the novel that came from it."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

from noveltrans.epub_update import (
    KIND_CHANGED,
    KIND_KNOWN,
    KIND_NEW,
    KIND_SKIPPED,
    KIND_UNSURE,
    UpdatePlan,
)

_KIND_LABELS = {
    KIND_NEW: "🆕",
    KIND_UNSURE: "❓",
    KIND_SKIPPED: "⏭",
    KIND_CHANGED: "✎",
}


class EpubUpdateDialog(QDialog):
    """`chosen()` is valid once accepted. Chapters the novel already has are not listed."""

    def __init__(self, plan: UpdatePlan, novel_name: str, file_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cập nhật từ EPUB")
        self.setMinimumSize(560, 460)

        head = QLabel(f"Truyện: {novel_name}\nFile: {file_name}")
        self.summary_label = QLabel(
            f"🆕 {plan.count(KIND_NEW)} chương mới · "
            f"❓ {plan.count(KIND_UNSURE)} không chắc · "
            f"✎ {plan.count(KIND_CHANGED)} đổi nội dung (không ghi đè) · "
            f"⏭ {plan.count(KIND_SKIPPED)} mục bỏ qua"
        )
        hint = QLabel(
            "Chương được chọn sẽ thêm vào cuối truyện. Chương cũ, bản dịch và audio giữ nguyên."
        )
        for label in (head, self.summary_label, hint):
            label.setWordWrap(True)
            # Text from the file must never be read as markup.
            label.setTextFormat(Qt.TextFormat.PlainText)

        self.chapter_list = QListWidget()
        self.chapter_list.setUniformItemSizes(True)
        self._positions: list[int] = []  # list row -> position in plan.items
        first_checked = None
        for position, entry in enumerate(plan.items):
            if entry.kind == KIND_KNOWN:
                continue
            text = f"{_KIND_LABELS[entry.kind]} {entry.chapter.title}"
            text += f"  —  {len(entry.chapter.text)} chữ"
            if entry.note:
                text += f"  ({entry.note})"
            item = QListWidgetItem(text)
            if entry.addable:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(
                    Qt.CheckState.Checked if entry.checked else Qt.CheckState.Unchecked
                )
            else:
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.chapter_list.addItem(item)
            self._positions.append(position)
            if entry.checked and first_checked is None:
                first_checked = item
        self.count_label = QLabel("")

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.chapter_list.itemChanged.connect(self._sync)
        self._sync()

        layout = QVBoxLayout(self)
        layout.addWidget(head)
        layout.addWidget(self.summary_label)
        layout.addWidget(self.chapter_list, stretch=1)
        layout.addWidget(hint)
        layout.addWidget(self.count_label)
        layout.addWidget(self.buttons)
        if first_checked is not None:
            self.chapter_list.scrollToItem(first_checked)

    def _sync(self, *_args) -> None:
        count = len(self.chosen())
        self.count_label.setText(f"Sẽ thêm {count} chương." if count else "Chưa chọn chương nào.")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(count > 0)

    def chosen(self) -> list[int]:
        """Positions in `plan.items` of the ticked chapters, in reading order."""
        return [
            position
            for row, position in enumerate(self._positions)
            if self.chapter_list.item(row).checkState() == Qt.CheckState.Checked
        ]
