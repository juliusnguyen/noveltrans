"""Shared GUI widgets and models."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QRect,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QPushButton,
    QTableView,
    QTableWidgetItem,
)

from PySide6.QtGui import QColor

from noveltrans.gui import shortcuts
from noveltrans.gui.jobs import job_registry
from noveltrans.models import (
    SourceAudio,
    AUDIO_SOURCE_DOWNLOADED,
    STATUS_DOWNLOADED,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_TRANSLATED,
    Chapter,
)
from noveltrans.storage import Library

# The sort key a cell offers, distinct from what it displays: "3m05s" and "Đã dịch" do
# not sort as text, and `#` sorts 1, 10, 2 as a string. UserRole is already taken — the
# button columns use it to mean "this row is eligible" — so the key gets its own role.
SORT_ROLE = Qt.ItemDataRole.UserRole + 1

# Pipeline order, not alphabetical order. "Lỗi" belongs beside "Chưa tải" (both mean
# "this chapter is not done"), never between "Đã tải" and "Đã dịch".
_STATUS_RANK = {
    STATUS_ERROR: 0,
    STATUS_PENDING: 1,
    STATUS_DOWNLOADED: 2,
    STATUS_TRANSLATED: 3,
}
# "Cần tạo lại" sits with "Chưa tạo", not with "Đã tạo": both mean "this chapter still
# needs a TTS run", and sorting by status exists to gather exactly those together.
_AUDIO_RANK = {
    "Lỗi": 0,
    "Chưa dịch": 1,
    "Chưa tải": 1,
    "Chưa tạo": 2,
    "Cần tạo lại": 3,
    "Đã tạo": 4,
    "Đã tải": 5,
}


class _DisabledLastProxy(QSortFilterProxyModel):
    """Sorts on SORT_ROLE, but a disabled chapter always sorts below every enabled one.

    Whatever the column and whichever the direction. The case that forced it: a novel whose
    first 2173 chapters were skipped (still "Chưa tải") and 17 freshly scanned ones (also
    "Chưa tải"). Sorted by status, the new chapters sat buried after 2173 skipped rows, the
    bottom of the table ended at the last translated chapter, and it read as "the scan found
    nothing". A skipped chapter is one the user has said to ignore, so it goes last.

    Qt sorts descending by reversing `lessThan`, so the enabled/disabled tie-break has to
    read `sortOrder()` and flip itself back, or a descending click would float every
    disabled chapter to the top.

    Only models exposing `chapter_at(row)` take part; any other source sorts plainly.
    """

    def _enabled(self, index) -> bool:
        chapter_at = getattr(self.sourceModel(), "chapter_at", None)
        chapter = chapter_at(index.row()) if chapter_at is not None else None
        return True if chapter is None else bool(chapter.enabled)

    def lessThan(self, left, right) -> bool:
        left_on, right_on = self._enabled(left), self._enabled(right)
        if left_on != right_on:
            ascending = self.sortOrder() == Qt.SortOrder.AscendingOrder
            return left_on if ascending else right_on
        return super().lessThan(left, right)


def sorting_proxy(model, parent=None) -> QSortFilterProxyModel:
    """A proxy that sorts on SORT_ROLE, for the four QTableViews.

    Disabled chapters always sort last — see `_DisabledLastProxy`.

    `setDynamicSortFilter(False)` is deliberate. These models emit `dataChanged` per
    chapter while a run is in progress, and with dynamic sorting on, a chapter that
    finishes translating **jumps out from under the cursor** mid-run. Off, the order holds
    until the next header click or `set_chapters` reset.
    """
    proxy = _DisabledLastProxy(parent)
    proxy.setSourceModel(model)
    proxy.setSortRole(SORT_ROLE)
    proxy.setDynamicSortFilter(False)
    return proxy


def enable_table_sorting(
    table, *, config=None, list_id: str = "", default_column: int = 0, ascending: bool = True
) -> None:
    """Turn on header-click sorting, apply the remembered order, and remember changes.

    **`sortByColumn` is not optional.** `setSortingEnabled(True)` alone leaves the header's
    indicator at its default — which is *Descending* — so every table would open backwards,
    chapter 6 above chapter 1. Measured, and caught only because the multi-select tests
    assert on real row numbers.

    The default is always `#` ascending: chapter order is the data, not a presentation
    choice, and a table that opens in any other order is lying about the novel.

    `config`/`list_id` are optional so a table can sort without persisting (the picker, and
    every test that builds a bare tab). The column *count* travels with the saved value —
    see `AppConfig.sort_state` for why.
    """
    from PySide6.QtCore import Qt as _Qt

    model = table.model()
    column_count = model.columnCount() if model is not None else 0
    column, asc = default_column, ascending
    if config is not None and list_id:
        saved = config.sort_state(list_id, column_count)
        if saved is not None:
            column, asc = saved
    table.setSortingEnabled(True)
    table.sortByColumn(
        column, _Qt.SortOrder.AscendingOrder if asc else _Qt.SortOrder.DescendingOrder
    )
    if config is not None and list_id:
        table.horizontalHeader().sortIndicatorChanged.connect(
            lambda c, o: config.set_sort_state(
                list_id, c, o == _Qt.SortOrder.AscendingOrder, column_count
            )
        )


def source_index(view, index):
    """`index` in the SOURCE model's coordinates. Identity when the view has no proxy.

    Every read of a row has to come through here or through `source_rows`. A view row is a
    position on screen; a chapter is a row in the model. They are the same number only
    until someone clicks a header — and then "Tạo lại 30 chương" acts on the wrong
    chapters, silently.
    """
    model = view.model()
    if isinstance(model, QSortFilterProxyModel) and index.model() is model:
        return model.mapToSource(index)
    return index


def source_rows(view) -> list[int]:
    """The selected rows, as SOURCE row numbers, ascending.

    Ascending in *chapter* order rather than in screen order, which is what every caller
    actually wants: they feed these to a worker that walks the novel forwards.
    """
    selection = view.selectionModel()
    if selection is None:
        return []
    return sorted({source_index(view, i).row() for i in selection.selectedIndexes()})


def menu_source_rows(view, index) -> list[int]:
    """Rows a right-click at `index` acts on, as SOURCE rows, ascending.

    The selection when the click landed inside it, otherwise just the clicked row — the
    same rule `focus_index_keeping_selection` applies to what stays highlighted.
    """
    rows = source_rows(view)
    clicked = source_index(view, index).row()
    return rows if clicked in rows else [clicked]


class SortableItem(QTableWidgetItem):
    """A QTableWidget cell that sorts by an explicit key instead of by its own text.

    For the tables built out of items rather than a model. Python's `__lt__` **is**
    honoured by `QTableWidget.sortItems` (measured), so "Phần 9" / "Phần 10" / "Phần 100"
    come back in that order rather than 10, 100, 9.
    """

    def __init__(self, text: str, key=None):
        super().__init__(text)
        if key is not None:
            self.setData(SORT_ROLE, key)

    def __lt__(self, other) -> bool:
        mine = self.data(SORT_ROLE)
        theirs = other.data(SORT_ROLE) if isinstance(other, QTableWidgetItem) else None
        if mine is None or theirs is None:
            return super().__lt__(other)
        return mine < theirs


STATUS_LABELS = {
    STATUS_PENDING: "Chưa tải",
    STATUS_DOWNLOADED: "Đã tải",
    STATUS_TRANSLATED: "Đã dịch",
    STATUS_ERROR: "Lỗi",
}


def format_duration(seconds: float) -> str:
    """Compact duration for the chapter table: 42s / 3m05s / 1h02m ("" if unset)."""
    seconds = int(round(seconds))
    if seconds <= 0:
        return ""
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def char_count(text: str | None) -> int:
    """Characters in a chapter's text, counted the same way as the audio tab: raw `len`."""
    return len(text) if text else 0


