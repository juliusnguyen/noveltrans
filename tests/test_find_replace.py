"""Tests for the pure find-and-replace core — no GUI, no storage."""

from __future__ import annotations

import pytest

from noveltrans.find_replace import (
    ALL_FIELDS,
    FIELD_CONTENT,
    FIELD_TITLE,
    FIELD_TRANSLATED,
    FIELD_TRANSLATED_TITLE,
    MatchWalk,
    apply_to_text,
    chapter_count,
    find_next,
    rebase,
    scan,
    total_matches,
)
from noveltrans.models import Chapter


def _chapter(index: int, **fields) -> Chapter:
    return Chapter(index=index, title=fields.pop("title", f"Chương {index + 1}"),
                   url=f"https://x/{index}", **fields)


class TestApplyToText:
    def test_basic_replace_and_count(self):
        assert apply_to_text("a cat and a cat", "cat", "dog", False) == ("a dog and a dog", 2)

    def test_no_match_leaves_text_untouched(self):
        assert apply_to_text("hello", "xyz", "q", False) == ("hello", 0)

    def test_empty_search_is_a_noop(self):
        # Replacing "nothing" is meaningless — must not explode or match between chars.
        assert apply_to_text("hello", "", "X", False) == ("hello", 0)

    def test_case_insensitive_by_default(self):
        assert apply_to_text("Bob and BOB and bob", "bob", "Ann", False) == (
            "Ann and Ann and Ann",
            3,
        )

    def test_case_sensitive_matches_exact_case_only(self):
        assert apply_to_text("Bob and BOB and bob", "bob", "Ann", True) == (
            "Bob and BOB and Ann",
            1,
        )

    def test_replacement_containing_search_does_not_loop(self):
        # "cat" -> "cats" must replace once per match, not re-scan the inserted text.
        assert apply_to_text("cat", "cat", "cats", False) == ("cats", 1)

    def test_backreference_syntax_is_inserted_literally(self):
        # The lambda replacer is the whole point: a bare-string re.sub would read
        # \g<0> / \1 as group references (and raise on a nonexistent group).
        assert apply_to_text("x", "x", r"\g<0>", True) == (r"\g<0>", 1)
        assert apply_to_text("x", "x", r"a\1b", True) == (r"a\1b", 1)

    def test_backslashes_survive(self):
        assert apply_to_text("path", "path", r"C:\temp", True) == (r"C:\temp", 1)


class TestScan:
    def test_returns_only_chapters_with_matches_in_order(self):
        chapters = [
            _chapter(0, translated="Lâm Phong đến"),
            _chapter(1, translated="không có ai"),
            _chapter(2, translated="Lâm Phong lại đến"),
        ]
        matches = scan(chapters, "Lâm Phong", "Diệp Vân", [FIELD_TRANSLATED], case_sensitive=False)
        assert [m.index for m in matches] == [0, 2]  # ch.1 (no match) excluded
        assert matches[1].count == 1
        assert matches[1].changes[0].new == "Diệp Vân lại đến"

    def test_sums_counts_across_selected_fields(self):
        ch = _chapter(0, title="Lâm Phong", translated_title="Lâm Phong dịch",
                      content="Lâm Phong", translated="Lâm Phong Lâm Phong")
        matches = scan(
            [ch], "Lâm Phong", "X",
            [FIELD_TITLE, FIELD_CONTENT, FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE],
            case_sensitive=False,
        )
        assert len(matches) == 1
        # 1 (title) + 1 (content) + 2 (translated) + 1 (translated_title) = 5
        assert matches[0].count == 5
        assert {c.field for c in matches[0].changes} == {
            FIELD_TITLE, FIELD_CONTENT, FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE
        }

    def test_field_selection_excludes_unselected_columns(self):
        ch = _chapter(0, content="Lâm Phong", translated="Lâm Phong")
        # Only scan the translated body — the identical hit in `content` must be ignored.
        matches = scan([ch], "Lâm Phong", "X", [FIELD_TRANSLATED], case_sensitive=False)
        assert matches[0].count == 1
        assert [c.field for c in matches[0].changes] == [FIELD_TRANSLATED]

    def test_empty_search_or_no_fields_returns_nothing(self):
        ch = _chapter(0, translated="Lâm Phong")
        assert scan([ch], "", "X", [FIELD_TRANSLATED], case_sensitive=False) == []
        assert scan([ch], "Lâm Phong", "X", [], case_sensitive=False) == []

    def test_label_omits_a_blank_title(self):
        ch = _chapter(0, title="", translated="Lâm Phong")
        matches = scan([ch], "Lâm Phong", "X", [FIELD_TRANSLATED], case_sensitive=False)
        assert matches[0].label == "Chương 1"  # no trailing " — "

    def test_helpers(self):
        chapters = [
            _chapter(0, translated="a a a"),
            _chapter(1, translated="a"),
            _chapter(2, translated="none"),
        ]
        matches = scan(chapters, "a", "b", [FIELD_TRANSLATED], case_sensitive=True)
        assert total_matches(matches) == 4
        assert chapter_count(matches) == 2


