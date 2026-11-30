"""Feature 072 — the per-novel character-name list. Pure: no Qt, no sqlite, no network.

The headline is `merge_detected`. A user who corrects a reading is making the one judgement
the machine cannot make for them, so a later re-detect must never quietly undo it — that
would destroy the only thing this file exists to provide.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from noveltrans.name_glossary import (
    ORIGIN_AUTO,
    ORIGIN_MANUAL,
    NameEntry,
    applied_glossary,
    merge_detected,
    names_path,
    confirmed_glossary,
    machine_reading,
    read_names,
    rederive,
    set_latin,
    set_terms,
    stored_detector_version,
    stored_latin_mode,
    write_names,
)


def _by_source(entries):
    return {e.source: e for e in entries}


class TestStorage:
    def test_the_file_sits_at_the_project_root(self, tmp_path):
        assert names_path(tmp_path) == tmp_path / "names.json"

    def test_a_project_with_no_file_reads_as_empty(self, tmp_path):
        assert read_names(tmp_path) == []

    def test_every_field_round_trips(self, tmp_path):
        entry = NameEntry(
            source="夏檸七", reading="Hạ Ninh Thất", auto="Hạ Nịnh Thất",
            edited=True, enabled=False, count=812, origin=ORIGIN_MANUAL,
        )
        write_names(tmp_path, [entry], chapters_scanned=195)
        assert read_names(tmp_path) == [entry]

    @pytest.mark.parametrize(
        "raw", ["", "not json", "[1,2]", "null", '{"names": 3}', '{"names": [1, "x"]}']
    )
    def test_unreadable_content_degrades_to_empty(self, tmp_path, raw):
        """A hand-edited or truncated file must not fail a translate run."""
        names_path(tmp_path).write_text(raw, encoding="utf-8")
        assert read_names(tmp_path) == []

    def test_the_detector_version_round_trips(self, tmp_path):
        write_names(tmp_path, [NameEntry(source="江城", reading="Giang Thành")],
                    detector_version=2)
        assert stored_detector_version(tmp_path) == 2

    def test_a_save_without_a_version_keeps_the_stored_one(self, tmp_path):
        write_names(tmp_path, [NameEntry(source="江城", reading="Giang Thành")],
                    detector_version=2)
        write_names(tmp_path, [NameEntry(source="江城", reading="Giang Thanh")])
        assert stored_detector_version(tmp_path) == 2

    def test_an_old_file_reads_as_version_zero(self, tmp_path):
        assert stored_detector_version(tmp_path) == 0
        names_path(tmp_path).write_text(
            json.dumps({"version": 1, "names": []}), encoding="utf-8"
        )
        assert stored_detector_version(tmp_path) == 0

    def test_no_temp_file_is_left_behind(self, tmp_path):
        write_names(tmp_path, [NameEntry(source="江城", reading="Giang Thành")])
        assert list(tmp_path.glob("*.tmp")) == []

    def test_duplicate_sources_are_collapsed(self, tmp_path):
        names_path(tmp_path).write_text(
            json.dumps({"names": [
                {"source": "江城", "reading": "A"}, {"source": "江城", "reading": "B"},
            ]}),
            encoding="utf-8",
        )
        assert [e.reading for e in read_names(tmp_path)] == ["A"]


class TestMergeRule:
    """A detection never changes an edited reading, and never removes an entry."""

    def test_a_user_edited_reading_survives_a_redetect(self):
        stored = [NameEntry(source="夏檸七", reading="Hạ Ninh Thất",
                            auto="Hạ Nịnh Thất", edited=True, count=100)]
        merged = _by_source(merge_detected(stored, [("夏檸七", "Hạ Nịnh Thất", 812)]))

        assert merged["夏檸七"].reading == "Hạ Ninh Thất", "the user's correction was undone"
        assert merged["夏檸七"].auto == "Hạ Nịnh Thất", "but the machine's answer is refreshed"
        assert merged["夏檸七"].count == 812

    def test_an_unedited_reading_does_follow_the_detector(self):
        """An entry nobody touched should still track a better table later."""
        stored = [NameEntry(source="江城", reading="Giang Thanh", auto="Giang Thanh")]
        merged = _by_source(merge_detected(stored, [("江城", "Giang Thành", 40)]))
        assert merged["江城"].reading == "Giang Thành"

    def test_a_manual_entry_the_detector_cannot_see_is_kept(self):
        """The escape hatch: the detector needs 5+ occurrences and a known surname, so a
        hand-typed name must not vanish the next time it runs."""
        stored = [NameEntry(source="秦九霄", reading="Tần Cửu Tiêu",
                            origin=ORIGIN_MANUAL, count=7)]
        merged = _by_source(merge_detected(stored, [("江城", "Giang Thành", 40)]))

        assert "秦九霄" in merged
        assert merged["秦九霄"].reading == "Tần Cửu Tiêu"
        assert merged["秦九霄"].count == 0, "no longer counted, but not removed"
        assert merged["秦九霄"].enabled is True

    def test_an_unedited_auto_entry_the_detector_no_longer_finds_is_disabled(self):
        """Feature 118: 于一 (from 集…于一身) was the detector's claim; once the detector
        withdraws it, it must stop being substituted as "Vu Nhất" — kept, but off."""
        stored = [NameEntry(source="于一", reading="Vu Nhất", auto="Vu Nhất", count=6)]
        merged = _by_source(merge_detected(stored, [("江城", "Giang Thành", 40)]))

        assert "于一" in merged, "never removed"
        assert merged["于一"].count == 0
        assert merged["于一"].enabled is False

    def test_a_name_that_only_changed_length_is_not_switched_off(self):
        """Measured on a real novel: 顧墨染 stored, the detector now returns 顧墨. Turning
        顧墨染 off would let 顧墨 cut it in half — "Cố Mặc染"."""
        stored = [
            NameEntry(source="顧墨染", reading="Cố Mặc Nhiễm", auto="Cố Mặc Nhiễm", count=59),
            NameEntry(source="江景", reading="Giang Cảnh", auto="Giang Cảnh", count=1342),
        ]
        merged = _by_source(merge_detected(
            stored, [("顧墨", "Cố Mặc", 3074), ("江景承", "Giang Cảnh Thừa", 1336)]
        ))
        assert merged["顧墨染"].enabled is True
        assert merged["江景"].enabled is True

    def test_an_edited_auto_entry_the_detector_no_longer_finds_stays_on(self):
        stored = [NameEntry(source="于谦", reading="Vu Khiêm", auto="Vu Khiêm",
                            edited=True, count=6)]
        merged = _by_source(merge_detected(stored, []))
        assert merged["于谦"].enabled is True
        assert merged["于谦"].reading == "Vu Khiêm"

    def test_a_disabled_entry_stays_disabled_through_a_redetect(self):
        """Otherwise a false positive would come straight back on the next scan."""
        stored = [NameEntry(source="江城", reading="Giang Thành", enabled=False)]
        merged = _by_source(merge_detected(stored, [("江城", "Giang Thành", 40)]))
        assert merged["江城"].enabled is False

    def test_a_new_name_is_appended_enabled(self):
        merged = _by_source(merge_detected([], [("江城", "Giang Thành", 40)]))
        assert merged["江城"].enabled is True
        assert merged["江城"].origin == ORIGIN_AUTO
        assert merged["江城"].edited is False

    def test_a_name_with_no_reading_is_appended_disabled(self):
        """`to_hanviet` drops a name whole when one character has no entry. It is shown
        so it can be filled in, but it must not be substituted as an empty string."""
        merged = _by_source(merge_detected([], [("江婳", "", 41)]))
        assert merged["江婳"].reading == ""
        assert merged["江婳"].enabled is False


class TestAppliedGlossary:
    def test_disabled_entries_are_not_substituted(self):
        entries = [NameEntry(source="江城", reading="Giang Thành", enabled=False)]
        assert applied_glossary(entries) == {}

    def test_an_empty_reading_is_never_substituted(self):
        """`apply_glossary` is a blind str.replace — an empty replacement would DELETE
        every occurrence of the name from the source text."""
        entries = [NameEntry(source="江婳", reading="", enabled=True)]
        assert applied_glossary(entries) == {}

    def test_a_reading_still_containing_chinese_is_refused(self):
        """It would defeat the point and confuse the leftover-CJK retry scoring."""
        entries = [NameEntry(source="江城", reading="Giang 城", enabled=True)]
        assert applied_glossary(entries) == {}

    def test_a_good_entry_is_substituted(self):
        entries = [NameEntry(source="江城", reading="Giang Thành", enabled=True)]
        assert applied_glossary(entries) == {"江城": "Giang Thành"}


class TestTheReportedSymptomShape:
    """`Hạ Ninh Thất` came back as something else in one chapter. Three spellings are
    reachable for the same name, and only one of them is the user's."""

    def test_the_table_reading_and_the_users_reading_can_differ(self):
        from noveltrans.translators.names import to_hanviet

        assert to_hanviet("夏寧七") == "Hạ Ninh Thất"
        assert to_hanviet("夏檸七") == "Hạ Nịnh Thất"
        # 宁 is the simplified form of 寧, but the table carries the reading of the
        # unrelated character simplification merged it with.
        assert to_hanviet("夏宁七") == "Hạ Trữ Thất"

    def test_the_user_can_pin_a_reading_the_table_disagrees_with(self):
        """The whole point of the editable list: whatever the table says, the reader of
        that novel gets the final say, and a re-detect leaves it alone."""
        stored = [NameEntry(source="夏宁七", reading="Hạ Ninh Thất",
                            auto="Hạ Trữ Thất", edited=True, count=500)]
        merged = _by_source(merge_detected(stored, [("夏宁七", "Hạ Trữ Thất", 640)]))
        assert merged["夏宁七"].reading == "Hạ Ninh Thất"


