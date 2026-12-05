"""Workspace — one independent crawl/translate/TTS flow (the inner four-tab stack).

MainWindow hosts N of these in an outer tab bar so several novels can be scanned,
downloaded, translated and voiced in parallel. Each workspace owns its own project
selection and its own QThread workers; the shared AppState (recent/last project) is
injected so all workspaces agree on one on-disk state file.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from noveltrans.config import AppConfig
from noveltrans.gui.tab_audio import AudioTab
from noveltrans.gui.tab_export import ExportTab
from noveltrans.gui.tab_scrape import ScrapeTab
from noveltrans.gui.tab_translate import TranslateTab
from noveltrans.gui.tab_video import VideoTab
from noveltrans.storage import AppState


class Workspace(QWidget):
    # loaded novel title → the host updates this workspace's outer tab label
    title_changed = Signal(str)
    # project path opened here → the host registers it for the same-project guard
    project_opened = Signal(str)

    def __init__(self, config: AppConfig, state: AppState, parent=None):
        super().__init__(parent)
        self.config = config
        self.state = state  # shared across all workspaces (one state.json)
        # host guard: (workspace, path) -> may this workspace open that project?
        self._open_guard: Callable[[Workspace, str], bool] | None = None

        self.tabs = QTabWidget()
        self.scrape_tab = ScrapeTab(config)
        self.translate_tab = TranslateTab(config)
        self.export_tab = ExportTab(config)
        self.audio_tab = AudioTab(config)
        self.video_tab = VideoTab(config)
        self.tabs.addTab(self.scrape_tab, "1. Tải truyện")
        self.tabs.addTab(self.translate_tab, "2. Dịch")
        self.tabs.addTab(self.export_tab, "3. Xuất file")
        self.tabs.addTab(self.audio_tab, "4. Nghe audio")
        self.tabs.addTab(self.video_tab, "5. Video")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)

        # A scan/load/download in the scrape tab is the authoritative "project opened"
        # event: it fans out to the sibling pickers, the tab title, and the host guard.
        self.scrape_tab.project_changed.connect(self._on_scrape_project)
        # Relabel on every metadata refresh, not just on open: a novel translated while
        # its tab is already open would otherwise keep showing the pre-translation name
        # until the app restarts. Signal-to-signal — the host does the rest.
        self.scrape_tab.title_changed.connect(self.title_changed)
        # The other pickers only record recency. They must NOT re-refresh here: a
        # picker's refresh() re-emits project_selected, so refreshing from this handler
        # would recurse forever.
        self.translate_tab.picker.project_selected.connect(self.state.touch_project)
        self.export_tab.picker.project_selected.connect(self.state.touch_project)
        self.audio_tab.picker.project_selected.connect(self.state.touch_project)
        self.video_tab.picker.project_selected.connect(self.state.touch_project)

        # the scrape tab consults the host before opening a project (same-project guard)
        self.scrape_tab.can_open_project = self._can_open_project
        # ...and before inserting a chapter, which renumbers rows other tabs' jobs hold
        self.scrape_tab.workspace_busy = self.has_running_workers

        # Every workspace lists the whole library in its pickers so novels opened in
        # other tabs are choosable here too — but with no selection, so a fresh tab
        # doesn't auto-open a novel. Workspace #1 additionally reopens the last project.
        self.populate_lists()

    def set_open_guard(self, guard: "Callable[[Workspace, str], bool]") -> None:
        self._open_guard = guard

    def _can_open_project(self, path: str) -> bool:
        return self._open_guard is None or self._open_guard(self, path)

    def populate_lists(self) -> None:
        library_dir = self.config.library_dir
        for tab in (self.scrape_tab, self.translate_tab, self.export_tab,
                    self.audio_tab, self.video_tab):
            tab.picker.refresh(library_dir, default_to_first=False)

    def _on_scrape_project(self, path: str) -> None:
        self.state.touch_project(path)
        # refresh the *other* pickers so a scan in the scrape tab shows up in the rest
        self.translate_tab.refresh_projects(path)
        self.export_tab.refresh_projects(path)
        self.audio_tab.refresh_projects(path)
        self.video_tab.refresh_projects(path)
        self.title_changed.emit(self.scrape_tab.current_title())
        self.project_opened.emit(path)

    def open_project(self, path: str, *, default_to_first: bool = False) -> bool:
        """Open `path` in every inner tab. True if the scrape tab ended up on `path`.

        With `default_to_first=False` (the default) a path missing from the library opens
        nothing — so a restored tab whose novel moved does not silently become another one.
        """
        if not path and not default_to_first:
            return False
        self.scrape_tab.refresh_recent(select_path=path, default_to_first=default_to_first)
        if path:
            self.translate_tab.refresh_projects(select_path=path)
            self.export_tab.refresh_projects(select_path=path)
            self.audio_tab.refresh_projects(select_path=path)
            self.video_tab.refresh_projects(select_path=path)
        return bool(path) and self.current_project_path() == path

    def reopen_last_project(self) -> None:
        """Reopen the novel from the previous session (first workspace only).

        Kept for state files from before tab restore: falls back to the first novel in
        the library when the last one is gone, as it always has.
        """
        self.open_project(self.state.valid_last_project(), default_to_first=True)

    def current_project_path(self) -> str:
        project = self.scrape_tab.project
        return str(project.path) if project is not None else ""

    def current_title(self) -> str:
        return self.scrape_tab.current_title()

    def current_step(self) -> int:
        return max(0, self.tabs.currentIndex())

    def set_step(self, step: int) -> None:
        self.tabs.setCurrentIndex(max(0, min(step, self.tabs.count() - 1)))

    def _inner_tabs(self) -> tuple:
        return (self.scrape_tab, self.translate_tab, self.export_tab,
                self.audio_tab, self.video_tab)

    def running_jobs(self, registry) -> list:
        """This workspace's jobs still live in `registry`.

        The registry deliberately holds no widget references (jobs.py), so ownership is
        read from the other side: each inner tab keeps the Job it registered. A tab that
        runs two jobs at once remembers only the latest, so this list can be short by
        one; `is_busy` does not depend on it alone.
        """
        jobs, seen = [], set()
        for tab in self._inner_tabs():
            for attr in ("_job", "_push_job"):
                job = getattr(tab, attr, None)
                if job is not None and job.id not in seen and registry.job(job.id) is job:
                    seen.add(job.id)
                    jobs.append(job)
        return jobs

    def is_busy(self, registry) -> bool:
        """Anything running here — workers the tabs track (scans included, which never
        reach the registry) or registry jobs (video uploads etc., which the tabs' own
        `has_running_workers` does not all cover)."""
        return self.has_running_workers() or bool(self.running_jobs(registry))

    def has_running_workers(self) -> bool:
        return any(
            tab.has_running_workers()
            for tab in (self.scrape_tab, self.translate_tab, self.export_tab,
                        self.audio_tab, self.video_tab)
        )

    def shutdown(self) -> None:
        for tab in (self.scrape_tab, self.translate_tab, self.export_tab,
                    self.audio_tab, self.video_tab):
            tab.shutdown()
