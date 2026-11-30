"""Feature 072 — the Tên nhân vật dialog: review, correct, add, and repair.

The dialog is where the user overrules the Hán-Việt table for their own novel, so the
tests weight toward the decisions surviving: an edit must persist as an override, a
hand-typed name must be storable, and a rename must not quietly rewrite chapters without
asking.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QMessageBox

from noveltrans.gui.name_glossary_dialog import (
    _COL_COUNT,
    _COL_READING,
    _COL_SOURCE,
    NameGlossaryDialog,
)
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.name_glossary import NameEntry, read_names, write_names
from noveltrans.storage import Library

NAME = "夏檸七"
AUTO = "Hạ Nịnh Thất"
WANTED = "Hạ Ninh Thất"


@pytest.fixture
def project(tmp_path):
    library = Library(tmp_path / "lib")
    meta = NovelMeta(url="https://x/1", site="x", title="Truyện", source_lang="zh")
    refs = [ChapterRef(index=i, title=f"第{i + 1}章", url=f"https://x/{i}") for i in range(2)]
    p = library.create_project(meta, refs)
    p.save_content(0, f"{NAME}走進院子。")
    p.save_translation(0, "第1章", f"{AUTO} bước vào sân.", "vi")
    p.save_content(1, "風吹過。")
    yield p
    p.close()


def _dialog(qapp, project, monkeypatch, entries=None):
    """The dialog with its background scan stubbed out — it is not what these test."""
    monkeypatch.setattr(NameGlossaryDialog, "_rescan", lambda self: None)
    if entries is not None:
        write_names(project.path, entries)
    return NameGlossaryDialog(project)


class TestReview:
    def test_stored_names_populate_the_table(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
            NameEntry(source="江城", reading="Giang Thành", auto="Giang Thành", count=40),
        ])
        assert dialog.table.rowCount() == 2
        # ordered by count, so the names that matter most are the ones you see first
        assert dialog.table.item(0, _COL_SOURCE).text() == NAME

    def test_a_name_with_no_reading_says_so(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source="江婳", reading="", auto="", enabled=False, count=41),
        ])
        assert "không đọc được" in dialog.table.item(0, 2).text()


class TestEditing:
    def test_editing_a_reading_saves_it_as_an_override(self, qapp, project, monkeypatch):
        """The point of the whole feature: the table says one thing, the user says another,
        and the user wins from then on."""
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
        ])
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.StandardButton.Cancel)
        dialog.table.item(0, _COL_READING).setText(WANTED)

        dialog._save()

        stored = {e.source: e for e in read_names(project.path)}
        assert stored[NAME].reading == WANTED
        assert stored[NAME].edited is True, "not marked as an override — a re-detect would undo it"
        assert stored[NAME].auto == AUTO, "the machine's answer is kept for reference"

    def test_unticking_a_name_disables_it(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source="江城", reading="Giang Thành", auto="Giang Thành"),
        ])
        dialog.table.item(0, _COL_SOURCE).setCheckState(Qt.CheckState.Unchecked)

        dialog._save()

        assert read_names(project.path)[0].enabled is False

    def test_an_enabled_row_with_no_reading_is_refused(self, qapp, project, monkeypatch):
        """An empty reading would DELETE the name from the source — `apply_glossary` is a
        blind str.replace."""
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source="江婳", reading="", auto="", enabled=True),
        ])
        warned = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a))

        dialog._save()

        assert warned, "saved an enabled name with nothing to substitute"
        # The save is refused, so the dialog stays open for the user to fix the row.
        assert dialog.result() != QDialog.DialogCode.Accepted

    def test_a_hand_typed_name_is_stored(self, qapp, project, monkeypatch):
        """The escape hatch for names the detector cannot find."""
        dialog = _dialog(qapp, project, monkeypatch, [])
        dialog._add_row()
        dialog.table.item(dialog.table.rowCount() - 1, _COL_SOURCE).setText("秦九霄")
        dialog.table.item(dialog.table.rowCount() - 1, _COL_READING).setText("Tần Cửu Tiêu")

        dialog._save()

        stored = read_names(project.path)
        assert [e.source for e in stored] == ["秦九霄"]
        assert stored[0].reading == "Tần Cửu Tiêu"

    def test_typing_a_name_absent_from_the_novel_is_flagged(
        self, qapp, project, monkeypatch
    ):
        """The likeliest mistakes here are a typo and pasting the wrong script — both save
        an entry that silently never matches. The count says so immediately."""
        dialog = _dialog(qapp, project, monkeypatch, [])
        dialog._add_row()
        dialog.table.item(dialog.table.rowCount() - 1, _COL_SOURCE).setText("不存在")

        assert "0" in dialog.table.item(dialog.table.rowCount() - 1, _COL_COUNT).text()

    def test_typing_a_name_present_in_the_novel_shows_its_count(
        self, qapp, project, monkeypatch
    ):
        dialog = _dialog(qapp, project, monkeypatch, [])
        dialog._add_row()
        dialog.table.item(dialog.table.rowCount() - 1, _COL_SOURCE).setText(NAME)

        assert dialog.table.item(dialog.table.rowCount() - 1, _COL_COUNT).text() == "1"


class TestRepairOffer:
    def test_renaming_offers_to_fix_existing_translations(
        self, qapp, project, monkeypatch
    ):
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
        ])
        asked = []
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **k: (asked.append(a), QMessageBox.StandardButton.Yes)[1],
        )
        dialog.table.item(0, _COL_READING).setText(WANTED)

        dialog._save()

        assert asked, "the old spelling was left in the finished translation"
        assert project.chapter(0).translated == f"{WANTED} bước vào sân."

    def test_declining_leaves_the_translation_alone(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
        ])
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.StandardButton.Cancel)
        dialog.table.item(0, _COL_READING).setText(WANTED)

        dialog._save()

        assert project.chapter(0).translated == f"{AUTO} bước vào sân."
        assert read_names(project.path)[0].reading == WANTED, "the list is still saved"

    def test_choosing_retranslate_emits_the_indices(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
        ])
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.StandardButton.No)
        requested = []
        dialog.retranslate_requested.connect(requested.append)
        dialog.table.item(0, _COL_READING).setText(WANTED)

        dialog._save()

        assert requested == [[0]]
        assert project.chapter(0).translated == f"{AUTO} bước vào sân.", "not touched here"

    def test_a_one_syllable_rename_is_never_bulk_replaced(
        self, qapp, project, monkeypatch
    ):
        """Too short to replace blind — it would hit ordinary Vietnamese words."""
        project.save_translation(1, "第2章", "Gió thổi qua.", "vi")
        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source="風", reading="Gió", auto="Gió", count=9),
        ])
        asked = []
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **k: (asked.append(a), QMessageBox.StandardButton.Yes)[1],
        )
        dialog.table.item(0, _COL_READING).setText("Phong")

        dialog._save()

        assert asked == [], "offered to bulk-replace a one-syllable name"
        assert project.chapter(1).translated == "Gió thổi qua."


class TestDetectorVersion:
    """Feature 118 — only a rescan marks the list as detected by the current detector."""

    def test_saving_without_a_rescan_keeps_the_stored_version(self, qapp, project, monkeypatch):
        from noveltrans.name_glossary import stored_detector_version

        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
        ])
        dialog._save()
        assert stored_detector_version(project.path) == 0

    def test_saving_after_a_rescan_records_the_current_version(
        self, qapp, project, monkeypatch
    ):
        from noveltrans.name_glossary import stored_detector_version
        from noveltrans.translators.names import DETECTOR_VERSION

        dialog = _dialog(qapp, project, monkeypatch, [
            NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800),
        ])
        dialog._on_scanned([NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800)])
        dialog._save()
        assert stored_detector_version(project.path) == DETECTOR_VERSION


class TestLatinMode:
    """Feature 120 — the "Tên phương Tây giữ dạng Latin" option and its AI proposal."""

    AVERY = NameEntry(source="艾芙瑞", reading="Ngải Phù Thụy", auto="Ngải Phù Thụy",
                      count=162, latin="Avery")

    def _latin_dialog(self, qapp, project, monkeypatch, entries, latin_mode=False):
        monkeypatch.setattr(NameGlossaryDialog, "_rescan", lambda self: None)
        write_names(project.path, entries, latin_mode=latin_mode)
        return NameGlossaryDialog(project, engine="claude_cli", config=_FakeConfig())

    def test_toggling_re_derives_unedited_readings(self, qapp, project, monkeypatch):
        dialog = self._latin_dialog(qapp, project, monkeypatch, [self.AVERY])
        dialog.latin_check.setChecked(True)
        assert dialog.table.item(0, _COL_READING).text() == "Avery"
        dialog.latin_check.setChecked(False)
        assert dialog.table.item(0, _COL_READING).text() == "Ngải Phù Thụy"

    def test_saving_an_unedited_latin_row_does_not_mark_it_edited(
        self, qapp, project, monkeypatch
    ):
        from noveltrans.name_glossary import stored_latin_mode

        dialog = self._latin_dialog(qapp, project, monkeypatch, [self.AVERY])
        dialog.latin_check.setChecked(True)
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.StandardButton.Cancel)
        dialog._save()

        stored = read_names(project.path)[0]
        assert stored.reading == "Avery"
        assert stored.edited is False
        assert stored_latin_mode(project.path) is True

    def test_the_ai_reply_fills_the_latin_spelling(self, qapp, project, monkeypatch):
        entry = NameEntry(source="艾芙瑞", reading="Ngải Phù Thụy", auto="Ngải Phù Thụy",
                          count=162)
        dialog = self._latin_dialog(qapp, project, monkeypatch, [entry])
        dialog.latin_check.setChecked(True)
        prompts = []
        monkeypatch.setattr(
            "noveltrans.gui.name_glossary_dialog.CompletionWorker.start",
            lambda worker: prompts.append(worker.prompt),
        )
        dialog._ask_latin()
        assert prompts and "艾芙瑞" in prompts[0]

        dialog._on_latin_reply("艾芙瑞 | Avery")
        assert dialog.table.item(0, _COL_READING).text() == "Avery"

    def test_the_rename_offers_to_fix_old_translations(self, qapp, project, monkeypatch):
        project.save_content(0, "艾芙瑞走進院子。")
        project.save_translation(0, "第1章", "Ngải Phù Thụy bước vào sân.", "vi")
        dialog = self._latin_dialog(qapp, project, monkeypatch, [self.AVERY])
        dialog.latin_check.setChecked(True)
        asked = []
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes,
        )
        dialog._save()

        assert asked and "Ngải Phù Thụy" in asked[0] and "Avery" in asked[0]
        assert "Avery bước vào sân." in project.chapter(0).translated

    def test_a_western_novel_gets_the_hint(self, qapp, project, monkeypatch):
        """Only shown when the user has turned the (default) option off."""
        dialog = self._latin_dialog(qapp, project, monkeypatch, [self.AVERY])
        assert "phương Tây" in dialog.header.text()

    def test_latin_mode_is_the_default(self, qapp, project, monkeypatch):
        monkeypatch.setattr(NameGlossaryDialog, "_rescan", lambda self: None)
        dialog = NameGlossaryDialog(project)
        assert dialog.latin_check.isChecked()

    def test_opening_in_latin_mode_shows_the_latin_proposal(self, qapp, project, monkeypatch):
        """A file whose unedited row still reads Hán-Việt must not be saved as a hand edit."""
        dialog = self._latin_dialog(qapp, project, monkeypatch, [self.AVERY], latin_mode=True)
        assert dialog.table.item(0, _COL_READING).text() == "Avery"
        assert dialog._rows()[0].edited is False


class _FakeConfig:
    claude_api_key = ""
    lmstudio_url = ""

    def model_for_engine(self, engine):
        return ""

    def cli_command_for(self, engine):
        return "claude"


class TestKinds:
    """Feature 121 — the "Loại" column and filter."""

    SECT = NameEntry(source="羽神宗", reading="Vũ Thần Tông", auto="Vũ Thần Tông", count=859,
                     kind="org")
    PERSON = NameEntry(source=NAME, reading=AUTO, auto=AUTO, count=800)

    def test_kind_is_shown_and_saved(self, qapp, project, monkeypatch):
        from noveltrans.gui.name_glossary_dialog import _COL_KIND

        dialog = _dialog(qapp, project, monkeypatch, [self.SECT, self.PERSON])
        kinds = {dialog.table.item(r, _COL_SOURCE).text(): dialog.table.item(r, _COL_KIND).text()
                 for r in range(dialog.table.rowCount())}
        assert kinds == {"羽神宗": "Môn phái / tổ chức", NAME: "Người"}

        row = next(r for r in range(2) if dialog.table.item(r, _COL_SOURCE).text() == "羽神宗")
        dialog.table.item(row, _COL_KIND).setData(Qt.ItemDataRole.UserRole, "place")
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.StandardButton.Cancel)
        dialog._save()
        assert {e.source: e.kind for e in read_names(project.path)}["羽神宗"] == "place"

    def test_the_filter_hides_other_kinds(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [self.SECT, self.PERSON])
        dialog.kind_filter.setCurrentIndex(dialog.kind_filter.findData("org"))
        visible = [dialog.table.item(r, _COL_SOURCE).text()
                   for r in range(dialog.table.rowCount()) if not dialog.table.isRowHidden(r)]
        assert visible == ["羽神宗"]

    def test_a_rescan_keeps_the_detected_kind(self, qapp, project, monkeypatch):
        dialog = _dialog(qapp, project, monkeypatch, [self.PERSON])
        dialog._on_scanned([self.PERSON, self.SECT])
        assert {e.source: e.kind for e in dialog._rows()}["羽神宗"] == "org"

    def test_the_ai_reply_corrects_a_term(self, qapp, project, monkeypatch):
        sect = NameEntry(source="無相神宗", reading="Vô Tương Thần Tông",
                         auto="Vô Tương Thần Tông", count=59, kind="org")
        monkeypatch.setattr(NameGlossaryDialog, "_rescan", lambda self: None)
        write_names(project.path, [sect])
        dialog = NameGlossaryDialog(project, engine="claude_cli", config=_FakeConfig())
        monkeypatch.setattr(
            "noveltrans.gui.name_glossary_dialog.CompletionWorker.start", lambda worker: None
        )
        dialog._ask_terms()
        dialog._on_terms_reply("無相神宗 | Vô Tướng Thần Tông")

        assert dialog.table.item(0, _COL_READING).text() == "Vô Tướng Thần Tông"
        assert dialog._rows()[0].edited is False