class TestConfirmedGlossary:
    """Feature 086 — QC is held to a higher standard of evidence than the substitution."""

    def _entry(self, source, reading, **kw):
        from noveltrans.name_glossary import NameEntry

        return NameEntry(source=source, reading=reading, **kw)

    def test_auto_detected_names_are_excluded(self):
        """Checking against every auto entry flagged 38-94% of chapters per novel in a real
        library: a detected "name" like 武者 can never appear in a translation."""
        from noveltrans.name_glossary import applied_glossary, confirmed_glossary

        entries = [self._entry("武者", "Vũ Giả", auto="Vũ Giả", enabled=True)]
        assert applied_glossary(entries) == {"武者": "Vũ Giả"}  # still substituted
        assert confirmed_glossary(entries) == {}  # but never used to fail a chapter

    def test_an_edited_reading_is_trusted(self):
        from noveltrans.name_glossary import confirmed_glossary

        entries = [self._entry("尹志平", "Doãn Chí Bình", enabled=True, edited=True)]
        assert confirmed_glossary(entries) == {"尹志平": "Doãn Chí Bình"}

    def test_a_hand_added_name_is_trusted(self):
        from noveltrans.name_glossary import ORIGIN_MANUAL, confirmed_glossary

        entries = [self._entry("尹志平", "Doãn Chí Bình", enabled=True, origin=ORIGIN_MANUAL)]
        assert confirmed_glossary(entries) == {"尹志平": "Doãn Chí Bình"}

    def test_a_disabled_name_is_never_checked(self):
        from noveltrans.name_glossary import confirmed_glossary

        entries = [self._entry("尹志平", "Doãn Chí Bình", enabled=False, edited=True)]
        assert confirmed_glossary(entries) == {}


