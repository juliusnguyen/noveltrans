"""Tab 1 — Scrape / Download: URL -> scan metadata + TOC -> download chapters."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QInputDialog,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from noveltrans.chapter_insert import apply_insert, plan_insert
from noveltrans.config import AppConfig
from noveltrans.discord_unlock import valid_channel_url
from noveltrans.epub_import import EpubBook
from noveltrans.epub_update import KIND_CHANGED, KIND_NEW, KIND_UNSURE, import_entries, plan_update
from noveltrans.gui.description_dialog import DescriptionDialog
from noveltrans.gui.epub_import_dialog import EpubImportDialog
from noveltrans.gui.epub_update_dialog import EpubUpdateDialog
from noveltrans.gui.jobs import job_registry
from noveltrans.gui.keep_awake import track_worker
from noveltrans.gui.local_novel_dialog import AddChaptersDialog, LocalNovelDialog
from noveltrans.gui.notify import clear_dock_badge, request_attention, set_dock_badge
from noveltrans.gui.rename_novel import rename_novel
from noveltrans.gui.supported_sites import SupportedSitesPanel
from noveltrans.gui.widgets import (
    PauseButton,
    CellEditorDelegate,
    ChapterTableModel,
    ProjectPicker,
    add_enable_actions,
    enable_cell_copy,
    sorting_proxy,
    enable_table_sorting,
    source_index,
)
from noveltrans.gui.workers import (
    DownloadWorker,
    EpubReadWorker,
    ScanWorker,
    UnlockWorker,
    _drop_cues,
)
from noveltrans.models import LOCAL_URL_PREFIX, epub_url
from noveltrans.storage import Library, NovelProject
from noveltrans.storage.library import EpubMatch

_MAX_AUTO_UNLOCKS = 3  # consecutive auto-unlocks with no progress before giving up
# Grace period after the /mochuong command is sent before resuming the download.
# "Command sent" isn't "cap lifted": the bot needs a moment to process the code, and
# resuming too soon just re-hits the limit page (burning a fresh single-use code) and
# triggers a redundant second unlock.
_UNLOCK_SETTLE_MS = 6_000


class ScrapeTab(QWidget):
    project_changed = Signal(str)  # project path — other tabs refresh their pickers
    # the novel's name changed (or first arrived) — the workspace tab relabels itself.
    # Separate from project_changed because the NAME can change without the project
    # doing so: the first slot of `novel_label` is the translation, which only exists
    # after a translation run fills it in on a novel that was already open.
    title_changed = Signal(str)

    def __init__(self, config: AppConfig, parent=None):
        super().__init__(parent)
        self.config = config
        self.project: NovelProject | None = None
        # Host veto: returns False if this project is already open in another workspace,
        # so we never open the same SQLite project in two tabs. None = always allowed.
        self.can_open_project: Callable[[str], bool] | None = None
        # Set by the workspace: True while any of its tabs runs a job. Inserting a chapter
        # renumbers rows that a running translate/audio/video job may be holding by idx.
        self.workspace_busy: Callable[[], bool] | None = None
        self._scan_worker: ScanWorker | None = None
        # (project path, chapter indices) of the open novel when a scan starts, so the
        # scan's result can say which chapters it added — see `_reveal_new_chapters`.
        self._pre_scan: tuple[str, set[int]] | None = None
        self._download_worker: DownloadWorker | None = None
        self._unlock_worker: UnlockWorker | None = None
        self._epub_worker: EpubReadWorker | None = None
        # Project path the EPUB being read should update; "" = it is a new import.
        self._epub_target = ""
        self._auto_unlocking = False  # suppress the "download finished" chrome mid-unlock
        self._unlock_attempts = 0  # consecutive auto-unlocks with no chapter progress
        # last daily-limit hit, kept so the manual fallback can still offer the code
        # even when auto-unlock is what failed
        self._last_limit_message = ""
        self._last_limit_code = ""
        # Delays the post-unlock resume so the bot has time to lift the cap; owned by
        # self so shutdown() can stop it before the widget is torn down.
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        # Resume after an unlock re-runs the download with the SAME scope that was
        # interrupted (stored below), not always "all pending".
        self._resume_timer.timeout.connect(self._launch_download)
        # Current download scope: 0-based inclusive [start, end] and whether to
        # force re-fetch. Defaults = the whole novel (plain "download all").
        self._dl_start = 0
        self._dl_end: int | None = None
        self._dl_force = False
        # An explicit, scattered set of chapters — the residue repair. Held alongside the
        # range because the unlock's resume path re-launches from this stored scope, and
        # forgetting it there would turn an interrupted repair into a full re-download.
        self._dl_indices: list[int] | None = None

        # --- recent projects row: continue a novel without pasting its URL
        self.picker = ProjectPicker()
        self.picker.project_selected.connect(self._load_project)
        recent_row = QHBoxLayout()
        recent_row.addWidget(QLabel("Truyện gần đây:"))
        recent_row.addWidget(self.picker, stretch=1)

        # --- URL row
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(
            "Dán URL trang tiểu thuyết, ví dụ: https://medoctruyen.vn/tu-bao-tien-bon"
        )
        self.scan_button = QPushButton("Quét")
        self.scan_button.setProperty("primary", True)
        self.scan_button.clicked.connect(self._start_scan)
        self.url_edit.returnPressed.connect(self._start_scan)
        # Starting your own novel is the same kind of act as starting one from a URL, so
        # it lives on the same row rather than behind a menu.
        self.local_button = QPushButton("✍️ Truyện tự viết")
        self.local_button.setToolTip("Tạo truyện do bạn tự viết (không cần link nguồn).")
        self.local_button.clicked.connect(self._create_local_novel)
        self.epub_button = QPushButton("📖 Thêm từ EPUB")
        self.epub_button.setToolTip(
            "Thêm một file EPUB trên máy làm truyện mới, hoặc cập nhật truyện đã thêm từ "
            "bản cũ của file đó."
        )
        self.epub_button.clicked.connect(self._import_epub)
        url_row = QHBoxLayout()
        url_row.addWidget(self.url_edit, stretch=1)
        url_row.addWidget(self.scan_button)
        url_row.addWidget(self.local_button)
        url_row.addWidget(self.epub_button)

        # --- metadata panel
        self.title_label = QLabel("—")
        self.author_label = QLabel("—")
        self.count_label = QLabel("—")
        # Long names wrap instead of widening the whole tab.
        self.title_label.setWordWrap(True)
        self.author_label.setWordWrap(True)
        self.desc_label = QLabel("—")
        self.desc_label.setWordWrap(True)
        self.desc_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        # The description used to be a height-capped label, so anything past ~5 lines was
        # simply cut off. The cap now lives on a scroll area instead: the box stays the same
        # height (the chapter table keeps its room) and the overflow scrolls.
        self.desc_scroll = QScrollArea()
        self.desc_scroll.setWidget(self.desc_label)
        self.desc_scroll.setWidgetResizable(True)  # label tracks the width, so it wraps
        self.desc_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.desc_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.desc_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.desc_scroll.setMaximumHeight(90)
        # Transparent, so the row still reads as a plain form value.
        self.desc_scroll.setStyleSheet("QScrollArea { background: transparent; }")
        self.desc_scroll.viewport().setAutoFillBackground(False)
        self.desc_label.setAutoFillBackground(False)
        # Let the user select/copy the title, author and description (e.g. for a video
        # title/description). QLabels aren't selectable by default.
        _selectable = (
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        for _label in (self.title_label, self.author_label, self.count_label, self.desc_label):
            _label.setTextInteractionFlags(_selectable)
        # Renaming the NOVEL sits on the same row that shows its name — and one form row
        # below where renaming a CHAPTER already lives (`set_title_editable`), so the two
        # renames are found in the same place rather than one here and one in the Video tab.
        self.rename_button = QPushButton("✏️ Đổi tên")
        self.rename_button.setToolTip("Đổi tên truyện (tên hiển thị ở mọi nơi)")
        self.rename_button.setEnabled(False)
        self.rename_button.clicked.connect(self._rename_novel)
        # A container WIDGET, not a bare layout: QFormLayout does not propagate
        # height-for-width from a nested layout, so a wrapped title was clipped to one line.
        title_row = QWidget()
        title_layout = QHBoxLayout(title_row)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.addWidget(self.title_label, stretch=1)
        title_layout.addWidget(self.rename_button, alignment=Qt.AlignmentFlag.AlignTop)

        self.desc_button = QPushButton("✏️ Sửa mô tả")
        self.desc_button.setToolTip("Sửa mô tả truyện (dùng khi xuất file)")
        self.desc_button.setEnabled(False)
        self.desc_button.clicked.connect(self._edit_description)
        desc_row = QWidget()
        desc_layout = QHBoxLayout(desc_row)
        desc_layout.setContentsMargins(0, 0, 0, 0)
        desc_layout.addWidget(self.desc_scroll, stretch=1)
        desc_layout.addWidget(self.desc_button, alignment=Qt.AlignmentFlag.AlignTop)

        meta_box = QGroupBox("Thông tin truyện")
        meta_form = QFormLayout(meta_box)
        meta_form.addRow("Tên truyện:", title_row)
        meta_form.addRow("Tác giả:", self.author_label)
        meta_form.addRow("Số chương:", self.count_label)
        meta_form.addRow("Mô tả:", desc_row)

        # --- chapter table
        self.model = ChapterTableModel(self)
        # Renaming lives here rather than in the Dịch tab: this is where the chapter list
        # arrives, and a wrong name is easiest to fix before anything is built on it.
        self.model.set_title_editable(True)
        self.model.title_edited.connect(self._on_title_edited)
        self.model.enabled_toggled.connect(self._on_enabled_toggled)
        self.model.enabled_batch_toggled.connect(self._on_enabled_batch_toggled)
        self.table = QTableView()
        # A proxy, so the header sorts the view without ever reordering the chapter list
        # itself. Every read of a row goes through source_index / source_rows — a view row
        # is a position on screen, a chapter is a row in the model, and they are the same
        # number only until the user clicks a header.
        self.proxy = sorting_proxy(self.model, self)
        self.table.setModel(self.proxy)
        enable_table_sorting(self.table, config=config, list_id="chapters.scrape")
        # Without this the styled QLineEdit editor is taller than the row and the title
        # is clipped mid-glyph while you type.
        self.table.setItemDelegate(CellEditorDelegate(self.table))
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        # Ctrl+C copies a cell; the right-click menu also offers "download from here"
        # / "only this chapter" and skip/re-enable via the extra_actions hook (see
        # _table_context_actions).
        enable_cell_copy(self.table, extra_actions=self._table_context_actions)

        # --- download row
        # A hand-written novel has no TOC to scan, so chapters are created here. It has
        # to be a button and not just a context-menu item: a brand-new local novel has no
        # rows at all, and the table's menu only opens over a valid one.
        self.add_chapter_button = QPushButton("＋ Thêm chương")
        self.add_chapter_button.setToolTip("Thêm chương cho truyện tự viết (mỗi dòng một tên).")
        self.add_chapter_button.setVisible(False)
        self.add_chapter_button.clicked.connect(self._add_chapters)
        self.epub_update_button = QPushButton("🔄 Cập nhật từ EPUB")
        self.epub_update_button.setToolTip(
            "Đọc lại file EPUB của truyện này và thêm các chương mới vào cuối truyện."
        )
        self.epub_update_button.setVisible(False)
        self.epub_update_button.clicked.connect(lambda: self._update_from_epub())
        self.download_button = QPushButton("Tải các chương")
        self.download_button.setProperty("primary", True)
        self.download_button.setEnabled(False)
        self.download_button.clicked.connect(self._download_all)
        # timotxt scrambles a random subset of characters per response. The adapter now
        # re-fetches to recover them, but chapters downloaded before that shipped kept
        # whatever the one draw happened to garble — this repairs those in place.
        self.repair_button = QPushButton("Sửa chương lỗi ký tự")
        self.repair_button.setToolTip(
            "Tìm các chương còn ký tự chưa giải mã được từ trang nguồn và tải lại chúng."
        )
        self.repair_button.setVisible(False)
        self.repair_button.clicked.connect(self._repair_residue)
        self.cancel_button = QPushButton("Dừng")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_download)
        self.pause_button = PauseButton()
        self.progress = QProgressBar()
        self.progress.setFormat("%v / %m chương")
        self.status_label = QLabel("")
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        download_row = QHBoxLayout()
        download_row.addWidget(self.add_chapter_button)
        download_row.addWidget(self.epub_update_button)
        download_row.addWidget(self.download_button)
        download_row.addWidget(self.repair_button)
        download_row.addWidget(self.cancel_button)
        download_row.addWidget(self.pause_button)
        download_row.addWidget(self.progress, stretch=1)

        # --- range row: download a chosen span of chapters (1-based chapter numbers)
        self.range_from = QSpinBox()
        self.range_from.setMinimum(1)
        self.range_from.setMaximum(1)
        self.range_to = QSpinBox()
        self.range_to.setMinimum(1)
        self.range_to.setMaximum(1)
        self.range_button = QPushButton("Tải khoảng")
        self.range_button.setEnabled(False)
        self.range_button.clicked.connect(self._download_range)
        range_row = QHBoxLayout()
        range_row.addWidget(QLabel("Tải khoảng chương — từ"))
        range_row.addWidget(self.range_from)
        range_row.addWidget(QLabel("đến"))
        range_row.addWidget(self.range_to)
        range_row.addWidget(self.range_button)
        range_row.addStretch(1)
        range_row.addWidget(
            QLabel("(hoặc chuột phải một chương để tải từ đó)"),
        )

        layout = QVBoxLayout(self)
        layout.addLayout(recent_row)
        layout.addLayout(url_row)
        # Supported sites sit beside the info box: tab 1 is where a URL gets pasted, so this
        # is where the user wonders which sites work.
        self.meta_box = meta_box
        self.sites_panel = SupportedSitesPanel()
        info_row = QHBoxLayout()
        info_row.addWidget(meta_box, stretch=1)
        info_row.addWidget(self.sites_panel)
        layout.addLayout(info_row)
        layout.addWidget(self.table, stretch=1)
        layout.addLayout(download_row)
        layout.addLayout(range_row)
        layout.addWidget(self.status_label)

    # --------------------------------------------------------- load existing

    def refresh_recent(self, select_path: str = "", default_to_first: bool = True) -> None:
        """Re-list library projects in the picker; optionally select one.

        `default_to_first=False` opens nothing when `select_path` is not in the library —
        restoring several saved tabs must never make them all open the first novel.
        """
        self.picker.refresh(self.config.library_dir, select_path, default_to_first=default_to_first)

    def _select_in_picker(self, path: str) -> None:
        """Set the recent picker to `path` (or blank) without re-triggering a load."""
        self.picker.blockSignals(True)
        self.picker.setCurrentIndex(self.picker.findData(path) if path else -1)
        self.picker.blockSignals(False)

    def _load_project(self, path: str) -> None:
        """Open an existing project (no network) so work can just continue."""
        if not path:
            return
        if self.project is not None and str(self.project.path) == path:
            return
        # Refuse if another workspace already owns this project — revert the picker to
        # the current project (or blank) so nothing gets opened twice.
        if self.can_open_project is not None and not self.can_open_project(path):
            self._select_in_picker(str(self.project.path) if self.project else "")
            return
        if self.project is not None:
            self.project.close()
        self.project = NovelProject.open(path)
        self._apply_project_ui()
        self.project_changed.emit(path)

    def _is_local(self) -> bool:
        return self.project is not None and self.project.meta.is_local

    def _is_timotxt(self) -> bool:
        """Whether the open project came from timotxt.

        Deliberately site-gated rather than general. "Hangul in a chapter body" only means
        damage because timotxt substitutes Hangul for Han; anywhere else it is just text —
        a novel quoting Korean, or some future Korean-source adapter — and offering to
        re-download those chapters would destroy good translations for nothing.

        Two signals because either alone can go stale: `meta.site` is written at creation
        and refreshed by every re-scan, and `meta.url` is pinned to the canonical form by
        the adapter's own `read_url`, so a project whose `site` predates an adapter rename
        is still recognised.
        """
        from noveltrans.scrapers.timotxt import TimotxtAdapter

        if self.project is None:
            return False
        meta = self.project.meta
        return meta.site == TimotxtAdapter.name or TimotxtAdapter.matches(meta.url or "")

    def _residue_chapters(self) -> list:
        """Downloaded chapters whose stored text still holds undecodable characters."""
        from noveltrans.scrapers.timotxt import needs_refetch

        if self.project is None or not self._is_timotxt():
            return []
        return [c for c in self.project.chapters() if c.content and needs_refetch(c.content)]

    def _repair_residue(self) -> None:
        """Re-download chapters that were stored with characters the decoder missed.

        Their translations go too, unconditionally. The damage is NOT detectable in the
        translation: in the report that prompted this, the model met an undecodable glyph
        and emitted a plausible-looking Han character that appears nowhere in the source —
        it could as easily have emitted a plausible Vietnamese word that no scan could
        find. So residue in the source means the translation derived from it is
        untrustworthy, full stop. Audio goes with it, because `pending_audio` re-queues on
        an empty path or a voice/source mismatch and never on the translation changing —
        leaving it would let the video pipeline consume audio read from the bad text.

        Cleared up front rather than per-chapter as bodies land: that keeps it to one
        transaction on this thread instead of writing to the database while the worker
        writes to it. The cost is that a failed re-download leaves a chapter with bad
        content and an empty translation — but that state is loud (nothing downstream can
        consume an empty translation, and this detector still flags it), whereas keeping
        the old translation would be silently wrong.
        """
        running = self._download_worker is not None and self._download_worker.isRunning()
        if self.project is None or running:
            return
        damaged = self._residue_chapters()
        if not damaged:
            QMessageBox.information(
                self,
                "Không có gì cần sửa",
                "Không tìm thấy chương nào còn ký tự lỗi.",
            )
            return

        indices = [c.index for c in damaged]
        translated = sum(1 for c in damaged if c.translated)
        voiced = sum(1 for c in damaged if c.audio_path)
        lines = [
            f"Tìm thấy {len(damaged)} chương còn ký tự chưa giải mã được từ trang timotxt.",
            "",
            f"• Sẽ tải lại {len(damaged)} chương này từ trang web.",
        ]
        if translated:
            lines.append(
                f"• {translated} chương trong số đó đã dịch — bản dịch sẽ bị xoá (kể cả "
                "sửa tay và bản viết lại) vì nó được dịch từ nội dung lỗi. Tải xong hãy "
                "bấm “Dịch” ở tab Dịch để dịch lại."
            )
        if voiced:
            lines.append(
                f"• {voiced} chương đã có audio — audio cũng sẽ bị xoá và cần tạo lại."
            )
        lines += ["", "Tiếp tục chứ?"]
        if QMessageBox.question(self, "Sửa chương lỗi ký tự", "\n".join(lines)) != (
            QMessageBox.StandardButton.Yes
        ):
            return

        self.project.clear_translations(indices)
        self.project.clear_audio(indices=indices)
        self._reload_table()
        self._begin_download(0, None, True, indices=indices)

    def _apply_project_ui(self) -> None:
        """Show the open project and set the chrome its kind supports.

        A local novel has nothing to scan and nothing to fetch, so the whole download
        half of this tab is switched off and the "Thêm chương" button takes its place.
        The URL box is *blanked but left enabled* — it is still how you scan a different
        novel while this one is open, and showing `local://3f9c…` would only invite
        someone to press Quét on it.
        """
        if self.project is None:
            return
        meta = self.project.meta
        local = meta.is_local
        self.url_edit.setText("" if local else meta.url)
        self._show_meta(meta)
        self._reload_table()
        counts = self.project.counts()
        self.count_label.setText(str(counts["total"]))
        self.download_button.setEnabled(not local)
        self.range_button.setEnabled(not local)
        self.range_from.setEnabled(not local)
        self.range_to.setEnabled(not local)
        self.add_chapter_button.setVisible(local)
        self.epub_update_button.setVisible(meta.is_epub_import)
        self.repair_button.setVisible(self._is_timotxt())
        if meta.is_epub_import:
            self.status_label.setText(
                f"Truyện từ EPUB: {counts['total']} chương, "
                f"{counts['downloaded']} đã có nội dung. Sang tab Dịch để dịch. "
                "File EPUB có chương mới thì bấm “Cập nhật từ EPUB”."
            )
        elif local:
            self.status_label.setText(
                f"Truyện tự viết: {counts['total']} chương, "
                f"{counts['downloaded']} đã có nội dung. Thêm chương ở đây, rồi dán nội "
                "dung vào ô “Bản gốc” ở tab Dịch."
            )
        else:
            self.status_label.setText(
                f"Đang làm: {counts['downloaded']}/{counts['total']} chương đã tải, "
                f"{counts['translated']} đã dịch. Bấm 'Quét' nếu truyện có chương mới."
            )

    # ---------------------------------------------------------- self-written

    def _create_local_novel(self) -> None:
        """Create a novel with no source website and open it in this tab."""
        dialog = LocalNovelDialog(self)
        if dialog.exec() != LocalNovelDialog.DialogCode.Accepted:
            return
        project = Library(self.config.library_dir).create_local_project(dialog.meta())
        path = str(project.path)
        project.close()  # _load_project opens it again; never hold two handles
        self.refresh_recent(select_path=path)
        self._load_project(path)

    # --------------------------------------------------------- EPUB import

    def _import_epub(self) -> None:
        """Pick an EPUB and read it in the background; `_on_epub_parsed` takes over."""
        if self.has_running_workers():
            QMessageBox.information(
                self, "Đang bận", "Hãy đợi việc đang chạy ở tab này xong rồi thêm file EPUB."
            )
            return
        path, _filter = QFileDialog.getOpenFileName(
            self, "Chọn file EPUB", "", "EPUB (*.epub)"
        )
        if path:
            self._read_epub(path)

    def _read_epub(self, path: str, target: str = "") -> None:
        """Parse `path` in the background, as an update of project `target` if given."""
        self._epub_target = target
        previous_status = self.status_label.text()
        buttons = (self.scan_button, self.local_button, self.epub_button, self.epub_update_button)
        for button in buttons:
            button.setEnabled(False)
        self.status_label.setText("Đang đọc file EPUB…")

        def restore() -> None:
            for button in buttons:
                button.setEnabled(True)

        def done() -> None:
            restore()
            self.status_label.setText(previous_status)

        worker = self._epub_worker = EpubReadWorker(path)
        # Restored before the dialogs open, so cancelling one leaves nothing to undo.
        worker.parsed.connect(done)
        worker.failed.connect(done)
        worker.parsed.connect(self._on_epub_parsed)
        worker.failed.connect(self._on_epub_failed)
        worker.finished.connect(restore)
        worker.start()

    def _on_epub_failed(self, message: str) -> None:
        QMessageBox.warning(self, "Không đọc được EPUB", message)

    def _on_epub_parsed(self, book: EpubBook) -> None:
        worker, target = self._epub_worker, self._epub_target
        path = ""
        if worker is not None:
            if worker.cancelled:
                return  # the window is closing
            # `parsed` arrives while the thread is still unwinding, which would make this
            # tab look busy with the very read that has just finished.
            worker.wait()
            path = worker.path
        if target:
            if self.project is not None and str(self.project.path) == target:
                self._offer_epub_update(book, path)
            else:
                self.status_label.setText("Đã chuyển sang truyện khác nên không cập nhật EPUB.")
            return

        library = Library(self.config.library_dir)
        url = epub_url(book.file_hash)
        match = self._best_epub_match(library.find_epub_matches(book))
        if match is not None and match.exact:
            choice = self._ask_existing_epub(match.name)
            if choice == "open":
                self.refresh_recent(select_path=str(match.path))
            if choice != "copy":
                return
            url = epub_url(book.file_hash, copy=True)
        elif match is not None:
            choice = self._ask_epub_version(match.name)
            if choice == "update":
                self.refresh_recent(select_path=str(match.path))
                # Not opened: another workspace holds it, and has already said so.
                if self.project is not None and self.project.path == match.path:
                    self._offer_epub_update(book, path)
            if choice != "new":
                return

        dialog = EpubImportDialog(book, self)
        if dialog.exec() != EpubImportDialog.DialogCode.Accepted:
            return
        chapters = dialog.chapters()
        entries = import_entries(book, dialog.chosen())
        try:
            project = library.create_imported_project(
                dialog.meta(url),
                chapters,
                lambda p: p.save_epub_record(book.file_hash, path, book.title, entries),
            )
        except Exception as exc:  # disk full, folder taken, … — already cleaned up
            QMessageBox.warning(self, "Không thêm được truyện", str(exc))
            return
        path = str(project.path)
        project.close()  # the picker opens it again; never hold two handles
        # Selecting it in the picker is what loads it — calling `_load_project` as well
        # would show the "đang mở ở tab khác" warning twice.
        self.refresh_recent(select_path=path)
        if self.project is not None and str(self.project.path) == path:
            self.status_label.setText(
                f"Đã thêm {len(chapters)} chương từ EPUB. Sang tab Dịch để dịch."
            )

    def _best_epub_match(self, matches: list[EpubMatch]) -> EpubMatch | None:
        """The best match; between equally exact ones, the novel that is open wins."""
        if not matches:
            return None
        if self.project is not None:
            for match in matches:
                if match.exact == matches[0].exact and match.path == self.project.path:
                    return match
        return matches[0]

    # --------------------------------------------------------- EPUB update

    def _epub_update_blocked(self) -> bool:
        if not self._insert_busy():
            return False
        QMessageBox.information(
            self,
            "Đang bận",
            "Đang có tác vụ chạy trên truyện này (tải/dịch/audio/video). "
            "Hãy dừng hoặc chờ xong rồi cập nhật từ EPUB.",
        )
        return True

    def _update_from_epub(self, pick: bool = False) -> None:
        """Read the open novel's EPUB again; asks for the file when it is not where it was."""
        if self.project is None or not self.project.meta.is_epub_import:
            return
        if self._epub_update_blocked():
            return
        target = str(self.project.path)
        path = self.project.epub_record().path
        if pick or not path or not Path(path).is_file():
            folder = next((p for p in Path(path).parents if p.is_dir()), None) if path else None
            path, _filter = QFileDialog.getOpenFileName(
                self, "Chọn file EPUB của truyện này", str(folder or ""), "EPUB (*.epub)"
            )
        if path:
            self._read_epub(path, target)

    def _offer_epub_update(self, book: EpubBook, path: str) -> None:
        """Show what `book` adds to the open novel, and add what the user ticks."""
        project = self.project
        if project is None or self._epub_update_blocked():
            return
        record = project.epub_record()
        plan = plan_update(record, book)
        name = project.meta.display_name()
        if not plan.same_book and not self._confirm_other_book(name, book.title):
            return
        if not plan.count(KIND_NEW, KIND_UNSURE):
            if plan.same_book:
                project.remember_epub_file(book.file_hash, path, book.title)
            choice = self._ask_nothing_new(name, Path(path).name, plan)
            if choice == "pick":
                self._update_from_epub(pick=True)
            if choice != "details":
                return

        dialog = EpubUpdateDialog(plan, name, Path(path).name, self)
        if dialog.exec() != EpubUpdateDialog.DialogCode.Accepted:
            return
        # The dialog may have been open for a while.
        if self.project is not project or self._epub_update_blocked():
            return
        chosen = dialog.chosen()
        chapters = [(plan.items[i].chapter.title, plan.items[i].chapter.text) for i in chosen]
        before = (str(project.path), {c.index for c in project.chapters()})
        try:
            added = project.apply_epub_update(
                record,
                chapters,
                plan.entries(chosen),
                file_hash=book.file_hash,
                path=path,
                book_title=book.title,
            )
        except Exception as exc:  # noqa: BLE001 — rolled back, nothing was added
            QMessageBox.warning(
                self, "Cập nhật thất bại", f"Không thêm được chương: {exc}\nKhông có gì thay đổi."
            )
            return
        self._pre_scan = before
        self._apply_project_ui()
        self._reveal_new_chapters(str(project.path))
        self.status_label.setText(
            f"+{len(added)} chương mới từ EPUB — đã chọn sẵn trong bảng. Sang tab Dịch để dịch."
        )
        self.project_changed.emit(str(project.path))

    def _confirm_other_book(self, name: str, book_title: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Có vẻ là sách khác")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"File “{book_title}” hầu như không có chương nào giống truyện “{name}”.\n"
            "Vẫn xem danh sách chương để thêm vào truyện này?"
        )
        view_button = box.addButton("Vẫn xem", QMessageBox.ButtonRole.AcceptRole)
        cancel_button = box.addButton("Huỷ", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        return box.clickedButton() is view_button

    def _ask_nothing_new(self, name: str, file_name: str, plan) -> str:
        """No new chapter: "pick" another file, see the "details", or ""."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Không có chương mới")
        box.setTextFormat(Qt.TextFormat.PlainText)
        text = f"File {file_name} không có chương mới nào cho truyện “{name}”."
        changed = plan.count(KIND_CHANGED)
        if changed:
            text += f"\n{changed} chương có nội dung khác bản trong app (không ghi đè)."
        box.setText(text)
        ok_button = box.addButton("Đóng", QMessageBox.ButtonRole.AcceptRole)
        pick_button = box.addButton("Chọn file khác…", QMessageBox.ButtonRole.ActionRole)
        choices = {pick_button: "pick"}
        if changed or any(item.addable for item in plan.items):
            details = box.addButton("Xem chi tiết", QMessageBox.ButtonRole.ActionRole)
            choices[details] = "details"
        box.setDefaultButton(ok_button)
        box.setEscapeButton(ok_button)
        box.exec()
        return choices.get(box.clickedButton(), "")

    def _ask_epub_version(self, name: str) -> str:
        """A newer version of a known file: "update" that novel, import "new", or ""."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Truyện này đã có trong thư viện")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"File này có vẻ là bản khác của truyện đã có: {name}")
        update_button = box.addButton("Cập nhật truyện này", QMessageBox.ButtonRole.AcceptRole)
        new_button = box.addButton("Thêm thành truyện mới", QMessageBox.ButtonRole.ActionRole)
        cancel_button = box.addButton("Huỷ", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(update_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        return {update_button: "update", new_button: "new"}.get(box.clickedButton(), "")

    def _ask_existing_epub(self, name: str) -> str:
        """This exact file was imported before: "open" it, import a "copy", or ""."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("File EPUB đã có trong thư viện")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"File này đã được thêm trước đây: {name}")
        open_button = box.addButton("Mở truyện đã có", QMessageBox.ButtonRole.AcceptRole)
        copy_button = box.addButton("Thêm bản nữa", QMessageBox.ButtonRole.ActionRole)
        cancel_button = box.addButton("Huỷ", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(open_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        return {open_button: "open", copy_button: "copy"}.get(box.clickedButton(), "")

    def _add_chapters(self) -> None:
        if self.project is None or not self._is_local():
            return
        dialog = AddChaptersDialog(self)
        if dialog.exec() != AddChaptersDialog.DialogCode.Accepted:
            return
        indices = self.project.add_chapters(dialog.titles())
        if not indices:
            return
        self._reload_table()
        row = self.model.row_for_index(indices[0])
        if row is not None:
            # selectRow/scrollTo speak VIEW rows: under a sort the new chapter is wherever
            # the current ordering puts it, not at the bottom.
            view_index = self.proxy.mapFromSource(self.model.index(row, self.model.TITLE_COLUMN))
            self.table.selectRow(view_index.row())
            self.table.scrollTo(view_index)
        self.count_label.setText(str(self.project.counts()["total"]))
        self.status_label.setText(
            f"Đã thêm {len(indices)} chương. Dán nội dung vào ô “Bản gốc” ở tab Dịch."
        )
        self.project_changed.emit(str(self.project.path))

    def _insert_busy(self) -> bool:
        """True while anything may be holding this novel's chapters by idx.

        The job registry covers every workspace (another window can have the same novel
        open in its Dịch tab); the workspace hook and this tab's own workers cover jobs
        that never registered.
        """
        if self.has_running_workers():
            return True
        if self.workspace_busy is not None and self.workspace_busy():
            return True
        novel = self._job_novel()
        return bool(novel) and any(job.novel == novel for job in job_registry.jobs())

    def _insert_chapter(self, ref_idx: int, below: bool) -> None:
        """Insert a hand-made chapter above or below chapter `ref_idx` (feature 104)."""
        if self.project is None:
            return
        if self._insert_busy():
            QMessageBox.information(
                self,
                "Đang bận",
                "Đang có tác vụ chạy trên truyện này (tải/dịch/audio/video). "
                "Hãy dừng hoặc chờ xong rồi chèn chương.",
            )
            return
        if below:
            at = ref_idx + 1
        elif ref_idx > 0 and self.project.chapter(ref_idx - 1) is None:
            at = ref_idx - 1  # a hole right above: fill it, nothing gets renumbered
        else:
            at = ref_idx
        where = "dưới" if below else "trên"
        title, ok = QInputDialog.getText(
            self, "Thêm chương", f"Tên chương mới (chèn {where} chương {ref_idx + 1}):"
        )
        title = title.strip()
        if not ok or not title:
            return
        plan = plan_insert(self.project, at, title, ref_idx, below=below)
        if plan.collisions:
            QMessageBox.warning(
                self,
                "Không thể chèn chương",
                f"Không thể đổi tên vì trùng file đã có: {plan.collisions[0].name}. "
                "Hãy xoá/đổi tên file đó rồi thử lại.",
            )
            return
        question = self._insert_question(plan)
        if question:
            answer = QMessageBox.question(self, "Thêm chương", question)
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            warnings = apply_insert(self.project, plan)
        except Exception as exc:  # noqa: BLE001 — apply_insert rolled everything back
            QMessageBox.warning(
                self, "Chèn chương thất bại", f"Không chèn được: {exc}. Không có gì thay đổi."
            )
            return
        if warnings:
            QMessageBox.warning(self, "Thêm chương", "\n".join(warnings))
        self._reload_table()
        row = self.model.row_for_index(at)
        if row is not None:
            # VIEW rows, as in _add_chapters: under a sort the new row is wherever the
            # current ordering puts it.
            view_index = self.proxy.mapFromSource(self.model.index(row, self.model.TITLE_COLUMN))
            self.table.selectRow(view_index.row())
            self.table.scrollTo(view_index)
        self.count_label.setText(str(self.project.counts()["total"]))
        status = f"Đã chèn chương {at + 1}. Dán nội dung vào ô “Bản gốc” ở tab Dịch."
        if not self._is_local():
            status += (
                " Chương này không có trên trang nguồn nên sẽ không được tải; "
                "lần quét sau vẫn giữ nguyên vị trí."
            )
        if plan.affected:
            status += " Phần video có chương mới đã được đánh dấu — xem tab Video."
        self.status_label.setText(status)
        self.project_changed.emit(str(self.project.path))

    @staticmethod
    def _insert_question(plan) -> str:
        """What the confirm dialog says, or "" when the insert changes nothing else."""
        shift = plan.shift
        lines = []
        if plan.renumbers:
            n, q = shift.new_num, shift.last_shifted
            moved = (
                f"chương {n}–{q} sẽ thành {n + 1}–{q + 1}" if q > n
                else f"chương {n} sẽ thành chương {n + 1}"
            )
            files = f" (đổi tên {plan.audio_renames} file audio)" if plan.audio_renames else ""
            lines.append(f"Chương mới sẽ là chương {n}; {moved}{files}.")
        for part in plan.affected:
            if part.old is None:
                lines.append("• Video toàn truyện sẽ cần render lại.")
                continue
            (a, b), (na, nb) = part.old, part.new
            lines.append(
                f"• Phần video chương {a}–{b} sẽ thành chương {na}–{nb} và được đánh dấu "
                "“có chương mới chèn” — cần render lại ở tab Video."
            )
            if part.uploaded:
                lines.append("   ⚠️ Phần này đã tải lên YouTube: video đã đăng không tự đổi.")
        if plan.renamed_parts:
            lines.append(
                f"• {plan.renamed_parts} phần video sau đó được đổi tên theo số chương mới "
                "(nội dung không đổi); bản sao trên OneDrive sẽ được tải lại theo tên mới."
            )
        for path in plan.delete_merged:
            lines.append(f"• File audio gộp {path.name} sẽ bị xoá (ghép lại sau ở tab Audio).")
        if not lines:
            return ""
        return "\n".join(lines) + "\n\nTiếp tục?"

    def _delete_chapter(self, idx: int) -> None:
        """Remove one hand-made chapter, and the audio nothing points at any more.

        Hand-made means every chapter of a local novel, or one inserted into a scraped
        novel — a scraped chapter would only come back with the next scan.
        """
        if self.project is None:
            return
        chapter = self.project.chapter(idx)
        if chapter is None or not (self._is_local() or chapter.is_manual):
            return
        question = f"Xoá chương {idx + 1} — “{chapter.title}”?"
        if chapter.has_audio:
            question += "\n\nFile audio của chương này cũng sẽ bị xoá."
        answer = QMessageBox.question(self, "Xoá chương", question)
        if answer != QMessageBox.StandardButton.Yes:
            return
        deleted = self.project.delete_chapter(idx)
        if deleted is None:
            return
        if deleted.audio_path:
            audio = self.project.path / deleted.audio_path
            audio.unlink(missing_ok=True)
            _drop_cues(audio)  # stale cues describe a take that no longer exists
        self._reload_table()
        self.count_label.setText(str(self.project.counts()["total"]))
        self.status_label.setText(f"Đã xoá chương {idx + 1}.")
        self.project_changed.emit(str(self.project.path))

    # ------------------------------------------------------------------ scan

    def _start_scan(self) -> None:
        url = self.url_edit.text().strip()
        if not url:
            return
        # Nothing serves local://; refuse before building a worker so the user gets
        # silence rather than "Chưa hỗ trợ trang web này".
        if url.startswith(LOCAL_URL_PREFIX):
            return
        # Enter in the URL box gets here even while the button is disabled.
        if self._epub_worker is not None and self._epub_worker.isRunning():
            return
        self.scan_button.setEnabled(False)
        self.download_button.setEnabled(False)
        self.range_button.setEnabled(False)
        self.status_label.setText("Đang quét metadata và mục lục…")
        self._pre_scan = (
            (str(self.project.path), {c.index for c in self.project.chapters()})
            if self.project is not None
            else None
        )

        self._scan_worker = ScanWorker(
            url,
            self.config.library_dir,
            self.config.request_delay,
            cookies=self.config.cookies_for_url(url),
        )
        self._scan_worker.progress.connect(self.status_label.setText)
        self._scan_worker.scanned.connect(self._on_scanned)
        self._scan_worker.failed.connect(self._on_scan_failed)
        self._scan_worker.finished.connect(lambda: self.scan_button.setEnabled(True))
        self._scan_worker.start()

    def _on_scanned(self, path: str, _meta, count: int) -> None:
        if self.project is not None:
            self.project.close()
        self.project = NovelProject.open(path)
        # display the on-disk meta — it keeps translations from earlier runs
        self._apply_project_ui()
        self.count_label.setText(str(count))
        counts = self.project.counts()
        status = f"Đã quét xong: {counts['total']} chương, {counts['downloaded']} đã tải."
        added = self._reveal_new_chapters(path)
        if added:
            status += f" +{added} chương mới — đã chọn sẵn trong bảng."
        self.status_label.setText(status)
        self.refresh_recent(select_path=path)  # same-path guard avoids a reload
        self.project_changed.emit(path)

    def _reveal_new_chapters(self, path: str) -> int:
        """Select the chapters this scan added and scroll to the first; return how many.

        Only for a re-scan of the novel that was open when the scan started. A first scan
        (or a scan of a different novel) has no "before", and calling all 2000 chapters of
        a fresh novel "new" would be noise rather than news.

        Selected in VIEW order through the proxy, and scrolled to whichever new chapter
        the current sort shows first — under a status sort the new rows are not at the
        bottom. Selecting all of them (not just the first) leaves the right-click download
        acting on exactly what the scan found.
        """
        before, self._pre_scan = self._pre_scan, None
        if before is None or before[0] != path:
            return 0
        known = before[1]
        new_rows = [
            row
            for row in range(self.model.rowCount())
            if (chapter := self.model.chapter_at(row)) is not None and chapter.index not in known
        ]
        if not new_rows:
            return 0
        view_rows = sorted(
            self.proxy.mapFromSource(self.model.index(row, self.model.TITLE_COLUMN)).row()
            for row in new_rows
        )
        selection = self.table.selectionModel()
        selection.clearSelection()
        flags = (
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        )
        for view_row in view_rows:
            selection.select(self.proxy.index(view_row, 0), flags)
        first = self.proxy.index(view_rows[0], self.model.TITLE_COLUMN)
        self.table.scrollTo(first, QAbstractItemView.ScrollHint.PositionAtTop)
        return len(new_rows)

    def _on_scan_failed(self, message: str) -> None:
        self.status_label.setText("")
        QMessageBox.warning(self, "Quét thất bại", message)

    # -------------------------------------------------------------- download

    def _table_context_actions(self, menu: QMenu, index) -> None:
        # A wrapper rather than an append inside `_add_download_actions`: that one returns
        # early for a local novel, which would silently drop the skip/re-enable items.
        self._add_download_actions(menu, index)
        add_enable_actions(menu, self.table, self.model, index)

    def _add_download_actions(self, menu: QMenu, index) -> None:
        """Append per-chapter download actions to the table's right-click menu."""
        source = source_index(self.table, index)
        chapter = self.model.chapter_at(source.row())
        if chapter is None:
            return
        running = self._download_worker is not None and self._download_worker.isRunning()
        menu.addSeparator()
        rename = menu.addAction("Sửa tên chương")
        # `index` (the view's) rather than `source`: edit() opens the editor on screen.
        rename.triggered.connect(
            lambda: self.table.edit(index.sibling(index.row(), self.model.TITLE_COLUMN))
        )
        if chapter.title_custom:
            # Only offered once there is something to undo, and it says what it will do:
            # "reset" on a title nobody changed reads like it might erase something.
            restore = menu.addAction("Lấy lại tên gốc từ trang web")
            restore.triggered.connect(lambda: self._reset_title(chapter.index))
        # On the clicked row even inside a multi-row selection: an insert has one position.
        busy = self._insert_busy()
        for label, below in (("Thêm chương phía trên", False), ("Thêm chương phía dưới", True)):
            action = menu.addAction(label)
            action.setEnabled(not busy)
            action.triggered.connect(
                lambda _=False, below=below: self._insert_chapter(chapter.index, below)
            )
        menu.addSeparator()
        if self._is_local() or chapter.is_manual:
            # Deliberately NOT offered for a scraped chapter: the next scan's replace_toc
            # would put the row back, so the delete would silently undo itself. A chapter
            # made by hand is invisible to a scan, so deleting it sticks.
            remove = menu.addAction(f"Xoá chương {chapter.index + 1}")
            remove.triggered.connect(lambda: self._delete_chapter(chapter.index))
        if self._is_local():
            return  # nothing to re-download
        from_here = menu.addAction(f"Tải từ chương {chapter.index + 1}")
        from_here.setEnabled(not running)
        from_here.triggered.connect(lambda: self._begin_download(chapter.index, None, False))
        if chapter.is_manual:
            return  # no URL: nothing to re-download
        only_this = menu.addAction(f"Chỉ tải lại chương {chapter.index + 1}")
        only_this.setEnabled(not running)
        only_this.triggered.connect(
            lambda: self._begin_download(chapter.index, chapter.index, True)
        )

    def _download_all(self) -> None:
        self._begin_download(0, None, False)

    def _download_range(self) -> None:
        start = self.range_from.value() - 1  # UI is 1-based; storage idx is 0-based
        end = self.range_to.value() - 1
        if end < start:
            start, end = end, start  # tolerate a reversed range
        self._begin_download(start, end, False)

    def _begin_download(
        self,
        start_index: int,
        end_index: int | None,
        force: bool,
        indices: list[int] | None = None,
    ) -> None:
        """Record the scope, then launch. Resume-after-unlock reuses this scope."""
        if self._is_local():
            return  # backstop behind the disabled buttons — there is nothing to fetch
        self._dl_start = start_index
        self._dl_end = end_index
        self._dl_force = force
        self._dl_indices = indices
        self._launch_download()

    def _selected_pending(self) -> list:
        """The chapters the current scope will fetch — matches the worker's choice."""
        if self.project is None:
            return []
        if self._dl_indices is not None:
            wanted = set(self._dl_indices)
            chapters = [c for c in self.project.chapters() if c.index in wanted]
        elif self._dl_force:
            chapters = self.project.chapters_in_range(self._dl_start, self._dl_end)
        else:
            return self.project.pending_download(self._dl_start, self._dl_end)
        return [c for c in chapters if c.url]  # same rule as DownloadWorker._select_chapters

    def _launch_download(self) -> None:
        # The unlock's resume lands here; we're downloading again, so the "unlock in
        # flight" state is over. If this resumed batch immediately re-hits the cap,
        # _on_daily_limit re-sets the flag before _on_download_finished reads it.
        self._auto_unlocking = False
        if self.project is None:
            return
        pending = len(self._selected_pending())
        if pending == 0:
            QMessageBox.information(
                self, "Đã đủ", "Không có chương nào cần tải trong phạm vi đã chọn."
            )
            return

        self.download_button.setEnabled(False)
        self.range_button.setEnabled(False)
        self.scan_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.progress.setMaximum(pending)
        self.progress.setValue(0)
        clear_dock_badge()  # starting fresh — drop any leftover limit badge

        self._download_worker = DownloadWorker(
            self.project.path,
            self.config.request_delay,
            cookies=self.config.cookies_for_url(self.project.meta.url),
            start_index=self._dl_start,
            end_index=self._dl_end,
            force=self._dl_force,
            indices=self._dl_indices,
        )
        self._download_worker.progress.connect(self._on_progress)
        self._download_worker.chapter_done.connect(self._on_chapter_done)
        self._download_worker.chapter_error.connect(lambda idx, _msg: self._on_chapter_updated(idx))
        self._download_worker.daily_limit_hit.connect(self._on_daily_limit)
        self._download_worker.finished_ok.connect(self._on_download_finished)
        track_worker(self._download_worker)  # keep the Mac awake for the batch
        self._job = job_registry.register(
            self._download_worker, kind="Tải truyện", novel=self._job_novel()
        )
        self.pause_button.set_job(self._job.id if self._job else None)
        self._download_worker.start()

    def _cancel_download(self) -> None:
        if self._download_worker is not None:
            self._download_worker.cancel()
            self.status_label.setText("Đang dừng sau chương hiện tại…")

    def _on_progress(self, done: int, total: int, title: str) -> None:
        self.progress.setMaximum(total)
        self.progress.setValue(done)
        if title:
            self.status_label.setText(f"Đang tải: {title}")

    def _on_chapter_done(self, idx: int) -> None:
        # A real download landed → the last unlock actually worked; reset the
        # runaway-loop guard so a genuinely long novel keeps unlocking as needed.
        self._unlock_attempts = 0
        self._on_chapter_updated(idx)

    def _on_chapter_updated(self, idx: int) -> None:
        if self.project is None:
            return
        chapter = self.project.chapter(idx)
        if chapter is not None:
            self.model.update_chapter(chapter)

    def _on_daily_limit(self, message: str, code: str) -> None:
        # The batch stopped on the site's per-day cap. If auto-unlock is configured,
        # run the site's Discord /mochuong <code> unlock and resume automatically;
        # otherwise flag the Dock and show the manual steps.
        self._last_limit_message = message
        self._last_limit_code = code
        if (
            self.config.discord_autounlock_enabled
            and code
            and valid_channel_url(self.config.discord_channel_url)
        ):
            self._start_auto_unlock(code)
            return
        set_dock_badge(1)
        request_attention(self.window())
        self._show_manual_unlock(message, code)

    # -------------------------------------------------------- auto-unlock (Discord)

    def _start_auto_unlock(self, code: str) -> None:
        # If several unlocks in a row buy no new chapters, the unlock isn't really
        # working (wrong channel, bot didn't act, still capped) — stop auto-looping
        # and hand off to the manual flow instead of hammering Discord.
        if self._unlock_attempts >= _MAX_AUTO_UNLOCKS:
            self._unlock_attempts = 0
            set_dock_badge(1)
            request_attention(self.window())
            QMessageBox.warning(
                self,
                "Tự mở khoá không hiệu quả",
                f"Đã thử tự mở khoá {_MAX_AUTO_UNLOCKS} lần nhưng vẫn bị giới hạn. "
                "Kiểm tra lại link kênh #mở-khoá và tài khoản Discord phụ, hoặc mở "
                "khoá thủ công.",
            )
            self._show_manual_unlock(self._last_limit_message, code)
            return
        self._unlock_attempts += 1
        self._auto_unlocking = True
        self.download_button.setEnabled(False)
        self.range_button.setEnabled(False)
        self.status_label.setText("🔓 Đang tự mở khoá qua Discord (/mochuong)… giữ cửa sổ mở.")
        self._unlock_worker = UnlockWorker(self.config.discord_channel_url, code)
        self._unlock_worker.unlocked.connect(self._on_unlocked)
        self._unlock_worker.needs_login.connect(self._on_unlock_needs_login)
        self._unlock_worker.failed.connect(self._on_unlock_failed)
        self._unlock_worker.start()

    def _on_unlocked(self) -> None:
        # Keep _auto_unlocking True through the settle wait: the resume can immediately
        # re-hit the cap, and _on_download_finished must still stay quiet if so.
        clear_dock_badge()
        self.status_label.setText("✅ Đã gửi lệnh mở khoá — chờ bot xử lý rồi tải tiếp…")
        # Wait before resuming: the bot lifts the cap a moment after the command lands;
        # resuming instantly re-hits the limit and wastes a fresh code (see constant).
        self._resume_timer.start(_UNLOCK_SETTLE_MS)

    def _on_unlock_needs_login(self, message: str) -> None:
        self._auto_unlocking = False
        self.download_button.setEnabled(True)
        self.range_button.setEnabled(True)
        set_dock_badge(1)
        request_attention(self.window())
        QMessageBox.warning(
            self,
            "Cần đăng nhập Discord",
            f"{message}\n\nVào Cài đặt → “Đăng nhập Discord” để đăng nhập tài khoản "
            "phụ một lần, rồi bấm “Tải các chương” lại.",
        )

    def _on_unlock_failed(self, message: str) -> None:
        # Auto-unlock failed — fall back to the manual flow so the user isn't stuck.
        self._auto_unlocking = False
        self.download_button.setEnabled(True)
        self.range_button.setEnabled(True)
        set_dock_badge(1)
        request_attention(self.window())
        QMessageBox.warning(
            self,
            "Tự mở khoá không thành công",
            f"Không tự chạy được /mochuong: {message}\n\n"
            "Bạn có thể mở khoá thủ công theo hướng dẫn tiếp theo.",
        )
        # Hand over the code the batch actually stopped on — this is exactly when the
        # user has to type /mochuong themselves.
        self._show_manual_unlock(self._last_limit_message, self._last_limit_code)

    def _show_manual_unlock(self, message: str, code: str) -> None:
        """Fallback: show the unlock steps and pre-copy the command to the clipboard."""
        self.status_label.setText(f"🔒 {message}")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Đã đạt giới hạn đọc trong ngày")
        box.setText(message)
        open_channel = None
        if code:
            QGuiApplication.clipboard().setText(f"/mochuong {code}")
            box.setInformativeText(
                f"Đã copy lệnh “/mochuong {code}” vào clipboard — dán vào kênh #mở-khoá rồi Enter."
            )
            if valid_channel_url(self.config.discord_channel_url):
                open_channel = box.addButton("Mở kênh #mở-khoá", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Ok)
        box.exec()
        if open_channel is not None and box.clickedButton() is open_channel:
            QDesktopServices.openUrl(QUrl(self.config.discord_channel_url))

    def _on_download_finished(self, ok: int, errors: int) -> None:
        self.scan_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        if self._auto_unlocking:
            # An auto-unlock is in flight (this "finished" is just the batch stopping
            # on the cap); leave the download button disabled and the status as-is.
            return
        self.download_button.setEnabled(True)
        self.range_button.setEnabled(True)
        message = f"Tải xong: {ok} chương thành công"
        if errors:
            message += f", {errors} lỗi (bấm 'Tải các chương' để thử lại)"
        self.status_label.setText(message + ".")
        if self.project is not None:
            self.project_changed.emit(str(self.project.path))

    # ------------------------------------------------------------------ misc

    def _rename_novel(self) -> None:
        """Ask for a new name, then run the shared rename.

        The prompt is seeded with the name currently in use rather than with the raw
        override, so the box shows what the user sees everywhere else instead of being
        empty on a novel that has never been renamed.
        """
        if self.project is None:
            return
        meta = self.project.meta
        previous = meta.display_name()
        wanted, ok = QInputDialog.getText(
            self,
            "Đổi tên truyện",
            "Tên truyện:",
            text=meta.display_title or previous,
        )
        if not ok:
            return
        if not rename_novel(self, self.project, wanted, busy=self._workspace_busy()):
            return
        # `.title.txt` still holds the OLD name on every rendered part, and only this
        # call knows what that name was. Done here rather than in the video tab because
        # the video tab is reached (below) without a previous name to compare against.
        from noveltrans import video_settings
        from noveltrans.rename import resync_title_sidecars

        meta = self.project.meta
        resync_title_sidecars(
            self.project.video_dir,
            meta.slug_name(),
            meta.display_name(),
            (previous, meta.display_title, meta.translated_title, meta.title),
            video_settings.effective(meta.video_settings, self.config)["video_title_order"],
        )
        self._show_meta(self.project.reload_meta())
        # The documented fan-out: Workspace._on_scrape_project re-selects this novel in
        # every other tab's picker, which re-labels them and makes the video tab rebuild
        # its parts table and re-read its sidecars under the new name.
        self.project_changed.emit(str(self.project.path))

    def _edit_description(self) -> None:
        if self.project is None:
            return
        # Fresh from disk: a translation run may have filled the description since.
        dialog = DescriptionDialog(self.project.reload_meta(), self)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.changed():
            return
        self.project.save_display_description(dialog.value())
        self._show_meta(self.project.reload_meta())
        self.project_changed.emit(str(self.project.path))

    def _workspace_busy(self) -> bool:
        """Is any job running in this novel's workspace? See VideoTab._workspace_busy."""
        widget = self.parent()
        while widget is not None:
            checker = getattr(widget, "has_running_workers", None)
            if callable(checker):
                return bool(checker())
            widget = widget.parent()
        return self.has_running_workers()

    def _show_meta(self, meta) -> None:
        """Fill the metadata panel; translated info shows next to the original."""
        # Same naming the picker and the novel tab bar show, formatted in one place.
        # No source here: this panel sits under the URL box the novel was scraped from,
        # so repeating the domain would only spend width on something already on screen.
        self.title_label.setText(meta.novel_label(with_source=False))
        self.rename_button.setEnabled(self.project is not None)
        self.author_label.setText(meta.author or "—")
        self.desc_button.setEnabled(self.project is not None)
        shown = meta.shown_description()
        self.desc_label.setText(shown or "—")
        # original on hover, when it is not what is already on screen
        self.desc_label.setToolTip(meta.description if shown != meta.description else "")
        # `_show_meta` is the single point where fresh meta reaches the UI — on load, and
        # again from `showEvent` once a translation run has filled `translated_title`. So
        # this is the one place that can keep the tab label from going stale. The host's
        # handler is idempotent, so re-emitting the same name costs nothing.
        self.title_changed.emit(self.current_title())

    def showEvent(self, event) -> None:  # a translation run may have filled the meta
        busy = any(
            w is not None and w.isRunning()
            for w in self._workers()
        )
        if self.project is not None and not busy:
            self._show_meta(self.project.reload_meta())
        super().showEvent(event)

    def _on_title_edited(self, idx: int, title: str) -> None:
        if self.project is None:
            return
        self.project.edit_title(idx, title)
        # Re-read the row so the "tên bạn đặt" tooltip reflects what is on disk rather
        # than what the model assumed it wrote.
        chapter = self.project.chapter(idx)
        if chapter is not None:
            self.model.update_chapter(chapter)

    def _on_enabled_toggled(self, idx: int, enabled: bool) -> None:
        if self.project is None:
            return
        self.project.set_enabled(idx, enabled)
        chapter = self.project.chapter(idx)
        if chapter is not None:
            self.model.update_chapter(chapter)

    def _on_enabled_batch_toggled(self, indices: list[int], enabled: bool) -> None:
        # One write for the whole selection. No re-read: the model already holds the
        # new state, and only `enabled` changed.
        if self.project is not None:
            self.project.set_enabled_many(indices, enabled)

    def _reset_title(self, idx: int) -> None:
        """Undo a rename: put the site's own title back, now."""
        if self.project is None:
            return
        self.project.reset_title(idx)
        chapter = self.project.chapter(idx)
        if chapter is not None:
            self.model.update_chapter(chapter)
            self.status_label.setText(f"Chương {idx + 1}: đã lấy lại tên gốc.")

    def _reload_table(self) -> None:
        if self.project is not None:
            self.model.set_chapters(self.project.chapters())
            self._sync_range_bounds()

    def _sync_range_bounds(self) -> None:
        """Clamp the From/To spin boxes to the novel's chapter count."""
        count = self.model.rowCount()
        top = max(1, count)
        for box in (self.range_from, self.range_to):
            box.setMaximum(top)
        self.range_to.setValue(top)  # default: to the last chapter

    def current_title(self) -> str:
        """The loaded novel's name for the workspace tab and its tooltip, or "".

        The one naming rule (`NovelMeta.novel_label`): translation — original — source,
        the same string the picker shows, so the bar and the picker cannot disagree about
        what a novel is called.
        """
        return self.project.meta.novel_label() if self.project is not None else ""

    def _job_novel(self) -> str:
        """The novel label for the menu-bar job row — this tab's own project.

        Deliberately not Workspace.current_title(): each tab has an independent picker,
        so an audio job on a different novel would be labelled with the scrape tab's.
        """
        return self.project.meta.display_name() if self.project is not None else ""

    def _workers(self) -> tuple:
        return (
            self._scan_worker, self._download_worker, self._unlock_worker, self._epub_worker
        )

    def has_running_workers(self) -> bool:
        return any(
            w is not None and w.isRunning()
            for w in self._workers()
        )

    def shutdown(self) -> None:
        """Cancel running workers and wait for them (called on window close)."""
        self._resume_timer.stop()  # don't let a pending resume fire post-teardown
        for worker in self._workers():
            if worker is not None and worker.isRunning():
                if hasattr(worker, "cancel"):
                    worker.cancel()
                worker.wait(30_000)
