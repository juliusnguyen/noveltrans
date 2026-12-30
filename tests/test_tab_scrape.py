"""Tab 1 (Tải truyện) widget behaviour."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFileDialog, QMenu, QMessageBox

from noveltrans.config import AppConfig
from noveltrans.epub_import import EpubBook, EpubChapter
from noveltrans.gui.epub_import_dialog import EpubImportDialog
from noveltrans.gui.epub_update_dialog import EpubUpdateDialog
from noveltrans.gui.tab_scrape import ScrapeTab
from noveltrans.gui.widgets import source_index
from noveltrans.gui.workers import EpubReadWorker
from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.storage import Library, NovelProject


@pytest.mark.parametrize(
    "label_name", ["title_label", "author_label", "count_label", "desc_label"]
)
def test_novel_info_labels_are_selectable(qapp, label_name):
    # "Thông tin truyện" values must be selectable so the user can copy the title,
    # author, or description (e.g. for a video title/description).
    tab = ScrapeTab(AppConfig())
    flags = getattr(tab, label_name).textInteractionFlags()
    assert flags & Qt.TextInteractionFlag.TextSelectableByMouse


QWIDGETSIZE_MAX = (1 << 24) - 1


def test_description_scrolls_instead_of_being_clipped(qapp):
    # A long description used to be cut off by a height cap on the label itself; the
    # overflow must now be reachable by scrolling.
    tab = ScrapeTab(AppConfig())
    tab.resize(800, 600)
    tab.desc_label.setText("很長的簡介。" * 400)
    tab.show()
    qapp.processEvents()
    assert tab.desc_scroll.widget() is tab.desc_label
    assert tab.desc_label.maximumHeight() == QWIDGETSIZE_MAX
    assert tab.desc_scroll.verticalScrollBar().maximum() > 0
    tab.close()


def test_description_box_does_not_grow_with_the_text(qapp):
    # The cap moved to the scroll area, so the chapter table keeps its room.
    tab = ScrapeTab(AppConfig())
    assert tab.desc_scroll.maximumHeight() == 90


def test_description_never_scrolls_sideways(qapp):
    tab = ScrapeTab(AppConfig())
    assert (
        tab.desc_scroll.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )


@pytest.mark.parametrize("label_name", ["title_label", "author_label", "desc_label"])
def test_long_novel_info_wraps(qapp, label_name):
    assert getattr(ScrapeTab(AppConfig()), label_name).wordWrap()


def _tab_with_project(qapp, library_dir, n=5) -> ScrapeTab:
    config = AppConfig()
    config.library_dir = library_dir
    meta = NovelMeta(url="https://fake.test/book/1", site="fake", title="T")
    refs = [ChapterRef(index=i, title=f"C{i + 1}", url=f"https://fake.test/{i}") for i in range(n)]
    project = NovelProject.create(library_dir, meta, refs)
    project.close()
    tab = ScrapeTab(config)
    tab._load_project(project.path)
    return tab


def test_range_controls_start_disabled(qapp):
    tab = ScrapeTab(AppConfig())
    assert not tab.range_button.isEnabled()


def test_loading_a_project_sets_range_bounds(qapp, library_dir):
    tab = _tab_with_project(qapp, library_dir, n=5)
    assert tab.range_from.maximum() == 5
    assert tab.range_to.maximum() == 5
    assert tab.range_to.value() == 5  # defaults to the last chapter
    assert tab.range_button.isEnabled()


def test_download_all_uses_the_whole_novel(qapp, library_dir, monkeypatch):
    tab = _tab_with_project(qapp, library_dir)
    scope = _capture_scope(tab, monkeypatch)
    tab._download_all()
    assert scope == [(0, None, False)]


def test_download_range_maps_1based_numbers_to_0based_idx(qapp, library_dir, monkeypatch):
    tab = _tab_with_project(qapp, library_dir)
    tab.range_from.setValue(2)
    tab.range_to.setValue(4)
    scope = _capture_scope(tab, monkeypatch)
    tab._download_range()
    assert scope == [(1, 3, False)]  # chapters 2..4 → idx 1..3, not forced


def test_download_range_tolerates_a_reversed_span(qapp, library_dir, monkeypatch):
    tab = _tab_with_project(qapp, library_dir)
    tab.range_from.setValue(4)
    tab.range_to.setValue(2)
    scope = _capture_scope(tab, monkeypatch)
    tab._download_range()
    assert scope == [(1, 3, False)]


def test_context_menu_offers_from_here_and_only_this(qapp, library_dir, monkeypatch):
    tab = _tab_with_project(qapp, library_dir)
    scope = _capture_scope(tab, monkeypatch)
    menu = QMenu()
    tab._add_download_actions(menu, tab.model.index(2, 0))  # right-click chapter 3
    labels = [a.text() for a in menu.actions() if a.text()]
    assert "Tải từ chương 3" in labels
    assert "Chỉ tải lại chương 3" in labels

    _trigger(menu, "Tải từ chương 3")
    assert scope[-1] == (2, None, False)  # from idx 2 to the end, not forced
    _trigger(menu, "Chỉ tải lại chương 3")
    assert scope[-1] == (2, 2, True)  # only idx 2, forced re-fetch


def _capture_scope(tab, monkeypatch) -> list:
    """Replace _launch_download so scope is recorded instead of starting a worker."""
    scope: list = []
    monkeypatch.setattr(
        tab, "_launch_download", lambda: scope.append((tab._dl_start, tab._dl_end, tab._dl_force))
    )
    return scope


def _trigger(menu: QMenu, text: str) -> None:
    for action in menu.actions():
        if action.text() == text:
            action.trigger()
            return
    raise AssertionError(f"menu action not found: {text}")


# ------------------------------------------------ novels the user writes themselves


def _tab_with_local_project(qapp, library_dir, titles=("Chương 1", "Chương 2")) -> ScrapeTab:
    config = AppConfig()
    config.library_dir = library_dir
    project = Library(library_dir).create_local_project(
        NovelMeta(url="", site="", title="Truyện của tôi", source_lang="vi")
    )
    project.add_chapters(list(titles))
    path = str(project.path)
    project.close()
    tab = ScrapeTab(config)
    tab._load_project(path)
    return tab


def test_local_project_hides_the_download_controls(qapp, library_dir):
    tab = _tab_with_local_project(qapp, library_dir)
    assert not tab.download_button.isEnabled()
    assert not tab.range_button.isEnabled()
    # isHidden, not isVisible: the tab itself is never shown in these tests, so every
    # child reports invisible regardless of what we set.
    assert not tab.add_chapter_button.isHidden()


def test_local_project_leaves_the_url_box_blank(qapp, library_dir):
    # Showing local://3f9c… would only invite someone to press Quét on it.
    tab = _tab_with_local_project(qapp, library_dir)
    assert tab.url_edit.text() == ""


def test_scraped_project_keeps_download_and_hides_add_chapter(qapp, library_dir):
    tab = _tab_with_project(qapp, library_dir)
    assert tab.download_button.isEnabled()
    assert tab.range_button.isEnabled()
    assert tab.add_chapter_button.isHidden()
    assert tab.url_edit.text() == "https://fake.test/book/1"


def test_local_context_menu_offers_delete_not_download(qapp, library_dir):
    tab = _tab_with_local_project(qapp, library_dir)
    menu = QMenu()
    tab._add_download_actions(menu, tab.model.index(1, 0))
    labels = [a.text() for a in menu.actions() if a.text()]
    assert "Xoá chương 2" in labels
    assert "Tải từ chương 2" not in labels
    assert "Chỉ tải lại chương 2" not in labels
    assert "Sửa tên chương" in labels  # renaming still applies


def test_scraped_context_menu_offers_no_delete(qapp, library_dir):
    tab = _tab_with_project(qapp, library_dir)
    menu = QMenu()
    tab._add_download_actions(menu, tab.model.index(1, 0))
    labels = [a.text() for a in menu.actions() if a.text()]
    assert "Xoá chương 2" not in labels


def test_begin_download_is_a_no_op_on_a_local_project(qapp, library_dir, monkeypatch):
    tab = _tab_with_local_project(qapp, library_dir)
    scope = _capture_scope(tab, monkeypatch)
    tab._begin_download(0, None, False)
    assert scope == []


def test_scan_refuses_a_local_url(qapp, library_dir, monkeypatch):
    tab = _tab_with_local_project(qapp, library_dir)
    started: list = []
    monkeypatch.setattr(
        "noveltrans.gui.tab_scrape.ScanWorker", lambda *a, **k: started.append(a) or None
    )
    tab.url_edit.setText("local://deadbeef")
    tab._start_scan()
    assert started == []


def test_add_chapters_appends_and_refreshes_the_table(qapp, library_dir, monkeypatch):
    tab = _tab_with_local_project(qapp, library_dir)

    class _Dialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, *a, **k):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def titles(self):
            return ["Chương 3"]

    monkeypatch.setattr("noveltrans.gui.tab_scrape.AddChaptersDialog", _Dialog)
    tab._add_chapters()
    assert tab.model.rowCount() == 3
    assert tab.model.chapter_at(2).title == "Chương 3"
    assert tab.count_label.text() == "3"


def test_delete_chapter_removes_the_row_and_its_audio(qapp, library_dir, monkeypatch):
    tab = _tab_with_local_project(qapp, library_dir)
    audio = tab.project.path / "exports" / "audio" / "0002-c2.mp3"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"x")
    tab.project.save_audio(1, "exports/audio/0002-c2.mp3", "v1", 1.0, source="original")
    tab.model.set_chapters(tab.project.chapters())

    monkeypatch.setattr(
        "noveltrans.gui.tab_scrape.QMessageBox.question",
        lambda *a, **k: QMessageBox.StandardButton.Yes,
    )
    tab._delete_chapter(1)
    assert tab.model.rowCount() == 1
    assert not audio.exists()


def test_delete_chapter_respects_a_cancelled_confirm(qapp, library_dir, monkeypatch):
    tab = _tab_with_local_project(qapp, library_dir)
    monkeypatch.setattr(
        "noveltrans.gui.tab_scrape.QMessageBox.question",
        lambda *a, **k: QMessageBox.StandardButton.No,
    )
    tab._delete_chapter(1)
    assert tab.model.rowCount() == 2


def test_delete_chapter_is_refused_on_a_scraped_project(qapp, library_dir, monkeypatch):
    tab = _tab_with_project(qapp, library_dir)
    monkeypatch.setattr(
        "noveltrans.gui.tab_scrape.QMessageBox.question",
        lambda *a, **k: QMessageBox.StandardButton.Yes,
    )
    tab._delete_chapter(1)
    assert tab.model.rowCount() == 5  # replace_toc would restore it anyway


# ------------------------------------------------ menu-bar job registration (049)


def test_launching_a_download_registers_a_job(qapp, library_dir, monkeypatch):
    from noveltrans.gui.jobs import job_registry

    job_registry.reset()
    tab = _tab_with_project(qapp, library_dir)

    class _Sig:
        def connect(self, *_a):
            pass

    class _FakeWorker:
        progress = _Sig()
        finished = _Sig()

        def __init__(self, *a, **kw):
            self.finished_ok = self.chapter_done = self.chapter_error = _Sig()
            self.daily_limit_hit = _Sig()

        def start(self):
            pass

        def isRunning(self):
            return False

        def isFinished(self):
            return False

    monkeypatch.setattr("noveltrans.gui.tab_scrape.DownloadWorker", _FakeWorker)
    monkeypatch.setattr("noveltrans.gui.tab_scrape.track_worker", lambda *_a: None)
    tab._begin_download(0, None, False)

    jobs = job_registry.jobs()
    assert [j.kind for j in jobs] == ["Tải truyện"]
    assert jobs[0].novel == "T"  # this tab's own novel, not the workspace's
    assert tab.pause_button.isEnabled()
    job_registry.reset()


def test_the_pause_button_starts_disabled(qapp, library_dir):
    tab = _tab_with_project(qapp, library_dir)
    assert not tab.pause_button.isEnabled()  # nothing running yet


def _timotxt_tab(qapp, library_dir, n=4) -> ScrapeTab:
    """A tab on a timotxt project whose chapter 1 was stored with an undecoded glyph."""
    config = AppConfig()
    config.library_dir = library_dir
    meta = NovelMeta(
        url="https://www.timotxt.com/2608569069/", site="timotxt", title="T"
    )
    refs = [
        ChapterRef(index=i, title=f"C{i + 1}", url=f"https://www.timotxt.com/2608569069/{i + 1}.html")
        for i in range(n)
    ]
    project = NovelProject.create(library_dir, meta, refs)
    project.save_content(0, "뷁走進院子。")          # residue — needs repair
    project.save_translation(0, "C1", "bản dịch hỏng", "vi")
    project.save_audio(0, "exports/audio/0.wav", "Ngọc Lan", 9.0)
    project.save_content(1, "他走進院子。")           # clean — must be left alone
    project.save_translation(1, "C2", "bản dịch tốt", "vi")
    project.close()
    tab = ScrapeTab(config)
    tab._load_project(project.path)
    return tab


class TestResidueRepair:
    """Feature 071 — repairing chapters stored before the adapter learned to re-fetch."""

    def test_the_button_is_only_shown_for_timotxt(self, qapp, library_dir):
        assert not _tab_with_project(qapp, library_dir).repair_button.isVisible()

    def test_the_button_is_shown_for_a_timotxt_project(self, qapp, library_dir):
        tab = _timotxt_tab(qapp, library_dir)
        assert tab._is_timotxt()
        assert tab.repair_button.isVisibleTo(tab)

    def test_the_detector_finds_only_damaged_chapters(self, qapp, library_dir):
        tab = _timotxt_tab(qapp, library_dir)
        assert [c.index for c in tab._residue_chapters()] == [0]

    def test_a_non_timotxt_project_detects_nothing(self, qapp, library_dir):
        """Hangul in a chapter body only means damage on timotxt. Anywhere else it is
        just text, and offering to re-download would destroy a good translation."""
        config = AppConfig()
        config.library_dir = library_dir
        meta = NovelMeta(url="https://fake.test/book/9", site="fake", title="T")
        refs = [ChapterRef(index=0, title="C1", url="https://fake.test/9")]
        project = NovelProject.create(library_dir, meta, refs)
        project.save_content(0, "뷁走進院子。")
        project.close()
        tab = ScrapeTab(config)
        tab._load_project(project.path)

        assert tab._residue_chapters() == []

    def test_confirming_clears_the_translation_and_audio_and_scopes_the_download(
        self, qapp, library_dir, monkeypatch
    ):
        """The test that fails if someone re-fetches the source without invalidating what
        was derived from it. The damage is not visible in the translation, so a repair that
        keeps it is silently wrong."""
        tab = _timotxt_tab(qapp, library_dir)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        launched: list = []
        monkeypatch.setattr(tab, "_launch_download", lambda: launched.append(tab._dl_indices))

        tab._repair_residue()

        assert launched == [[0]], "the download is scoped to the damaged chapter only"
        assert tab.project.chapter(0).translated == ""
        assert not tab.project.chapter(0).has_audio
        assert tab.project.chapter(1).translated == "bản dịch tốt", "untouched"

    def test_cancelling_changes_nothing(self, qapp, library_dir, monkeypatch):
        tab = _timotxt_tab(qapp, library_dir)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No
        )
        launched: list = []
        monkeypatch.setattr(tab, "_launch_download", lambda: launched.append(1))

        tab._repair_residue()

        assert launched == []
        assert tab.project.chapter(0).translated == "bản dịch hỏng"
        assert tab.project.chapter(0).has_audio

    def test_the_dialog_names_what_will_be_lost(self, qapp, library_dir, monkeypatch):
        """Manual edits and rewrites go too — the user must see that before agreeing."""
        tab = _timotxt_tab(qapp, library_dir)
        asked: list = []
        monkeypatch.setattr(
            QMessageBox,
            "question",
            lambda *a, **k: (asked.append(a), QMessageBox.StandardButton.No)[1],
        )

        tab._repair_residue()

        text = asked[0][2]
        assert "1 chương" in text
        assert "sửa tay" in text
        assert "audio" in text

    def test_nothing_to_repair_says_so_and_starts_no_worker(
        self, qapp, library_dir, monkeypatch
    ):
        tab = _timotxt_tab(qapp, library_dir)
        tab.project.save_content(0, "我走進院子。")  # fix it by hand first
        shown: list = []
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: shown.append(a))
        launched: list = []
        monkeypatch.setattr(tab, "_launch_download", lambda: launched.append(1))

        tab._repair_residue()

        assert launched == []
        assert shown and "Không có gì cần sửa" in shown[0][1]


class TestRenameNovel:
    """The ✏️ button on the "Thông tin truyện" panel (074).

    QInputDialog is patched out in every case — a real one blocks the suite forever.
    """

    def _tab(self, qapp, library_dir):
        return _tab_with_project(qapp, library_dir)

    def test_the_button_is_disabled_until_a_novel_is_open(self, qapp):
        assert not ScrapeTab(AppConfig()).rename_button.isEnabled()

    def test_it_is_enabled_once_a_novel_is_open(self, qapp, library_dir):
        assert self._tab(qapp, library_dir).rename_button.isEnabled()

    def test_renaming_updates_the_panel_and_the_tab_label(
        self, qapp, library_dir, monkeypatch
    ):
        tab = self._tab(qapp, library_dir)
        titles = []
        tab.title_changed.connect(titles.append)
        monkeypatch.setattr(
            "noveltrans.gui.tab_scrape.QInputDialog.getText",
            lambda *a, **k: ("Trọng Sinh", True),
        )
        tab._rename_novel()
        assert tab.project.meta.display_name() == "Trọng Sinh"
        assert "Trọng Sinh" in tab.title_label.text()
        assert titles and "Trọng Sinh" in titles[-1]

    def test_cancelling_the_prompt_changes_nothing(self, qapp, library_dir, monkeypatch):
        tab = self._tab(qapp, library_dir)
        monkeypatch.setattr(
            "noveltrans.gui.tab_scrape.QInputDialog.getText",
            lambda *a, **k: ("Trọng Sinh", False),
        )
        tab._rename_novel()
        assert tab.project.meta.display_title == ""

    def test_it_tells_the_other_tabs_to_refresh(self, qapp, library_dir, monkeypatch):
        # Workspace._on_scrape_project is what re-labels the pickers and makes the video
        # tab rebuild its parts table under the new name.
        tab = self._tab(qapp, library_dir)
        changed = []
        tab.project_changed.connect(changed.append)
        monkeypatch.setattr(
            "noveltrans.gui.tab_scrape.QInputDialog.getText",
            lambda *a, **k: ("Trọng Sinh", True),
        )
        tab._rename_novel()
        assert changed == [str(tab.project.path)]

    def test_a_rendered_part_keeps_its_old_title_sidecar_in_step(
        self, qapp, library_dir, monkeypatch
    ):
        """The flag-6 fix, reached through the button a user actually presses."""
        tab = self._tab(qapp, library_dir)
        # Pin the order the sidecar below is written in; the app default is part_first.
        tab.project.save_video_settings({"video_title_order": "name_first"})
        stem = f"{tab.project.meta.slug_name()}-0001-0005"
        part = tab.project.video_dir / stem
        part.mkdir(parents=True)
        (part / f"{stem}.mp4").write_bytes(b"mp4")
        (part / f"{stem}.title.txt").write_text("T - Phần 1\n", encoding="utf-8")
        monkeypatch.setattr(
            "noveltrans.gui.tab_scrape.QInputDialog.getText",
            lambda *a, **k: ("Trọng Sinh", True),
        )
        # A rendered part means the consequences dialog opens; answer "keep the files".
        monkeypatch.setattr(
            "noveltrans.gui.rename_novel._ask", lambda parent, plan, busy: ("keep", False)
        )
        tab._rename_novel()
        assert (part / f"{stem}.title.txt").read_text(
            encoding="utf-8"
        ).strip() == "Trọng Sinh - Phần 1"
        assert (part / f"{stem}.mp4").is_file()  # kept, as chosen


class TestSkipFromTheMenu:
    """Feature 103: skip / re-enable the selection from the right-click menu."""

    def _labels(self, tab, row):
        menu = QMenu(tab)
        tab._table_context_actions(menu, tab.table.model().index(row, 0))
        return {a.text(): a for a in menu.actions() if a.text()}

    def test_skips_the_selection_and_persists(self, qapp, library_dir):
        tab = _tab_with_project(qapp, library_dir)
        selection = tab.table.selectionModel()
        for row in (1, 2):
            selection.select(
                tab.table.model().index(row, 0),
                selection.SelectionFlag.Select | selection.SelectionFlag.Rows,
            )
        self._labels(tab, 1)["Bỏ qua 2 chương"].trigger()
        path = tab.project.path
        reopened = NovelProject.open(path)
        assert [c.enabled for c in reopened.chapters()] == [True, False, False, True, True]
        reopened.close()

    def test_offered_on_a_local_novel_too(self, qapp, library_dir):
        # `_add_download_actions` returns early for a local novel; the items must survive.
        tab = _tab_with_local_project(qapp, library_dir)
        assert "Bỏ qua chương này" in self._labels(tab, 0)


class TestInsertChapter:
    """Feature 104: right-click → add a chapter above / below, local and scraped novels."""

    def _menu(self, tab, row):
        menu = QMenu(tab)
        tab._table_context_actions(menu, tab.table.model().index(row, 0))
        return menu

    def _labels(self, menu):
        return [a.text() for a in menu.actions() if a.text()]

    def _answer(self, monkeypatch, title="Mới", ok=True, confirm=True):
        from PySide6.QtWidgets import QInputDialog

        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: (title, ok))
        answers = {"question": [], "warning": [], "information": []}
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **k: answers["question"].append(a) or (yes if confirm else no),
        )
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: answers["warning"].append(a))
        monkeypatch.setattr(
            QMessageBox, "information", lambda *a, **k: answers["information"].append(a)
        )
        return answers

    def _titles(self, tab):
        return [c.title for c in tab.project.chapters()]

    def test_offered_on_local_and_scraped_novels(self, qapp, library_dir, tmp_path):
        local = _tab_with_local_project(qapp, library_dir)
        scraped = _tab_with_project(qapp, tmp_path / "other")
        for tab in (local, scraped):
            labels = self._labels(self._menu(tab, 0))
            assert "Thêm chương phía trên" in labels and "Thêm chương phía dưới" in labels

    def test_insert_below_on_a_local_novel(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B", "C"))
        answers = self._answer(monkeypatch, title="Chen")
        _trigger(self._menu(tab, 0), "Thêm chương phía dưới")
        assert self._titles(tab) == ["A", "Chen", "B", "C"]
        assert answers["question"]  # it renumbers, so it asked first
        assert tab.count_label.text() == "4"
        assert tab.model.rowCount() == 4

    def test_insert_above_the_first_chapter(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B"))
        self._answer(monkeypatch, title="Mở đầu")
        _trigger(self._menu(tab, 0), "Thêm chương phía trên")
        assert self._titles(tab) == ["Mở đầu", "A", "B"]

    def test_insert_below_the_last_asks_nothing(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B"))
        answers = self._answer(monkeypatch, title="C")
        _trigger(self._menu(tab, 1), "Thêm chương phía dưới")
        assert self._titles(tab) == ["A", "B", "C"]
        assert answers["question"] == []

    def test_declining_the_renumber_changes_nothing(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B"))
        self._answer(monkeypatch, confirm=False)
        _trigger(self._menu(tab, 0), "Thêm chương phía trên")
        assert self._titles(tab) == ["A", "B"]

    def test_cancelling_the_title_prompt_changes_nothing(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B"))
        self._answer(monkeypatch, ok=False)
        _trigger(self._menu(tab, 0), "Thêm chương phía dưới")
        assert self._titles(tab) == ["A", "B"]

    def test_scraped_novel_manual_row_is_deletable_and_not_downloaded(
        self, qapp, library_dir, monkeypatch
    ):
        tab = _tab_with_project(qapp, library_dir)
        self._answer(monkeypatch, title="Ngoại truyện")
        _trigger(self._menu(tab, 1), "Thêm chương phía dưới")
        assert self._titles(tab)[2] == "Ngoại truyện"
        labels = self._labels(self._menu(tab, 2))
        assert "Xoá chương 3" in labels
        assert "Chỉ tải lại chương 3" not in labels
        assert "Xoá chương 1" not in self._labels(self._menu(tab, 0))  # scraped: still none
        tab._dl_indices, tab._dl_force = None, True
        tab._dl_start, tab._dl_end = 0, None
        assert 2 not in [c.index for c in tab._selected_pending()]

    def test_insert_over_voiced_chapters_renames_their_audio(
        self, qapp, library_dir, monkeypatch
    ):
        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B", "C"))
        audio_dir = tab.project.audio_dir
        audio_dir.mkdir(parents=True)
        (audio_dir / "0003-c-voice.wav").write_bytes(b"x")
        tab.project.save_audio(2, "exports/audio/0003-c-voice.wav", "voice", 5.0)
        answers = self._answer(monkeypatch, title="Chen")
        _trigger(self._menu(tab, 0), "Thêm chương phía dưới")
        assert self._titles(tab) == ["A", "Chen", "B", "C"]
        assert "đổi tên 1 file audio" in answers["question"][0][2]
        assert tab.project.chapter(3).audio_path == "exports/audio/0004-c-voice.wav"
        assert (audio_dir / "0004-c-voice.wav").is_file()

    def test_insert_into_a_rendered_part_marks_it(self, qapp, library_dir, monkeypatch):
        from noveltrans.video_inserts import read_marker

        tab = _tab_with_local_project(qapp, library_dir, titles=("A", "B", "C", "D"))
        slug = tab.project.meta.slug_name()
        part = tab.project.video_dir / f"{slug}-0001-0002"
        part.mkdir(parents=True)
        (part / f"{slug}-0001-0002.mp4").write_bytes(b"v")
        (part / f"{slug}-0001-0002.upload.json").write_text("{}", encoding="utf-8")
        later = tab.project.video_dir / f"{slug}-0003-0004"
        later.mkdir()
        (later / f"{slug}-0003-0004.mp4").write_bytes(b"v")
        answers = self._answer(monkeypatch, title="Chen")
        _trigger(self._menu(tab, 0), "Thêm chương phía dưới")
        question = answers["question"][0][2]
        assert "Phần video chương 1–2 sẽ thành chương 1–3" in question
        assert "đã tải lên YouTube" in question
        new_part = tab.project.video_dir / f"{slug}-0001-0003" / f"{slug}-0001-0003.mp4"
        assert read_marker(new_part)["chapters"] == [2]
        assert (new_part.parent / f"{slug}-0001-0003.upload.json").is_file()
        assert (tab.project.video_dir / f"{slug}-0004-0005" / f"{slug}-0004-0005.mp4").is_file()
        assert "đã được đánh dấu" in tab.status_label.text()

    def test_disabled_while_the_workspace_is_busy(self, qapp, library_dir):
        tab = _tab_with_local_project(qapp, library_dir)
        tab.workspace_busy = lambda: True
        menu = self._menu(tab, 0)
        actions = [a for a in menu.actions() if a.text().startswith("Thêm chương")]
        assert actions and not any(a.isEnabled() for a in actions)


class TestRevealNewChaptersAfterScan:
    """A re-scan selects the chapters it added and scrolls to the first of them."""

    class _Worker:
        """Stands in for ScanWorker: `_start_scan` only wires signals and starts it."""

        class _Signal:
            def connect(self, *_a):
                pass

        def __init__(self, *_a, **_k):
            self.progress = self.scanned = self.failed = self.finished = self._Signal()

        def start(self):
            pass

    def _rescan(self, tab, monkeypatch, total: int) -> None:
        """Run a scan of the open novel that finds `total` chapters."""
        monkeypatch.setattr("noveltrans.gui.tab_scrape.ScanWorker", self._Worker)
        tab._start_scan()
        path = tab.project.path
        refs = [
            ChapterRef(index=i, title=f"C{i + 1}", url=f"https://fake.test/{i}")
            for i in range(total)
        ]
        other = NovelProject.open(path)
        other.replace_toc(refs)
        other.close()
        tab._on_scanned(str(path), None, total)

    def _selected_indices(self, tab) -> list[int]:
        from noveltrans.gui.widgets import source_rows

        return [tab.model.chapter_at(r).index for r in source_rows(tab.table)]

    def test_the_new_chapters_are_selected_and_announced(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_project(qapp, library_dir, n=5)
        self._rescan(tab, monkeypatch, total=8)
        assert self._selected_indices(tab) == [5, 6, 7]
        assert "+3 chương mới" in tab.status_label.text()

    def test_a_scan_that_finds_nothing_selects_nothing(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_project(qapp, library_dir, n=5)
        self._rescan(tab, monkeypatch, total=5)
        assert self._selected_indices(tab) == []
        assert "chương mới" not in tab.status_label.text()

    def test_under_a_sort_it_scrolls_to_the_first_new_row_on_screen(
        self, qapp, library_dir, monkeypatch
    ):
        tab = _tab_with_project(qapp, library_dir, n=5)
        tab.table.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        self._rescan(tab, monkeypatch, total=8)
        assert self._selected_indices(tab) == [5, 6, 7]
        current_top = tab.table.selectionModel().selectedRows()
        assert min(i.row() for i in current_top) == 0  # newest first under descending

    def test_a_scan_of_another_novel_announces_nothing(self, qapp, library_dir, monkeypatch):
        tab = _tab_with_project(qapp, library_dir, n=5)
        monkeypatch.setattr("noveltrans.gui.tab_scrape.ScanWorker", self._Worker)
        tab._start_scan()
        meta = NovelMeta(url="https://fake.test/book/2", site="fake", title="Khác")
        refs = [ChapterRef(index=i, title=f"C{i + 1}", url=f"https://fake.test/2/{i}") for i in range(4)]
        other = NovelProject.create(library_dir, meta, refs)
        other.close()
        tab._on_scanned(str(other.path), None, 4)
        assert self._selected_indices(tab) == []
        assert "chương mới" not in tab.status_label.text()


# ------------------------------------------------------------- EPUB import


def _book(**kwargs) -> EpubBook:
    chapters = [
        EpubChapter("封面", "", selected=False, note="không có chữ"),
        EpubChapter("第1章", "甲"),
        EpubChapter("第2章", "乙"),
    ]
    return EpubBook("书", "某", "介绍", "zh", "ab" * 32, chapters, **kwargs)


def _epub_tab(library_dir) -> ScrapeTab:
    config = AppConfig()
    config.library_dir = library_dir
    return ScrapeTab(config)


def _answer(monkeypatch, code) -> None:
    monkeypatch.setattr(EpubImportDialog, "exec", lambda self: code)


def test_epub_dialog_prefills_and_follows_the_ticks(qapp):
    dialog = EpubImportDialog(_book(warnings=["w"]))
    ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert dialog.chapters() == [("第1章", "甲"), ("第2章", "乙")]
    assert "2 chương" in dialog.count_label.text()
    assert dialog.lang_combo.currentData() == "zh"
    assert "w" in dialog.warning_label.text()
    assert ok.isEnabled()
    dialog.title_edit.setText("  ")
    assert not ok.isEnabled()
    dialog.title_edit.setText("T")
    for row in (1, 2):
        dialog.chapter_list.item(row).setCheckState(Qt.CheckState.Unchecked)
    assert not ok.isEnabled()


def test_accepting_an_epub_creates_and_opens_the_novel(qapp, library_dir, monkeypatch):
    tab = _epub_tab(library_dir)
    _answer(monkeypatch, QDialog.DialogCode.Accepted)
    tab._on_epub_parsed(_book())
    assert tab.project is not None and tab.project.meta.is_epub_import
    assert [c.content for c in tab.project.chapters()] == ["甲", "乙"]
    assert "2 chương từ EPUB" in tab.status_label.text()
    assert not tab.download_button.isEnabled()
    tab.project.close()


def test_cancelling_an_epub_creates_nothing(qapp, library_dir, monkeypatch):
    tab = _epub_tab(library_dir)
    _answer(monkeypatch, QDialog.DialogCode.Rejected)
    tab._on_epub_parsed(_book())
    assert tab.project is None
    assert Library(library_dir).list_projects() == []


@pytest.mark.parametrize(("choice", "novels"), [("open", 1), ("copy", 2), ("", 1)])
def test_importing_the_same_epub_again(qapp, library_dir, monkeypatch, choice, novels):
    first = _epub_tab(library_dir)
    _answer(monkeypatch, QDialog.DialogCode.Accepted)
    first._on_epub_parsed(_book())
    original = first.project.path
    first.project.close()

    tab = _epub_tab(library_dir)
    monkeypatch.setattr(tab, "_ask_existing_epub", lambda name: choice)
    tab._on_epub_parsed(_book())
    assert len(Library(library_dir).list_projects()) == novels
    if choice:
        assert (tab.project.path == original) == (choice == "open")
        tab.project.close()
    else:
        assert tab.project is None


def test_epub_worker_reports_a_bad_file(qapp, tmp_path):
    path = tmp_path / "x.epub"
    path.write_text("no", encoding="utf-8")
    worker = EpubReadWorker(str(path))
    failures = []
    worker.failed.connect(failures.append)
    worker.run()
    assert len(failures) == 1
    worker.cancel()
    worker.run()
    assert len(failures) == 1  # a cancelled read stays silent


def test_reading_an_epub_restores_the_buttons(qapp, library_dir, tmp_path, monkeypatch):
    path = tmp_path / "x.epub"
    path.write_text("no", encoding="utf-8")
    tab = _epub_tab(library_dir)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]))
    tab._import_epub()
    assert not tab.epub_button.isEnabled()
    assert tab._epub_worker.wait(10_000)
    qapp.processEvents()
    assert len(shown) == 1
    assert tab.epub_button.isEnabled() and tab.scan_button.isEnabled()


def test_a_running_epub_read_counts_as_busy(qapp):
    class Running:
        def isRunning(self):
            return True

    tab = ScrapeTab(AppConfig())
    assert not tab.has_running_workers()
    tab._epub_worker = Running()
    assert tab.has_running_workers()
    tab._epub_worker = None


class TestEditDescription:
    """Feature 145: "✏️ Sửa mô tả"."""

    def _run(self, monkeypatch, act, accept=True):
        from noveltrans.gui.description_dialog import DescriptionDialog

        def fake_exec(dialog):
            act(dialog)
            return QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected

        monkeypatch.setattr(DescriptionDialog, "exec", fake_exec)

    def _tab(self, qapp, library_dir):
        tab = _tab_with_project(qapp, library_dir)
        tab.project.save_meta_translation("Tên", "Dòng 1\r\nDòng\u00a02", "vi")
        self.changed = []
        tab.project_changed.connect(self.changed.append)
        return tab

    def test_disabled_until_a_novel_is_open(self, qapp, library_dir):
        assert not ScrapeTab(AppConfig()).desc_button.isEnabled()
        assert _tab_with_project(qapp, library_dir).desc_button.isEnabled()

    def test_edit_then_restore(self, qapp, library_dir, monkeypatch):
        tab = self._tab(qapp, library_dir)
        self._run(monkeypatch, lambda d: d.edit.setPlainText("Của tôi\n"))
        tab._edit_description()
        assert tab.project.reload_meta().display_description == "Của tôi"
        assert tab.desc_label.text() == "Của tôi"
        assert self.changed == [str(tab.project.path)]

        self._run(monkeypatch, lambda d: d.restore_button.click())
        tab._edit_description()
        assert tab.project.reload_meta().display_description is None
        assert tab.desc_label.text().startswith("Dòng 1")

    def test_a_blank_description_is_kept_blank(self, qapp, library_dir, monkeypatch):
        tab = self._tab(qapp, library_dir)
        self._run(monkeypatch, lambda d: d.edit.clear())
        tab._edit_description()
        assert tab.project.reload_meta().display_description == ""
        assert tab.desc_label.text() == "—"

    def test_ok_without_a_change_writes_nothing(self, qapp, library_dir, monkeypatch):
        # Saving the untouched text would freeze it and hide every later translation.
        tab = self._tab(qapp, library_dir)
        self._run(monkeypatch, lambda d: None)
        tab._edit_description()
        assert tab.project.reload_meta().display_description is None
        assert self.changed == []

    def test_cancel_writes_nothing(self, qapp, library_dir, monkeypatch):
        tab = self._tab(qapp, library_dir)
        self._run(monkeypatch, lambda d: d.edit.setPlainText("X"), accept=False)
        tab._edit_description()
        assert tab.project.reload_meta().display_description is None


class TestEpubUpdate:
    """Feature 146: "🔄 Cập nhật từ EPUB"."""

    @staticmethod
    def _longer(extra=2, digest="cd") -> EpubBook:
        book = _book()
        book.file_hash = digest * 32
        book.chapters += [EpubChapter(f"第{i}章", f"新{i}") for i in range(3, 3 + extra)]
        return book

    @pytest.fixture
    def tab(self, qapp, library_dir, monkeypatch):
        tab = _epub_tab(library_dir)
        _answer(monkeypatch, QDialog.DialogCode.Accepted)
        tab._on_epub_parsed(_book())
        self.dialogs = []

        def fake_exec(dialog):
            self.dialogs.append(dialog)
            return self.answer

        self.answer = QDialog.DialogCode.Accepted
        monkeypatch.setattr(EpubUpdateDialog, "exec", fake_exec)
        self.boxes = []
        for kind in ("information", "warning"):
            monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: self.boxes.append(a[2]))
        yield tab
        tab._epub_worker = None
        tab.project.close()

    def _reload(self, tab, book):
        tab._epub_target = str(tab.project.path)
        tab._on_epub_parsed(book)

    def test_the_button_is_only_for_epub_novels(self, tab, qapp, library_dir):
        assert not tab.epub_update_button.isHidden()
        local = _tab_with_local_project(qapp, library_dir)
        assert local.epub_update_button.isHidden()
        local.project.close()

    def test_new_chapters_are_added_and_selected(self, tab):
        changed = []
        tab.project_changed.connect(changed.append)
        self._reload(tab, self._longer())
        assert [c.title for c in tab.project.chapters()] == ["第1章", "第2章", "第3章", "第4章"]
        rows = tab.table.selectionModel().selectedRows()
        assert sorted(tab.model.chapter_at(source_index(tab.table, i).row()).index for i in rows) == [2, 3]
        assert "+2 chương mới" in tab.status_label.text()
        assert tab.count_label.text() == "4"
        assert changed == [str(tab.project.path)]

    def test_the_dialog_lists_all_but_known_chapters(self, tab):
        self._reload(tab, self._longer())
        dialog = self.dialogs[0]
        assert dialog.chapter_list.count() == 3  # the cover and two new ones
        assert "2 chương mới" in dialog.summary_label.text()
        ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
        assert ok.isEnabled()
        for row in range(3):
            dialog.chapter_list.item(row).setCheckState(Qt.CheckState.Unchecked)
        assert not ok.isEnabled()

    def test_cancelling_writes_nothing(self, tab):
        self.answer = QDialog.DialogCode.Rejected
        before = tab.project.epub_record()
        self._reload(tab, self._longer())
        assert len(self.dialogs) == 1 and tab.project.epub_record() == before

    def test_nothing_new_says_so_and_remembers_the_file(self, tab, monkeypatch):
        asked = []
        monkeypatch.setattr(tab, "_ask_nothing_new", lambda *a: asked.append(a) or "")
        book = _book()
        book.file_hash = "ef" * 32
        self._reload(tab, book)
        assert len(asked) == 1 and self.dialogs == []
        assert tab.project.epub_record().knows_file("ef" * 32)

    def test_another_book_needs_confirming(self, tab, monkeypatch):
        other = self._longer()
        other.title = "别的"
        for chapter in other.chapters:
            chapter.text += "异"
        monkeypatch.setattr(tab, "_confirm_other_book", lambda *a: False)
        self._reload(tab, other)
        assert self.dialogs == [] and len(tab.project.chapters()) == 2

    def test_busy_before_and_after_the_dialog(self, tab):
        tab.workspace_busy = lambda: True
        tab._update_from_epub()
        assert len(self.boxes) == 1 and tab._epub_worker is None
        tab.workspace_busy = lambda: bool(self.dialogs)  # a job started meanwhile
        self._reload(tab, self._longer())
        assert len(self.boxes) == 2 and len(tab.project.chapters()) == 2

    def test_switching_novel_during_the_read_drops_the_update(self, tab):
        tab._epub_target = "/somewhere/else"
        tab._on_epub_parsed(self._longer())
        assert self.dialogs == [] and len(tab.project.chapters()) == 2

    def test_the_file_is_reread_or_asked_for(self, tab, tmp_path, monkeypatch):
        picked, read = [], []
        monkeypatch.setattr(
            QFileDialog, "getOpenFileName", lambda *a, **k: picked.append(a[2]) or ("/new.epub", "")
        )
        monkeypatch.setattr(tab, "_read_epub", lambda path, target: read.append(path))
        tab._update_from_epub()  # imported without a path
        path = tmp_path / "gone" / "a.epub"
        path.parent.mkdir()
        path.write_bytes(b"x")
        tab.project.remember_epub_file("ab" * 32, str(path), "书")
        tab._update_from_epub()
        path.unlink()
        path.parent.rmdir()
        tab._update_from_epub()
        assert read == ["/new.epub", str(path), "/new.epub"]
        assert picked == ["", str(tmp_path)]

    def test_a_real_read_does_not_block_itself(self, tab, qapp, tmp_path, monkeypatch):
        book = self._longer()
        monkeypatch.setattr("noveltrans.gui.workers.read_epub", lambda path, cancelled: book)
        path = tmp_path / "a.epub"
        path.write_bytes(b"x")
        tab.project.remember_epub_file("ab" * 32, str(path), "书")
        tab.epub_update_button.click()
        assert not tab.epub_update_button.isEnabled()
        assert tab._epub_worker.wait(10_000)
        qapp.processEvents()
        assert self.boxes == [] and len(tab.project.chapters()) == 4
        assert tab.epub_update_button.isEnabled()
        assert tab.project.epub_record().path == str(path)

    @pytest.mark.parametrize(
        ("choice", "novels", "chapters"), [("update", 1, 4), ("new", 2, 4), ("", 1, 2)]
    )
    def test_adding_a_newer_file_offers_to_update(
        self, tab, library_dir, monkeypatch, choice, novels, chapters
    ):
        monkeypatch.setattr(tab, "_ask_epub_version", lambda name: choice)
        tab._on_epub_parsed(self._longer())
        assert len(Library(library_dir).list_projects()) == novels
        assert len(tab.project.chapters()) == chapters

    def test_a_novel_held_by_another_workspace_is_left_alone(
        self, tab, library_dir, monkeypatch
    ):
        other = _epub_tab(library_dir)
        other.can_open_project = lambda path: False
        monkeypatch.setattr(other, "_ask_epub_version", lambda name: "update")
        other._on_epub_parsed(self._longer())
        assert other.project is None and self.dialogs == []
        assert len(tab.project.chapters()) == 2