def format_char_count(text: str | None) -> str:
    """"" when there is no text yet (not downloaded / not translated), else e.g. "1,234"."""
    return f"{char_count(text):,}" if text else ""


STATUS_COLORS = {
    STATUS_PENDING: QColor("gray"),
    STATUS_DOWNLOADED: QColor("#2e7d32"),  # green
    STATUS_TRANSLATED: QColor("#1565c0"),  # blue
    STATUS_ERROR: QColor("#c62828"),  # red
}

# "Đang dịch" is a transient, in-flight state a worker reports while a chapter is on a
# translate thread — never persisted (there is no matching STATUS_* value), so it lives
# outside STATUS_COLORS and is overlaid by ChapterTableModel instead.
STATUS_COLOR_TRANSLATING = QColor("#ef6c00")  # amber

# A disabled chapter (feature 098) dims its WHOLE row, independent of column/status —
# a separate token from STATUS_COLORS since it overrides every column's own color.
DISABLED_ROW_COLOR = QColor("#9e9e9e")


def _fold(text: str) -> str:
    """A case- and diacritic-insensitive sort key, so "Ấ" files beside "A" not after "Z".

    `đ` is spelled out because it has **no NFKD decomposition** — it is its own letter, not
    a d with a mark — so stripping combining characters leaves it, and its codepoint sorts
    it after "z". `slugify` carries the same special case for the same reason.
    """
    import unicodedata

    text = (text or "").replace("đ", "d").replace("Đ", "D")
    stripped = unicodedata.normalize("NFKD", text)
    return "".join(c for c in stripped if not unicodedata.combining(c)).casefold()


def _picker_label(meta) -> str:
    """One row of the novel picker: "Bản dịch — 原文 — site.com".

    `project_meta` already parses the whole meta.json, so the translated title is in hand
    here — no project open, no extra disk read. `NovelMeta.novel_label` owns the format,
    shared with the novel tab bar and the "Thông tin truyện" header so the three cannot
    drift apart; each part is dropped when absent.
    """
    return meta.novel_label()


class ProjectPicker(QComboBox):
    """Dropdown of NovelProjects in the library. Emits the selected path."""

    project_selected = Signal(str)  # project path ("" when none)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._library_dir: Path | None = None
        self.currentIndexChanged.connect(self._on_index_changed)

    def refresh(
        self, library_dir: Path, select_path: str = "", default_to_first: bool = True
    ) -> None:
        """Re-list projects; keep (or set) the selection when possible.

        `default_to_first=False` leaves the picker with no selection when nothing
        matches — used to populate a fresh workspace's list without auto-opening a
        novel it never asked for.
        """
        self._library_dir = Path(library_dir)
        current = select_path or (self.currentData() or "")
        library = Library(self._library_dir)
        self.blockSignals(True)
        self.clear()
        # By the label, not by folder name. `Library.list_projects` sorts on the folder,
        # which is `slugify(meta.title)-<hash>` — the ORIGINAL title — while every row
        # here shows the translation first. So the list looked unsorted: the key the user
        # could see was never the key it was ordered by.
        rows = [
            (_picker_label(meta := library.project_meta(path)) or "", str(path), meta)
            for path in library.list_projects()
        ]
        rows.sort(key=lambda row: _fold(row[0]))
        for label, path, _meta in rows:
            self.addItem(label, path)
        index = self.findData(current)
        if index < 0 and default_to_first and self.count():
            index = 0
        self.setCurrentIndex(index)
        self.blockSignals(False)
        self._on_index_changed(self.currentIndex())

    def selected_path(self) -> str:
        return self.currentData() or ""

    def _on_index_changed(self, _index: int) -> None:
        self.project_selected.emit(self.selected_path())


