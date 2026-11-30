"""Tên nhân vật — review and correct the per-novel character-name list.

The list is what makes a character's name identical in every chapter: recurring Chinese
names are replaced with their Hán-Việt reading before the text reaches the engine, so
nothing depends on the model remembering what it did last chapter. `name_glossary.py`
owns the file and the merge rule; this file is only the Qt wiring.

The reason it is editable rather than automatic: the Hán-Việt table has one reading per
character, but a name can have a conventional spelling that differs from it, and some
characters have no reading at all so the detector drops the whole name. Both are things
only the reader of that novel can settle, and neither is visible until it is shown in a
list. Correcting a reading here pins it — a later re-detect will not undo it.

The dialog does not own a batch worker: it emits what the user asked for and the tab
starts it, keeping `has_running_workers` / `shutdown` / the job registry in one place. It
does own the name *scan*, which writes nothing.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from noveltrans.find_replace import FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE, scan
from noveltrans.name_glossary import (
    KIND_ITEM,
    KIND_ORG,
    KIND_PERSON,
    KIND_PLACE,
    ORIGIN_MANUAL,
    NameEntry,
    latin_candidates,
    machine_reading,
    merge_detected,
    read_names,
    person_entries,
    rederive,
    set_latin,
    set_terms,
    stored_latin_mode,
    term_candidates,
    write_names,
)
from noveltrans.gui.widgets import SortableItem, enable_table_sorting
from noveltrans.gui.workers import CompletionWorker, NameScanWorker
from noveltrans.storage import NovelProject
from noveltrans.translators.foreign_names import (
    SUGGEST_SHARE,
    build_latin_prompt,
    context_snippet,
    foreign_share,
    looks_transliterated,
    parse_latin_reply,
)
from noveltrans.translators.names import to_hanviet
from noveltrans.translators.terms import build_terms_prompt, parse_terms_reply

# Workers still inside an engine call when the dialog closed: kept alive until they finish,
# so Qt does not destroy a running thread.
_DETACHED: set = set()

_COL_SOURCE = 0  # also carries the "use this name" checkbox
_COL_READING = 1
_COL_AUTO = 2
_COL_COUNT = 3
_COL_KIND = 4  # feature 121

_KIND_LABELS = {
    KIND_PERSON: "Người",
    KIND_PLACE: "Địa danh",
    KIND_ORG: "Môn phái / tổ chức",
    KIND_ITEM: "Vật phẩm / công pháp",
}


class _KindDelegate(QStyledItemDelegate):
    """A combo box for the "Loại" column; the kind itself lives in UserRole."""

    def createEditor(self, parent, option, index):  # noqa: N802 — Qt override
        combo = QComboBox(parent)
        for kind, label in _KIND_LABELS.items():
            combo.addItem(label, kind)
        return combo

    def setEditorData(self, editor, index):  # noqa: N802 — Qt override
        at = editor.findData(index.data(Qt.ItemDataRole.UserRole))
        editor.setCurrentIndex(max(at, 0))

    def setModelData(self, editor, model, index):  # noqa: N802 — Qt override
        model.setData(index, editor.currentData(), Qt.ItemDataRole.UserRole)
        model.setData(index, editor.currentText(), Qt.ItemDataRole.DisplayRole)

# Below this, a reading is too short to replace safely across a whole novel — a
# one-syllable name collides with ordinary Vietnamese words.
_MIN_REPAIR_SYLLABLES = 2


class NameGlossaryDialog(QDialog):
    """The per-novel name list: review, correct, add, and optionally repair what is done."""

    applied = Signal(set)  # {chapter index, …} rewritten in place
    retranslate_requested = Signal(list)  # [chapter index, …] to translate again

    def __init__(
        self, project: NovelProject, parent=None, *, engine: str = "", config=None
    ):
        super().__init__(parent)
        self.setWindowTitle("Tên riêng")
        self.resize(760, 540)
        self.project = project
        self._entries: list[NameEntry] = read_names(project.path)
        self._original = {e.source: e.reading for e in self._entries}
        self._scan_worker: NameScanWorker | None = None
        self._rescanned = False  # a "Dò lại" ran with the current detector
        # Feature 120: the translate tab's engine, asked for Latin spellings of foreign names.
        self._engine = engine
        self.config = config
        self._latin_worker: CompletionWorker | None = None
        self._latin_asked: list[str] = []
        self._terms_worker: CompletionWorker | None = None
        self._terms_asked: list[str] = []
        self._terms_auto: dict[str, str] = {}
        self._terms_western = False
        self._filling = False  # guards the itemChanged handler against its own writes

        self.header = QLabel("")
        self.header.setWordWrap(True)

        self.latin_check = QCheckBox(
            "Tên phương Tây giữ dạng Latin (Avery thay vì Ngải Phù Thụy)"
        )
        self.latin_check.setToolTip(
            "Cho truyện bối cảnh phương Tây: tên phiên âm như 艾芙瑞, 梵拉 sẽ được viết bằng "
            "tên Latin gốc thay vì đọc Hán-Việt từng chữ. Bấm “Đề xuất tên Latin” để AI "
            "gợi ý, rồi kiểm tra trước khi Lưu."
        )
        self.latin_check.setChecked(stored_latin_mode(project.path))
        # The file's `edited` flags are trusted here (the table's are derived later), so an
        # unedited entry is shown with the proposal for the current mode, not a stale one.
        self._entries = rederive(self._entries, self.latin_check.isChecked())
        self.latin_check.toggled.connect(self._on_latin_toggled)
        self.latin_button = QPushButton("✨ Đề xuất tên Latin")
        self.latin_button.setToolTip(
            "Hỏi AI (engine đang chọn ở tab Dịch) tên Latin gốc của các tên phiên âm "
            "chưa có. Một lần gọi; bạn xem lại trước khi Lưu."
        )
        self.latin_button.clicked.connect(self._ask_latin)
        self.latin_button.setEnabled(self.latin_check.isChecked())

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Tên gốc (✓ = dùng)", "Cách viết", "Máy đề xuất", "Số lần", "Loại"]
        )
        self.table.setItemDelegateForColumn(_COL_KIND, _KindDelegate(self.table))

        self.kind_filter = QComboBox()
        self.kind_filter.addItem("Tất cả loại", "")
        for kind, label in _KIND_LABELS.items():
            self.kind_filter.addItem(label, kind)
        self.kind_filter.currentIndexChanged.connect(self._apply_filter)
        self.terms_button = QPushButton("✨ Đề xuất tên địa danh/vật phẩm")
        self.terms_button.setToolTip(
            "Hỏi AI (engine đang chọn ở tab Dịch) cách viết đúng cho địa danh, môn phái, vật "
            "phẩm, công pháp — sửa chữ đa âm (無相 → Vô Tướng) hoặc bỏ mục không phải tên riêng."
        )
        self.terms_button.clicked.connect(self._ask_terms)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(
            _COL_READING, QHeaderView.ResizeMode.Stretch
        )
        self.table.itemChanged.connect(self._on_item_changed)
        # Most-seen first, which is the order `_reload_table` already builds — so turning
        # sorting on changes nothing until the user clicks a header.
        enable_table_sorting(self.table, default_column=_COL_COUNT, ascending=False)

        self.scan_button = QPushButton("🔍 Dò lại từ bản gốc")
        self.scan_button.setToolTip(
            "Quét lại toàn bộ truyện để tìm tên mới. Cách viết bạn đã sửa sẽ được giữ nguyên."
        )
        self.scan_button.clicked.connect(self._rescan)
        self.add_button = QPushButton("＋ Thêm tên")
        self.add_button.setToolTip("Thêm một tên mà máy không tự tìm ra.")
        self.add_button.clicked.connect(self._add_row)
        self.remove_button = QPushButton("Xoá dòng")
        self.remove_button.clicked.connect(self._remove_row)
        self.save_button = QPushButton("Lưu")
        self.save_button.setProperty("primary", True)
        self.save_button.clicked.connect(self._save)
        self.close_button = QPushButton("Đóng")
        self.close_button.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(self.scan_button)
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.remove_button)
        buttons.addStretch(1)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.close_button)

        latin_row = QHBoxLayout()
        latin_row.addWidget(self.latin_check)
        latin_row.addStretch(1)
        latin_row.addWidget(self.latin_button)
        latin_row.addWidget(self.terms_button)
        latin_row.addWidget(self.kind_filter)

        layout = QVBoxLayout(self)
        layout.addWidget(self.header)
        layout.addLayout(latin_row)
        layout.addWidget(self.table, stretch=1)
        layout.addLayout(buttons)

        self._reload_table()
        if not self._entries:
            self._rescan()  # nothing stored yet — offer something to look at immediately

    # ------------------------------------------------------------------ table

    def _reload_table(self) -> None:
        # Sorting off while filling: every setItem would otherwise re-sort and move the
        # row being built. `_rows()` reads the table by walking it, and each row carries
        # its entry in UserRole, so the order it comes back in does not matter.
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        for entry in sorted(self._entries, key=lambda e: (-e.count, e.source)):
            self._insert_row(entry)
        self.table.setSortingEnabled(True)
        self._apply_filter()
        self._refresh_header()

    def _row_kind(self, row: int) -> str:
        item = self.table.item(row, _COL_KIND)
        kind = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return kind or KIND_PERSON

    def _apply_filter(self) -> None:
        wanted = self.kind_filter.currentData() or ""
        for row in range(self.table.rowCount()):
            self.table.setRowHidden(row, bool(wanted) and self._row_kind(row) != wanted)

    def _insert_row(self, entry: NameEntry) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)

        source = QTableWidgetItem(entry.source)
        source.setFlags(source.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        source.setCheckState(
            Qt.CheckState.Checked if entry.enabled else Qt.CheckState.Unchecked
        )
        source.setData(Qt.ItemDataRole.UserRole, entry)
        self.table.setItem(row, _COL_SOURCE, source)

        reading = QTableWidgetItem(entry.reading)
        if entry.edited:
            reading.setToolTip("Bạn đã sửa cách viết này — máy sẽ không ghi đè.")
        self.table.setItem(row, _COL_READING, reading)

        proposal = machine_reading(entry, self._latin_on())
        auto = QTableWidgetItem(proposal or "— không đọc được")
        auto.setFlags(auto.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if proposal and proposal != entry.auto and entry.auto:
            auto.setToolTip(f"Hán-Việt: {entry.auto}")
        self.table.setItem(row, _COL_AUTO, auto)

        # Keyed on the number: "—" and "12" and "9" do not sort as text.
        count = SortableItem(str(entry.count) if entry.count else "—", entry.count or 0)
        count.setFlags(count.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.table.setItem(row, _COL_COUNT, count)

        kind = QTableWidgetItem(_KIND_LABELS.get(entry.kind, _KIND_LABELS[KIND_PERSON]))
        kind.setData(Qt.ItemDataRole.UserRole, entry.kind)
        self.table.setItem(row, _COL_KIND, kind)

    def _refresh_header(self) -> None:
        if not self._entries:
            self.header.setText(
                "⚠️ Chưa có danh sách tên. Bấm “Dò lại từ bản gốc” để máy tìm giúp."
            )
            return
        used = sum(1 for e in self._entries if e.enabled and e.reading)
        by_kind = {
            label: sum(1 for e in self._entries if e.kind == kind)
            for kind, label in _KIND_LABELS.items()
        }
        breakdown = ", ".join(f"{n} {label.lower()}" for label, n in by_kind.items() if n)
        text = (
            f"{len(self._entries)} tên ({breakdown}), {used} tên đang được dùng khi dịch. "
            "Sửa cột “Cách viết” để ghim cách viết bạn muốn — lần dò sau sẽ không ghi đè. "
            "Địa danh / vật phẩm không có đuôi quen (豌豆射手) phải tự thêm."
        )
        share = foreign_share({e.source: e.count for e in person_entries(self._entries)})
        if not self._latin_on() and share >= SUGGEST_SHARE:
            text += (
                f"\n💡 Truyện này có vẻ bối cảnh phương Tây ({share:.0%} số lần gặp tên là "
                "tên phiên âm) — thử bật “Tên phương Tây giữ dạng Latin”."
            )
        self.header.setText(text)

    def _latin_on(self) -> bool:
        return self.latin_check.isChecked()

    def _rows(self, latin_mode: bool | None = None) -> list[NameEntry]:
        """The table's current state, as entries. `edited` is derived, never trusted.

        `latin_mode` is the mode the table was FILLED in — the checkbox's previous state
        while it is being toggled — since that is what "the machine's proposal" meant.
        """
        if latin_mode is None:
            latin_mode = self._latin_on()
        out: list[NameEntry] = []
        for row in range(self.table.rowCount()):
            source_item = self.table.item(row, _COL_SOURCE)
            reading_item = self.table.item(row, _COL_READING)
            if source_item is None:
                continue
            stored: NameEntry = source_item.data(Qt.ItemDataRole.UserRole)
            source = source_item.text().strip()
            reading = (reading_item.text() if reading_item else "").strip()
            if not source:
                continue
            out.append(
                NameEntry(
                    source=source,
                    reading=reading,
                    auto=stored.auto if stored else "",
                    # Editing a reading back to what the machine suggested is no longer an
                    # override, so the flag comes off again and the entry resumes tracking.
                    # In Latin mode the machine's proposal may be the Latin spelling, so an
                    # unedited "Avery" must not be mistaken for a hand edit.
                    edited=bool(reading)
                    and reading != (machine_reading(stored, latin_mode) if stored else ""),
                    enabled=source_item.checkState() == Qt.CheckState.Checked,
                    count=stored.count if stored else 0,
                    origin=stored.origin if stored else ORIGIN_MANUAL,
                    latin=stored.latin if stored else "",
                    kind=self._row_kind(row),
                    ai=stored.ai if stored else "",
                )
            )
        return out

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        """Fill in a hand-typed name: suggest a reading, and say how often it occurs.

        The occurrence count is the important half. A name typed by hand is exactly where
        a typo, or the traditional form pasted into a simplified novel, goes unnoticed —
        and either one saves an entry that silently never matches anything. Showing "0 lần
        trong truyện" the moment it is typed catches both before the list is saved.
        """
        if item.column() != _COL_SOURCE or self._filling:
            return
        source = item.text().strip()
        if not source:
            return
        self._filling = True
        try:
            reading_item = self.table.item(item.row(), _COL_READING)
            if reading_item is not None and not reading_item.text().strip():
                # A transliteration typed in Latin mode wants a Latin name, which only the
                # user (or "Đề xuất tên Latin") can supply — a Hán-Việt pre-fill would be wrong.
                if not (self._latin_on() and looks_transliterated(source)):
                    # Only a person's first character takes the surname reading.
                    person = self._row_kind(item.row()) == KIND_PERSON
                    reading_item.setText(to_hanviet(source, as_name=person) or "")
            occurrences = sum(
                (c.content or "").count(source) for c in self.project.chapters()
            )
            count_item = self.table.item(item.row(), _COL_COUNT)
            if count_item is not None:
                count_item.setText(str(occurrences) if occurrences else "0 ⚠️")
                count_item.setToolTip(
                    "Không tìm thấy tên này trong bản gốc — kiểm tra lại chữ, hoặc có thể "
                    "bạn đang dán bản phồn thể vào truyện giản thể (hay ngược lại)."
                    if not occurrences
                    else f"Xuất hiện {occurrences} lần trong bản gốc."
                )
        finally:
            self._filling = False

    # ------------------------------------------------------------------ actions

    def _add_row(self) -> None:
        self._insert_row(NameEntry(source="", reading="", origin=ORIGIN_MANUAL))
        self.table.scrollToBottom()
        self.table.editItem(self.table.item(self.table.rowCount() - 1, _COL_SOURCE))

    def _remove_row(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def _rescan(self) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return
        self.scan_button.setEnabled(False)
        self.header.setText("Đang dò tên nhân vật trong toàn bộ truyện…")
        self._scan_worker = NameScanWorker(
            self.project.path, self, latin_mode=self._latin_on()
        )
        self._scan_worker.scanned.connect(self._on_scanned)
        self._scan_worker.start()

    def _on_scanned(self, detected: list) -> None:
        self.scan_button.setEnabled(True)
        self._rescanned = True
        # Merge into what the table currently shows, not into what was last saved, so an
        # edit made just before pressing "Dò lại" is not thrown away.
        self._entries = merge_detected(
            self._rows(), [(e.source, e.auto, e.count) for e in detected],
            latin_mode=self._latin_on(),
            kinds={e.source: e.kind for e in detected},
        )
        self._reload_table()

    # ------------------------------------------------------------------ Latin names

    def _on_latin_toggled(self, on: bool) -> None:
        self.latin_button.setEnabled(on)
        self._entries = rederive(self._rows(latin_mode=not on), on)
        self._reload_table()
        if on and not self._rescanned:
            # Surname-less transliterations (梵拉) are only found by a scan in Latin mode.
            self._rescan()

    def _ask_latin(self) -> None:
        if self._latin_worker is not None and self._latin_worker.isRunning():
            return
        candidates = latin_candidates(self._rows())
        if not candidates:
            QMessageBox.information(
                self, "Đề xuất tên Latin",
                "Không có tên phiên âm nào cần đề xuất (đã có tên Latin, đã sửa tay, hoặc "
                "đang tắt). Bấm “Dò lại từ bản gốc” nếu nghĩ còn tên bị sót.",
            )
            return
        if not self._engine or self.config is None:
            QMessageBox.information(
                self, "Đề xuất tên Latin", "Hãy chọn một engine AI ở tab Dịch trước."
            )
            return
        corpus = "\n".join(c.content for c in self.project.chapters() if c.content)
        items = [(e.source, context_snippet(corpus, e.source)) for e in candidates]
        self._latin_asked = [e.source for e in candidates]
        engine = self._engine
        self._latin_worker = CompletionWorker(
            engine,
            build_latin_prompt(items),
            api_key=self.config.claude_api_key,
            model=self.config.model_for_engine(engine),
            cli_command=self.config.cli_command_for(engine),
            base_url=self.config.lmstudio_url if engine == "lmstudio" else "",
            parent=self,
        )
        self._latin_worker.finished_ok.connect(self._on_latin_reply)
        self._latin_worker.failed.connect(self._on_latin_failed)
        self.latin_button.setEnabled(False)
        self.header.setText(f"Đang hỏi AI tên Latin cho {len(items)} tên…")
        self._latin_worker.start()

    def _on_latin_reply(self, reply: str) -> None:
        self.latin_button.setEnabled(self._latin_on())
        proposals = parse_latin_reply(reply, self._latin_asked)
        self._entries = set_latin(self._rows(), proposals, self._latin_on())
        self._reload_table()
        missing = len(self._latin_asked) - len(proposals)
        self.header.setText(
            self.header.text()
            + f"\n✨ Đã nhận {len(proposals)} tên Latin"
            + (f" ({missing} tên AI không chắc — điền tay nếu cần)" if missing else "")
            + ". Kiểm tra cột “Cách viết” rồi bấm Lưu."
        )

    # ------------------------------------------------------------------ terms (feature 121)

    def _western(self) -> bool:
        share = foreign_share({e.source: e.count for e in person_entries(self._rows())})
        return share >= SUGGEST_SHARE

    def _ask_terms(self) -> None:
        if self._terms_worker is not None and self._terms_worker.isRunning():
            return
        todo = term_candidates(self._rows())
        if not todo:
            QMessageBox.information(
                self, "Đề xuất tên địa danh/vật phẩm",
                "Không có địa danh / vật phẩm nào cần đề xuất (đã có đề xuất, đã sửa tay, hoặc "
                "đang tắt).",
            )
            return
        if not self._engine or self.config is None:
            QMessageBox.information(
                self, "Đề xuất tên địa danh/vật phẩm", "Hãy chọn một engine AI ở tab Dịch trước."
            )
            return
        corpus = "\n".join(c.content for c in self.project.chapters() if c.content)
        items = [(e.source, e.auto, context_snippet(corpus, e.source)) for e in todo]
        self._terms_asked = [e.source for e in todo]
        self._terms_auto = {e.source: e.auto for e in todo}
        self._terms_western = self._western()
        engine = self._engine
        self._terms_worker = CompletionWorker(
            engine,
            build_terms_prompt(items, western=self._terms_western),
            api_key=self.config.claude_api_key,
            model=self.config.model_for_engine(engine),
            cli_command=self.config.cli_command_for(engine),
            base_url=self.config.lmstudio_url if engine == "lmstudio" else "",
            parent=self,
        )
        self._terms_worker.finished_ok.connect(self._on_terms_reply)
        self._terms_worker.failed.connect(self._on_terms_failed)
        self.terms_button.setEnabled(False)
        self.header.setText(f"Đang hỏi AI cách viết cho {len(items)} địa danh/vật phẩm…")
        self._terms_worker.start()

    def _on_terms_reply(self, reply: str) -> None:
        self.terms_button.setEnabled(True)
        renderings, rejected = parse_terms_reply(
            reply, self._terms_asked, self._terms_auto, western=self._terms_western,
        )
        self._entries = set_terms(self._rows(), renderings, rejected)
        self._reload_table()
        self.header.setText(
            self.header.text()
            + f"\n✨ Đã nhận {len(renderings)} cách viết, bỏ {len(rejected)} mục không phải "
            "tên riêng. Kiểm tra rồi bấm Lưu."
        )

    def _on_terms_failed(self, message: str) -> None:
        self.terms_button.setEnabled(True)
        self._refresh_header()
        QMessageBox.warning(self, "Đề xuất tên địa danh/vật phẩm", message)

    def _on_latin_failed(self, message: str) -> None:
        self.latin_button.setEnabled(self._latin_on())
        self._refresh_header()
        QMessageBox.warning(self, "Đề xuất tên Latin", message)

    def _save(self) -> None:
        entries = self._rows()
        bad = [e.source for e in entries if e.enabled and not e.reading]
        if bad:
            QMessageBox.warning(
                self,
                "Thiếu cách viết",
                "Những tên này đang bật nhưng chưa có cách viết:\n\n"
                + ", ".join(bad[:10])
                + "\n\nHãy điền cách viết, hoặc bỏ tick để không dùng.",
            )
            return

        changed = [
            (e.source, self._original[e.source], e.reading)
            for e in entries
            if e.source in self._original and self._original[e.source] != e.reading
        ]
        # A name that is new to the list (梵拉, found by the Latin-mode scan) was translated
        # before with the engine's Hán-Việt guess, so offer to repair that one too.
        changed += [
            (e.source, e.auto, e.reading)
            for e in entries
            if e.source not in self._original and e.enabled and e.auto and e.reading
            and e.reading != e.auto
        ]
        from noveltrans.translators.names import DETECTOR_VERSION

        # Only a rescan in this dialog brings the list up to the current detector; a save of
        # hand edits keeps the stored version, so the translate run still re-detects it.
        write_names(
            self.project.path, entries,
            chapters_scanned=self.project.counts()["total"],
            detector_version=DETECTOR_VERSION if self._rescanned else None,
            latin_mode=self._latin_on(),
            content_chapters=self.project.counts()["downloaded"] if self._rescanned else None,
        )
        self._entries = entries
        self._original = {e.source: e.reading for e in entries}
        self._offer_repair(changed)
        self.accept()

    # ------------------------------------------------------------------ repair

    def _offer_repair(self, changed: list[tuple[str, str, str]]) -> None:
        """Offer to fix chapters already translated with the old spelling.

        Only for a rename of two syllables or more: a one-syllable reading is short enough
        to appear inside ordinary Vietnamese words, and a blind replace across a whole
        novel would hit them all. Those fall through to Tìm & thay thế, where the user sees
        every match first.
        """
        for _source, old, new in changed:
            if not old or not new or len(old.split()) < _MIN_REPAIR_SYLLABLES:
                continue
            matches = scan(
                self.project.chapters(),
                old,
                new,
                [FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE],
                case_sensitive=True,
            )
            if not matches:
                continue

            hits = sum(m.count for m in matches)
            indices = [m.index for m in matches]
            answer = QMessageBox.question(
                self,
                "Sửa bản dịch cũ?",
                f"Đã đổi “{old}” → “{new}”.\n\n"
                f"Tìm thấy {hits} chỗ trong {len(indices)} chương đã dịch.\n\n"
                "• Chọn “Yes” để sửa thẳng trong bản dịch (nhanh, không tốn AI).\n"
                "• Chọn “No” để dịch lại những chương đó — bản dịch cũ sẽ bị xoá, "
                "kể cả sửa tay và bản viết lại.\n"
                "• Chọn “Cancel” để giữ nguyên.",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Yes:
                updates = {
                    m.index: {c.field: c.new for c in m.changes} for m in matches
                }
                self.project.apply_replacements(updates)
                self.applied.emit(set(indices))
            elif answer == QMessageBox.StandardButton.No:
                self.retranslate_requested.emit(indices)

    # ------------------------------------------------------------------ teardown

    def shutdown(self) -> None:
        """Stop the scan thread. Safe to call twice; never raises."""
        worker = self._scan_worker
        if worker is not None and worker.isRunning():
            worker.wait(5000)
        self._scan_worker = None
        for attr in ("_latin_worker", "_terms_worker"):
            ai = getattr(self, attr)
            setattr(self, attr, None)
            if ai is None or not ai.isRunning():
                continue
            # Still inside an engine call: let it finish on its own, talking to nobody.
            for signal in (ai.finished_ok, ai.failed):
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):
                    pass
            ai.setParent(None)
            _DETACHED.add(ai)
            ai.finished.connect(lambda w=ai: _DETACHED.discard(w))

    def reject(self) -> None:
        self.shutdown()
        super().reject()

    def accept(self) -> None:
        self.shutdown()
        super().accept()
