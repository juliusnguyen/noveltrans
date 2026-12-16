"""Sao chép cài đặt video từ một truyện khác (feature 137).

The user picks a source novel and ticks the groups to copy. Ticked groups overwrite the
open novel's values; unticked groups are left alone. The dialog only collects the choice;
the tab does the copy and the save (see `VideoTab._open_copy_settings_dialog`).
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
)

from noveltrans import video_settings

_COVER_TOOLTIP = (
    "Ảnh bìa dùng chung ảnh nền khi để trống. Nếu chỉ sao chép nhóm này, "
    "bìa có thể đổi theo ảnh nền của truyện hiện tại."
)


class CopyVideoSettingsDialog(QDialog):
    """Pick a source novel and the groups to copy. Read `source_path` and `groups` after exec()."""

    def __init__(
        self,
        sources: list[tuple[str, str]],
        changes: Callable[[str, set[str]], int],
        parent=None,
    ):
        """`sources` is [(label, project path)]. `changes(source_path, groups)` returns how
        many values the copy would change on the open novel, for the hint line."""
        super().__init__(parent)
        self.setWindowTitle("Sao chép cài đặt video từ truyện khác")
        self.resize(460, 0)
        self.source_path: str = ""
        self.groups: set[str] = set()
        self._changes = changes

        self.source_combo = QComboBox()
        for label, path in sources:
            self.source_combo.addItem(label, path)
        self.source_combo.currentIndexChanged.connect(lambda _i: self._refresh())

        self.group_checks: dict[str, QCheckBox] = {}
        for group, label in video_settings.COPY_GROUP_LABELS.items():
            check = QCheckBox(label)
            check.setChecked(group in video_settings.COPY_GROUPS_DEFAULT)
            keys = ", ".join(video_settings.COPY_GROUPS[group])
            check.setToolTip(_COVER_TOOLTIP if group == "cover" else keys)
            check.toggled.connect(lambda _c: self._refresh())
            self.group_checks[group] = check

        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #8b93a1;")

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Sao chép")
        self.buttons.accepted.connect(self._accept_choice)
        self.buttons.rejected.connect(self.reject)

        form = QFormLayout()
        form.addRow("Lấy từ truyện:", self.source_combo)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(QLabel("Chọn nhóm cài đặt sẽ ghi đè lên truyện hiện tại:"))
        for check in self.group_checks.values():
            layout.addWidget(check)
        layout.addWidget(self.hint)
        layout.addWidget(self.buttons)

        if not sources:
            self.hint.setText(
                "Chưa có truyện nào khác đã cấu hình cài đặt video để sao chép."
            )
        self._refresh()

    def _selected_groups(self) -> set[str]:
        return {g for g, check in self.group_checks.items() if check.isChecked()}

    def _refresh(self) -> None:
        source = self.source_combo.currentData() or ""
        groups = self._selected_groups()
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(bool(source) and bool(groups))
        if not source:
            return
        if not groups:
            self.hint.setText("Hãy chọn ít nhất một nhóm.")
            return
        count = self._changes(source, groups)
        self.hint.setText(
            f"Sẽ thay đổi {count} thiết lập của truyện hiện tại."
            if count
            else "Các thiết lập đã giống truyện nguồn — không có gì thay đổi."
        )

    def _accept_choice(self) -> None:
        self.source_path = self.source_combo.currentData() or ""
        self.groups = self._selected_groups()
        self.accept()