class CheckableHeaderView(QHeaderView):
    """A horizontal header with a check indicator in one section — "toggle every row".

    QHeaderView has no checkable section, so the indicator is painted over the ordinary
    section and clicks landing inside it are intercepted. Only clicks on the indicator
    itself count: the section is wide and toggling every row at once is consequential,
    so a stray click on the label must not trigger it.

    The view only *displays* a state. What toggling means is the owner's decision — it
    handles `toggled` and calls `set_state` to reflect whatever actually happened.
    """

    toggled = Signal(bool)  # True = the user asked to check all, False = uncheck all

    def __init__(self, column: int, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._column = column
        self._state = Qt.CheckState.Unchecked
        self.setSectionsClickable(True)

    def set_state(self, state: Qt.CheckState) -> None:
        if state != self._state:
            self._state = state
            self.updateSection(self._column)

    def check_state(self) -> Qt.CheckState:
        return self._state

    def _indicator_rect(self, rect: QRect) -> QRect:
        size = self.style().pixelMetric(
            QStyle.PixelMetric.PM_IndicatorWidth, QStyleOptionButton(), self
        )
        return QRect(
            rect.left() + 4, rect.top() + (rect.height() - size) // 2, size, size
        )

    def paintSection(self, painter, rect, logicalIndex) -> None:
        painter.save()
        super().paintSection(painter, rect, logicalIndex)
        painter.restore()
        if logicalIndex != self._column:
            return
        option = QStyleOptionButton()
        option.rect = self._indicator_rect(rect)
        option.state = QStyle.StateFlag.State_Enabled | {
            Qt.CheckState.Checked: QStyle.StateFlag.State_On,
            Qt.CheckState.Unchecked: QStyle.StateFlag.State_Off,
            Qt.CheckState.PartiallyChecked: QStyle.StateFlag.State_NoChange,
        }[self._state]
        self.style().drawPrimitive(
            QStyle.PrimitiveElement.PE_IndicatorCheckBox, option, painter, self
        )

    def mousePressEvent(self, event) -> None:
        index = self.logicalIndexAt(event.position().toPoint())
        if index == self._column:
            section = QRect(
                self.sectionViewportPosition(index), 0, self.sectionSize(index), self.height()
            )
            if self._indicator_rect(section).contains(event.position().toPoint()):
                # Partially checked reads as "not all" → the useful action is check-all.
                self.toggled.emit(self._state != Qt.CheckState.Checked)
                return
        super().mousePressEvent(event)


class CellEditorDelegate(QStyledItemDelegate):
    """Makes an in-cell editor actually fit the cell.

    The app stylesheet gives every `QLineEdit` `padding: 6px 9px` and a 1px border, which
    is right for a form field and ~14px too tall for a table row. Qt sizes an editor to
    the cell rectangle, so the styled editor's *content* area ended up shorter than the
    text and the chapter name was clipped mid-glyph — visible, unreadable, and easy to
    mistake for lost text.

    Two things fix it together: strip the padding so the editor matches the row's own
    metrics, and let the editor grow past a short row rather than clipping (Qt allows an
    editor to overflow its cell — this is what a compact table is supposed to do).
    """

    _EDITOR_QSS = "QLineEdit { padding: 0 4px; border-radius: 4px; margin: 0; }"

    def createEditor(self, parent, option, index):
        editor = super().createEditor(parent, option, index)
        if editor is None:  # Qt returns None for a column it has no editor for
            return editor
        editor.setStyleSheet(self._EDITOR_QSS)
        return editor

    def updateEditorGeometry(self, editor, option, index) -> None:
        if editor is None:
            return
        rect = QRect(option.rect)
        wanted = editor.sizeHint().height()
        if wanted > rect.height():
            # Grow symmetrically so the text stays on the row's own baseline.
            grow = wanted - rect.height()
            rect.setTop(rect.top() - grow // 2)
            rect.setHeight(wanted)
        editor.setGeometry(rect)


class RowButtonDelegate(QStyledItemDelegate):
    """Paints a per-row push button without creating row widgets.

    The button shows only when the cell's UserRole data is truthy.
    """

    # The INDEX, not a row number. A row number is a position on screen, and once a proxy
    # sorts the view those stop being chapter numbers — the button would then act on
    # whatever chapter happens to sit at that position. Slots call `source_index`.
    clicked = Signal(QModelIndex)

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.text = text

    def paint(self, painter, option, index) -> None:
        if not index.data(Qt.ItemDataRole.UserRole):
            return  # row not eligible for this action
        button = QStyleOptionButton()
        button.rect = option.rect.adjusted(4, 3, -4, -3)
        button.text = self.text
        button.state = QStyle.StateFlag.State_Enabled
        if option.state & QStyle.StateFlag.State_MouseOver:
            button.state |= QStyle.StateFlag.State_MouseOver
        QApplication.style().drawControl(QStyle.ControlElement.CE_PushButton, button, painter)

    def editorEvent(self, event, model, option, index) -> bool:
        if (
            event.type() == QEvent.Type.MouseButtonRelease
            # Left button only: without this a right-click on the button cell both fired
            # the row's action and opened the context menu — so right-clicking a
            # multi-row selection in the button column started a one-chapter job and
            # then offered a greyed-out "Tạo lại N chương".
            and event.button() == Qt.MouseButton.LeftButton
            and index.data(Qt.ItemDataRole.UserRole)
            and option.rect.contains(event.position().toPoint())
        ):
            self.clicked.emit(index)
            return True
        return False


class RetranslateButtonDelegate(RowButtonDelegate):
    def __init__(self, parent=None):
        super().__init__("↻ Dịch lại", parent)


class AudioChapterTableModel(QAbstractTableModel):
    """Table over Chapter rows, audio-pipeline view. Only the "Bật" checkbox is editable."""

    enabled_toggled = Signal(int, bool)  # chapter.index, new enabled state
    enabled_batch_toggled = Signal(list, bool)  # chapter indices, new enabled state

    COLUMNS = (
        "#", "Tên chương (dịch)", "Ký tự", "Âm thanh", "Thời lượng", "Giọng", "Lỗi", "", "Bật",
    )
    TITLE_COLUMN = 1
    CHARS_COLUMN = 2
    STATUS_COLUMN = 3
    DURATION_COLUMN = 4
    VOICE_COLUMN = 5
    ERROR_COLUMN = 6
    REGENERATE_COLUMN = 7
    ENABLED_COLUMN = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self._chapters: list[Chapter] = []
        self._use_translation = True  # which text the audio is voiced from

    def set_chapters(self, chapters: list[Chapter]) -> None:
        self.beginResetModel()
        self._chapters = list(chapters)
        self.endResetModel()

    def set_source(self, use_translation: bool) -> None:
        """Switch the source-text the status column reflects (Bản dịch / Bản gốc)."""
        if use_translation == self._use_translation:
            return
        self.beginResetModel()
        self._use_translation = use_translation
        self.endResetModel()

    def update_chapter(self, chapter: Chapter) -> None:
        for row, existing in enumerate(self._chapters):
            if existing.index == chapter.index:
                self._chapters[row] = chapter
                self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))
                return

    def chapter_at(self, row: int) -> Chapter | None:
        return self._chapters[row] if 0 <= row < len(self._chapters) else None

    def set_rows_enabled(self, rows, enabled: bool) -> list[int]:
        """Batch form of the checkbox; see `_apply_rows_enabled`."""
        return _apply_rows_enabled(self, self._chapters, rows, enabled)

    def _audio_status(self, chapter: Chapter) -> tuple[str, QColor]:
        if self._use_translation and not chapter.translated:
            return "Chưa dịch", STATUS_COLORS[STATUS_PENDING]
        if not self._use_translation and not chapter.content:
            return "Chưa tải", STATUS_COLORS[STATUS_PENDING]
        if chapter.audio_error:
            return "Lỗi", STATUS_COLORS[STATUS_ERROR]
        if chapter.has_audio and chapter.audio_source == AUDIO_SOURCE_DOWNLOADED:
            # Narration fetched from the source site, not synthesised here — worth its
            # own label so the user can see at a glance what a re-voice would destroy.
            return "Đã tải", STATUS_COLORS[STATUS_TRANSLATED]
        if chapter.audio_is_stale:
            # The text was edited after this was voiced, so the file narrates the old
            # version. Coloured as actionable rather than as an error: nothing is broken,
            # the recording is just out of date, and it stays playable until re-voiced.
            return "Cần tạo lại", STATUS_COLORS[STATUS_DOWNLOADED]
        if chapter.has_audio:
            return "Đã tạo", STATUS_COLORS[STATUS_TRANSLATED]
        return "Chưa tạo", STATUS_COLORS[STATUS_DOWNLOADED]

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._chapters)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.COLUMNS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        chapter = self._chapters[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return chapter.index + 1
            if column == self.TITLE_COLUMN:
                if self._use_translation:
                    return chapter.translated_title or chapter.title
                return chapter.title
            if column == self.CHARS_COLUMN:
                text = chapter.translated if self._use_translation else chapter.content
                return f"{len(text):,}" if text else ""
            if column == self.STATUS_COLUMN:
                return self._audio_status(chapter)[0]
            if column == self.DURATION_COLUMN:
                return format_duration(chapter.audio_seconds)
            if column == self.VOICE_COLUMN:
                return voice_display_name(chapter.audio_voice)
            if column == self.ERROR_COLUMN:
                return chapter.audio_error
        if (
            role == Qt.ItemDataRole.ToolTipRole
            and column == self.ERROR_COLUMN
            and chapter.audio_error
        ):
            return chapter.audio_error  # full text on hover (cell is truncated)
        if role == SORT_ROLE:
            # The displayed strings do not sort: "3m05s" < "10s" as text, and the status
            # words are alphabetical nonsense. Every key here is comparable.
            if column == 0:
                return chapter.index
            if column == self.TITLE_COLUMN:
                title = chapter.translated_title or chapter.title
                return (title if self._use_translation else chapter.title).casefold()
            if column == self.CHARS_COLUMN:
                text = chapter.translated if self._use_translation else chapter.content
                return len(text or "")
            if column == self.STATUS_COLUMN:
                return _AUDIO_RANK.get(self._audio_status(chapter)[0], 9)
            if column == self.DURATION_COLUMN:
                return chapter.audio_seconds or 0.0
            if column == self.VOICE_COLUMN:
                return voice_display_name(chapter.audio_voice).casefold()
            if column == self.ERROR_COLUMN:
                # "Which rows failed" is the question, and it is one click.
                return (bool(chapter.audio_error), (chapter.audio_error or "").casefold())
            return None  # the button column has no key; its header is not clickable
        if role == Qt.ItemDataRole.ForegroundRole:
            # Same as the chapter tables: a disabled row dims every column.
            if not chapter.enabled:
                return DISABLED_ROW_COLOR
            if column == self.STATUS_COLUMN:
                return self._audio_status(chapter)[1]
        if role == Qt.ItemDataRole.TextAlignmentRole and column in (
            self.CHARS_COLUMN,
            self.DURATION_COLUMN,
        ):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if column == self.REGENERATE_COLUMN:
            has_source = bool(chapter.translated if self._use_translation else chapter.content)
            # A downloaded row has nothing to re-synthesise: pressing 🔊 would replace
            # fetched narration with TTS. Both the delegate's painter and its click
            # handler gate on UserRole, so returning False removes the button entirely.
            downloadable = chapter.audio_source == AUDIO_SOURCE_DOWNLOADED
            if role == Qt.ItemDataRole.UserRole:
                return has_source and not downloadable
            if role == Qt.ItemDataRole.ToolTipRole and has_source and not downloadable:
                return "Tạo (lại) audio riêng chương này"
        if column == self.ENABLED_COLUMN:
            if role == Qt.ItemDataRole.CheckStateRole:
                return Qt.CheckState.Checked if chapter.enabled else Qt.CheckState.Unchecked
            if role == Qt.ItemDataRole.ToolTipRole:
                return "Bỏ qua chương này" if chapter.enabled else "Bật lại chương này"
        return None

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() == self.ENABLED_COLUMN:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole) -> bool:
        if (
            not index.isValid()
            or index.column() != self.ENABLED_COLUMN
            or role != Qt.ItemDataRole.CheckStateRole
        ):
            return False
        chapter = self._chapters[index.row()]
        new_enabled = int(value) == int(Qt.CheckState.Checked.value)
        if new_enabled == chapter.enabled:
            return False
        chapter.enabled = new_enabled
        # The whole row, not just the checkbox: every column dims.
        row = index.row()
        self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))
        self.enabled_toggled.emit(chapter.index, new_enabled)
        return True


