"""Feature 137 — the dialog that picks a source novel and the setting groups to copy."""

from __future__ import annotations

from PySide6.QtWidgets import QDialogButtonBox

from noveltrans import video_settings
from noveltrans.gui.copy_video_settings_dialog import CopyVideoSettingsDialog


def _dialog(qapp, sources=(("Truyện A", "/lib/a"),), changes=lambda s, g: 3):
    return CopyVideoSettingsDialog(list(sources), changes)


def _ok(dialog):
    return dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)


class TestCopyDialog:
    def test_only_the_cover_group_is_ticked_by_default(self, qapp):
        dialog = _dialog(qapp)
        ticked = {g for g, c in dialog.group_checks.items() if c.isChecked()}
        assert ticked == set(video_settings.COPY_GROUPS_DEFAULT) == {"cover"}

    def test_ok_is_enabled_with_a_source_and_a_group(self, qapp):
        dialog = _dialog(qapp)
        assert _ok(dialog).isEnabled()

    def test_ok_is_disabled_when_every_group_is_unticked(self, qapp):
        dialog = _dialog(qapp)
        for check in dialog.group_checks.values():
            check.setChecked(False)
        assert not _ok(dialog).isEnabled()
        assert "ít nhất một nhóm" in dialog.hint.text()

    def test_no_sources_disables_ok_and_explains(self, qapp):
        dialog = _dialog(qapp, sources=())
        assert not _ok(dialog).isEnabled()
        assert "Chưa có truyện" in dialog.hint.text()

    def test_hint_reports_how_many_values_would_change(self, qapp):
        dialog = _dialog(qapp, changes=lambda source, groups: 7)
        assert "7 thiết lập" in dialog.hint.text()

    def test_hint_says_nothing_changes_when_count_is_zero(self, qapp):
        dialog = _dialog(qapp, changes=lambda source, groups: 0)
        assert "không có gì thay đổi" in dialog.hint.text()

    def test_accept_exposes_the_source_and_the_ticked_groups(self, qapp):
        dialog = _dialog(qapp, sources=(("A", "/lib/a"), ("B", "/lib/b")))
        dialog.source_combo.setCurrentIndex(1)
        dialog.group_checks["background"].setChecked(True)
        dialog._accept_choice()
        assert dialog.source_path == "/lib/b"
        assert dialog.groups == {"cover", "background"}
