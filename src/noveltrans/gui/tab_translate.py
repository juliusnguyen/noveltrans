"""Tab 2 — Translate: pick a novel, an engine and a language; translate chapters."""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from noveltrans.config import (
    CLI_ENGINES,
    CLI_MODEL_SUGGESTIONS,
    TARGET_LANGS,
    AppConfig,
    translator_labels,
)
from noveltrans.find_replace import FIELD_CONTENT, FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE
from noveltrans.gui.find_replace_dialog import FindReplaceDialog
from noveltrans.gui.jobs import job_registry
from noveltrans.gui.keep_awake import track_worker
from noveltrans.gui.qc_dialog import NameFixReviewDialog, QcDialog, QcResultDialog
from noveltrans.gui.rewrite_dialog import RewriteDialog
from noveltrans.gui.widgets import (
    PauseButton,
    ChapterTableModel,
    TranslateChapterTableModel,
    ProjectPicker,
    sorting_proxy,
    enable_table_sorting,
    source_index,
    source_rows,
    CellEditorDelegate,
    RetranslateButtonDelegate,
    add_enable_actions,
    enable_cell_copy,
)
from noveltrans.gui.workers import (
    CliModelsWorker,
    LmStudioModelsWorker,
    QcEngineSpec,
    QcScanWorker,
    RewriteWorker,
    TranslateWorker,
    chapters_to_qc,
    chapters_to_rewrite,
    qc_settings_from_config,
    split_retranslation,
)
from noveltrans.models import Chapter
from noveltrans.storage import NovelProject
from noveltrans.translators.cli_agent import binary_name

# Batches of this many chapters or more ask before starting; smaller ones just run, so the
# per-row "↻ Dịch lại" button stays a one-click action. Same threshold as the audio tab's
# REGENERATE_CONFIRM_FROM — the two menus are the same gesture on the same table.
TRANSLATE_CONFIRM_FROM = 5