def voice_display_name(voice: str) -> str:
    """The short name a table cell shows for an `audio_voice`: a voice clone by its own
    name (`🎙 Anh Minh`), anything else as it is."""
    from noveltrans.tts import custom_voices

    if custom_voices.is_clone_id(voice):
        clone = custom_voices.get_custom_voice(voice)
        return f"🎙 {clone.name}" if clone else "🎙 (giọng đã xoá)"
    return voice or ""


def audio_source_label(voice: str, pretty: dict[str, str] | None = None) -> str:
    """A readable label for an `audio_voice` value.

    That column holds two unrelated kinds of thing: a TTS engine voice id, and — for
    narration fetched from a source site — the ADAPTER's name. A combo showing a bare
    "tieuthuyetmang" among engine voices gives the user no way to tell which is which.

    The set of adapter names is read from the registry rather than hardcoded, so a second
    site that grows audio support is labelled correctly without touching this.
    """
    from noveltrans.scrapers import ADAPTERS

    from noveltrans.tts import custom_voices

    if any(cls.name == voice and hasattr(cls, "fetch_audio_url") for cls in ADAPTERS):
        return f"{voice} (tải từ trang)"
    if custom_voices.is_clone_id(voice):  # a voice clone: its name, or that it was deleted
        clone = custom_voices.get_custom_voice(voice)
        return clone.label if clone else "🎙 (giọng nhân bản đã xoá)"
    return (pretty or {}).get(voice, voice)


