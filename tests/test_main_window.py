"""MainWindow workspace-host tests (offscreen Qt).

Cover the structural guarantees of the multi-workspace refactor: one workspace on
launch, independent workspaces, a shared AppState, isolated shutdown, the
last-workspace refill, and the same-project-open guard. Real parallel downloads and
worker lifecycles are verified manually (see 007.02-INITIAL-PLAN.md §Manual).
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QTableWidget,
    QTableWidgetItem,
)

from noveltrans.app import DockActivateFilter
from noveltrans.config import AppConfig
from noveltrans.gui import main_window as mw
from noveltrans.gui.workspace import Workspace
from noveltrans.storage.state import AppState


@pytest.fixture
def main(qapp, tmp_path, monkeypatch):
    # isolate session state so tests never read/write the real ~/.noveltrans, and so
    # "reopen last project" starts empty (no real SQLite project gets opened)
    monkeypatch.setattr(mw, "AppState", lambda: AppState(state_dir=tmp_path))
    window = mw.MainWindow(AppConfig())
    yield window
    window.close()


class TestWorkspaceLifecycle:
    def test_starts_with_one_workspace(self, main):
        assert main.workspaces.count() == 1
        assert isinstance(main.workspaces.widget(0), Workspace)

    def test_new_workspace_is_independent(self, main):
        ws1 = main.workspaces.widget(0)
        ws2 = main._add_workspace()
        assert main.workspaces.count() == 2
        assert ws1 is not ws2
        assert ws1.scrape_tab is not ws2.scrape_tab
        assert ws1.audio_tab is not ws2.audio_tab

    def test_all_workspaces_share_one_appstate(self, main):
        ws1 = main.workspaces.widget(0)
        ws2 = main._add_workspace()
        assert ws1.state is main.state
        assert ws2.state is main.state

    def test_close_shuts_down_only_that_workspace(self, main):
        ws1 = main.workspaces.widget(0)
        ws2 = main._add_workspace()
        closed = []

        def spy(ws, name):
            original = ws.shutdown

            def wrapped():
                closed.append(name)
                original()  # still join real worker threads

            return wrapped

        ws1.shutdown = spy(ws1, "ws1")  # type: ignore[method-assign]
        ws2.shutdown = spy(ws2, "ws2")  # type: ignore[method-assign]
        main._close_workspace(main.workspaces.indexOf(ws2))
        assert closed == ["ws2"]  # only the closed workspace was shut down
        assert main.workspaces.count() == 1

    def test_closing_last_workspace_refills(self, main):
        assert main.workspaces.count() == 1
        main._close_workspace(0)
        # never leaves an empty window
        assert main.workspaces.count() == 1
        assert isinstance(main.workspaces.widget(0), Workspace)

    def test_running_worker_close_is_confirmed(self, main, monkeypatch):
        ws2 = main._add_workspace()
        ws2.has_running_workers = lambda: True  # type: ignore[method-assign]
        monkeypatch.setattr(
            mw.QMessageBox,
            "question",
            lambda *a, **k: mw.QMessageBox.StandardButton.No,
        )
        main._close_workspace(main.workspaces.indexOf(ws2))
        # user declined → tab stays
        assert main.workspaces.count() == 2


class TestSameProjectGuard:
    def test_duplicate_open_is_refused_and_focuses_owner(self, main, monkeypatch):
        ws1 = main.workspaces.widget(0)
        ws2 = main._add_workspace()
        warned = []
        monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: warned.append(a))
        assert main._claim_project(ws1, "/lib/novel-x") is True
        assert main._claim_project(ws2, "/lib/novel-x") is False  # refused
        assert main._open_paths["/lib/novel-x"] is ws1  # original stays the owner
        assert warned  # user was warned
        assert main.workspaces.currentWidget() is ws1  # focused the owner

    def test_switching_project_releases_old_path(self, main):
        ws1 = main.workspaces.widget(0)
        main._claim_project(ws1, "/lib/novel-a")
        main._claim_project(ws1, "/lib/novel-b")
        assert "/lib/novel-a" not in main._open_paths  # released
        assert main._open_paths["/lib/novel-b"] is ws1

    def test_claiming_same_project_twice_from_owner_is_allowed(self, main):
        ws1 = main.workspaces.widget(0)
        assert main._claim_project(ws1, "/lib/novel-a") is True
        assert main._claim_project(ws1, "/lib/novel-a") is True  # idempotent for owner

    def test_closing_workspace_releases_its_project(self, main):
        ws2 = main._add_workspace()
        main._claim_project(ws2, "/lib/novel-c")
        main._close_workspace(main.workspaces.indexOf(ws2))
        assert "/lib/novel-c" not in main._open_paths


class TestSettingsDialog:
    def _config(self, tmp_path):
        from PySide6.QtCore import QSettings

        config = AppConfig()
        config._s = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        return config

    def test_tts_workers_persists(self, qapp, tmp_path):
        from noveltrans.gui.settings_dialog import SettingsDialog

        config = self._config(tmp_path)
        dialog = SettingsDialog(config)
        assert dialog.tts_workers_spin.value() == 1  # default reflected
        dialog.tts_workers_spin.setValue(3)
        dialog.accept()
        assert config.tts_workers == 3


class TestLibraryFolderChange:
    """Switching “Thư mục thư viện” must take effect immediately, not on next launch."""

    def _config(self, tmp_path, library_dir):
        from PySide6.QtCore import QSettings

        config = AppConfig()
        config._s = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        config.library_dir = library_dir
        return config

    def _library_with(self, root, title):
        from noveltrans.models import ChapterRef, NovelMeta
        from noveltrans.storage import NovelProject

        root.mkdir(parents=True, exist_ok=True)
        meta = NovelMeta(url=f"https://example.com/{title}", site="example", title=title)
        refs = [ChapterRef(index=0, title="第1章", url="https://example.com/1")]
        NovelProject.create(root, meta, refs).close()
        return root

    def _titles(self, ws):
        picker = ws.scrape_tab.picker
        return [picker.itemText(i) for i in range(picker.count())]

    def _window(self, tmp_path, monkeypatch, library_dir):
        monkeypatch.setattr(mw, "AppState", lambda: AppState(state_dir=tmp_path))
        return mw.MainWindow(self._config(tmp_path, library_dir))

    def _settings_that_switches_to(self, monkeypatch, window, new_dir):
        """Stand in for the dialog: accepting it is what writes the new library path."""

        class _FakeDialog:
            def __init__(self, config, parent=None):
                self.config = config

            def exec(self):
                self.config.library_dir = new_dir

        monkeypatch.setattr(mw, "SettingsDialog", _FakeDialog)

    def test_new_library_is_listed_without_restarting(self, qapp, tmp_path, monkeypatch):
        old = self._library_with(tmp_path / "old", "Truyện Cũ")
        new = self._library_with(tmp_path / "new", "Truyện Mới")
        window = self._window(tmp_path, monkeypatch, old)
        try:
            ws = window.workspaces.widget(0)
            assert self._titles(ws) == ["Truyện Cũ — example.com"]
            self._settings_that_switches_to(monkeypatch, window, new)
            window._open_settings()
            assert self._titles(ws) == ["Truyện Mới — example.com"]
        finally:
            window.close()

    def test_every_workspace_is_relisted(self, qapp, tmp_path, monkeypatch):
        old = self._library_with(tmp_path / "old", "Truyện Cũ")
        new = self._library_with(tmp_path / "new", "Truyện Mới")
        window = self._window(tmp_path, monkeypatch, old)
        try:
            ws2 = window._add_workspace()
            self._settings_that_switches_to(monkeypatch, window, new)
            window._open_settings()
            for index in range(window.workspaces.count()):
                assert self._titles(window.workspaces.widget(index)) == ["Truyện Mới — example.com"]
            assert ws2 is window.workspaces.widget(1)
        finally:
            window.close()

    def test_all_tabs_are_relisted_not_just_the_first(self, qapp, tmp_path, monkeypatch):
        old = self._library_with(tmp_path / "old", "Truyện Cũ")
        new = self._library_with(tmp_path / "new", "Truyện Mới")
        window = self._window(tmp_path, monkeypatch, old)
        try:
            ws = window.workspaces.widget(0)
            self._settings_that_switches_to(monkeypatch, window, new)
            window._open_settings()
            for tab in (ws.scrape_tab, ws.translate_tab, ws.export_tab,
                        ws.audio_tab, ws.video_tab):
                titles = [tab.picker.itemText(i) for i in range(tab.picker.count())]
                assert titles == ["Truyện Mới — example.com"]
        finally:
            window.close()

    def test_a_folder_that_does_not_exist_yet_is_created_not_crashed_on(
        self, qapp, tmp_path, monkeypatch
    ):
        """The path can be typed by hand, and listing a missing folder would raise."""
        old = self._library_with(tmp_path / "old", "Truyện Cũ")
        fresh = tmp_path / "brand-new"
        window = self._window(tmp_path, monkeypatch, old)
        try:
            self._settings_that_switches_to(monkeypatch, window, fresh)
            window._open_settings()
            assert fresh.is_dir()
            assert self._titles(window.workspaces.widget(0)) == []
        finally:
            window.close()

    def test_unchanged_library_does_not_relist(self, qapp, tmp_path, monkeypatch):
        """Only react to an actual change — Cancel and unrelated edits must be no-ops."""
        old = self._library_with(tmp_path / "old", "Truyện Cũ")
        window = self._window(tmp_path, monkeypatch, old)
        try:
            self._settings_that_switches_to(monkeypatch, window, old)
            reloaded = []
            monkeypatch.setattr(window, "_reload_library", lambda: reloaded.append(True))
            window._open_settings()
            assert reloaded == []
        finally:
            window.close()


class TestHideToMenuBar:
    """Closing the window hides it once a tray is installed — and must NOT shut down."""

    def _spy_shutdowns(self, main) -> list:
        closed: list = []
        for index in range(main.workspaces.count()):
            ws = main.workspaces.widget(index)
            original = ws.shutdown

            def wrapped(_ws=ws, _original=original):
                closed.append(_ws)
                _original()

            ws.shutdown = wrapped  # type: ignore[method-assign]
        return closed

    def test_close_hides_instead_of_quitting(self, main):
        main.show()
        main.hide_to_tray_enabled = True
        closed = self._spy_shutdowns(main)

        event = QCloseEvent()
        main.closeEvent(event)

        assert not event.isAccepted()  # ignored → Qt does not destroy the window
        assert not main.isVisible()
        # The whole feature: a hide must not cancel and join the running workers.
        assert closed == []

    def test_close_still_saves_geometry(self, main):
        main.show()
        main.hide_to_tray_enabled = True
        main.config.window_geometry = None
        main.closeEvent(QCloseEvent())
        assert main.config.window_geometry is not None

    def test_without_a_tray_close_still_shuts_down(self, main):
        # The degrade path. If this regressed, a machine with no system tray would hide
        # its only window with no way to bring it back or quit.
        main.hide_to_tray_enabled = False
        closed = self._spy_shutdowns(main)
        main.closeEvent(QCloseEvent())
        assert len(closed) == main.workspaces.count()

    def test_show_from_tray_restores_and_clears_the_badge(self, main, monkeypatch):
        cleared: list = []
        monkeypatch.setattr(mw, "clear_dock_badge", lambda: cleared.append(True))
        main.hide()
        main.show_from_tray()
        assert main.isVisible()
        assert cleared == [True]


class TestQuit:
    def test_quit_app_asks_the_application_to_quit(self, main, monkeypatch):
        calls: list = []
        monkeypatch.setattr(mw.QApplication.instance(), "quit", lambda: calls.append(True))
        main.quit_app()
        assert calls == [True]

    def test_shutdown_all_shuts_every_workspace(self, main):
        main._add_workspace()
        closed = TestHideToMenuBar()._spy_shutdowns(main)
        main.shutdown_all()
        assert len(closed) == 2

    def test_shutdown_all_is_idempotent(self, main):
        closed = TestHideToMenuBar()._spy_shutdowns(main)
        main.shutdown_all()
        main.shutdown_all()  # aboutToQuit and closeEvent can both reach it
        assert len(closed) == 1

    def test_a_quit_action_exists_with_the_macos_quit_role(self, main):
        # QuitRole is what makes this THE macOS Quit item, so ⌘Q, the App menu and the
        # popup's "Thoát" all converge on one path. Asserted on the action rather than
        # the menu bar: macOS relocates the action into the native application menu.
        action = main.quit_action
        assert action.text() == "&Thoát"
        assert action.menuRole() == mw.QAction.MenuRole.QuitRole

    def test_triggering_the_quit_action_quits(self, main, monkeypatch):
        calls: list = []
        monkeypatch.setattr(main, "quit_app", lambda: calls.append(True))
        main.quit_action.triggered.disconnect()
        main.quit_action.triggered.connect(main.quit_app)
        main.quit_action.trigger()
        assert calls == [True]


class TestDockActivate:
    """Re-show on activation, but ONLY when a Dock icon exists to have been clicked.

    The policy is monkeypatched in every case: it is process-wide state that other tests
    (and Qt itself) can move, so reading the real one would make these pass or fail on
    test ordering.
    """

    def _activate(
        self, main, monkeypatch, policy, event_type=QEvent.Type.ApplicationActivate
    ) -> list:
        import noveltrans.app as app_module

        calls: list = []
        monkeypatch.setattr(app_module, "current_policy", lambda: policy)
        monkeypatch.setattr(main, "show_from_tray", lambda: calls.append(True))
        DockActivateFilter(main).eventFilter(main, QEvent(event_type))
        return calls

    def test_clicking_the_dock_reshows_a_hidden_window(self, main, monkeypatch):
        main.hide()
        assert self._activate(main, monkeypatch, 0) == [True]  # Regular = tile present

    def test_clicking_the_menu_bar_icon_does_not_reopen_the_window(self, main, monkeypatch):
        # The reported bug. Clicking the status item activates the app, so an unguarded
        # filter reopened the window — Dock icon and all — before the progress panel
        # could appear. While hidden the policy is Accessory, so nothing happens here and
        # the tray's own `activated` handler gets to show the popup.
        main.hide()
        assert self._activate(main, monkeypatch, 1) == []  # Accessory = no tile

    def test_it_leaves_a_visible_window_alone(self, main, monkeypatch):
        main.show()
        assert self._activate(main, monkeypatch, 0) == []

    def test_other_events_are_ignored(self, main, monkeypatch):
        main.hide()
        assert self._activate(main, monkeypatch, 0, QEvent.Type.WindowActivate) == []


class TestDockIcon:
    """Hiding to the menu bar drops the Dock tile too, and reopening puts it back (050).

    The real calls are patched out: they would change pytest's OWN activation policy,
    and `tests/test_dock.py` already exercises the Objective-C side for real.
    """

    def _patch(self, monkeypatch) -> list:
        calls: list = []
        monkeypatch.setattr(mw, "hide_dock_icon", lambda: calls.append("hide") or True)
        monkeypatch.setattr(mw, "show_dock_icon", lambda: calls.append("show") or True)
        return calls

    def test_hiding_to_the_menu_bar_drops_the_dock_icon(self, main, monkeypatch):
        calls = self._patch(monkeypatch)
        main.show()
        main.hide_to_tray_enabled = True
        main.closeEvent(QCloseEvent())
        assert calls == ["hide"]

    def test_reopening_brings_the_dock_icon_back(self, main, monkeypatch):
        calls = self._patch(monkeypatch)
        main.hide()
        main.show_from_tray()
        assert calls == ["show"]
        assert main.isVisible()

    def test_without_a_tray_the_dock_icon_is_left_alone(self, main, monkeypatch):
        # The close really quits in that case, and dropping the tile with no menu-bar
        # item would leave a running app with no way to reach it at all.
        calls = self._patch(monkeypatch)
        main.hide_to_tray_enabled = False
        main.closeEvent(QCloseEvent())
        assert calls == []

    def test_the_dock_icon_returns_before_the_window_is_raised(self, main, monkeypatch):
        # Switching out of Accessory is what gives the app its menu bar back; a window
        # raised first can land behind whatever the user was looking at.
        order: list = []
        monkeypatch.setattr(mw, "show_dock_icon", lambda: order.append("dock") or True)
        monkeypatch.setattr(main, "showNormal", lambda: order.append("window"))
        main.show_from_tray()
        assert order == ["dock", "window"]


class TestWorkspaceTabOrientation:
    """Feature 068 — the novel bar as a left-hand column, and the naming that goes on it.

    Two of these are regressions for Qt behaviour that is easy to miss and impossible to
    see in a unit test that only checks `tabPosition()`: Qt places a vertical tab's close
    button from the transposed frame (top-centre instead of right-edge), and it gives a
    QTabWidget's corner widgets zero geometry entirely when the bar is West/East.
    """

    def _config(self, tmp_path, *, vertical):
        from PySide6.QtCore import QSettings

        config = AppConfig()
        config._s = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        config.workspace_tabs_vertical = vertical
        # An EMPTY library, not the default one. `AppConfig.library_dir` falls back to the
        # real ~/NovelTrans, and a fresh workspace's picker auto-selects the first project
        # it finds there — so without this a test asserting on a fresh tab's label reads
        # whatever novel happens to sort first on the developer's machine.
        library = tmp_path / "empty-library"
        library.mkdir(exist_ok=True)
        config.library_dir = library
        return config

    def _window(self, tmp_path, monkeypatch, *, vertical):
        monkeypatch.setattr(mw, "AppState", lambda: AppState(state_dir=tmp_path))
        return mw.MainWindow(self._config(tmp_path, vertical=vertical))

    def test_the_bar_is_vertical_by_default(self, main):
        from PySide6.QtWidgets import QTabWidget

        assert main.workspaces.tabPosition() is QTabWidget.TabPosition.West
        assert main.workspaces.tabBar().is_vertical is True

    def test_horizontal_setting_puts_the_bar_back_on_top(self, qapp, tmp_path, monkeypatch):
        from PySide6.QtWidgets import QTabWidget

        window = self._window(tmp_path, monkeypatch, vertical=False)
        try:
            assert window.workspaces.tabPosition() is QTabWidget.TabPosition.North
            assert window.workspaces.tabBar().is_vertical is False
            # the vertical override sheet is cleared, so the app-wide rules apply again
            assert window.workspaces.styleSheet() == ""
        finally:
            window.close()

    def test_switching_orientation_keeps_every_tab(self, main):
        """The live-apply guarantee: flipping the setting must not cost tabs or state."""
        ws2 = main._add_workspace()
        main._set_ws_title(main.workspaces.widget(0), "Truyện A — 原文 — a.com")
        main._set_ws_title(ws2, "Truyện B — 原文 — b.com")
        main.workspaces.setCurrentIndex(1)
        before = (
            main.workspaces.count(),
            [main.workspaces.tabText(i) for i in range(main.workspaces.count())],
            [main.workspaces.tabToolTip(i) for i in range(main.workspaces.count())],
            main.workspaces.currentIndex(),
        )

        main.config.workspace_tabs_vertical = False
        main._apply_tab_orientation()
        main.config.workspace_tabs_vertical = True
        main._apply_tab_orientation()

        assert (
            main.workspaces.count(),
            [main.workspaces.tabText(i) for i in range(main.workspaces.count())],
            [main.workspaces.tabToolTip(i) for i in range(main.workspaces.count())],
            main.workspaces.currentIndex(),
        ) == before

    def test_vertical_tabs_are_wide_rows_not_tall_columns(self, main):
        from noveltrans.gui.style import TAB_COLUMN_WIDTH

        bar = main.workspaces.tabBar()
        hint = bar.tabSizeHint(0)
        assert hint.width() == TAB_COLUMN_WIDTH
        assert hint.height() < hint.width()

    def test_the_close_button_sits_at_the_right_edge_of_a_vertical_tab(self, main):
        """Regression: Qt puts it top-centre (x≈86 of 190) using the transposed frame."""
        from PySide6.QtWidgets import QTabBar

        bar = main.workspaces.tabBar()
        bar.resize(bar.sizeHint())
        bar.grab()  # force a real paintEvent, which is where the buttons are placed
        button = bar.tabButton(0, QTabBar.ButtonPosition.RightSide)
        tab = bar.tabRect(0)
        assert button is not None
        assert tab.right() - button.geometry().right() < 12, "button is not at the edge"
        assert tab.top() < button.geometry().center().y() < tab.bottom()

    def test_the_settings_and_new_buttons_are_visible_in_both_orientations(self, main):
        """Regression: Qt gives corner widgets QRect(0,0,0,0) on a West/East bar, so the
        ⚙ and ＋ buttons silently vanish unless they are rehoused."""
        for vertical in (True, False, True):
            main.config.workspace_tabs_vertical = vertical
            main._apply_tab_orientation()
            main.show()
            for button in (main.settings_button, main.new_button):
                assert button.isVisibleTo(main), f"hidden when vertical={vertical}"
                assert button.sizeHint().width() > 0
        main.hide()

    def test_the_tab_label_is_not_hand_truncated(self, main):
        """Elision plus a tooltip replaced the old 24-character chop, so the full name is
        what is stored — and the tooltip is what makes the elided part readable."""
        label = "Xuyên thư thành phản diện — 穿書反派 — twkan.com"
        main._set_ws_title(main.workspaces.widget(0), label)
        assert main.workspaces.tabText(0) == label
        assert main.workspaces.tabToolTip(0) == label
        assert "…" not in main.workspaces.tabText(0)

    def test_a_tab_with_no_novel_has_no_tooltip(self, qapp, tmp_path, monkeypatch):
        """Its "Truyện 1" label is fully visible; a tooltip repeating it is noise.

        Builds its own window because the shared `main` fixture isolates AppState but not
        the library, so its first workspace auto-loads a real novel and is never blank.
        """
        window = self._window(tmp_path, monkeypatch, vertical=True)
        try:
            assert window.workspaces.tabText(0).startswith("Truyện")
            assert window.workspaces.tabToolTip(0) == ""
        finally:
            window.close()

    def test_an_empty_title_leaves_the_default_label_alone(self, qapp, tmp_path, monkeypatch):
        window = self._window(tmp_path, monkeypatch, vertical=True)
        try:
            window._set_ws_title(window.workspaces.widget(0), "")
            assert window.workspaces.tabText(0).startswith("Truyện")
            assert window.workspaces.tabToolTip(0) == ""
        finally:
            window.close()


class TestEditMenu:
    """The Edit menu, and the ambiguity it must not create.

    `test_no_table_owns_a_copy_shortcut` is the important one: a QShortcut and a QAction
    on the same StandardKey inside one window make Qt log "Ambiguous shortcut overload:
    ⌘C" and fire NEITHER. That failure is invisible except as a line on stderr, so it
    gets a structural assertion rather than a manual check.
    """

    def _actions(self, main) -> dict:
        return {a.text().replace("&", ""): a for a in main.edit_menu.actions() if a.text()}

    def test_the_menu_offers_the_standard_edit_commands(self, main):
        assert set(self._actions(main)) == {
            "Hoàn tác",
            "Làm lại",
            "Cắt",
            "Sao chép",
            "Dán",
            "Chọn tất cả",
        }

    def test_every_shortcut_comes_from_a_standard_key(self, main):
        # Never a literal "Ctrl+C": one code path has to give macOS ⌘ and Windows Ctrl.
        for name, key in (
            ("Sao chép", QKeySequence.StandardKey.Copy),
            ("Dán", QKeySequence.StandardKey.Paste),
            ("Cắt", QKeySequence.StandardKey.Cut),
            ("Chọn tất cả", QKeySequence.StandardKey.SelectAll),
            ("Hoàn tác", QKeySequence.StandardKey.Undo),
            ("Làm lại", QKeySequence.StandardKey.Redo),
        ):
            assert self._actions(main)[name].shortcut() == QKeySequence(key)

    def test_no_table_owns_a_copy_shortcut(self, main):
        # The ambiguity guard. enable_cell_copy used to install one of these per table.
        copy_sequence = QKeySequence(QKeySequence.StandardKey.Copy)
        owned = [
            s
            for s in main.findChildren(QShortcut)
            if s.key() == copy_sequence
        ]
        assert owned == []

    def test_copy_acts_on_whatever_has_focus(self, main, qapp):
        table = QTableWidget(1, 1)
        table.setItem(0, 0, QTableWidgetItem("một dòng"))
        table.show()
        QApplication.setActiveWindow(table)
        table.setFocus()
        table.setCurrentCell(0, 0)
        QApplication.clipboard().clear()
        self._actions(main)["Sao chép"].trigger()
        assert QApplication.clipboard().text() == "một dòng"
        table.close()


# --- feature 126: tabs survive a restart; ⏳/⏸/✅ marks on busy tabs -----------------------


def _isolated_config(tmp_path, library_dir):
    from PySide6.QtCore import QSettings

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    config.library_dir = library_dir
    return config


def _make_project(library, title):
    from noveltrans.models import ChapterRef, NovelMeta
    from noveltrans.storage import NovelProject

    library.mkdir(parents=True, exist_ok=True)
    meta = NovelMeta(url=f"https://example.com/{title}", site="example", title=title)
    refs = [ChapterRef(index=0, title="第1章", url="https://example.com/1")]
    project = NovelProject.create(library, meta, refs)
    path = str(project.path)
    project.close()
    return path


class TestTabRestore:
    @pytest.fixture
    def library(self, tmp_path):
        library = tmp_path / "library"
        paths = [_make_project(library, t) for t in ("Một", "Hai", "Ba")]
        return library, paths

    def _window(self, tmp_path, monkeypatch, library):
        monkeypatch.setattr(mw, "AppState", lambda: AppState(state_dir=tmp_path / "state"))
        return mw.MainWindow(_isolated_config(tmp_path, library))

    def _seed(self, tmp_path, tabs, current=0):
        from noveltrans.storage.state import OpenTab

        state = AppState(state_dir=tmp_path / "state")
        state.open_tabs = [OpenTab(p, s) for p, s in tabs]
        state.current_tab = current
        state.save()

    def _paths(self, window):
        return [
            window.workspaces.widget(i).current_project_path()
            for i in range(window.workspaces.count())
        ]

    def _saved(self, tmp_path):
        return AppState(state_dir=tmp_path / "state")

    def test_restores_novels_in_order_on_their_step(self, qapp, tmp_path, monkeypatch, library):
        lib, (one, two, three) = library
        self._seed(tmp_path, [(three, 1), (one, 3)], current=1)
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [three, one]
            assert window.workspaces.currentIndex() == 1
            assert window.workspaces.widget(0).tabs.currentIndex() == 1
            assert window.workspaces.widget(1).tabs.currentIndex() == 3
            assert window.state.last_project == one  # the tab on screen
        finally:
            window.close()

    def test_a_vanished_novel_is_skipped(self, qapp, tmp_path, monkeypatch, library):
        lib, (one, _two, _three) = library
        self._seed(tmp_path, [(str(lib / "gone"), 0), (one, 0)], current=0)
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [one]
        finally:
            window.close()

    def test_a_novel_outside_the_library_is_skipped(self, qapp, tmp_path, monkeypatch, library):
        lib, (one, _two, _three) = library
        elsewhere = _make_project(tmp_path / "other-library", "Ngoài")
        self._seed(tmp_path, [(elsewhere, 0), (one, 0)])
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [one]
        finally:
            window.close()

    def test_a_duplicate_opens_once_without_a_warning(self, qapp, tmp_path, monkeypatch, library):
        lib, (one, two, _three) = library
        warnings = []
        monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: warnings.append(a))
        self._seed(tmp_path, [(one, 0), (two, 0), (one, 2)])
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [one, two]
            assert warnings == []
        finally:
            window.close()

    def test_nothing_to_restore_gives_one_blank_tab(self, qapp, tmp_path, monkeypatch, library):
        """Every novel was closed last time: one blank tab, no auto-picked novel."""
        lib, _paths = library
        self._seed(tmp_path, [])
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [""]
        finally:
            window.close()

    def test_old_state_files_keep_the_single_last_novel(self, qapp, tmp_path, monkeypatch, library):
        lib, (_one, two, _three) = library
        state = AppState(state_dir=tmp_path / "state")
        state.touch_project(two)
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [two]
            assert self._saved(tmp_path).open_tabs is not None  # migrated on first run
        finally:
            window.close()

    def test_a_broken_novel_does_not_block_startup(self, qapp, tmp_path, monkeypatch, library):
        lib, (one, two, _three) = library
        real = Workspace.open_project

        def flaky(self, path, **kw):
            if path == one:
                raise RuntimeError("corrupt")
            return real(self, path, **kw)

        monkeypatch.setattr(Workspace, "open_project", flaky)
        self._seed(tmp_path, [(one, 0), (two, 0)])
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            assert self._paths(window) == [two]
        finally:
            window.close()

    def test_restore_resumes_no_job(self, qapp, tmp_path, monkeypatch, library):
        lib, (one, two, _three) = library
        self._seed(tmp_path, [(one, 0), (two, 0)])
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            for i in range(window.workspaces.count()):
                assert not window.workspaces.widget(i).is_busy(window._job_registry)
        finally:
            window.close()

    def test_every_change_is_saved_at_once(self, qapp, tmp_path, monkeypatch, library):
        from noveltrans.storage.state import OpenTab

        lib, (one, two, three) = library
        self._seed(tmp_path, [(one, 0), (two, 0)])
        window = self._window(tmp_path, monkeypatch, lib)
        try:
            ws3 = window._add_workspace()
            assert self._saved(tmp_path).open_tabs == [
                OpenTab(one),
                OpenTab(two),
            ]  # blank: not saved
            ws3.open_project(three)
            assert self._saved(tmp_path).open_tabs == [OpenTab(one), OpenTab(two), OpenTab(three)]
            window.workspaces.tabBar().moveTab(0, 2)
            assert [t.path for t in self._saved(tmp_path).open_tabs] == [two, three, one]
            window.workspaces.widget(0).tabs.setCurrentIndex(2)
            assert self._saved(tmp_path).open_tabs[0] == OpenTab(two, 2)
            window.workspaces.setCurrentIndex(1)
            assert self._saved(tmp_path).current_tab == 1
            window._close_workspace(1)
            assert [t.path for t in self._saved(tmp_path).open_tabs] == [two, one]
        finally:
            window.close()

    def test_closing_the_window_does_not_shrink_the_saved_list(
        self, qapp, tmp_path, monkeypatch, library
    ):
        lib, (one, two, three) = library
        self._seed(tmp_path, [(one, 0), (two, 0), (three, 0)], current=2)
        window = self._window(tmp_path, monkeypatch, lib)
        window.close()
        window.deleteLater()
        qapp.processEvents()
        saved = self._saved(tmp_path)
        assert [t.path for t in saved.open_tabs] == [one, two, three]
        assert saved.current_tab == 2


class TestRunningMarks:
    @pytest.fixture
    def window(self, qapp, tmp_path, monkeypatch):
        from noveltrans.gui.jobs import JobRegistry

        monkeypatch.setattr(mw, "job_registry", JobRegistry())
        monkeypatch.setattr(mw, "AppState", lambda: AppState(state_dir=tmp_path / "state"))
        window = mw.MainWindow(_isolated_config(tmp_path, tmp_path / "empty-library"))
        window._badge_timer.stop()  # tests drive refreshes by hand
        yield window
        window.close()

    def _busy(self, monkeypatch, ws, busy):
        monkeypatch.setattr(ws, "has_running_workers", lambda: busy)

    def _text(self, window, i=0):
        return window.workspaces.tabText(i), window.workspaces.tabToolTip(i)

    def test_idle_tabs_look_exactly_as_before(self, window):
        window._refresh_running_badges()
        assert self._text(window) == ("Truyện 1", "")

    def test_running_then_done_then_cleared_by_a_click(self, window, monkeypatch):
        ws = window.workspaces.widget(0)
        window._set_ws_title(ws, "Tên Truyện")
        self._busy(monkeypatch, ws, True)
        window._refresh_running_badges()
        text, tip = self._text(window)
        assert text == f"{mw.RUNNING_MARK} Tên Truyện"
        assert tip.startswith("Tên Truyện\n") and "Đang chạy" in tip

        self._busy(monkeypatch, ws, False)
        window._refresh_running_badges()
        assert self._text(window)[0] == f"{mw.DONE_MARK} Tên Truyện"
        window._refresh_running_badges()  # stays done until clicked
        assert self._text(window)[0] == f"{mw.DONE_MARK} Tên Truyện"

        # the tab is already current: a click must still clear it
        window.workspaces.tabBar().tabBarClicked.emit(0)
        assert self._text(window) == ("Tên Truyện", "Tên Truyện")

    def test_switching_tabs_without_a_click_keeps_the_done_mark(self, window, monkeypatch):
        ws = window.workspaces.widget(0)
        window._add_workspace()
        self._busy(monkeypatch, ws, True)
        window._refresh_running_badges()
        self._busy(monkeypatch, ws, False)
        window._refresh_running_badges()
        window.workspaces.setCurrentIndex(0)
        assert self._text(window)[0].startswith(mw.DONE_MARK)

    def test_running_again_overrides_done(self, window, monkeypatch):
        ws = window.workspaces.widget(0)
        for busy in (True, False, True):
            self._busy(monkeypatch, ws, busy)
            window._refresh_running_badges()
        assert self._text(window)[0].startswith(mw.RUNNING_MARK)

    def test_a_tab_that_never_ran_never_shows_done(self, window):
        for _ in range(3):
            window._refresh_running_badges()
        assert self._text(window)[0] == "Truyện 1"

    def test_retitling_while_running_keeps_the_mark(self, window, monkeypatch):
        ws = window.workspaces.widget(0)
        self._busy(monkeypatch, ws, True)
        window._refresh_running_badges()
        window._set_ws_title(ws, "Tên Mới")
        assert self._text(window)[0] == f"{mw.RUNNING_MARK} Tên Mới"

    def test_registry_jobs_name_the_work_and_show_pause(self, window, qapp):
        from tests.test_job_registry import _FakeWorker

        ws = window.workspaces.widget(0)
        registry = window._job_registry
        worker = _FakeWorker()
        job = registry.register(worker, kind="Dịch", novel="x")
        ws.translate_tab._job = job
        qapp.processEvents()  # job_added → deferred refresh, no timer needed
        text, tip = self._text(window)
        assert text.startswith(mw.RUNNING_MARK) and "Đang chạy: Dịch" in tip

        registry.pause(job.id)
        qapp.processEvents()
        text, tip = self._text(window)
        assert text.startswith(mw.PAUSED_MARK) and "(tạm dừng)" in tip

        worker.finished.emit()
        qapp.processEvents()
        assert self._text(window)[0].startswith(mw.DONE_MARK)

    def test_closing_a_running_tab_leaves_no_stale_entry(self, window, monkeypatch):
        ws = window._add_workspace()
        self._busy(monkeypatch, ws, True)
        window._refresh_running_badges()
        monkeypatch.setattr(
            mw.QMessageBox, "question", lambda *a, **k: mw.QMessageBox.StandardButton.Yes
        )
        monkeypatch.setattr(ws, "shutdown", lambda: None)
        window._close_workspace(window.workspaces.indexOf(ws))
        window._refresh_running_badges()
        assert ws not in window._ws_state and ws not in window._ws_shown

    @pytest.mark.parametrize("vertical", [True, False])
    def test_marks_paint_in_both_orientations(self, window, monkeypatch, vertical):
        window.config.workspace_tabs_vertical = vertical
        window._apply_tab_orientation()
        ws = window.workspaces.widget(0)
        self._busy(monkeypatch, ws, True)
        window._refresh_running_badges()
        bar = window.workspaces.tabBar()
        assert not bar.grab().isNull()
        assert bar.tabText(0).startswith(mw.RUNNING_MARK)