class _Text:
    """Chapter text a walk reads and writes, standing in for the project."""

    def __init__(self, chapters):
        self.chapters = {c.index: c for c in chapters}
        self.writes = 0

    def read(self, index, field):
        chapter = self.chapters.get(index)
        return None if chapter is None else getattr(chapter, field)

    def write(self, index, field, text):
        self.writes += 1
        setattr(self.chapters[index], field, text)

    def walk(self, search, replacement, *, case_sensitive=False):
        matches = scan(
            self.chapters.values(), search, replacement, ALL_FIELDS, case_sensitive=case_sensitive
        )
        return MatchWalk(
            matches, search, replacement,
            case_sensitive=case_sensitive, read=self.read, write=self.write,
        )


class TestRebase:
    def test_unchanged(self):
        assert rebase("abcdef", "abcdef", 2, 4) == (2, True)

    def test_edit_before_shifts(self):
        assert rebase("abcdef", "XXabcdef", 2, 4) == (4, True)

    def test_edit_after_leaves_it(self):
        assert rebase("abcdef", "abcdefXX", 2, 4) == (2, True)

    def test_edit_touching_the_span(self):
        assert rebase("abcdef", "abXdef", 2, 4) == (2, False)

    def test_empty_span_after_a_deletion(self):
        assert rebase("abcdef", "Xabcdef", 3, 3) == (4, True)


class TestMatchWalk:
    @pytest.mark.parametrize(
        ("text", "search", "replacement"),
        [
            ("Phong, phong và PHONG", "phong", "Vân"),
            ("Phong gặp Phong", "Phong", "Lâm Phong"),  # must not find its own output
            ("aaaaa", "aa", "a"),
            ("một hai một", "một", ""),
        ],
    )
    def test_replacing_everything_equals_the_bulk_result(self, text, search, replacement):
        store = _Text([_chapter(0, translated=text)])
        walk = store.walk(search, replacement)
        while walk.current:
            assert walk.replace()
        assert store.read(0, "translated") == apply_to_text(text, search, replacement, False)[0]

    def test_mixed_decisions_across_fields_and_chapters_in_reading_order(self):
        store = _Text([
            _chapter(0, translated_title="X0", translated="X1 X2"),
            _chapter(3, translated="X3", content="X4"),
        ])
        walk = store.walk("X", "Y")
        seen = []
        while walk.current:
            hit = walk.current
            seen.append((hit.index, hit.field, hit.start))
            (walk.replace if len(seen) % 2 else walk.skip)()
        assert seen == [
            (0, "translated_title", 0), (0, "translated", 0), (0, "translated", 3),
            (3, "translated", 0), (3, "content", 0),
        ]
        assert store.read(0, "translated_title") == "Y0"
        assert store.read(0, "translated") == "X1 Y2"
        assert (store.read(3, "translated"), store.read(3, "content")) == ("X3", "Y4")
        assert (walk.replaced, walk.skipped) == (3, 2)

    @pytest.mark.parametrize("replacement", ["Vân", "", "Lâm Phong"])
    def test_back_undoes_every_step_with_the_original_case(self, replacement):
        store = _Text([_chapter(0, translated="Phong PHONG phong")])
        walk = store.walk("phong", replacement)
        walk.replace(), walk.skip(), walk.replace()
        assert walk.current is None
        for _ in range(3):
            assert walk.back()
        assert store.read(0, "translated") == "Phong PHONG phong"
        assert walk.current.start == 0
        assert (walk.replaced, walk.skipped, walk.can_go_back) == (0, 0, False)

    def test_an_edited_match_is_not_written(self):
        store = _Text([_chapter(0, translated="Phong rồi Phong")])
        walk = store.walk("Phong", "Vân")
        store.chapters[0].translated = "Phượng rồi Phong"
        assert not walk.replace()
        assert store.writes == 0
        assert walk.current.start == 11  # moved to the surviving match

    def test_an_edit_elsewhere_is_kept(self):
        store = _Text([_chapter(0, translated="Phong rồi Phong")])
        walk = store.walk("Phong", "Vân")
        store.chapters[0].translated = "Và Phong rồi Phong"
        assert walk.replace()
        assert store.read(0, "translated") == "Và Vân rồi Phong"
        store.chapters[0].translated += " nữa"
        assert walk.back()
        assert store.read(0, "translated") == "Và Phong rồi Phong nữa"

    def test_back_refuses_when_the_replacement_was_edited(self):
        store = _Text([_chapter(0, translated="Phong đến")])
        walk = store.walk("Phong", "Vân")
        walk.replace()
        store.chapters[0].translated = "Vũ đến"
        assert not walk.back()
        assert store.read(0, "translated") == "Vũ đến"
        assert walk.replaced == 1

    def test_a_deleted_chapter_is_passed_over(self):
        store = _Text([_chapter(0, translated="Phong"), _chapter(1, translated="Phong")])
        walk = store.walk("Phong", "Vân")
        del store.chapters[0]
        assert not walk.replace()
        assert walk.current.index == 1

    def test_case_flag_with_vietnamese_letters(self):
        assert find_next("Đao", "đ", 0, case_sensitive=False) == (0, 1)
        assert find_next("Đao", "đ", 0, case_sensitive=True) is None