class TestLatinMode:
    """Feature 120 — a transliterated Western name can be written in Latin (Avery)."""

    AVERY = NameEntry(source="艾芙瑞", reading="Ngải Phù Thụy", auto="Ngải Phù Thụy", count=162)

    def test_latin_round_trips_and_old_files_read_empty(self, tmp_path):
        write_names(tmp_path, [NameEntry(source="艾芙瑞", reading="Avery", latin="Avery")])
        assert read_names(tmp_path)[0].latin == "Avery"
        names_path(tmp_path).write_text(
            json.dumps({"names": [{"source": "江城", "reading": "Giang Thành"}]}),
            encoding="utf-8",
        )
        assert read_names(tmp_path)[0].latin == ""
        assert stored_latin_mode(tmp_path) is True, "Latin mode is the default"

    def test_the_mode_is_kept_when_not_given(self, tmp_path):
        write_names(tmp_path, [self.AVERY], latin_mode=False)
        write_names(tmp_path, [self.AVERY])
        assert stored_latin_mode(tmp_path) is False

    def test_machine_reading_follows_the_mode(self):
        entry = replace(self.AVERY, latin="Avery")
        assert machine_reading(entry, True) == "Avery"
        assert machine_reading(entry, False) == "Ngải Phù Thụy"
        # a Chinese name never takes a Latin spelling, even if one was stored
        assert machine_reading(NameEntry(source="林雨彤", reading="x", auto="Lâm Vũ Đồng",
                                         latin="Lin"), True) == "Lâm Vũ Đồng"

    def test_set_latin_moves_unedited_entries_only(self):
        edited = NameEntry(source="安格瑞", reading="Angry", auto="An Cách Thụy", edited=True)
        out = _by_source(set_latin([self.AVERY, edited],
                                   {"艾芙瑞": "Avery", "安格瑞": "Angrie"}, True))
        assert out["艾芙瑞"].reading == "Avery"
        assert out["安格瑞"].reading == "Angry", "a hand edit was overwritten"
        assert out["安格瑞"].latin == "Angrie"

    def test_turning_the_mode_off_restores_han_viet(self):
        entry = replace(self.AVERY, reading="Avery", latin="Avery")
        assert rederive([entry], False)[0].reading == "Ngải Phù Thụy"

    def test_a_redetect_keeps_the_latin_reading(self):
        entry = replace(self.AVERY, reading="Avery", latin="Avery")
        merged = merge_detected([entry], [("艾芙瑞", "Ngải Phù Thụy", 170)], latin_mode=True)
        assert merged[0].reading == "Avery"
        assert merged[0].count == 170

    def test_machine_latin_is_substituted_but_not_used_by_qc(self):
        entry = replace(self.AVERY, reading="Avery", latin="Avery")
        assert applied_glossary([entry]) == {"艾芙瑞": "Avery"}
        assert confirmed_glossary([entry]) == {}