class AudioSourceTableModel(QAbstractTableModel):
    """Read-only table over the audio a source site publishes.

    Rows are `SourceAudio` releases, not chapters, and there is deliberately no "Chương"
    column: a release covers a range of chapters and belongs to a different edition of the
    work, so pinning it to one row is exactly the confusion this table exists to undo.
    """

    COLUMNS = ("#", "Tên mục audio", "Âm thanh", "Thời lượng", "Lỗi", "")
    TITLE_COLUMN = 1
    STATUS_COLUMN = 2
    DURATION_COLUMN = 3
    ERROR_COLUMN = 4
    REDOWNLOAD_COLUMN = 5

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: list[SourceAudio] = []

    def set_items(self, items: list[SourceAudio]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> SourceAudio | None:
        return self._items[row] if 0 <= row < len(self._items) else None

    def items(self) -> list[SourceAudio]:
        return list(self._items)

    def update_item(self, release: SourceAudio) -> None:
        """Replace the row for `release.number`, so a finished download shows at once."""
        for row, existing in enumerate(self._items):
            if existing.number == release.number:
                self._items[row] = release
                self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))
                return

    def _status(self, item: SourceAudio) -> tuple[str, QColor]:
        if item.error:
            return "Lỗi", STATUS_COLORS[STATUS_ERROR]
        if item.has_audio:
            return "Đã tải", STATUS_COLORS[STATUS_TRANSLATED]
        return "Chưa tải", STATUS_COLORS[STATUS_DOWNLOADED]

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._items)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.COLUMNS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self._items[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return item.ord or index.row() + 1
            if column == self.TITLE_COLUMN:
                return item.title
            if column == self.STATUS_COLUMN:
                return self._status(item)[0]
            if column == self.DURATION_COLUMN:
                return format_duration(item.seconds)
            if column == self.ERROR_COLUMN:
                return item.error
        if role == Qt.ItemDataRole.ToolTipRole and column == self.ERROR_COLUMN:
            return item.error
        if role == SORT_ROLE:
            if column == 0:
                return item.ord or index.row() + 1
            if column == self.TITLE_COLUMN:
                return (item.title or "").casefold()
            if column == self.STATUS_COLUMN:
                return _AUDIO_RANK.get(self._status(item)[0], 9)
            if column == self.DURATION_COLUMN:
                return item.seconds or 0.0
            if column == self.ERROR_COLUMN:
                return (bool(item.error), (item.error or "").casefold())
            return None
        if role == Qt.ItemDataRole.ForegroundRole and column == self.STATUS_COLUMN:
            return self._status(item)[1]
        if role == Qt.ItemDataRole.TextAlignmentRole and column == self.DURATION_COLUMN:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if column == self.REDOWNLOAD_COLUMN:
            # On every row, including ones already downloaded — re-fetching one release is
            # what this button is for, and it is the only affordance that overrides the
            # skip-what-we-have rule.
            if role == Qt.ItemDataRole.UserRole:
                return True
            if role == Qt.ItemDataRole.ToolTipRole:
                return "Tải lại mục audio này từ trang nguồn"
        return None


class ChapterTableModel(QAbstractTableModel):
    """Table over a list of Chapter rows; 'Tên dịch' is editable in place.

    'Tên chương' is editable too, but only where a tab has opted in with
    `set_title_editable(True)` and connected `title_edited`. Off by default on purpose:
    an editable cell whose edits nobody saves looks like it worked and loses the text on
    the next refresh.
    """

    translated_title_edited = Signal(int, str)  # chapter.index, new title
    title_edited = Signal(int, str)  # chapter.index, new chapter title
    enabled_toggled = Signal(int, bool)  # chapter.index, new enabled state
    enabled_batch_toggled = Signal(list, bool)  # chapter indices, new enabled state

    COLUMNS = (
        "#", "Tên chương", "Tên dịch", "Trạng thái", "Dịch bằng", "Thời gian", "Lỗi", "", "Bật",
    )
    TITLE_COLUMN = 1
    TRANSLATED_TITLE_COLUMN = 2
    STATUS_COLUMN = 3
    TRANSLATOR_COLUMN = 4
    DURATION_COLUMN = 5
    ERROR_COLUMN = 6
    RETRANSLATE_COLUMN = 7
    ENABLED_COLUMN = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self._chapters: list[Chapter] = []
        self._title_editable = False
        # Chapters a TranslateWorker has told us it just started, not yet persisted as
        # "translated"/"error" — see `mark_in_progress`. In-memory only, on purpose: see
        # the comment above `STATUS_COLOR_TRANSLATING`.
        self._in_progress: set[int] = set()

    def set_title_editable(self, editable: bool) -> None:
        """Opt this table in to renaming chapters. Connect `title_edited` as well."""
        self._title_editable = editable

    # ------------------------------------------------------------- population

    def set_chapters(self, chapters: list[Chapter]) -> None:
        self.beginResetModel()
        self._chapters = list(chapters)
        self._in_progress = set()
        self.endResetModel()

    def update_chapter(self, chapter: Chapter) -> None:
        """Refresh one row in place (chapters are keyed by index order)."""
        self._in_progress.discard(chapter.index)  # a fresh read is no longer in flight
        for row, existing in enumerate(self._chapters):
            if existing.index == chapter.index:
                self._chapters[row] = chapter
                self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))
                return

    def set_rows_enabled(self, rows, enabled: bool) -> list[int]:
        """Batch form of the checkbox; see `_apply_rows_enabled`."""
        return _apply_rows_enabled(self, self._chapters, rows, enabled)

    def mark_in_progress(self, chapter_index: int) -> None:
        """Show `chapter_index` as `Đang dịch` until its next `update_chapter`."""
        self._in_progress.add(chapter_index)
        row = self.row_for_index(chapter_index)
        if row is not None:
            self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))

    def clear_in_progress(self) -> None:
        """Drop every in-flight mark — a run that ended (done/cancelled/failed) leaves none."""
        if not self._in_progress:
            return
        self._in_progress.clear()
        last_row = self.rowCount() - 1
        if last_row >= 0:
            self.dataChanged.emit(self.index(0, 0), self.index(last_row, self.columnCount() - 1))

    def chapter_at(self, row: int) -> Chapter | None:
        return self._chapters[row] if 0 <= row < len(self._chapters) else None

    def row_for_index(self, chapter_index: int) -> int | None:
        """The table row showing chapter `chapter_index`, or None.

        Not the identity function: a deleted chapter leaves a gap in the index sequence,
        so row N and chapter N part ways as soon as one is removed.
        """
        for row, chapter in enumerate(self._chapters):
            if chapter.index == chapter_index:
                return row
        return None

    # ---------------------------------------------------------------- Qt API

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._chapters)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.COLUMNS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        chapter = self._chapters[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return chapter.index + 1
            if column == self.TITLE_COLUMN:
                return chapter.title
            if column == self.TRANSLATED_TITLE_COLUMN:
                return chapter.translated_title
            if column == self.STATUS_COLUMN:
                if chapter.index in self._in_progress:
                    return "Đang dịch"
                return STATUS_LABELS.get(chapter.status, chapter.status)
            if column == self.TRANSLATOR_COLUMN:
                # Suffixes rather than new columns: a ninth column would shift
                # RETRANSLATE_COLUMN and every hard-coded index that follows it, for facts
                # two characters convey at a glance. An UNCHECKED chapter gets no mark at
                # all — that is what keeps a library that predates QC looking untouched.
                marks = ""
                if chapter.is_rewritten:
                    marks += " ✍️"
                if chapter.is_address_fixed:
                    marks += " 🗣"
                if chapter.qc_failed:
                    marks += " ⚠️"
                elif chapter.qc_ok:
                    marks += " ✅"
                return f"{chapter.translator}{marks}".strip()
            if column == self.DURATION_COLUMN:
                return format_duration(chapter.translate_seconds)
            if column == self.ERROR_COLUMN:
                return chapter.error
        if role == Qt.ItemDataRole.ToolTipRole and column == self.ERROR_COLUMN and chapter.error:
            return chapter.error  # full text on hover (cell is truncated)
        if role == Qt.ItemDataRole.ToolTipRole and column == self.TRANSLATOR_COLUMN:
            hints = []
            if chapter.is_rewritten:
                hints.append("Đã viết lại văn phong — chuột phải để hoàn tác")
            if chapter.is_address_fixed:
                hints.append("Đã sửa xưng hô theo bảng — chuột phải để hoàn tác")
            if chapter.qc_failed:
                hints.append(f"Kiểm tra chất lượng: {chapter.qc_reason}")
            elif chapter.qc_ok:
                hints.append("Đã kiểm tra chất lượng — đạt")
            if hints:
                return "\n".join(hints)
        if role == Qt.ItemDataRole.EditRole and column == self.TRANSLATED_TITLE_COLUMN:
            return chapter.translated_title
        if role == Qt.ItemDataRole.EditRole and column == self.TITLE_COLUMN:
            return chapter.title
        if (
            role == Qt.ItemDataRole.ToolTipRole
            and column == self.TRANSLATED_TITLE_COLUMN
            and chapter.is_translated
        ):
            return "Nháy đúp để sửa tên dịch"
        if role == Qt.ItemDataRole.ToolTipRole and column == self.TITLE_COLUMN:
            if chapter.title_custom:
                original = (
                    f"\nTên gốc: {chapter.title_source}" if chapter.title_source else ""
                )
                return (
                    f"{chapter.title}\n(tên bạn đặt — quét lại sẽ không ghi đè){original}"
                )
            if self._title_editable:
                return f"{chapter.title}\nNháy đúp để sửa tên chương"
            return chapter.title
        if role == SORT_ROLE:
            if column == 0:
                return chapter.index
            if column == self.TITLE_COLUMN:
                return (chapter.title or "").casefold()
            if column == self.TRANSLATED_TITLE_COLUMN:
                return (chapter.translated_title or "").casefold()
            if column == self.STATUS_COLUMN:
                return _STATUS_RANK.get(chapter.status, 9)
            if column == self.TRANSLATOR_COLUMN:
                return (chapter.translator or "").casefold()
            if column == self.DURATION_COLUMN:
                return chapter.translate_seconds or 0.0
            if column == self.ERROR_COLUMN:
                return (bool(chapter.error), (chapter.error or "").casefold())
            return None
        if role == Qt.ItemDataRole.ForegroundRole:
            # A disabled row dims every column — it doesn't need its own status color
            # once it already reads as greyed-out.
            if not chapter.enabled:
                return DISABLED_ROW_COLOR
            if column == self.STATUS_COLUMN:
                if chapter.index in self._in_progress:
                    return STATUS_COLOR_TRANSLATING
                return STATUS_COLORS.get(chapter.status)
        if role == Qt.ItemDataRole.TextAlignmentRole and column == self.DURATION_COLUMN:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if column == self.RETRANSLATE_COLUMN:
            if role == Qt.ItemDataRole.UserRole:
                return bool(chapter.content)
            if role == Qt.ItemDataRole.ToolTipRole and chapter.content:
                return "Dịch lại riêng chương này"
        if column == self.ENABLED_COLUMN:
            if role == Qt.ItemDataRole.CheckStateRole:
                return Qt.CheckState.Checked if chapter.enabled else Qt.CheckState.Unchecked
            if role == Qt.ItemDataRole.ToolTipRole:
                return "Bỏ qua chương này" if chapter.enabled else "Bật lại chương này"
        return None

    def flags(self, index):
        flags = super().flags(index)
        if not index.isValid():
            return flags
        if (
            index.column() == self.TRANSLATED_TITLE_COLUMN
            and self._chapters[index.row()].is_translated
        ):
            flags |= Qt.ItemFlag.ItemIsEditable
        if index.column() == self.TITLE_COLUMN and self._title_editable:
            flags |= Qt.ItemFlag.ItemIsEditable
        if index.column() == self.ENABLED_COLUMN:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole) -> bool:
        if not index.isValid():
            return False
        chapter = self._chapters[index.row()]
        if index.column() == self.ENABLED_COLUMN and role == Qt.ItemDataRole.CheckStateRole:
            new_enabled = int(value) == int(Qt.CheckState.Checked.value)
            if new_enabled == chapter.enabled:
                return False
            chapter.enabled = new_enabled
            self.dataChanged.emit(index, index)
            self.enabled_toggled.emit(chapter.index, new_enabled)
            return True
        if role != Qt.ItemDataRole.EditRole:
            return False
        title = str(value).strip()
        if index.column() == self.TITLE_COLUMN:
            # A blank name is a mis-edit, not an instruction: the title is what the
            # export, the video and the TTS narration all use.
            if not self._title_editable or not title or title == chapter.title:
                return False
            chapter.title = title
            chapter.title_custom = True
            self.dataChanged.emit(index, index)
            self.title_edited.emit(chapter.index, title)
            return True
        if index.column() != self.TRANSLATED_TITLE_COLUMN:
            return False
        if not title or title == chapter.translated_title:
            return False
        chapter.translated_title = title
        self.dataChanged.emit(index, index)
        self.translated_title_edited.emit(chapter.index, title)
        return True


