import pytest
from PySide6.QtCore import Qt

from noveltrans.gui.widgets import format_duration
from noveltrans.models import Chapter


class TestAudioChapterTableModel:
    def _model(self, qapp):
        from noveltrans.gui.widgets import AudioChapterTableModel

        model = AudioChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="第1章", url="u"),  # not translated
                Chapter(index=1, title="第2章", url="u", content="x", translated="dịch",
                        translated_title="Chương 2"),  # translated, no audio
                Chapter(index=2, title="第3章", url="u", content="x", translated="dịch",
                        translated_title="Chương 3",
                        audio_path="exports/audio/0003-chuong-3.wav",
                        audio_voice="Ngọc Lan", audio_seconds=754.0),  # has audio
                Chapter(index=3, title="第4章", url="u", content="x", translated="dịch",
                        audio_error="hỏng"),  # audio error
            ]
        )
        return model

    def test_statuses_and_columns(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        col = m.STATUS_COLUMN
        statuses = [m.data(m.index(r, col)) for r in range(4)]
        assert statuses == ["Chưa dịch", "Chưa tạo", "Đã tạo", "Lỗi"]
        assert m.data(m.index(2, m.TITLE_COLUMN)) == "Chương 3"
        assert m.data(m.index(0, m.TITLE_COLUMN)) == "第1章"  # falls back to original
        assert m.data(m.index(2, m.DURATION_COLUMN)) == "12m34s"
        assert m.data(m.index(2, m.VOICE_COLUMN)) == "Ngọc Lan"
        assert m.data(m.index(3, m.ERROR_COLUMN)) == "hỏng"
        # regenerate button only for translated chapters
        assert m.data(m.index(0, m.REGENERATE_COLUMN), Qt.ItemDataRole.UserRole) is False
        assert m.data(m.index(1, m.REGENERATE_COLUMN), Qt.ItemDataRole.UserRole) is True

    def test_edited_text_shows_as_needing_a_rebuild(self, qapp):
        # Feature 077. Row 2 has audio; fingerprint it, then edit the text underneath it.
        m = self._model(qapp)
        chapter = m.chapter_at(2)
        chapter.audio_text_hash = chapter.audio_fingerprint(True)
        assert m.data(m.index(2, m.STATUS_COLUMN)) == "Đã tạo"

        chapter.translated = "dịch đã sửa"
        assert m.data(m.index(2, m.STATUS_COLUMN)) == "Cần tạo lại"

    def test_audio_made_before_fingerprints_still_reads_as_done(self, qapp):
        # Row 2 has audio and no hash, exactly like every row in an existing library.
        m = self._model(qapp)
        m.chapter_at(2).translated = "dịch đã sửa"
        assert m.data(m.index(2, m.STATUS_COLUMN)) == "Đã tạo"

    def test_needing_a_rebuild_sorts_with_the_unfinished_rows(self, qapp):
        # "Cần tạo lại" and "Chưa tạo" both mean "still needs a TTS run", and gathering
        # those is the reason to sort by status at all.
        from noveltrans.gui.widgets import SORT_ROLE

        m = self._model(qapp)
        chapter = m.chapter_at(2)
        chapter.audio_text_hash = chapter.audio_fingerprint(True)
        done = m.data(m.index(2, m.STATUS_COLUMN), SORT_ROLE)
        chapter.translated = "dịch đã sửa"
        stale = m.data(m.index(2, m.STATUS_COLUMN), SORT_ROLE)
        pending = m.data(m.index(1, m.STATUS_COLUMN), SORT_ROLE)  # "Chưa tạo"
        assert pending < stale < done

    def test_original_source_status_and_title(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        m.set_source(use_translation=False)  # Bản gốc
        col = m.STATUS_COLUMN
        # row 0 has no content → "Chưa tải" (not "Chưa dịch"); rows 1-2 have content
        assert m.data(m.index(0, col)) == "Chưa tải"
        assert m.data(m.index(1, col)) == "Chưa tạo"
        assert m.data(m.index(2, col)) == "Đã tạo"
        # title column shows the original title, not the translated one
        assert m.data(m.index(2, m.TITLE_COLUMN)) == "第3章"
        # regenerate button follows content availability now
        assert m.data(m.index(0, m.REGENERATE_COLUMN), Qt.ItemDataRole.UserRole) is False
        assert m.data(m.index(1, m.REGENERATE_COLUMN), Qt.ItemDataRole.UserRole) is True


class TestChapterTableModelEditing:
    def _model(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="第1章", url="u", content="x"),  # not translated
                Chapter(index=1, title="第2章", url="u", content="x", translated="dịch",
                        translated_title="Chương 2"),
            ]
        )
        return model

    def test_only_translated_titles_are_editable(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        col = m.TRANSLATED_TITLE_COLUMN
        assert not (m.flags(m.index(0, col)) & Qt.ItemFlag.ItemIsEditable)
        assert m.flags(m.index(1, col)) & Qt.ItemFlag.ItemIsEditable
        # other columns stay read-only
        assert not (m.flags(m.index(1, m.TITLE_COLUMN)) & Qt.ItemFlag.ItemIsEditable)

    def test_set_data_updates_and_emits(self, qapp):
        m = self._model(qapp)
        edits = []
        m.translated_title_edited.connect(lambda idx, title: edits.append((idx, title)))
        index = m.index(1, m.TRANSLATED_TITLE_COLUMN)
        assert m.setData(index, "  Chương Hai  ")
        assert m.data(index) == "Chương Hai"  # stored trimmed
        assert edits == [(1, "Chương Hai")]

    def test_set_data_rejects_empty_and_unchanged(self, qapp):
        m = self._model(qapp)
        edits = []
        m.translated_title_edited.connect(lambda idx, title: edits.append((idx, title)))
        index = m.index(1, m.TRANSLATED_TITLE_COLUMN)
        assert not m.setData(index, "   ")
        assert not m.setData(index, "Chương 2")  # same as current value
        assert m.data(index) == "Chương 2"
        assert edits == []


class TestChapterTableModelInProgress:
    """Feature 097 — a chapter a TranslateWorker just started shows `Đang dịch`."""

    def _model(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="第1章", url="u", content="x"),
                Chapter(index=1, title="第2章", url="u", content="x"),
            ]
        )
        return model

    def test_marked_row_reads_as_translating(self, qapp):
        from PySide6.QtCore import Qt

        from noveltrans.gui.widgets import STATUS_COLOR_TRANSLATING

        m = self._model(qapp)
        col = m.STATUS_COLUMN
        m.mark_in_progress(0)
        assert m.data(m.index(0, col)) == "Đang dịch"
        assert m.data(m.index(0, col), Qt.ItemDataRole.ForegroundRole) == STATUS_COLOR_TRANSLATING
        # the other row is untouched
        assert m.data(m.index(1, col)) == "Chưa tải"

    def test_a_fresh_read_clears_the_mark(self, qapp):
        m = self._model(qapp)
        col = m.STATUS_COLUMN
        m.mark_in_progress(0)
        m.update_chapter(Chapter(index=0, title="第1章", url="u", content="x", status="error"))
        assert m.data(m.index(0, col)) == "Lỗi"

    def test_clear_in_progress_resets_every_row(self, qapp):
        m = self._model(qapp)
        col = m.STATUS_COLUMN
        m.mark_in_progress(0)
        m.mark_in_progress(1)
        m.clear_in_progress()
        assert m.data(m.index(0, col)) == "Chưa tải"
        assert m.data(m.index(1, col)) == "Chưa tải"

    def test_set_chapters_resets_the_mark(self, qapp):
        m = self._model(qapp)
        m.mark_in_progress(0)
        m.set_chapters([Chapter(index=0, title="第1章", url="u", content="x")])
        assert m.data(m.index(0, m.STATUS_COLUMN)) == "Chưa tải"


