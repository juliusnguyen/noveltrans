"""Which chapters of a re-read EPUB count as new (feature 146)."""

from __future__ import annotations

import pytest

from noveltrans.epub_import import EpubBook, EpubChapter
from noveltrans.epub_update import (
    KIND_CHANGED,
    KIND_KNOWN,
    KIND_NEW,
    KIND_SKIPPED,
    KIND_UNSURE,
    STATE_GONE,
    STATE_IMPORTED,
    STATE_SKIPPED,
    EpubEntry,
    EpubRecord,
    import_entries,
    plan_update,
    similarity,
    text_hash,
    title_key,
)


def _book(*chapters, title="书", file_hash="cd" * 32) -> EpubBook:
    built = [
        EpubChapter(t, x, selected=bool(x), note="" if x else "không có chữ") for t, x in chapters
    ]
    return EpubBook(title, "", "", "zh", file_hash, built)


def _numbered(n, start=1):
    return [(f"第{i}章", f"正文{i}") for i in range(start, start + n)]


def _record(book, chosen=None, *, legacy=False, rows=None, entries=None) -> EpubRecord:
    if chosen is None:
        chosen = [i for i, c in enumerate(book.chapters) if c.selected]
    if rows is None:
        rows = [(book.chapters[i].title, book.chapters[i].text) for i in chosen]
    return EpubRecord(
        entries=tuple(import_entries(book, chosen) if entries is None else entries),
        legacy=legacy,
        file_hashes=frozenset({"ab" * 16}),
        path="",
        book_titles=frozenset({title_key(book.title)}),
        rows=tuple((i, title_key(t), text_hash(x)) for i, (t, x) in enumerate(rows)),
    )


def _legacy(*rows, file_hash="ab" * 32) -> EpubRecord:
    entries = [EpubEntry(title_key(t), text_hash(x)) for t, x in rows]
    return _record(_book(), rows=rows, entries=entries, legacy=True)


def _kinds(plan):
    return [item.kind for item in plan.items]


def _checked(plan):
    return [item.chapter.title for item in plan.items if item.checked]


def test_chapters_added_at_the_end_are_ticked():
    plan = plan_update(_record(_book(*_numbered(3))), _book(*_numbered(5)))
    assert _kinds(plan) == [KIND_KNOWN] * 3 + [KIND_NEW] * 2
    assert _checked(plan) == ["第4章", "第5章"]
    assert plan.same_book


def test_the_same_file_has_nothing_new():
    book = _book(("封面", ""), *_numbered(3))
    plan = plan_update(_record(book), book)
    assert _checked(plan) == [] and plan.count(KIND_NEW, KIND_UNSURE) == 0


def test_a_shorter_file_marks_the_missing_chapters_gone_and_knows_them_again():
    full = _book(*_numbered(4))
    plan = plan_update(_record(full), _book(*_numbered(2)))
    assert plan.count(KIND_NEW, KIND_UNSURE) == 0
    entries = plan.entries([])
    assert [e.state for e in entries] == [STATE_IMPORTED] * 2 + [STATE_GONE] * 2
    again = plan_update(_record(full, entries=entries), _book(*_numbered(5)))
    assert _checked(again) == ["第5章"]


def test_a_chapter_filling_a_gap_is_offered_but_not_ticked():
    old = _book(*_numbered(2), *_numbered(2, start=4))
    plan = plan_update(_record(old), _book(*_numbered(5)))
    assert _kinds(plan) == [KIND_KNOWN, KIND_KNOWN, KIND_NEW, KIND_KNOWN, KIND_KNOWN]
    assert _checked(plan) == [] and "giữa" in plan.items[2].note


def test_another_book_with_the_same_chapter_names_is_not_a_match():
    other = _book(*[(t, x + "异") for t, x in _numbered(6)], title="别的书")
    record = _record(_book(*_numbered(3)))
    assert similarity(record, other) == 0
    plan = plan_update(record, other)
    assert not plan.same_book and _checked(plan) == []


def test_same_title_and_chapter_names_survive_every_text_being_edited():
    revised = _book(*[(t, x + "改") for t, x in _numbered(4)])
    plan = plan_update(_record(_book(*_numbered(3))), revised)
    assert plan.same_book
    assert _kinds(plan) == [KIND_CHANGED] * 3 + [KIND_NEW]
    assert _checked(plan) == ["第4章"]