class TranslateChapterTableModel(ChapterTableModel):
    """The Translate tab's chapter table: the base table plus original/translation counts.

    The two count columns are appended (9 and 10), so no existing column index moves.
    A subclass rather than a flag, so the scrape tab, which shares the base model, keeps
    its nine columns unchanged.
    """

    COLUMNS = ChapterTableModel.COLUMNS + ("Ký tự gốc", "Ký tự dịch")
    ORIG_CHARS_COLUMN = 9
    TRANS_CHARS_COLUMN = 10

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.column() not in (
            self.ORIG_CHARS_COLUMN, self.TRANS_CHARS_COLUMN
        ):
            return super().data(index, role)
        chapter = self._chapters[index.row()]
        text = (
            chapter.content if index.column() == self.ORIG_CHARS_COLUMN else chapter.translated
        )
        if role == Qt.ItemDataRole.DisplayRole:
            return format_char_count(text)
        if role == SORT_ROLE:
            return char_count(text)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ForegroundRole and not chapter.enabled:
            return DISABLED_ROW_COLOR
        return None


def focus_index_keeping_selection(table: QTableView, index) -> None:
    """Make `index` the current cell without throwing away a multi-row selection.

    QAbstractItemView.setCurrentIndex issues ClearAndSelect, so calling it from a
    context-menu handler collapses the selection to the row under the cursor. Qt's own
    mousePressEvent already leaves an already-selected row alone — but
    customContextMenuRequested fires from contextMenuEvent, *after* the press, so the
    naive call undoes what Qt preserved. That broke "Tạo lại N chương", which reads the
    selection out of the very menu the right-click opens.

    Right-clicking outside the selection still collapses to that row, like every desktop
    table. The NoUpdate branch still moves the *current* index, so Ctrl+C and anything
    reading currentIndex() (e.g. the audio tab's "Xem trước văn bản") follow the cell you
    actually clicked instead of wherever a drag happened to end.
    """
    selection = table.selectionModel()
    if selection is not None and selection.isSelected(index):
        selection.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
    else:
        table.setCurrentIndex(index)