class TestChapterTableModelEnabled:
    """Feature 098 — a per-chapter checkbox to disable/enable it everywhere."""

    def _model(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="第1章", url="u", content="x"),
                Chapter(index=1, title="第2章", url="u", content="x", enabled=False),
            ]
        )
        return model

    def test_check_state_reflects_enabled(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        col = m.ENABLED_COLUMN
        assert m.data(m.index(0, col), Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
        assert m.data(m.index(1, col), Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Unchecked

    def test_only_the_enabled_column_is_user_checkable(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        assert m.flags(m.index(0, m.ENABLED_COLUMN)) & Qt.ItemFlag.ItemIsUserCheckable
        assert not (m.flags(m.index(0, m.STATUS_COLUMN)) & Qt.ItemFlag.ItemIsUserCheckable)

    def test_unchecking_mutates_and_emits(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        toggled: list[tuple[int, bool]] = []
        m.enabled_toggled.connect(lambda idx, enabled: toggled.append((idx, enabled)))
        index = m.index(0, m.ENABLED_COLUMN)
        assert m.setData(index, Qt.CheckState.Unchecked.value, Qt.ItemDataRole.CheckStateRole)
        assert toggled == [(0, False)]
        assert m.data(index, Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Unchecked

    def test_setting_the_same_state_is_a_noop(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        toggled: list[tuple[int, bool]] = []
        m.enabled_toggled.connect(lambda idx, enabled: toggled.append((idx, enabled)))
        index = m.index(0, m.ENABLED_COLUMN)
        assert not m.setData(index, Qt.CheckState.Checked.value, Qt.ItemDataRole.CheckStateRole)
        assert toggled == []

    def test_a_disabled_row_is_dimmed_across_every_column(self, qapp):
        from PySide6.QtCore import Qt

        from noveltrans.gui.widgets import DISABLED_ROW_COLOR

        m = self._model(qapp)
        for col in range(m.columnCount()):
            assert m.data(m.index(1, col), Qt.ItemDataRole.ForegroundRole) == DISABLED_ROW_COLOR
        # the enabled row keeps its normal (non-dimmed) status color
        assert m.data(
            m.index(0, m.STATUS_COLUMN), Qt.ItemDataRole.ForegroundRole
        ) != DISABLED_ROW_COLOR


class TestChapterTableModelRewriteMarker:
    """Feature 060 — "đã viết lại" is shown as a suffix, not a new column."""

    def _model(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="第1章", url="u", content="x", translated="dịch",
                        translator="Google Translate"),  # translated, not rewritten
                Chapter(index=1, title="第2章", url="u", content="x", translated="hay hơn",
                        translator="Google Translate", translated_raw="dịch"),  # rewritten
            ]
        )
        return model

    def test_the_marker_appears_only_on_a_rewritten_chapter(self, qapp):
        m = self._model(qapp)
        col = m.TRANSLATOR_COLUMN
        assert m.data(m.index(0, col)) == "Google Translate"
        assert m.data(m.index(1, col)) == "Google Translate ✍️"

    def test_a_rewritten_chapter_with_no_engine_recorded_has_no_stray_space(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [Chapter(index=0, title="t", url="u", translated="x", translated_raw="y")]
        )
        assert model.data(model.index(0, model.TRANSLATOR_COLUMN)) == "✍️"

    def test_the_marker_carries_a_tooltip_pointing_at_the_undo(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        col = m.TRANSLATOR_COLUMN
        assert m.data(m.index(0, col), Qt.ItemDataRole.ToolTipRole) is None
        tip = m.data(m.index(1, col), Qt.ItemDataRole.ToolTipRole)
        assert "hoàn tác" in tip

    def test_no_column_was_inserted_before_retranslate(self, qapp):
        # A column inserted BEFORE RETRANSLATE_COLUMN would shift it and every index that
        # follows it across tab_translate.py. New columns (e.g. ENABLED_COLUMN, feature
        # 098) are appended after it instead, precisely to avoid that.
        m = self._model(qapp)
        assert m.RETRANSLATE_COLUMN == 7


class TestDefaultExportName:
    def _meta(self, **overrides):
        from noveltrans.models import NovelMeta

        return NovelMeta(
            url="https://example.com/n/1", site="example", title="斗破苍穹", **overrides
        )

    def test_prefers_translated_title(self, qapp):
        from noveltrans.gui.tab_export import default_export_name

        meta = self._meta(translated_title="Đấu Phá Thương Khung")
        assert default_export_name(meta, True, ".epub") == "dau-pha-thuong-khung.epub"

    def test_original_export_keeps_original_title(self, qapp):
        from noveltrans.gui.tab_export import default_export_name

        meta = self._meta(translated_title="Đấu Phá Thương Khung")
        assert default_export_name(meta, False, ".epub") == "novel.epub"  # CJK slug fallback

    def test_untranslated_falls_back(self, qapp):
        from noveltrans.gui.tab_export import default_export_name

        assert default_export_name(self._meta(), True, ".docx") == "novel.docx"

    def test_a_renamed_novel_wins_in_both_editions(self, qapp):
        from noveltrans.gui.tab_export import default_export_name

        meta = self._meta(translated_title="Đấu Phá", display_title="Tên Mới")
        assert default_export_name(meta, True, ".epub") == "ten-moi.epub"
        assert default_export_name(meta, False, ".epub") == "ten-moi.epub"


class TestFormatDuration:
    def test_unset_is_blank(self):
        assert format_duration(0) == ""
        assert format_duration(-1) == ""
        assert format_duration(0.4) == ""  # rounds to 0

    def test_seconds(self):
        assert format_duration(42) == "42s"
        assert format_duration(59.6) == "1m00s"  # rounds up past a minute

    def test_minutes(self):
        assert format_duration(65) == "1m05s"
        assert format_duration(104) == "1m44s"

    def test_hours(self):
        assert format_duration(3725) == "1h02m"


class TestCheckableHeaderView:
    """The "toggle every row" indicator in a table header.

    QHeaderView has no checkable section, so both the indicator's geometry and the
    click-target logic are ours and can regress silently — the painting can't be
    asserted, but where the indicator sits and what counts as a click on it can.
    """

    def _header(self, qapp, column=5, sections=7):
        from PySide6.QtWidgets import QTableWidget

        from noveltrans.gui.widgets import CheckableHeaderView

        table = QTableWidget(0, sections)
        header = CheckableHeaderView(column, table)
        table.setHorizontalHeader(header)
        table.resize(900, 100)
        return table, header

    def test_starts_unchecked(self, qapp):
        from PySide6.QtCore import Qt

        _table, header = self._header(qapp)
        assert header.check_state() == Qt.CheckState.Unchecked

    def test_set_state_round_trips(self, qapp):
        from PySide6.QtCore import Qt

        _table, header = self._header(qapp)
        for state in (
            Qt.CheckState.Checked,
            Qt.CheckState.PartiallyChecked,
            Qt.CheckState.Unchecked,
        ):
            header.set_state(state)
            assert header.check_state() == state

    def test_indicator_sits_inside_its_own_section(self, qapp):
        """A stray indicator would be unclickable, or would hijack the wrong column."""
        from PySide6.QtCore import QRect

        _table, header = self._header(qapp)
        section = QRect(header.sectionViewportPosition(5), 0, header.sectionSize(5), 20)
        indicator = header._indicator_rect(section)
        assert section.contains(indicator)
        assert indicator.width() > 0

    def _click(self, header, x):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        got = []
        header.toggled.connect(got.append)
        point = QPointF(x, header.height() / 2)
        event = QMouseEvent(  # local + global positions: the 5-arg form is deprecated
            QEvent.Type.MouseButtonPress,
            point,
            point,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        header.mousePressEvent(event)
        return got

    def test_clicking_the_indicator_asks_to_check_all(self, qapp):
        _table, header = self._header(qapp)
        x = header.sectionViewportPosition(5) + 6
        assert self._click(header, x) == [True]

    def test_clicking_the_indicator_when_all_checked_asks_to_uncheck(self, qapp):
        from PySide6.QtCore import Qt

        _table, header = self._header(qapp)
        header.set_state(Qt.CheckState.Checked)
        x = header.sectionViewportPosition(5) + 6
        assert self._click(header, x) == [False]

    def test_partially_checked_asks_to_check_all(self, qapp):
        """"Some" reads as "not all", so the useful next step is to finish the job."""
        from PySide6.QtCore import Qt

        _table, header = self._header(qapp)
        header.set_state(Qt.CheckState.PartiallyChecked)
        x = header.sectionViewportPosition(5) + 6
        assert self._click(header, x) == [True]

    def test_clicking_another_column_does_not_toggle(self, qapp):
        """Only the indicator counts — toggling every row is too big for a stray click."""
        _table, header = self._header(qapp)
        x = header.sectionViewportPosition(1) + 6
        assert self._click(header, x) == []


class TestChapterTableModelQcMarker:
    """Feature 084 — the QC verdict is a suffix too, for the same reason."""

    def _model(self, statuses):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(
                    index=i, title=f"第{i}章", url="u", content="x", translated="dịch",
                    translator="CLI (agy)", qc_status=status,
                    qc_reason="bản dịch ra tiếng Anh" if status == "fail" else "",
                )
                for i, status in enumerate(statuses)
            ]
        )
        return model

    def test_an_unchecked_chapter_carries_no_mark(self, qapp):
        """The whole reason upgrading is silent: every row in an existing library reads
        as "chưa kiểm tra", which shows nothing at all."""
        model = self._model([""])
        assert model.data(model.index(0, model.TRANSLATOR_COLUMN)) == "CLI (agy)"

    def test_a_pass_and_a_failure_are_told_apart(self, qapp):
        model = self._model(["ok", "fail"])
        col = model.TRANSLATOR_COLUMN
        assert model.data(model.index(0, col)) == "CLI (agy) ✅"
        assert model.data(model.index(1, col)) == "CLI (agy) ⚠️"

    def test_the_failure_tooltip_carries_the_reason(self, qapp):
        from PySide6.QtCore import Qt

        model = self._model(["fail"])
        tip = model.data(model.index(0, model.TRANSLATOR_COLUMN), Qt.ItemDataRole.ToolTipRole)
        assert "tiếng Anh" in tip

    def test_it_composes_with_the_rewrite_marker(self, qapp):
        from PySide6.QtCore import Qt

        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="t", url="u", translated="x", translated_raw="y",
                        translator="CLI (agy)", qc_status="fail", qc_reason="lỗi"),
            ]
        )
        col = model.TRANSLATOR_COLUMN
        assert model.data(model.index(0, col)) == "CLI (agy) ✍️ ⚠️"
        tip = model.data(model.index(0, col), Qt.ItemDataRole.ToolTipRole)
        assert "hoàn tác" in tip and "lỗi" in tip  # both facts, one hover

    def test_no_column_was_inserted_before_retranslate(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        assert ChapterTableModel.RETRANSLATE_COLUMN == 7


class TestChapterTableModelHelpers:
    def _model(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="Chương 1", url="", content="Nội dung.",
                        status="downloaded"),
                # a chapter added after a delete: index 2 sits at row 1
                Chapter(index=2, title="Chương 3", url="", status="pending"),
            ]
        )
        return model

    def test_row_for_index_is_not_the_identity_across_a_gap(self, qapp):
        m = self._model(qapp)
        assert m.row_for_index(0) == 0
        assert m.row_for_index(2) == 1
        assert m.row_for_index(1) is None  # deleted

    def test_hand_typed_content_reads_as_downloaded(self, qapp):
        # The status column is the one place that reads `status` rather than deriving it
        # from `content`, so a chapter whose text arrived via edit_content must not still
        # say "Chưa tải" while its content is plainly on screen.
        m = self._model(qapp)
        col = m.STATUS_COLUMN
        assert m.data(m.index(0, col)) == "Đã tải"
        assert m.data(m.index(1, col)) == "Chưa tải"


class TestPauseButton:
    """One button class backs both the tab row and the popup row — see 049."""

    def _setup(self, qapp):
        from PySide6.QtCore import QObject, Signal

        from noveltrans.gui.jobs import JobRegistry
        from noveltrans.gui.widgets import PauseButton

        class _Worker(QObject):
            progress = Signal(int, int, str)
            finished = Signal()

            def __init__(self):
                super().__init__()
                self.paused = False

            def isFinished(self):
                return False

            def pause(self):
                self.paused = True

            def resume(self):
                self.paused = False

        registry = JobRegistry()
        worker = _Worker()
        job = registry.register(worker, kind="Dịch", novel="Truyện A")
        return registry, worker, job, PauseButton(job.id, registry=registry)

    def test_it_starts_as_pause_and_enabled(self, qapp):
        _registry, _worker, _job, button = self._setup(qapp)
        assert button.text() == "⏸ Tạm dừng"
        assert button.isEnabled()

    def test_clicking_pauses_the_worker_and_flips_the_label(self, qapp):
        _registry, worker, _job, button = self._setup(qapp)
        button.click()
        assert worker.paused
        assert button.text() == "▶ Tiếp tục"
        assert "Chạy tiếp" in button.toolTip()

    def test_two_buttons_on_one_job_stay_in_step(self, qapp):
        # The tab's button and the popup's are separate widgets on the same Job; neither
        # owns state, so pressing one must relabel the other.
        from noveltrans.gui.widgets import PauseButton

        registry, worker, job, first = self._setup(qapp)
        second = PauseButton(job.id, registry=registry)
        first.click()
        assert worker.paused
        assert second.text() == "▶ Tiếp tục"
        second.click()
        assert not worker.paused
        assert first.text() == "⏸ Tạm dừng"

    def test_it_parks_itself_when_the_job_finishes(self, qapp):
        _registry, worker, _job, button = self._setup(qapp)
        worker.finished.emit()
        assert not button.isEnabled()
        assert button.text() == "⏸ Tạm dừng"

    def test_an_unbound_button_is_disabled_and_inert(self, qapp):
        from noveltrans.gui.widgets import PauseButton

        button = PauseButton()
        assert not button.isEnabled()
        button.click()  # must not raise

    def test_set_job_none_parks_it(self, qapp):
        _registry, _worker, _job, button = self._setup(qapp)
        button.set_job(None)
        assert not button.isEnabled()


class TestProjectPickerLabel:
    """The picker row: "原文  —  Bản dịch — site.com".

    The point of showing both titles is that the two audiences differ: the original is how
    the novel is recognised on the source site, the translation is how the user thinks
    about it. Each half is optional, and the failure that matters is a row that shows a
    dangling separator (or a UUID) when a half is missing.
    """

    def _meta(self, **kw):
        from noveltrans.models import NovelMeta

        base = dict(
            url="https://twkan.com/book/114283/index.html",
            site="twkan",
            title="穿書反派",
        )
        base.update(kw)
        return NovelMeta(**base)

    def test_shows_both_titles_and_the_site(self):
        from noveltrans.gui.widgets import _picker_label

        label = _picker_label(self._meta(translated_title="Xuyên thư thành phản diện"))
        assert label == "Xuyên thư thành phản diện — 穿書反派 — twkan.com"

    def test_an_untranslated_novel_has_no_dangling_separator(self):
        # Before the first translation run there is no Vietnamese title at all.
        from noveltrans.gui.widgets import _picker_label

        assert _picker_label(self._meta()) == "穿書反派 — twkan.com"

    def test_a_whitespace_only_translation_counts_as_none(self):
        from noveltrans.gui.widgets import _picker_label

        assert _picker_label(self._meta(translated_title="   ")) == "穿書反派 — twkan.com"

    def test_the_site_is_the_domain_not_the_adapter_name(self):
        # meta.site is "twkan"; what reads naturally in a list is what the user pasted.
        from noveltrans.gui.widgets import _picker_label

        assert _picker_label(self._meta()).endswith(" — twkan.com")

    def test_www_is_dropped_so_one_site_has_one_spelling(self):
        from noveltrans.gui.widgets import _picker_label

        label = _picker_label(
            self._meta(url="https://www.69shuba.com/book/59024/", site="69shuba")
        )
        assert label == "穿書反派 — 69shuba.com"

    def test_a_local_novel_shows_no_site_suffix(self):
        # Its URL is a synthetic local://<uuid>; the netloc is a UUID, and printing that
        # would be worse than printing nothing.
        from noveltrans.gui.widgets import _picker_label
        from noveltrans.models import new_local_url

        label = _picker_label(
            self._meta(url=new_local_url(), site="local", title="Truyện tự soạn")
        )
        assert label == "Truyện tự soạn"

    def test_the_scrape_tab_header_uses_the_same_naming_minus_the_site(self):
        # ScrapeTab._show_meta and the picker share one helper, so they cannot drift
        # apart. The header drops the site: it sits under the URL box the novel came
        # from, so the domain is already on screen.
        meta = self._meta(translated_title="Xuyên thư thành phản diện")
        assert meta.novel_label(with_source=False) == "Xuyên thư thành phản diện — 穿書反派"

    def test_the_translation_comes_first(self):
        """Feature 068 reversed this. A tab column shows ~20 characters, and spending them
        on text the user does not think in buried the half that identifies the novel."""
        meta = self._meta(translated_title="Xuyên thư thành phản diện")
        assert meta.novel_label().startswith("Xuyên thư thành phản diện")

    def test_a_display_title_override_wins_the_first_slot(self):
        """`display_title` is the user's own name for the novel (feature 025) and exists
        to drop tags like "[ĐM/EDIT] " — so it beats the raw machine translation here."""
        meta = self._meta(
            translated_title="[ĐM/EDIT] Xuyên thư thành phản diện",
            display_title="Xuyên Thư Phản Diện",
        )
        assert meta.novel_label() == "Xuyên Thư Phản Diện — 穿書反派 — twkan.com"

    def test_a_whitespace_only_display_title_falls_through(self):
        meta = self._meta(
            translated_title="Xuyên thư thành phản diện", display_title="   "
        )
        assert meta.novel_label().startswith("Xuyên thư thành phản diện")

    def test_a_local_untranslated_novel_is_just_its_title(self):
        """Every part optional: nothing to translate, no site — no stray separators."""
        from noveltrans.models import new_local_url

        meta = self._meta(url=new_local_url(), site="local", title="Truyện tự soạn")
        assert meta.novel_label() == "Truyện tự soạn"


class TestProjectPickerOrdering:
    """The picker lists novels by what it SHOWS, not by folder name (074).

    `Library.list_projects` sorts on the folder, which is `slugify(meta.title)-<hash>` —
    the ORIGINAL title — while every row shows the translation first. So the dropdown
    looked unsorted: the only key the user could see was never the key it was ordered by.
    """

    def _library(self, tmp_path):
        from noveltrans.models import ChapterRef, NovelMeta
        from noveltrans.storage import NovelProject

        root = tmp_path / "library"
        root.mkdir()
        # Folder order (by original title's slug) is the reverse of label order.
        for original, translated in (
            ("Zhu Ben", "Ánh Sáng"),
            ("Ai Ben", "Zô Cuối"),
            ("Mo Ben", "Muôn Trùng"),
        ):
            meta = NovelMeta(url=f"https://x/{original}", site="x", title=original)
            project = NovelProject.create(
                root, meta, [ChapterRef(index=0, title="C1", url="https://x/1")]
            )
            project.save_meta_translation(translated, "mô tả", "vi")
            project.close()
        return root

    def test_rows_are_ordered_by_their_label(self, qapp, tmp_path):
        from noveltrans.gui.widgets import ProjectPicker

        picker = ProjectPicker()
        picker.refresh(self._library(tmp_path), default_to_first=False)
        from noveltrans.gui.widgets import _fold

        labels = [picker.itemText(i) for i in range(picker.count())]
        # Folded, not raw: "Ánh" sorts after "Z" by codepoint, which is the very thing
        # _fold exists to prevent.
        assert labels == sorted(labels, key=_fold)
        assert labels[0].startswith("Ánh Sáng")  # not "Ai Ben", whose folder sorts first
        assert labels[-1].startswith("Zô Cuối")

    def test_diacritics_file_beside_their_base_letter(self, qapp, tmp_path):
        # "Ánh" belongs next to "A", not after "Z".
        from noveltrans.gui.widgets import _fold

        assert _fold("Ánh Sáng") < _fold("Bản")
        assert _fold("Đấu La") < _fold("Muôn")


class TestSetRowsEnabled:
    """Feature 103: the batch behind "Bỏ qua N chương" / "Bật lại N chương"."""

    def _chapters(self):
        # Gapped indices, so a row number leaking out as a chapter index would show.
        return [
            Chapter(index=0, title="a", url="u"),
            Chapter(index=2, title="b", url="u"),
            Chapter(index=5, title="c", url="u", enabled=False),
        ]

    @pytest.mark.parametrize("model_name", ["ChapterTableModel", "AudioChapterTableModel"])
    def test_changes_only_rows_that_need_it_and_emits_once(self, qapp, model_name):
        import noveltrans.gui.widgets as w

        model = getattr(w, model_name)()
        model.set_chapters(self._chapters())
        batches, changed = [], []
        model.enabled_batch_toggled.connect(lambda idx, en: batches.append((idx, en)))
        model.dataChanged.connect(lambda a, b: changed.append((a.row(), b.row(), b.column())))
        assert model.set_rows_enabled([0, 1, 2], False) == [0, 2]
        assert batches == [([0, 2], False)]
        assert changed == [(0, 1, model.columnCount() - 1)]  # the whole row dims
        assert [model.chapter_at(r).enabled for r in range(3)] == [False, False, False]

    def test_nothing_to_change_emits_nothing(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        model = ChapterTableModel()
        model.set_chapters(self._chapters())
        batches = []
        model.enabled_batch_toggled.connect(lambda *a: batches.append(a))
        assert model.set_rows_enabled([2, 9], False) == []
        assert batches == []


class TestAudioChapterTableModelEnabled:
    """The 098 checkbox the audio list never got."""

    def _model(self, qapp):
        from noveltrans.gui.widgets import AudioChapterTableModel

        model = AudioChapterTableModel()
        model.set_chapters(
            [
                Chapter(index=0, title="a", url="u", translated="x"),
                Chapter(index=1, title="b", url="u", translated="x", enabled=False),
            ]
        )
        return model

    def test_checkbox_reflects_enabled_and_is_checkable(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        col = m.ENABLED_COLUMN
        assert m.headerData(col, Qt.Orientation.Horizontal) == "Bật"
        assert m.data(m.index(0, col), Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
        assert m.data(m.index(1, col), Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Unchecked
        assert m.flags(m.index(0, col)) & Qt.ItemFlag.ItemIsUserCheckable
        assert not (m.flags(m.index(0, m.STATUS_COLUMN)) & Qt.ItemFlag.ItemIsUserCheckable)

    def test_unchecking_emits(self, qapp):
        from PySide6.QtCore import Qt

        m = self._model(qapp)
        toggled = []
        m.enabled_toggled.connect(lambda idx, en: toggled.append((idx, en)))
        assert m.setData(
            m.index(0, m.ENABLED_COLUMN), Qt.CheckState.Unchecked.value,
            Qt.ItemDataRole.CheckStateRole,
        )
        assert toggled == [(0, False)]

    def test_a_disabled_row_is_dimmed(self, qapp):
        from PySide6.QtCore import Qt

        from noveltrans.gui.widgets import DISABLED_ROW_COLOR

        m = self._model(qapp)
        assert m.data(m.index(1, m.STATUS_COLUMN), Qt.ItemDataRole.ForegroundRole) == (
            DISABLED_ROW_COLOR
        )
        assert m.data(m.index(1, 0), Qt.ItemDataRole.ForegroundRole) == DISABLED_ROW_COLOR


class TestAddEnableActions:
    def _table(self, qapp, chapters):
        from PySide6.QtWidgets import QTableView

        from noveltrans.gui.widgets import ChapterTableModel, sorting_proxy

        model = ChapterTableModel()
        model.set_chapters(chapters)
        table = QTableView()
        table.setModel(sorting_proxy(model, table))
        table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        return table, model

    def _select(self, table, view_rows):
        selection = table.selectionModel()
        for row in view_rows:
            selection.select(
                table.model().index(row, 0),
                selection.SelectionFlag.Select | selection.SelectionFlag.Rows,
            )

    def _menu(self, table, model, view_row):
        from PySide6.QtWidgets import QMenu

        from noveltrans.gui.widgets import add_enable_actions

        menu = QMenu(table)
        add_enable_actions(menu, table, model, table.model().index(view_row, 0))
        return {a.text(): a for a in menu.actions() if a.text()}

    def test_singular_for_one_row(self, qapp):
        table, model = self._table(qapp, [Chapter(index=i, title="t", url="u") for i in range(3)])
        assert list(self._menu(table, model, 1)) == ["Bỏ qua chương này"]

    def test_mixed_selection_offers_both_counts(self, qapp):
        chapters = [Chapter(index=i, title="t", url="u", enabled=i != 2) for i in range(4)]
        table, model = self._table(qapp, chapters)
        self._select(table, [0, 1, 2])
        assert list(self._menu(table, model, 1)) == ["Bỏ qua 2 chương", "Bật lại chương này"]

    def test_click_outside_the_selection_acts_on_that_row(self, qapp):
        table, model = self._table(qapp, [Chapter(index=i, title="t", url="u") for i in range(4)])
        self._select(table, [0, 1])
        self._menu(table, model, 3)["Bỏ qua chương này"].trigger()
        assert [c.enabled for c in (model.chapter_at(r) for r in range(4))] == [
            True, True, True, False,
        ]

    def test_acts_on_source_rows_when_the_view_is_sorted(self, qapp):
        from PySide6.QtCore import Qt

        table, model = self._table(qapp, [Chapter(index=i, title="t", url="u") for i in range(4)])
        table.model().sort(0, Qt.SortOrder.DescendingOrder)
        self._select(table, [0, 1])  # on screen: chapters 4 and 3
        self._menu(table, model, 0)["Bỏ qua 2 chương"].trigger()
        assert [model.chapter_at(r).enabled for r in range(4)] == [True, True, False, False]

    def test_nothing_for_an_index_from_another_model(self, qapp):
        from PySide6.QtWidgets import QMenu

        from noveltrans.gui.widgets import ChapterTableModel, add_enable_actions

        table, model = self._table(qapp, [Chapter(index=0, title="t", url="u")])
        other = ChapterTableModel()
        menu = QMenu(table)
        add_enable_actions(menu, table, other, table.model().index(0, 0))
        assert [a for a in menu.actions() if a.text()] == []


class TestCharCount:
    """Feature 108: original / translation character counts on the Translate tab."""

    def test_empty_or_missing_text_is_blank_not_zero(self):
        from noveltrans.gui.widgets import char_count, format_char_count

        assert format_char_count("") == ""
        assert format_char_count(None) == ""
        assert char_count("") == 0

    def test_counts_raw_characters_with_grouping(self):
        from noveltrans.gui.widgets import format_char_count

        assert format_char_count("abc") == "3"
        assert format_char_count("x" * 1234) == "1,234"

    def test_whitespace_and_cjk_count_one_each(self):
        from noveltrans.gui.widgets import char_count

        assert char_count("a b\nc") == 5
        assert char_count("你好") == 2


class TestTranslateChapterTableModel:
    def _model(self, qapp):
        from noveltrans.gui.widgets import TranslateChapterTableModel

        model = TranslateChapterTableModel()
        model.set_chapters([
            Chapter(index=0, title="第1章", url="u"),  # nothing yet
            Chapter(index=1, title="第2章", url="u", content="你好世界", translated="xin chào",
                    translated_title="Chương 2"),
            Chapter(index=2, title="第3章", url="u", content="x" * 50, translated="",
                    enabled=False),
        ])
        return model

    def _cell(self, model, row, column, role):
        return model.data(model.index(row, column), role)

    def test_appends_two_count_columns_and_keeps_existing_indices(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel, TranslateChapterTableModel

        model = self._model(qapp)
        assert model.columnCount() == 11
        assert TranslateChapterTableModel.ORIG_CHARS_COLUMN == 9
        assert TranslateChapterTableModel.TRANS_CHARS_COLUMN == 10
        assert ChapterTableModel.RETRANSLATE_COLUMN == 7
        assert ChapterTableModel.ENABLED_COLUMN == 8

    def test_shows_original_and_translation_counts(self, qapp):
        from noveltrans.gui.widgets import TranslateChapterTableModel as M

        model = self._model(qapp)
        assert self._cell(model, 1, M.ORIG_CHARS_COLUMN, Qt.ItemDataRole.DisplayRole) == "4"
        assert self._cell(model, 1, M.TRANS_CHARS_COLUMN, Qt.ItemDataRole.DisplayRole) == "8"
        # untranslated / undownloaded chapter: blank
        assert self._cell(model, 0, M.ORIG_CHARS_COLUMN, Qt.ItemDataRole.DisplayRole) == ""
        assert self._cell(model, 2, M.TRANS_CHARS_COLUMN, Qt.ItemDataRole.DisplayRole) == ""

    def test_numbers_are_right_aligned(self, qapp):
        from noveltrans.gui.widgets import TranslateChapterTableModel as M

        model = self._model(qapp)
        align = self._cell(model, 1, M.ORIG_CHARS_COLUMN, Qt.ItemDataRole.TextAlignmentRole)
        assert align & Qt.AlignmentFlag.AlignRight

    def test_sort_role_is_numeric_so_10_follows_9(self, qapp):
        from noveltrans.gui.widgets import SORT_ROLE
        from noveltrans.gui.widgets import TranslateChapterTableModel as M

        model = self._model(qapp)
        values = [self._cell(model, r, M.ORIG_CHARS_COLUMN, SORT_ROLE) for r in range(3)]
        assert values == [0, 4, 50]
        assert all(isinstance(v, int) for v in values)

    def test_disabled_row_is_dimmed_in_the_new_columns(self, qapp):
        from noveltrans.gui.widgets import DISABLED_ROW_COLOR
        from noveltrans.gui.widgets import TranslateChapterTableModel as M

        model = self._model(qapp)
        assert self._cell(model, 2, M.ORIG_CHARS_COLUMN,
                          Qt.ItemDataRole.ForegroundRole) == DISABLED_ROW_COLOR

    def test_retained_translation_raw_does_not_change_the_count(self, qapp):
        from noveltrans.gui.widgets import TranslateChapterTableModel as M

        model = self._model(qapp)
        chapter = model.chapter_at(1)
        chapter.translated_raw = "a much longer discarded draft " * 10
        assert self._cell(model, 1, M.TRANS_CHARS_COLUMN, Qt.ItemDataRole.DisplayRole) == "8"

    def test_update_chapter_refreshes_the_new_columns(self, qapp):
        from noveltrans.gui.widgets import TranslateChapterTableModel as M

        model = self._model(qapp)
        seen = []
        model.dataChanged.connect(lambda tl, br, roles=None: seen.append(br.column()))
        model.update_chapter(Chapter(index=1, title="第2章", url="u", content="你好世界!!",
                                     translated="xin chào bạn", translated_title="Chương 2"))
        assert self._cell(model, 1, M.ORIG_CHARS_COLUMN, Qt.ItemDataRole.DisplayRole) == "6"
        assert max(seen) == M.TRANS_CHARS_COLUMN

    def test_scrape_tab_model_is_unchanged(self, qapp):
        from noveltrans.gui.widgets import ChapterTableModel

        assert ChapterTableModel().columnCount() == 9