def test_retitled_and_respaced_chapters_are_still_known():
    old = _record(_book(("第1章", "甲 乙"), ("第2章", "丙")))
    plan = plan_update(old, _book(("Chương 1", "甲\n\n乙"), ("第 2 章", "丙"), ("第3章", "丁")))
    assert _kinds(plan) == [KIND_KNOWN, KIND_KNOWN, KIND_NEW]


def test_titles_repeating_in_each_volume():
    old = [("第1章", "卷一"), ("第1章", "卷二")]
    plan = plan_update(_record(_book(*old)), _book(*old, ("第1章", "卷三")))
    assert _checked(plan) == ["第1章"] and plan.items[2].checked


def test_a_chapter_rewritten_under_a_new_name_is_unsure():
    old = _numbered(3)
    plan = plan_update(_record(_book(*old)), _book(old[0], ("新名", "新文"), old[2], ("第4章", "丁")))
    assert _kinds(plan) == [KIND_KNOWN, KIND_UNSURE, KIND_KNOWN, KIND_NEW]
    assert _checked(plan) == ["第4章"]


def test_a_dropped_page_the_user_never_wanted_does_not_cast_doubt():
    old = _book(*_numbered(2), ("未完待续", "请等待"))
    plan = plan_update(_record(old, [0, 1]), _book(*_numbered(4)))
    assert _checked(plan) == ["第3章", "第4章"]


def test_unticked_entries_stay_skipped_unless_they_were_empty():
    old = _book(*_numbered(1), ("通知", "请假"), ("第2章", ""))
    plan = plan_update(_record(old, [0]), _book(*_numbered(1), ("通知", "请假"), ("第2章", "来了")))
    assert _kinds(plan) == [KIND_KNOWN, KIND_SKIPPED, KIND_NEW]
    assert _checked(plan) == ["第2章"]


def test_what_was_left_unticked_is_not_offered_as_new_next_time():
    new = _book(*_numbered(4))
    plan = plan_update(_record(_book(*_numbered(2))), new)
    entries = plan.entries([2])
    assert [e.state for e in entries] == [STATE_IMPORTED] * 3 + [STATE_SKIPPED]
    again = plan_update(_record(new, entries=entries), new)
    assert _kinds(again) == [KIND_KNOWN] * 3 + [KIND_SKIPPED]


@pytest.mark.parametrize("own", [("第3章", "自己写"), ("别名", "正文3")])
def test_a_chapter_the_user_already_added_by_hand_is_not_ticked(own):
    book = _book(*_numbered(2))
    plan = plan_update(_record(book, rows=[*_numbered(2), own]), _book(*_numbered(3)))
    assert plan.items[2].kind == KIND_NEW and not plan.items[2].checked
    assert "trùng" in plan.items[2].note


class TestLegacyNovel:
    """Imported before the record existed: only the chapter rows to go by."""

    def test_only_what_follows_the_last_known_chapter_is_ticked(self):
        rows = [_numbered(1)[0], *_numbered(2, start=3)]  # chapter 2 was deleted
        plan = plan_update(_legacy(*rows), _book(("封面", ""), *_numbered(5)))
        assert _kinds(plan) == [
            KIND_SKIPPED, KIND_KNOWN, KIND_UNSURE, KIND_KNOWN, KIND_KNOWN, KIND_NEW,
        ]
        assert _checked(plan) == ["第5章"]

    def test_an_edited_or_renamed_chapter_is_recognised(self):
        rows = [("第1章", "sửa tay"), ("Tên mới", "正文2")]
        plan = plan_update(_legacy(*rows), _book(*_numbered(3)))
        assert _kinds(plan) == [KIND_CHANGED, KIND_KNOWN, KIND_NEW]

    def test_a_chapter_both_renamed_and_edited_is_found_by_its_first_name(self):
        entries = [EpubEntry("tênmới", text_hash("khác"), alt_title_key="第1章")]
        record = _record(_book(), rows=[("Tên mới", "khác")], entries=entries, legacy=True)
        assert _kinds(plan_update(record, _book(*_numbered(1)))) == [KIND_CHANGED]

    def test_the_original_file_holds_nothing_new(self):
        plan = plan_update(
            _legacy(*_numbered(2)), _book(*_numbered(3), file_hash="ab" * 32)
        )
        assert _kinds(plan) == [KIND_KNOWN, KIND_KNOWN, KIND_SKIPPED]