class TestTerms:
    """Feature 121 — places, sects and items in the same list."""

    SECT = NameEntry(source="無相神宗", reading="Vô Tương Thần Tông", auto="Vô Tương Thần Tông",
                     count=59, kind="org")

    def test_kind_and_ai_round_trip_and_old_files_are_people(self, tmp_path):
        write_names(tmp_path, [replace(self.SECT, ai="Vô Tướng Thần Tông")])
        stored = read_names(tmp_path)[0]
        assert (stored.kind, stored.ai) == ("org", "Vô Tướng Thần Tông")
        names_path(tmp_path).write_text(
            json.dumps({"names": [{"source": "江城", "reading": "Giang Thành"}]}),
            encoding="utf-8",
        )
        assert read_names(tmp_path)[0].kind == "person"

    def test_a_redetect_keeps_the_stored_kind(self):
        relabelled = replace(self.SECT, kind="place")
        merged = merge_detected([relabelled], [("無相神宗", "Vô Tương Thần Tông", 60)],
                                kinds={"無相神宗": "org"})
        assert merged[0].kind == "place"

    def test_a_new_term_takes_its_detected_kind(self):
        merged = merge_detected([], [("凝魂丹", "Ngưng Hồn Đan", 71)], kinds={"凝魂丹": "item"})
        assert merged[0].kind == "item" and merged[0].enabled

    def test_a_western_term_with_no_reading_arrives_off_and_the_ai_switches_it_on(self):
        merged = merge_detected([], [("執政宮", "", 12)], kinds={"執政宮": "place"})
        assert merged[0].enabled is False
        on = set_terms(merged, {"執政宮": "Cung Chấp chính"}, set())
        assert on[0].reading == "Cung Chấp chính" and on[0].enabled

    def test_the_ai_correction_and_veto(self):
        junk = NameEntry(source="大神宗", reading="Đại Thần Tông", auto="Đại Thần Tông", kind="org")
        out = _by_source(set_terms([self.SECT, junk], {"無相神宗": "Vô Tướng Thần Tông"}, {"大神宗"}))
        assert out["無相神宗"].reading == "Vô Tướng Thần Tông"
        assert out["大神宗"].enabled is False

    def test_an_edited_term_keeps_its_reading(self):
        edited = replace(self.SECT, reading="Vô Tướng Tông", edited=True)
        out = set_terms([edited], {"無相神宗": "Vô Tướng Thần Tông"}, {"無相神宗"})
        assert out[0].reading == "Vô Tướng Tông" and out[0].enabled

    def test_an_unedited_ai_reading_is_the_machine_proposal(self):
        entry = replace(self.SECT, ai="Vô Tướng Thần Tông", reading="Vô Tướng Thần Tông")
        assert machine_reading(entry, True) == "Vô Tướng Thần Tông"

    def test_qc_and_the_address_table_see_people_only(self):
        from noveltrans.name_glossary import person_readings

        person = NameEntry(source="江城", reading="Giang Thành")
        assert person_readings([person, self.SECT]) == {"江城": "Giang Thành"}
        edited = replace(self.SECT, edited=True, reading="Vô Tướng Thần Tông")
        assert "無相神宗" in confirmed_glossary([edited])