def enable_cell_copy(table: QTableView, extra_actions=None) -> None:
    """Give a table its right-click "Sao chép" menu and multi-row selection.

    The **keyboard** half no longer lives here. A `QShortcut(StandardKey.Copy, table)` and
    an Edit-menu `QAction` on the same key cannot coexist — Qt logs "Ambiguous shortcut
    overload: ⌘C" and fires *neither*, so the shortcut moved to `gui.shortcuts`, which
    serves every list in the app (including the five that never called this function)
    from one place. This is now menu-only; ⌘C arrives via `EditShortcutFilter`.

    `extra_actions`, if given, is called as `extra_actions(menu, index)` while the
    right-click menu is being built, so a caller can append its own actions (e.g.
    "download from this chapter") to the same menu rather than fighting over the
    table's single context-menu signal."""
    table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def show_menu(pos: QPoint) -> None:
        index = table.indexAt(pos)
        if not index.isValid():
            return
        # Before the menu is built, so "Sao chép" copies the same selection ⌘C would.
        focus_index_keeping_selection(table, index)
        menu = QMenu(table)
        menu.addAction("Sao chép", lambda: shortcuts.copy_from(table))
        if extra_actions is not None:
            extra_actions(menu, index)
        menu.exec(table.viewport().mapToGlobal(pos))

    table.customContextMenuRequested.connect(show_menu)


