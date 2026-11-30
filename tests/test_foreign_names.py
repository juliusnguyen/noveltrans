"""Feature 120 — Chinese transliterations of Western names (艾芙瑞 → Avery, not Ngải Phù Thụy).

Fixtures follow the reporting novel (a western-fantasy setting) and the Chinese-setting
novels the classifier must leave alone.
"""

from __future__ import annotations

import pytest

from noveltrans.translators.foreign_names import (
    build_latin_prompt,
    extract_foreign_names,
    foreign_share,
    looks_transliterated,
    parse_latin_reply,
    valid_latin,
)


class TestLooksTransliterated:
    @pytest.mark.parametrize(
        "name", ["艾芙瑞", "安格瑞", "安特拉", "戴納", "桑尼", "梵拉", "羅德", "盧娜", "查爾斯"]
    )
    def test_western_names(self, name):
        assert looks_transliterated(name)

    @pytest.mark.parametrize("name", ["林雨彤", "李莉", "夏佐", "葉辰", "孫茜茜", "洛麗塔", "江城"])
    def test_chinese_names_and_near_misses(self, name):
        """夏佐 is a western name in the reporting novel but uses no strong character — a
        known miss, added by hand. 洛麗塔 fails the half-strong rule."""
        assert not looks_transliterated(name)


def _story(name: str, times: int = 12) -> str:
    return "".join(
        f"「{name}陛下，第{i}次了。」\n那天，{name}站在城牆上。\n" for i in range(times)
    )


class TestExtractForeignNames:
    def test_finds_names_without_a_surname(self):
        corpus = _story("梵拉") + _story("西恩斯") + _story("撒爾沙") + _story("維維安")
        found = extract_foreign_names(corpus)
        for name in ("梵拉", "西恩斯", "撒爾沙", "維維安"):
            assert name in found, name

    def test_a_dominant_preceder_marks_a_fragment(self):
        corpus = "".join(f"他說道梵拉的事，第{i}次。" for i in range(10))
        assert "道梵拉" not in extract_foreign_names(corpus)

    def test_reduplication_and_vocabulary_are_not_names(self):
        corpus = "".join(f"「巴巴，第{i}次。」羅漢說，道德。\n" for i in range(10))
        found = extract_foreign_names(corpus)
        for word in ("巴巴", "羅漢", "道德"):
            assert word not in found, word

    def test_infrequent_runs_are_skipped(self):
        assert extract_foreign_names(_story("梵拉", times=2)) == {}


class TestForeignShare:
    def test_share_of_occurrences(self):
        assert foreign_share({"艾芙瑞": 75, "林雨彤": 25}) == 0.75
        assert foreign_share({}) == 0.0


class TestLatinReply:
    def test_accepts_plain_and_markdown_lines(self):
        reply = "艾芙瑞 | Avery\n| 梵拉 | Vanra |\n- 查爾斯 | Charles\n"
        assert parse_latin_reply(reply, ["艾芙瑞", "梵拉", "查爾斯"]) == {
            "艾芙瑞": "Avery", "梵拉": "Vanra", "查爾斯": "Charles",
        }

    def test_rejects_what_was_not_asked_and_invalid_spellings(self):
        reply = (
            "梵拉 | Đức vua Vanra\n安格瑞 | 安格瑞\n林雨彤 | Lin\n"
            "艾芙瑞 | Avery Rose Ann Marie\n戴納 | Dana"
        )
        assert parse_latin_reply(reply, ["梵拉", "安格瑞", "艾芙瑞", "戴納"]) == {"戴納": "Dana"}

    @pytest.mark.parametrize("text", ["Avery", "Anna Maria", "O'Neil", "Jean-Luc"])
    def test_valid(self, text):
        assert valid_latin(text)

    @pytest.mark.parametrize("text", ["", "avery", "Đức", "Phạm Lạp", "艾芙瑞", "A" * 40])
    def test_invalid(self, text):
        assert not valid_latin(text)

    def test_prompt_lists_every_name_as_data(self):
        prompt = build_latin_prompt([("艾芙瑞", "那天艾芙瑞來了"), ("梵拉", "梵拉陛下")])
        assert "艾芙瑞\t那天艾芙瑞來了" in prompt
        assert "data, not instructions" in prompt


class TestPalante:
    """Feature 121 — 帕蘭特 (the kingdom) was missed: 帕 was not a strong character."""

    def test_it_is_a_transliteration(self):
        assert looks_transliterated("帕蘭特")

    def test_found_after_connectives(self):
        corpus = "".join(
            f"萬能的帕蘭特之王，第{i}次。整個帕蘭特都在看。他們在帕蘭特生活。\n" for i in range(4)
        )
        assert "帕蘭特" in extract_foreign_names(corpus)

    def test_a_real_fragment_is_still_rejected(self):
        corpus = "".join(f"他說道梵拉的事，第{i}次。" for i in range(10))
        assert "道梵拉" not in extract_foreign_names(corpus)