class TranslateTab(QWidget):
    def __init__(self, config: AppConfig, parent=None):
        super().__init__(parent)
        self.config = config
        self.project: NovelProject | None = None
        self._preview_idx: int | None = None  # chapter shown in the preview panes
        self._worker: TranslateWorker | None = None
        # A second batch worker on the same tab. Every lifecycle site below — _busy,
        # _cancel, _reset_buttons, has_running_workers, shutdown — has to account for it,
        # or quitting mid-rewrite abandons a running QThread.
        self._rewrite_worker: RewriteWorker | None = None
        # Feature 113: QC `address_drift` chapters waiting for the translate run started
        # alongside them to finish — the two batches write the same rows, so never overlap.
        self._pending_address_fix: list[int] = []
        self._address_fix_errors: dict[int, str] = {}  # chapter index -> why it failed
        self._qc_worker: QcScanWorker | None = None
        self._rewrite_dialog: RewriteDialog | None = None
        self._names_dialog = None  # NameGlossaryDialog; imported lazily where used
        # Modeless, unlike the rewrite dialog: it stays up while the user fixes
        # matches by hand in the panes, so the tab has to track and steer it.
        self._find_dialog: FindReplaceDialog | None = None
        self._progress_verb = "Đang dịch"
        self._models_worker: CliModelsWorker | LmStudioModelsWorker | None = None
        self._model_suggestions: dict[str, list[str]] = {}  # binary/url -> model labels

        # --- top row: novel + engine + language
        self.picker = ProjectPicker()
        self.picker.project_selected.connect(self._on_project_selected)

        self.engine_combo = QComboBox()
        self._populate_engines(select=config.translator)
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)

        # server address — only for LM Studio, persisted across sessions
        self.url_label = QLabel("Reachable at:")
        self.url_edit = QLineEdit()
        self.url_edit.setMinimumWidth(180)
        self.url_edit.setPlaceholderText(config.lmstudio_url)
        self.url_edit.setToolTip("Địa chỉ server LM Studio (Developer → Start Server).")
        self.url_edit.editingFinished.connect(self._on_url_edited)

        # model box — for CLI engines and LM Studio, editable so any model works
        self.model_label = QLabel("Model:")
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setMinimumWidth(200)
        self.model_combo.lineEdit().setPlaceholderText("mặc định của CLI")
        self.model_combo.setToolTip(
            "Model cho CLI Agent (thêm --model vào lệnh). Để trống = model mặc định."
        )

        self.lang_combo = QComboBox()
        for key, label in TARGET_LANGS.items():
            self.lang_combo.addItem(label, key)
        self.lang_combo.setCurrentIndex(self.lang_combo.findData(config.target_lang))

        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("Truyện:"))
        top_row.addWidget(self.picker, stretch=1)
        top_row.addWidget(QLabel("Dịch bằng:"))
        top_row.addWidget(self.engine_combo)
        top_row.addWidget(self.url_label)
        top_row.addWidget(self.url_edit)
        top_row.addWidget(self.model_label)
        top_row.addWidget(self.model_combo)
        top_row.addWidget(QLabel("Sang:"))
        top_row.addWidget(self.lang_combo)

        # --- chapter table + side-by-side preview
        self.model = TranslateChapterTableModel(self)
        self.table = QTableView()
        # See ScrapeTab: the proxy sorts the view, never the chapter list. Row reads go
        # through source_index / source_rows.
        self.proxy = sorting_proxy(self.model, self)
        self.table.setModel(self.proxy)
        enable_table_sorting(self.table, config=config, list_id="chapters.translate")
        for column in (ChapterTableModel.TITLE_COLUMN, ChapterTableModel.TRANSLATED_TITLE_COLUMN):
            self.table.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.ResizeMode.Stretch
            )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        # Redundant with enable_cell_copy below, which sets the same mode. Stated here
        # anyway because the right-click "Dịch N chương" READS this selection — a future
        # edit to that helper must not silently take the batch away.
        self.table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        # Ctrl+C / right-click to copy a cell (e.g. errors); the same menu also carries
        # the per-chapter "Dịch" / "Viết lại" / "Hoàn tác" actions via the extra_actions
        # hook — RETRANSLATE_COLUMN already holds the table's only row-button slot.
        enable_cell_copy(self.table, extra_actions=self._table_context_actions)
        self.table.setMouseTracking(True)  # hover state for the row buttons
        self.model.translated_title_edited.connect(self._on_translated_title_edited)
        self.model.enabled_toggled.connect(self._on_enabled_toggled)
        self.model.enabled_batch_toggled.connect(self._on_enabled_batch_toggled)
        # Same clipping as the chapter title in Tải truyện: the styled QLineEdit
        # editor is taller than the row unless its padding is stripped.
        self.table.setItemDelegate(CellEditorDelegate(self.table))
        self._row_button_delegate = RetranslateButtonDelegate(self.table)
        self._row_button_delegate.clicked.connect(self._retranslate_row)
        self.table.setItemDelegateForColumn(
            ChapterTableModel.RETRANSLATE_COLUMN, self._row_button_delegate
        )
        self.table.setColumnWidth(ChapterTableModel.RETRANSLATE_COLUMN, 100)
        for column in (TranslateChapterTableModel.ORIG_CHARS_COLUMN,
                       TranslateChapterTableModel.TRANS_CHARS_COLUMN):
            self.table.setColumnWidth(column, 90)

        self.original_view = QPlainTextEdit()
        self.original_view.setReadOnly(True)  # editable once a chapter loads
        self.original_view.setPlaceholderText("Bản gốc (bấm vào để sửa/dán, tự lưu khi rời ô)")
        self.original_view.setToolTip(
            "Dán hoặc sửa nội dung gốc — dòng đầu là tên chương, cách một dòng trống rồi "
            "đến nội dung. Đây là chỗ nhập nội dung cho truyện tự viết."
        )
        self.original_view.installEventFilter(self)  # save edits on focus-out
        self.translated_view = QPlainTextEdit()
        self.translated_view.setReadOnly(True)  # editable once a translated chapter loads
        self.translated_view.setPlaceholderText("Bản dịch (bấm vào để sửa, tự lưu khi rời ô)")
        self.translated_view.setToolTip(
            "Sửa trực tiếp bản dịch — dòng đầu là tên chương, phần sau là nội dung."
        )
        self.translated_view.installEventFilter(self)  # save edits on focus-out
        preview = QSplitter(Qt.Orientation.Horizontal)
        preview.addWidget(self.original_view)
        preview.addWidget(self.translated_view)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(preview)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        # --- bottom row
        self.translate_button = QPushButton("Dịch tất cả")
        self.translate_button.setProperty("primary", True)
        self.translate_button.clicked.connect(lambda: self._start_translate())
        self.retranslate_button = QPushButton("Dịch lại từ đầu")
        self.retranslate_button.setToolTip(
            "Xoá toàn bộ bản dịch hiện có rồi dịch lại (dùng khi đổi engine/cách dịch tên)."
        )
        self.retranslate_button.clicked.connect(self._retranslate_all)
        self.find_replace_button = QPushButton("Tìm && thay thế")
        self.find_replace_button.setToolTip(
            "Tìm trong bản dịch/bản gốc rồi thay tất cả, hoặc duyệt từng chỗ để chọn "
            "thay hay bỏ qua (ví dụ: sửa một tên nhân vật)."
        )
        self.find_replace_button.clicked.connect(self._open_find_replace)
        self.names_button = QPushButton("👤 Tên riêng")
        self.names_button.setToolTip(
            "Xem và sửa cách viết tên nhân vật, địa danh, môn phái, vật phẩm. Tên trong danh "
            "sách được thay sẵn trước khi gửi cho AI, nên mọi chương đều viết giống nhau."
        )
        self.names_button.clicked.connect(self._open_names)
        self.address_button = QPushButton("🗣 Xưng hô")
        self.address_button.setToolTip(
            "Bảng xưng hô giữa các nhân vật (tôi/cậu, tao/mày…). Khi dịch bằng AI, hệ thống "
            "tự động dò cặp nhân vật mới từ bản gốc để cập nhật bảng và gửi kèm khi dịch."
        )
        self.address_button.clicked.connect(self._open_address)
        self.rewrite_button = QPushButton("✍️ Viết lại văn phong")
        self.rewrite_button.setToolTip(
            "Dùng AI viết lại bản dịch cho đúng văn phong tiếng Việt (truyện convert dịch "
            "word-by-word). Không đổi tên riêng, không đổi xưng hô. Có thể hoàn tác."
        )
        self.rewrite_button.clicked.connect(self._open_rewrite)
        self.qc_button = QPushButton("🔍 Kiểm tra chất lượng")
        self.qc_button.setToolTip(
            "Kiểm tra bản dịch có bị ra tiếng Anh, còn nguyên chữ Hán, bị cắt ngắn hay đặc "
            "Hán-Việt không — rồi chọn những chương hỏng để dịch lại."
        )
        self.qc_button.clicked.connect(self._open_qc)
        self.cancel_button = QPushButton("Dừng")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.pause_button = PauseButton()
        self.progress = QProgressBar()
        self.progress.setFormat("%v / %m chương")
        self.status_label = QLabel("")
        bottom_row = QHBoxLayout()
        bottom_row.addWidget(self.translate_button)
        bottom_row.addWidget(self.retranslate_button)
        bottom_row.addWidget(self.find_replace_button)
        bottom_row.addWidget(self.names_button)
        bottom_row.addWidget(self.address_button)
        bottom_row.addWidget(self.rewrite_button)
        bottom_row.addWidget(self.qc_button)
        bottom_row.addWidget(self.cancel_button)
        bottom_row.addWidget(self.pause_button)
        bottom_row.addWidget(self.progress, stretch=1)

        layout = QVBoxLayout(self)
        layout.addLayout(top_row)
        layout.addWidget(splitter, stretch=1)
        layout.addLayout(bottom_row)
        layout.addWidget(self.status_label)

        self.table.selectionModel().currentRowChanged.connect(self._on_row_selected)
        self._on_engine_changed()

    # -------------------------------------------------------------- projects

    def _populate_engines(self, select: str = "") -> None:
        """(Re)build the engine combo — the CLI entry names its actual command."""
        current = select or self.engine_combo.currentData() or ""
        self.engine_combo.blockSignals(True)
        self.engine_combo.clear()
        for key, label in translator_labels(self.config).items():
            self.engine_combo.addItem(label, key)
        index = self.engine_combo.findData(current)
        self.engine_combo.setCurrentIndex(index if index >= 0 else 0)
        self.engine_combo.blockSignals(False)
        if hasattr(self, "model_combo"):  # skip during __init__, called again at the end
            self._on_engine_changed()

    # ------------------------------------------------------------- model box

    def _cli_binary_for(self, engine: str) -> str:
        parts = self.config.cli_command_for(engine).split()
        return parts[0] if parts else ""

    def _on_engine_changed(self, *_args) -> None:
        engine = self.engine_combo.currentData()
        is_cli = engine in CLI_ENGINES
        is_lmstudio = engine == "lmstudio"
        self.url_label.setVisible(is_lmstudio)
        self.url_edit.setVisible(is_lmstudio)
        self.model_label.setVisible(is_cli or is_lmstudio)
        self.model_combo.setVisible(is_cli or is_lmstudio)
        if is_lmstudio:
            url = self.config.lmstudio_url
            self.url_edit.setText(url)
            source = url
        elif is_cli:
            source = self._cli_binary_for(engine)
            known = CLI_MODEL_SUGGESTIONS.get(binary_name(source)) if source else None
            if known is not None:  # seeding also stops `_fetch_models` running `<binary> models`
                self._model_suggestions.setdefault(source, list(known))
        else:
            return
        self._set_model_items(self._model_suggestions.get(source, []))
        self.model_combo.setEditText(self.config.cli_model_for(engine))
        if source and source not in self._model_suggestions:
            self._fetch_models(source, lmstudio=is_lmstudio)

    def _on_url_edited(self) -> None:
        """Persist the LM Studio address and refresh its model list."""
        url = self.url_edit.text().strip() or self.config.lmstudio_url
        self.url_edit.setText(url)
        if url != self.config.lmstudio_url:
            self.config.lmstudio_url = url
            self._model_suggestions.pop(url, None)
        if url not in self._model_suggestions:
            self._fetch_models(url, lmstudio=True)

    def _set_model_items(self, models: list[str]) -> None:
        text = self.model_combo.currentText()
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("")  # "" = the CLI's default model
        self.model_combo.addItems(models)
        self.model_combo.setEditText(text)
        self.model_combo.blockSignals(False)

    def _fetch_models(self, source: str, lmstudio: bool = False) -> None:
        if self._models_worker is not None and self._models_worker.isRunning():
            return
        worker_cls = LmStudioModelsWorker if lmstudio else CliModelsWorker
        self._models_worker = worker_cls(source)
        self._models_worker.models_listed.connect(self._on_models_listed)
        self._models_worker.start()

    def _on_models_listed(self, source: str, models: list) -> None:
        self._model_suggestions[source] = list(models)
        engine = self.engine_combo.currentData()
        if engine == "lmstudio":
            current = self.config.lmstudio_url
        elif engine in CLI_ENGINES:
            current = self._cli_binary_for(engine)
        else:
            return
        if current == source:
            self._set_model_items(models)

    def refresh_projects(self, select_path: str = "") -> None:
        self.picker.refresh(self.config.library_dir, select_path)

    def showEvent(self, event) -> None:  # refresh lists every time the tab appears
        if not self._busy():
            self.refresh_projects()
            self._populate_engines()  # pick up a changed CLI command in Settings
        super().showEvent(event)

    def _on_project_selected(self, path: str) -> None:
        self._save_preview_edits()
        self._save_original_edits()
        # It holds this project and would be scanning a closed handle a line from now.
        self._close_find_replace()
        if self.project is not None:
            self.project.close()
            self.project = None
        if path:
            self.project = NovelProject.open(path)
            self.model.set_chapters(self.project.chapters())
            counts = self.project.counts()
            message = (
                f"{counts['downloaded']}/{counts['total']} chương đã tải, "
                f"{counts['translated']} đã dịch."
            )
            if self.project.meta.is_epub_import:
                message = (
                    f"Truyện từ EPUB — {counts['downloaded']}/{counts['total']} chương đã có "
                    f"nội dung, {counts['translated']} đã dịch."
                )
            elif self.project.meta.is_local:
                message = (
                    f"Truyện tự viết — {counts['downloaded']}/{counts['total']} chương đã có "
                    f"nội dung, {counts['translated']} đã dịch. Chọn một chương rồi dán nội "
                    "dung vào ô “Bản gốc” bên trái."
                )
            self.status_label.setText(message)
        else:
            self.model.set_chapters([])
            self.status_label.setText("")
        self.original_view.clear()
        self.original_view.setReadOnly(True)
        self.translated_view.clear()
        self.translated_view.setReadOnly(True)
        self._preview_idx = None

    # --------------------------------------------------------------- preview

    def _on_row_selected(self, current, _previous) -> None:
        self._save_preview_edits()
        self._save_original_edits()
        chapter = (
            self.model.chapter_at(source_index(self.table, current).row())
            if current.isValid()
            else None
        )
        if chapter is None or self.project is None:
            return
        self._load_preview(self.project.chapter(chapter.index))
        if self._find_dialog is not None:
            self._find_dialog.set_current_chapter(self._preview_idx)

    def _load_preview(self, fresh: Chapter | None) -> None:
        if fresh is None:
            return
        self._preview_idx = fresh.index
        self.original_view.setPlainText(f"{fresh.title}\n\n{fresh.content}")
        self.original_view.setReadOnly(False)
        # setPlainText already clears the modified flag, so this is belt-and-braces: it
        # states the invariant the save-on-blur guard depends on — a freshly loaded pane
        # has nothing pending, so moving through chapters writes nothing back.
        self.original_view.document().setModified(False)
        if fresh.translated:
            self.translated_view.setPlainText(f"{fresh.translated_title}\n\n{fresh.translated}")
            self.translated_view.setReadOnly(False)
        else:
            self.translated_view.clear()
            self.translated_view.setReadOnly(True)
        self.translated_view.document().setModified(False)

    def _save_preview_edits(self) -> None:
        """Persist manual edits typed into the translated preview pane."""
        if (
            self.project is None
            or self._preview_idx is None
            or not self.translated_view.document().isModified()
        ):
            return
        raw = self.translated_view.toPlainText()
        if not raw.strip():  # an emptied pane is treated as an accidental clear
            return
        title, sep, body = raw.partition("\n\n")
        if not sep:  # blank line removed — fall back to first line = title
            title, _, body = raw.partition("\n")
        self.project.edit_translation(self._preview_idx, title=title.strip(), text=body.strip())
        self.translated_view.document().setModified(False)
        chapter = self.project.chapter(self._preview_idx)
        if chapter is not None:
            self.model.update_chapter(chapter)

    def _save_original_edits(self) -> None:
        """Persist manual edits typed into the original preview pane.

        Mirrors `_save_preview_edits` deliberately — same first-line-is-the-title
        convention, same "an emptied pane is an accident" guard — because this is the
        only place a hand-written novel gets its text, and two different rules for two
        panes sitting side by side would be a trap.
        """
        if (
            self.project is None
            or self._preview_idx is None
            or not self.original_view.document().isModified()
        ):
            return
        raw = self.original_view.toPlainText()
        if not raw.strip():  # an emptied pane is treated as an accidental clear
            return
        title, sep, body = raw.partition("\n\n")
        if not sep:  # blank line removed — fall back to first line = title
            title, _, body = raw.partition("\n")
        self.project.edit_content(self._preview_idx, body.strip())
        title = title.strip()
        stored = self.project.chapter(self._preview_idx)
        # Only on a real change: edit_title sets title_custom, and marking every blur as
        # a rename would make "Lấy lại tên gốc" appear on chapters nobody renamed.
        if title and stored is not None and title != stored.title:
            self.project.edit_title(self._preview_idx, title)
        self.original_view.document().setModified(False)
        chapter = self.project.chapter(self._preview_idx)
        if chapter is not None:
            self.model.update_chapter(chapter)

    def _on_translated_title_edited(self, idx: int, title: str) -> None:
        if self.project is None:
            return
        self.project.edit_translation(idx, title=title)
        if idx == self._preview_idx:
            self._load_preview(self.project.chapter(idx))

    def _on_enabled_toggled(self, idx: int, enabled: bool) -> None:
        if self.project is None:
            return
        self.project.set_enabled(idx, enabled)
        chapter = self.project.chapter(idx)
        if chapter is not None:
            self.model.update_chapter(chapter)

    def _on_enabled_batch_toggled(self, indices: list[int], enabled: bool) -> None:
        # See ScrapeTab: one write, no re-read.
        if self.project is not None:
            self.project.set_enabled_many(indices, enabled)

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.FocusOut:
            if obj is self.translated_view:
                self._save_preview_edits()
            elif obj is self.original_view:
                self._save_original_edits()
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------- translate

    def _start_translate(
        self,
        indices: list[int] | None = None,
        title_only: set[int] | None = None,
        name_fix: set[int] | None = None,
        approved_names: set | None = None,
        name_profile=None,
    ) -> None:
        # A pronoun fix queued by the QC plan belongs to THIS run only. Taken here, before
        # any early return, so it can never be left behind for an unrelated later run.
        address_fix, self._pending_address_fix = self._pending_address_fix, []
        self._save_preview_edits()
        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        # The buttons are already disabled during a run, but "Dịch lại từ đầu" and the
        # per-row retranslate reach this by other routes — and a translation racing a
        # rewrite would have them writing the same rows.
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        target = self.lang_combo.currentData()
        if indices is None:
            pending = self.project.pending_translation(target)
            meta_done = self.project.meta.translated_lang == target
            if not pending and meta_done:
                QMessageBox.information(self, "Đã đủ", "Không còn gì cần dịch.")
                return
            total = len(pending)
        else:
            total = len(indices)

        engine = self.engine_combo.currentData()
        base_url = ""
        if engine in CLI_ENGINES or engine == "lmstudio":
            model = self.model_combo.currentText().strip()
            self.config.set_cli_model_for(engine, model)
            if engine == "lmstudio":
                self.config.lmstudio_url = self.url_edit.text()
                base_url = self.config.lmstudio_url
        else:
            model = self.config.claude_model
        # remember choices for next time
        self.config.translator = engine
        self.config.target_lang = target

        self._progress_verb = "Đang dịch"
        self._close_find_replace()
        self.translate_button.setEnabled(False)
        self.retranslate_button.setEnabled(False)
        self.find_replace_button.setEnabled(False)
        self.rewrite_button.setEnabled(False)
        self.qc_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.picker.setEnabled(False)
        self.progress.setMaximum(max(total, 1))
        self.progress.setValue(0)

        self._worker = TranslateWorker(
            self.project.path,
            engine,
            target,
            api_key=self.config.claude_api_key,
            model=model,
            request_delay=self.config.request_delay,
            cli_command=self.config.cli_command_for(engine),
            base_url=base_url,
            indices=indices,
            qc=self._qc_settings(engine, model, base_url),
            title_only=title_only or frozenset(),
            name_fix=name_fix or frozenset(),
            approved_names=approved_names or frozenset(),
            name_profile=name_profile,
            translate_workers=self.config.translate_workers,
            auto_address=self.config.auto_detect_address,
        )
        self._worker.chapter_started.connect(self._on_chapter_started)
        self._worker.progress.connect(self._on_progress)
        self._worker.chapter_done.connect(self._on_chapter_updated)
        self._worker.chapter_error.connect(lambda idx, _msg: self._on_chapter_updated(idx))
        self._worker.failed.connect(self._on_failed)
        self._worker.finished_ok.connect(self._on_finished)
        if address_fix:
            # Started from the THREAD's finished signal, not finished_ok: finished_ok is
            # emitted while run() is still closing the project, so the worker still counts
            # as busy then and the fix would be refused.
            self._worker.address_fix_after = address_fix
            self._worker.address_fix_ok = False
            self._worker.finished.connect(self._on_translate_thread_done)
        track_worker(self._worker)  # keep the Mac awake while translating
        self._job = job_registry.register(
            self._worker, kind="Dịch", novel=self._job_novel()
        )
        self.pause_button.set_job(self._job.id if self._job else None)
        self._worker.start()

    def _selected_rows(self) -> list[int]:
        """The highlighted rows as MODEL rows, ascending, without duplicates.

        Model rather than view rows: under a sort the two part ways, and everything
        downstream converts a row to a `chapter.index`. `source_rows` also does the dedup
        `selectedIndexes()` needs — it yields one index per selected *cell*, so every
        column of every row.
        """
        return source_rows(self.table)

    def _translatable_indices(self, rows: list[int]) -> tuple[list[int], int]:
        """(chapter indices to translate, dropped for having no source text) for `rows`.

        Rows are table positions; TranslateWorker wants `chapter.index` — not the same
        number once a novel has gaps, so this is the one place that converts. A chapter
        with no downloaded content is dropped: the worker filters it out anyway, so
        counting it would overstate the job and leave the progress bar's maximum lying.
        Sorted because TranslateWorker walks `indices` in order.
        """
        if self.project is None:
            return [], 0
        indices: list[int] = []
        skipped = 0
        for row in rows:
            chapter = self.model.chapter_at(row)
            if chapter is None:
                continue
            if not chapter.content:
                skipped += 1
                continue
            indices.append(chapter.index)
        return sorted(dict.fromkeys(indices)), skipped

    def _retranslate_row(self, index) -> None:
        """The per-row '↻ Dịch lại' button — one chapter, no confirmation, as before.

        Takes the clicked INDEX, not a row number: under a sort the button's row is a
        screen position, and acting on it would re-translate a different chapter.
        """
        self._translate_rows([source_index(self.table, index).row()])

    def _translate_rows(self, rows: list[int]) -> None:
        """Translate exactly the given rows, whether that is one or a hundred.

        Shared by the per-row button and the context menu so the two paths cannot drift
        apart on the guards. No `clear_translations()` call is needed: TranslateWorker
        with an explicit `indices` list re-translates those chapters regardless of an
        existing translation (unlike the pending-only pass it makes when indices is
        None). Clearing first would blank good rows that then fail, and the
        `set_chapters()` reset it needs would drop the selection mid-batch.
        """
        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        indices, skipped = self._translatable_indices(rows)
        if not indices:
            self.status_label.setText(
                "Chương đã chọn chưa có nội dung gốc — hãy tải nội dung ở Tab 1 trước."
            )
            return
        if len(indices) >= TRANSLATE_CONFIRM_FROM:
            answer = QMessageBox.question(
                self,
                "Dịch các chương đã chọn?",
                f"Sẽ dịch {len(indices)} chương đã chọn "
                "(ghi đè bản dịch hiện có của những chương này). Tiếp tục chứ?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if skipped:
            self.status_label.setText(f"Bỏ qua {skipped} chương chưa có nội dung gốc.")
        self._start_translate(indices=indices)

    def _retranslate_all(self) -> None:
        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        translated = self.project.counts()["translated"]
        if translated:
            answer = QMessageBox.question(
                self,
                "Dịch lại từ đầu?",
                f"Sẽ xoá {translated} chương đã dịch và dịch lại toàn bộ. Tiếp tục chứ?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.project.clear_translations()
        self.model.set_chapters(self.project.chapters())
        self._start_translate()

    def _open_find_replace(self) -> None:
        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        if self._find_dialog is not None:  # already up — one search at a time
            self._find_dialog.raise_()
            self._find_dialog.activateWindow()
            return
        # Flush a half-typed manual edit to disk FIRST, so the scan sees the latest text
        # and a later focus-out can't overwrite the replacement. Both panes — a replace
        # can target the original text too (FIELD_CONTENT). The dialog is modeless, so
        # later edits are covered by its own staleness check instead.
        self._save_preview_edits()
        self._save_original_edits()

        dialog = FindReplaceDialog(self.project, self._preview_idx, self)
        dialog.applied.connect(self._on_replacements_applied)
        dialog.chapter_activated.connect(self._jump_to_match)
        dialog.flush_requested.connect(self._flush_pane_edits)
        dialog.match_activated.connect(self._show_match)
        dialog.chapter_replaced.connect(self._on_chapter_updated)
        dialog.finished.connect(lambda _result: setattr(self, "_find_dialog", None))
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._find_dialog = dialog
        dialog.show()

    def _close_find_replace(self) -> None:
        """Shut the dialog before a batch run — they write the same rows.

        Clears the handle here rather than waiting for `finished`: a dialog that was
        never actually shown emits nothing on close, and a stale handle would make the
        button think a dialog is still up.
        """
        dialog, self._find_dialog = self._find_dialog, None
        if dialog is not None:
            dialog.close()

    def _jump_to_match(self, index: int, field: str, search: str, case_sensitive: bool) -> None:
        """Open a chapter from the dialog's list and select its first match there.

        Selecting the row loads the panes through the normal path (which also flushes
        pending edits), then the pane re-finds the text rather than trusting an offset
        from the scan: a pane shows "title\n\nbody", so a raw field offset would land in
        the wrong place — and for a title match, in the wrong text entirely.
        """
        if self.project is None:
            return
        row = self.model.row_for_index(index)
        if row is None:
            return  # deleted since the preview — nothing to open
        was_open = self._preview_idx
        # VIEW rows: under a sort the chapter is wherever the current ordering puts it.
        view_index = self.proxy.mapFromSource(self.model.index(row, 0))
        self.table.selectRow(view_index.row())  # → _on_row_selected loads the preview panes
        self.table.scrollTo(view_index)
        view = (
            self.translated_view
            if field in (FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE)
            else self.original_view
        )
        flags = (
            QTextDocument.FindFlag.FindCaseSensitively
            if case_sensitive
            else QTextDocument.FindFlag(0)
        )
        if was_open != index:
            self._move_to_start(view)  # a freshly loaded pane starts from the top
        # Otherwise search on from the cursor, so double-clicking the same row again
        # walks a chapter with several hits instead of pinning the first one.
        if not view.find(search, flags):
            self._move_to_start(view)
            view.find(search, flags)  # wrap; a real miss just leaves the cursor at the top
        view.ensureCursorVisible()
        # The dialog has keyboard focus right now — hand it to the pane, or the user's
        # first keystroke on the sentence they came to fix lands in the search box.
        self.window().activateWindow()
        view.setFocus()

    def _flush_pane_edits(self) -> None:
        self._save_preview_edits()
        self._save_original_edits()

    def _show_match(self, index: int, field: str, start: int, length: int) -> None:
        """Select one exact match for the dialog's walk; `start` is a raw field offset.

        By position rather than `view.find`: the walk needs the Nth hit, not the next one
        from the cursor, and Qt and `re` disagree on some case-insensitive matches. Focus
        stays in the dialog, where the user is about to press Thay thế or Bỏ qua.
        """
        if self.project is None:
            return
        self._jump_to_chapter(index)
        chapter = self.project.chapter(index)
        if chapter is None:
            return
        # Reload even when the chapter was already open: saving strips whitespace the
        # pane still shows, and that would put the selection a few characters off.
        self._load_preview(chapter)
        if self._find_dialog is not None:
            self._find_dialog.set_current_chapter(index)
        if field in (FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE):
            view, title = self.translated_view, chapter.translated_title
        else:
            view, title = self.original_view, chapter.title
        if view.document().isEmpty():
            return  # a translated title without a body is not shown in the pane
        text = getattr(chapter, field) or ""
        lead = f"{title}\n\n" if field in (FIELD_TRANSLATED, FIELD_CONTENT) else ""
        cursor = view.textCursor()
        cursor.setPosition(self._pane_position(lead + text[:start]))
        cursor.setPosition(
            self._pane_position(lead + text[: start + length]),
            QTextCursor.MoveMode.KeepAnchor,
        )
        view.setTextCursor(cursor)
        view.centerCursor()

    @staticmethod
    def _pane_position(prefix: str) -> int:
        """Qt cursor position after `prefix`: UTF-16 units, with CRLF as one break."""
        return len(prefix.replace("\r\n", "\n").encode("utf-16-le")) // 2

    def _jump_to_chapter(self, index: int) -> None:
        """Open a chapter in the preview panes, from a dialog's list.

        The plain version of `_jump_to_match`: the QC result view has no search term, the
        user just wants to READ the chapter a verdict is about before deciding whether to
        believe it. Selecting the row loads the panes through the normal path, which also
        flushes any pending edit.
        """
        if self.project is None:
            return
        row = self.model.row_for_index(index)
        if row is None:
            return  # deleted since the scan — nothing to open
        # VIEW rows: under a sort the chapter is wherever the current ordering puts it.
        view_index = self.proxy.mapFromSource(self.model.index(row, 0))
        self.table.selectRow(view_index.row())  # → _on_row_selected loads the preview panes
        self.table.scrollTo(view_index)

    @staticmethod
    def _move_to_start(view: QPlainTextEdit) -> None:
        cursor = view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        view.setTextCursor(cursor)

    def _on_replacements_applied(self, indices: set) -> None:
        if self.project is None:
            return
        # Titles and the preview panes may both have changed; refresh the table, then
        # reload the open chapter. _load_preview clears the modified flag, so the
        # reloaded pane won't trigger a redundant save-on-blur.
        self.model.set_chapters(self.project.chapters())
        if self._preview_idx is not None and self._preview_idx in indices:
            self._load_preview(self.project.chapter(self._preview_idx))

    # --------------------------------------------------------------- rewrite

    def _open_names(self) -> None:
        """Review the novel's character-name list — see `name_glossary.py`."""
        from noveltrans.gui.name_glossary_dialog import NameGlossaryDialog

        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        # Same flush as the rewrite dialog: a half-typed manual edit must reach the database
        # before a dialog reads or rewrites the same rows.
        self._save_preview_edits()
        self._save_original_edits()

        dialog = NameGlossaryDialog(
            self.project, self, engine=self.engine_combo.currentData() or "",
            config=self.config,
        )
        self._names_dialog = dialog
        dialog.applied.connect(self._on_replacements_applied)  # same refresh as find/replace
        dialog.retranslate_requested.connect(self._retranslate_indices)
        try:
            dialog.exec()
        finally:
            self._names_dialog = None

    def _open_address(self) -> None:
        """Edit the novel's address table — see `address_table.py` (feature 113)."""
        from noveltrans.gui.address_table_dialog import AddressTableDialog

        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        self._save_preview_edits()  # the fix pass reads `translated` — flush edits first
        self._save_original_edits()
        dialog = AddressTableDialog(
            self.project, self, engine=self.engine_combo.currentData() or "",
            config=self.config,
        )
        dialog.retranslate_requested.connect(self._retranslate_indices)
        dialog.fix_requested.connect(self._start_address_fix)
        dialog.exec()

    def _start_qc_address_fix(self, indices: list) -> None:
        """The pronoun fix for chapters picked in the QC result view: run by the engine the
        user set up for QC (its AI check is what flagged them), not by the 🗣 Xưng hô
        dialog's, which they may never have opened."""
        self._start_address_fix(
            indices, engine=self.config.qc_ai_engine, model=self.config.qc_ai_model
        )

    def _start_address_fix(
        self, indices: list, engine: str | None = None, model: str | None = None
    ) -> None:
        """Fix the xưng hô of `indices` in place, by AI (feature 113, `AddressFixWorker`).

        Held in the rewrite slot: it is the same kind of job — it rewrites `translated` —
        so busy checks, Dừng, pause and shutdown all already cover it. `engine`/`model`
        default to the 🗣 Xưng hô dialog's choice.
        """
        from noveltrans.gui.workers import AddressFixWorker

        if self.project is None or not indices:
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        if engine is None:
            engine, model = self.config.address_ai_engine, self.config.address_ai_model
        worker = AddressFixWorker(
            self.project.path, engine, list(indices),
            api_key=self.config.claude_api_key,
            model=model or "",
            cli_command=self.config.cli_command_for(engine),
            base_url=self.config.lmstudio_url if engine == "lmstudio" else "",
        )
        self._rewrite_worker = worker
        self._progress_verb = f"Đang sửa xưng hô ({engine})"
        self._close_find_replace()
        for button in (self.translate_button, self.retranslate_button,
                       self.find_replace_button, self.rewrite_button, self.qc_button):
            button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.picker.setEnabled(False)
        self.progress.setMaximum(max(len(indices), 1))
        self.progress.setValue(0)
        worker.failed.connect(self._on_address_fix_failed)
        worker.progress.connect(self._on_progress)
        worker.chapter_done.connect(self._on_chapter_updated)
        self._address_fix_errors = {}
        worker.chapter_error.connect(self._on_address_fix_error)
        worker.finished_ok.connect(self._on_address_fix_finished)
        track_worker(worker)
        self._job = job_registry.register(worker, kind="Sửa xưng hô", novel=self._job_novel())
        self.pause_button.set_job(self._job.id if self._job else None)
        worker.start()

    def _on_address_fix_failed(self, message: str) -> None:
        self._reset_buttons()
        QMessageBox.warning(self, "Không sửa được xưng hô", message)

    def _on_address_fix_error(self, idx: int, message: str) -> None:
        self._address_fix_errors[idx] = message

    def _on_address_fix_finished(self, changed: int, unchanged: int, errors: int) -> None:
        self._reset_buttons()
        message = f"Sửa xưng hô xong: {changed} chương đã sửa"
        if unchanged:
            message += f", {unchanged} chương không cần sửa"
        if errors:
            # The reason varies (the AI changed other words, a timeout, a network error),
            # so name the chapters and the first reason rather than guess one for all.
            failed = sorted(self._address_fix_errors)
            numbers = ", ".join(str(i + 1) for i in failed[:10]) + ("…" if len(failed) > 10 else "")
            message += f", {errors} chương lỗi nên giữ nguyên bản cũ"
            if failed:
                message += f" (chương {numbers} — {self._address_fix_errors[failed[0]]})"
        self.status_label.setText(
            message + ". Hoàn tác được: chuột phải chương → “↩︎ Hoàn tác sửa xưng hô”."
        )

    def _retranslate_indices(self, indices: list) -> None:
        """Drop the translations of `indices` and queue exactly those for another pass.

        The refresh goes through `_on_replacements_applied` rather than repeating its two
        lines: clearing a translation changes the table AND, if that chapter is the one
        open, the preview panes — which is exactly what that handler already gets right.
        (It called a `_reload_table` that has never existed, since feature 072; the crash
        needed the Name Glossary dialog's re-translate button to reach it.)
        """
        if self.project is None or not indices:
            return
        indices = list(indices)
        self.project.clear_translations(indices)
        self._on_replacements_applied(set(indices))
        self._start_translate(indices=indices)

    # ------------------------------------------------- translation QC (084)

    def _qc_settings(self, engine: str, model: str, base_url: str):
        """The QC plan for a translate run, or None when QC is switched off.

        None is the whole backward-compatibility guarantee: with `qc_enabled` false the
        worker gets exactly the arguments it has always got.
        """
        if not self.config.qc_enabled:
            return None
        fallback = QcEngineSpec(
            engine_name=engine,
            model=model,
            api_key=self.config.claude_api_key,
            cli_command=self.config.cli_command_for(engine),
            base_url=base_url,
        )
        return qc_settings_from_config(self.config, fallback)

    def _open_qc(self) -> None:
        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        # Flush half-typed edits first, so the check reads what is actually on screen.
        self._save_preview_edits()
        self._save_original_edits()

        dialog = QcDialog(self.project, self.config, self)
        dialog.start_requested.connect(self._start_qc)
        dialog.results_requested.connect(self._show_qc_results)
        dialog.exec()

    def _start_qc(self, params: dict) -> None:
        """Run a quality scan. Writes verdicts only — never a translation."""
        if self.project is None or self._busy():
            return
        fallback = QcEngineSpec(
            engine_name=self.config.translator,
            model=self.config.cli_model_for(self.config.translator),
            api_key=self.config.claude_api_key,
            cli_command=self.config.cli_command_for(self.config.translator),
            base_url=self.config.lmstudio_url,
        )
        worker = QcScanWorker(
            self.project.path,
            qc_settings_from_config(self.config, fallback),
            params.get("target_lang", "vi"),
            start_idx=params.get("start_idx", 0),
            end_idx=params.get("end_idx"),
            force=bool(params.get("force")),
            limit=int(params.get("limit") or 0),
            indices=params.get("indices"),
        )
        self._qc_worker = worker
        total = len(
            chapters_to_qc(
                self.project,
                params.get("target_lang", "vi"),
                indices=params.get("indices"),
                start_idx=params.get("start_idx", 0),
                end_idx=params.get("end_idx"),
                force=bool(params.get("force")),
            )
        )
        if params.get("limit"):
            total = min(total, int(params["limit"]))
        self._progress_verb = "Đang kiểm tra"
        self._close_find_replace()
        self.translate_button.setEnabled(False)
        self.retranslate_button.setEnabled(False)
        self.find_replace_button.setEnabled(False)
        self.rewrite_button.setEnabled(False)
        self.qc_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.picker.setEnabled(False)
        self.progress.setMaximum(max(total, 1))
        self.progress.setValue(0)

        worker.progress.connect(self._on_progress)
        worker.chapter_done.connect(self._on_chapter_updated)
        worker.failed.connect(self._on_failed)
        worker.finished_ok.connect(self._on_qc_finished)
        track_worker(worker)  # a whole novel is a long run — don't let the Mac sleep
        self._job = job_registry.register(worker, kind="Kiểm tra dịch", novel=self._job_novel())
        self.pause_button.set_job(self._job.id if self._job else None)
        worker.start()

    def _on_qc_finished(self, checked: int, failed: int) -> None:
        self._reset_buttons()
        self.status_label.setText(
            f"Kiểm tra xong {checked} chương — {failed} chương chưa đạt."
            if failed
            else f"Kiểm tra xong {checked} chương — tất cả đều đạt."
        )
        if failed:
            self._show_qc_results()

    def _show_qc_results(self) -> None:
        """The review step: read the failures, pick the ones worth re-translating."""
        if self.project is None:
            return
        failures = self.project.qc_failures()
        if not failures:
            self.status_label.setText("Không có chương nào bị đánh dấu lỗi.")
            return
        dialog = QcResultDialog(failures, self)
        dialog.chapter_activated.connect(self._jump_to_chapter)
        dialog.retranslate_requested.connect(self._retranslate_qc_failures)
        dialog.exec()

    def _retranslate_qc_failures(self, indices: list) -> None:
        """Fix chapters picked in the QC result view by the cheapest route that works —
        the title alone, names corrected in place, or the whole chapter (features 094, 095;
        see `split_retranslation`).

        Only full re-translations are cleared: the other two keep their body, and clearing
        it first would throw away exactly the text those paths exist to protect.
        """
        if self.project is None or not indices:
            return
        chapters = [c for c in (self.project.chapter(i) for i in indices) if c is not None]
        plan = split_retranslation(chapters)

        # Name slips are fixed only as far as a person approves, pair by pair — see
        # `NameFixReviewDialog`. Asked BEFORE anything is cleared, so cancelling it leaves
        # every chapter exactly as it was.
        name_fix: set[int] = set()
        approved: set = set()
        profile = None
        if plan.name_fix:
            profile, proposals = self._name_fix_proposals(plan.name_fix)
            if proposals:
                dialog = NameFixReviewDialog(proposals, self)
                if not self._exec_name_fix_review(dialog):
                    self.status_label.setText("Đã huỷ dịch lại.")
                    return
                approved = dialog.approved_keys()
                name_fix = dialog.approved_chapters() & set(plan.name_fix)
            else:
                # Nothing left to propose (the novel changed since the scan): re-checking
                # is free, and it clears a verdict that no longer holds.
                name_fix = set(plan.name_fix)

        skipped = set(plan.name_fix) - name_fix  # unapproved: left as they are, still marked
        # Pronoun drift is fixed in place by its own worker (feature 113), after any
        # translate run below — never at the same time.
        address_fix = list(plan.address_fix)
        run = [i for i in indices if i not in skipped and i not in set(address_fix)]
        if not run and not address_fix:
            self.status_label.setText("Không sửa cặp tên nào — các chương giữ nguyên.")
            return
        if not run:
            self._start_qc_address_fix(address_fix)
            return
        self._pending_address_fix = address_fix
        if plan.full:
            self.project.clear_translations(plan.full)
            self._on_replacements_applied(set(plan.full))
        self._start_translate(
            indices=run,
            title_only=set(plan.title_only),
            name_fix=name_fix,
            approved_names=approved,
            name_profile=profile,
        )

    def _name_fix_proposals(self, indices: list[int]):
        """`(profile, proposals)` for the name-slip chapters among a QC re-translation.

        The profile is learned from the whole novel, as the scan learns it, and handed to
        the worker afterwards so the edits applied are exactly the ones reviewed.
        """
        from noveltrans.name_glossary import person_readings, read_names
        from noveltrans.translators.qc import build_name_profile, propose_name_fixes

        chapters = self.project.chapters()
        # BusyCursor, not WaitCursor: WaitCursor under a modal dialog's exec() crashes
        # Qt on macOS 27 (SIGTRAP in QImage::toCGImage). See changes/107-THUMBNAIL-ALL-CRASH.
        QApplication.setOverrideCursor(Qt.CursorShape.BusyCursor)
        try:
            profile = build_name_profile(
                (c.translated for c in chapters if c.translated),
                person_readings(read_names(self.project.path)).values(),
            )
            wanted = set(indices)
            texts = [
                (c.index, text)
                for c in chapters if c.index in wanted
                for text in (c.translated_title, c.translated)
            ]
            return profile, propose_name_fixes(texts, profile)
        finally:
            QApplication.restoreOverrideCursor()

    def _exec_name_fix_review(self, dialog) -> bool:
        """The seam tests drive instead of a live modal. True = continue."""
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _add_qc_action(self, menu, rows: list[int]) -> None:
        """Append "Kiểm tra chất lượng" for the translated chapters among `rows`."""
        chapters = [c for c in (self.model.chapter_at(row) for row in rows) if c is not None]
        indices = [c.index for c in chapters if c.translated]
        if not indices:
            return  # nothing translated here — offering it would only mislead

        menu.addSeparator()
        label = (
            "🔍 Kiểm tra chất lượng chương này"
            if len(indices) == 1
            else f"🔍 Kiểm tra chất lượng {len(indices)} chương"
        )
        action = menu.addAction(label)
        busy = self._busy()
        action.setEnabled(not busy)
        if busy:
            menu.setToolTipsVisible(True)  # QMenu hides action tooltips unless asked
            action.setToolTip(self._busy_message())
        action.triggered.connect(lambda _=False, idxs=indices: self._qc_rows(idxs))

    def _qc_rows(self, indices: list[int]) -> None:
        """Check exactly these chapters (the table's right-click menu)."""
        if not indices or self.project is None:
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        self._save_preview_edits()
        self._start_qc({"target_lang": "vi", "indices": indices, "force": True})

    def _open_rewrite(self) -> None:
        if self.project is None:
            QMessageBox.information(self, "Chưa chọn truyện", "Hãy tải một truyện ở Tab 1 trước.")
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        # Flush half-typed manual edits FIRST, so the rewrite reads the latest text and a
        # later focus-out cannot overwrite its result. The modal then blocks further pane
        # edits while it is open.
        self._save_preview_edits()
        self._save_original_edits()

        dialog = RewriteDialog(self.project, self.config, self._preview_idx, self)
        self._rewrite_dialog = dialog
        dialog.start_requested.connect(self._start_rewrite)
        dialog.preview_requested.connect(self._start_rewrite)
        dialog.undo_requested.connect(self._undo_rewrite)
        dialog.applied.connect(self._on_replacements_applied)  # same refresh either way
        try:
            dialog.exec()
        finally:
            self._rewrite_dialog = None

    def _start_rewrite(self, params: dict) -> None:
        """Run a rewrite batch, or a one-chapter preview when `dry_run` is set.

        One worker for both: a preview that took a different path would prove nothing
        about the hours-long run it exists to justify.
        """
        if self.project is None or self._busy():
            return
        engine = params.get("engine_name", "")
        dry_run = bool(params.get("dry_run"))
        worker = RewriteWorker(
            self.project.path,
            engine,
            params.get("target_lang", "vi"),
            api_key=self.config.claude_api_key,
            model=params.get("model", ""),
            cli_command=self.config.cli_command_for(engine),
            base_url=self.config.lmstudio_url if engine == "lmstudio" else "",
            indices=params.get("indices"),
            start_idx=params.get("start_idx", 0),
            end_idx=params.get("end_idx"),
            force=bool(params.get("force")),
            dry_run=dry_run,
        )
        self._rewrite_worker = worker
        worker.failed.connect(self._on_rewrite_failed)

        if dry_run:
            # Writes nothing, so it stays out of the progress bar, the job registry and
            # the wake-lock; its results go straight back to the dialog that asked.
            dialog = self._rewrite_dialog
            if dialog is not None:
                worker.preview_ready.connect(dialog.show_preview)
                worker.chapter_error.connect(dialog.show_preview_error)
                worker.finished_ok.connect(lambda *_: dialog.preview_finished())
            worker.start()
            return

        total = len(
            chapters_to_rewrite(
                self.project,
                params.get("target_lang", "vi"),
                indices=params.get("indices"),
                start_idx=params.get("start_idx", 0),
                end_idx=params.get("end_idx"),
                force=bool(params.get("force")),
            )
        )
        self._progress_verb = "Đang viết lại"
        self._close_find_replace()
        self.translate_button.setEnabled(False)
        self.retranslate_button.setEnabled(False)
        self.find_replace_button.setEnabled(False)
        self.rewrite_button.setEnabled(False)
        self.qc_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.picker.setEnabled(False)
        self.progress.setMaximum(max(total, 1))
        self.progress.setValue(0)

        worker.progress.connect(self._on_progress)
        worker.chapter_done.connect(self._on_chapter_updated)
        worker.chapter_error.connect(lambda idx, _msg: self._on_chapter_updated(idx))
        worker.finished_ok.connect(self._on_rewrite_finished)
        track_worker(worker)  # a whole novel is hours — don't let the Mac sleep
        self._job = job_registry.register(worker, kind="Viết lại", novel=self._job_novel())
        self.pause_button.set_job(self._job.id if self._job else None)
        worker.start()

    def _rewrite_rows(self, indices: list[int]) -> None:
        """Rewrite exactly these chapters (the table's right-click menu)."""
        if not indices or self.project is None:
            return
        if self._busy():
            self.status_label.setText(self._busy_message())
            return
        self._save_preview_edits()
        self._start_rewrite(
            {
                "engine_name": self.config.rewrite_ai_engine,
                "model": self.config.rewrite_ai_model,
                "target_lang": "vi",
                "indices": indices,
            }
        )

    def _undo_rewrite(self, idx) -> None:
        """Undo a rewrite: `idx` is a chapter index, or None for the whole novel."""
        if self.project is None:
            return
        restored = self.project.restore_translation(idx)
        if not restored:
            return
        self.model.set_chapters(self.project.chapters())
        if self._preview_idx is not None:
            self._load_preview(self.project.chapter(self._preview_idx))
        self.status_label.setText(f"Đã hoàn tác viết lại {restored} chương.")

    def _undo_rewrite_rows(self, indices: list[int]) -> None:
        for index in indices:
            self._undo_rewrite(index)

    def _undo_address_fix_rows(self, indices: list[int]) -> None:
        """Put back the body from before the pronoun fix (feature 113) — the fix alone."""
        if self.project is None:
            return
        restored = sum(self.project.restore_address_fix(i) for i in indices)
        if not restored:
            return
        self.model.set_chapters(self.project.chapters())
        if self._preview_idx is not None:
            self._load_preview(self.project.chapter(self._preview_idx))
        self.status_label.setText(f"Đã hoàn tác sửa xưng hô {restored} chương.")

    def _menu_rows(self, index) -> list[int]:
        """The rows a right-click at `index` should act on.

        The *selection*, so one right-click can act on everything highlighted —
        `enable_cell_copy` keeps a multi-row selection alive when the click lands inside
        it. A click outside the selection collapses to that row, like every desktop table.
        """
        rows = self._selected_rows()
        clicked = source_index(self.table, index).row() if index.isValid() else None
        if clicked is not None and clicked not in rows:
            return [clicked]
        return rows

    def _table_context_actions(self, menu, index) -> None:
        """Per-chapter "Dịch" / "Viết lại" / "Hoàn tác" on the table's right-click menu.

        Translate first: it is the tab's primary verb, and the button row below lists it
        first too.
        """
        if self.project is None:
            return
        rows = self._menu_rows(index)
        self._add_translate_action(menu, rows)
        self._add_rewrite_actions(menu, rows)
        self._add_qc_action(menu, rows)
        add_enable_actions(menu, self.table, self.model, index)

    def _add_translate_action(self, menu, rows: list[int]) -> None:
        """Append "Dịch"/"Dịch lại" for `rows` — the batch behind this feature."""
        indices, skipped = self._translatable_indices(rows)
        if not indices:
            return  # nothing downloaded here — offering it would only mislead
        translated = {
            c.index
            for row in rows
            if (c := self.model.chapter_at(row)) is not None and c.translated
        }
        # Say what the click will actually do. "Dịch lại" only when every target already
        # has a translation to replace; otherwise this is a first pass for at least one
        # of them and "Dịch lại" would be simply wrong.
        again = all(i in translated for i in indices)
        verb = "↻ Dịch lại" if again else "🔤 Dịch"
        label = f"{verb} chương này" if len(indices) == 1 else f"{verb} {len(indices)} chương"

        menu.addSeparator()
        action = menu.addAction(label)
        busy = self._busy()
        action.setEnabled(not busy)
        hints = []
        if busy:
            hints.append(self._busy_message())
        if skipped:
            hints.append(f"Bỏ qua {skipped} chương chưa có nội dung gốc.")
        if hints:
            menu.setToolTipsVisible(True)  # QMenu hides action tooltips unless asked
            action.setToolTip(" ".join(hints))
        # Snapshot the ROWS and re-resolve them at trigger time, so _translatable_indices
        # stays the only authority on what is eligible.
        rows_snapshot = list(rows)
        action.triggered.connect(lambda: self._translate_rows(rows_snapshot))

    def _add_rewrite_actions(self, menu, rows: list[int]) -> None:
        """Append "Viết lại" / "Hoàn tác viết lại" for `rows`."""
        chapters = [c for c in (self.model.chapter_at(row) for row in rows) if c is not None]
        rewritable = [c.index for c in chapters if c.translated]
        undoable = [c.index for c in chapters if c.is_rewritten]
        fixed = [c.index for c in chapters if c.is_address_fixed]
        if not rewritable and not undoable and not fixed:
            return  # nothing translated here — offering it would only mislead

        menu.addSeparator()
        busy = self._busy()
        if rewritable:
            label = (
                "✍️ Viết lại chương này"
                if len(rewritable) == 1
                else f"✍️ Viết lại {len(rewritable)} chương"
            )
            action = menu.addAction(label)
            action.setEnabled(not busy)
            action.triggered.connect(lambda _=False, idxs=rewritable: self._rewrite_rows(idxs))
        if undoable:
            label = (
                "↩︎ Hoàn tác viết lại"
                if len(undoable) == 1
                else f"↩︎ Hoàn tác viết lại {len(undoable)} chương"
            )
            action = menu.addAction(label)
            action.setEnabled(not busy)
            action.triggered.connect(
                lambda _=False, idxs=undoable: self._undo_rewrite_rows(idxs)
            )
        if fixed:
            label = (
                "↩︎ Hoàn tác sửa xưng hô"
                if len(fixed) == 1
                else f"↩︎ Hoàn tác sửa xưng hô {len(fixed)} chương"
            )
            action = menu.addAction(label)
            action.setEnabled(not busy)
            action.triggered.connect(
                lambda _=False, idxs=fixed: self._undo_address_fix_rows(idxs)
            )
        if busy:
            menu.setToolTipsVisible(True)  # QMenu hides action tooltips unless asked

    def _on_rewrite_failed(self, message: str) -> None:
        self._reset_buttons()
        if self._rewrite_dialog is not None:
            self._rewrite_dialog.preview_finished()
        QMessageBox.warning(self, "Không viết lại được", message)

    def _on_rewrite_finished(self, ok: int, errors: int) -> None:
        self._reset_buttons()
        message = f"Viết lại xong: {ok} chương"
        if errors:
            message += (
                f", {errors} chương giữ nguyên bản dịch cũ vì bản viết lại không đạt "
                "(xem cột Lỗi)"
            )
        self.status_label.setText(message + ".")

    # -------------------------------------------------------------- lifecycle

    def _busy_message(self) -> str:
        """Which run is in the way. Naming it beats a generic "something is running":
        the two batches take very different amounts of time to finish."""
        if self._rewrite_worker is not None and self._rewrite_worker.isRunning():
            return "Đang có phiên viết lại / sửa xưng hô chạy — chờ xong rồi thử lại."
        if self._qc_worker is not None and self._qc_worker.isRunning():
            return "Đang kiểm tra chất lượng — chờ xong rồi thử lại."
        return "Đang có phiên dịch chạy — chờ xong rồi thử lại."

    def _busy(self) -> bool:
        """True while either batch is running.

        The two must never overlap: they write the same rows, and a rewrite reads
        `translated` while a translation is replacing it.
        """
        return any(
            worker is not None and worker.isRunning()
            for worker in (self._worker, self._rewrite_worker, self._qc_worker)
        )

    def _cancel(self) -> None:
        cancelled = False
        for worker in (self._worker, self._rewrite_worker, self._qc_worker):
            if worker is not None:
                worker.cancel()
                cancelled = True
        if cancelled:
            self.status_label.setText("Đang dừng sau chương hiện tại…")

    def _on_progress(self, done: int, total: int, title: str) -> None:
        self.progress.setMaximum(total)
        self.progress.setValue(done)
        if title:
            self.status_label.setText(f"{self._progress_verb}: {title}")

    def _on_chapter_started(self, idx: int) -> None:
        self.model.mark_in_progress(idx)

    def _on_chapter_updated(self, idx: int) -> None:
        if self.project is None:
            return
        chapter = self.project.chapter(idx)
        if chapter is not None:
            self.model.update_chapter(chapter)
            if idx == self._preview_idx:  # fresh translation replaces the stale pane
                self._load_preview(chapter)

    def _on_failed(self, message: str) -> None:
        self._reset_buttons()
        QMessageBox.warning(self, "Không dịch được", message)

    def _on_finished(self, ok: int, errors: int) -> None:
        self._reset_buttons()
        message = f"Dịch xong: {ok} chương thành công"
        if errors:
            message += f", {errors} lỗi (bấm 'Dịch tất cả' để thử lại)"
        self.status_label.setText(message + ".")
        worker = self.sender()
        if worker is not None and getattr(worker, "address_fix_after", None):
            worker.address_fix_ok = True

    def _on_translate_thread_done(self) -> None:
        """Run the pronoun fix queued with this translate run, once its thread has ended.

        Only after a run that reported finished_ok: a failure, or a run that returned with
        no signal at all, drops it. A Dừng stops the whole request, not just its first half.
        """
        worker = self.sender()
        pending = list(getattr(worker, "address_fix_after", None) or [])
        if (
            pending
            and getattr(worker, "address_fix_ok", False)
            and not getattr(worker, "_cancelled", False)
        ):
            self._start_qc_address_fix(pending)

    def _reset_buttons(self) -> None:
        self.translate_button.setEnabled(True)
        self.retranslate_button.setEnabled(True)
        self.find_replace_button.setEnabled(True)
        self.rewrite_button.setEnabled(True)
        self.qc_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.picker.setEnabled(True)
        # Safety net: a cancelled/failed run must never leave a row stuck on "Đang dịch".
        self.model.clear_in_progress()

    def _job_novel(self) -> str:
        """The novel label for the menu-bar job row — this tab's own project.

        Deliberately not Workspace.current_title(): each tab has an independent picker,
        so an audio job on a different novel would be labelled with the scrape tab's.
        """
        return self.project.meta.display_name() if self.project is not None else ""

    def has_running_workers(self) -> bool:
        # Only the batch runs are user-meaningful work worth a close-confirm; the
        # models-list fetch is a short background metadata call (shutdown still joins it).
        return self._busy()

    def shutdown(self) -> None:
        self._save_preview_edits()
        self._save_original_edits()
        for worker in (self._worker, self._rewrite_worker, self._qc_worker):
            if worker is not None and worker.isRunning():
                worker.cancel()
                worker.wait(60_000)
        if self._models_worker is not None and self._models_worker.isRunning():
            self._models_worker.wait(20_000)  # bounded by the 15s subprocess timeout