def _apply_rows_enabled(model, chapters: list[Chapter], rows, enabled: bool) -> list[int]:
    """Set `enabled` on the chapters at source `rows`; return the chapter indices changed.

    Rows already in that state are left alone. One `dataChanged` over the affected span and
    one `enabled_batch_toggled`, however many rows — the tab persists them in a single
    write. Nothing is emitted when nothing changed.
    """
    changed_rows = [
        row for row in sorted(set(rows))
        if 0 <= row < len(chapters) and chapters[row].enabled != enabled
    ]
    if not changed_rows:
        return []
    for row in changed_rows:
        chapters[row].enabled = enabled
    model.dataChanged.emit(
        model.index(changed_rows[0], 0),
        model.index(changed_rows[-1], model.columnCount() - 1),
    )
    indices = [chapters[row].index for row in changed_rows]
    model.enabled_batch_toggled.emit(indices, enabled)
    return indices


def add_enable_actions(menu: QMenu, table: QTableView, model, index) -> None:
    """Append "Bỏ qua N chương" / "Bật lại N chương" for the rows a right-click covers.

    Covers the selection when the click is inside it, else the clicked row. Offers each
    direction only when some row would actually change, so a mixed selection gets both.
    Never greyed out while a job runs — neither is the checkbox; a running job already
    took its chapter list. Adds nothing when `index` is not from `model` (e.g. the audio
    tab's source view swaps the table to a different model).
    """
    if not index.isValid() or source_index(table, index).model() is not model:
        return
    chapters = [(row, model.chapter_at(row)) for row in menu_source_rows(table, index)]
    to_disable = [row for row, chapter in chapters if chapter is not None and chapter.enabled]
    to_enable = [row for row, chapter in chapters if chapter is not None and not chapter.enabled]
    if not to_disable and not to_enable:
        return
    menu.addSeparator()
    for verb, rows, enabled in (("Bỏ qua", to_disable, False), ("Bật lại", to_enable, True)):
        if not rows:
            continue
        label = f"{verb} chương này" if len(rows) == 1 else f"{verb} {len(rows)} chương"
        menu.addAction(
            label, lambda rows=tuple(rows), enabled=enabled: model.set_rows_enabled(rows, enabled)
        )


class PauseButton(QPushButton):
    """⏸ Tạm dừng / ▶ Tiếp tục for one job, wherever it is shown.

    The same class backs the button in a tab's button row and the one in the menu-bar
    popup, and neither holds any state: both read `Job.paused` and both write through
    `job_registry.toggle`. That is what stops the two copies from ever disagreeing.

    Bound to a job id rather than a Job so a tab can keep one button across many runs —
    `set_job(...)` rebinds it, `set_job(None)` parks it.
    """

    def __init__(self, job_id: int | None = None, registry=None, parent=None):
        super().__init__(parent)
        # Injectable so a popup built against a throwaway registry (tests) doesn't drive
        # the app-wide one. Production always passes none of it and gets the singleton.
        self.registry = registry if registry is not None else job_registry
        self._job_id: int | None = None
        # Appended to the tooltip on every state change rather than set once by the
        # caller: `_apply` rewrites the tooltip each time the job flips, so a tooltip
        # assigned from outside would vanish on the first press — which is exactly when
        # a warning like "this leaves Chrome open" needs to still be there.
        self._extra_hint = ""
        self.clicked.connect(self._toggle)
        self.registry.job_changed.connect(self._on_job_changed)
        self.registry.job_removed.connect(self._on_job_removed)
        self.set_job(job_id)

    def set_job(self, job_id: int | None) -> None:
        self._job_id = job_id
        job = self.registry.job(job_id) if job_id is not None else None
        self.setEnabled(job is not None and job.pausable)
        self._apply(job)

    def set_extra_hint(self, hint: str) -> None:
        """A job-kind-specific warning kept on the tooltip through every state change."""
        self._extra_hint = hint or ""
        self._apply(self.registry.job(self._job_id) if self._job_id is not None else None)

    def _apply(self, job) -> None:
        paused = bool(job is not None and job.paused)
        self.setText("▶ Tiếp tục" if paused else "⏸ Tạm dừng")
        tip = (
            "Chạy tiếp từ chỗ đang dừng."
            if paused
            else "Dừng lại sau khi xong mục đang chạy (không bỏ dở chương nào)."
        )
        if self._extra_hint:
            tip = f"{tip}\n\n{self._extra_hint}"
        self.setToolTip(tip)

    def _toggle(self) -> None:
        if self._job_id is not None:
            self.registry.toggle(self._job_id)

    def _on_job_changed(self, job) -> None:
        if job.id == self._job_id:
            self._apply(job)

    def _on_job_removed(self, job_id: int) -> None:
        if job_id == self._job_id:
            self.set_job(None)
