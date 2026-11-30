"""Feature 121 — place / sect / item proper nouns (羽神宗, 凝魂丹, 立政殿).

Only the "Tier A" suffix classes are detected; they measured 95.6% genuine over a 21-novel
library. Fixtures mimic the contexts those names appeared in.
"""

from __future__ import annotations

import pytest

from noveltrans.translators.terms import (
    KIND_ITEM,
    KIND_ORG,
    KIND_PLACE,
    extract_terms,
    parse_terms_reply,
    term_kind,
    term_reading,
)


def _varied(term: str, times: int = 8) -> str:
    """`term` in varied company, as a real name appears."""
    before = "他來到", "眾人望着", "據說", "那一夜", "傳聞中", "我們離開", "沒有人知道", "遠處"
    after = "，風很大。", "裏一片寂靜。", "的人都來了。", "，那是三年前。", "之中。", "外面。", "，無人回應。", "。"
    return "".join(f"{before[i % 8]}{term}{after[(i * 3) % 8]}\n" for i in range(times))


class TestKept:
    @pytest.mark.parametrize(
        "term",
        ["羽神宗", "天音神宗", "凝魂丹", "九轉冰凰訣", "立政殿", "縹緲峰", "苍云剑宗",
         "青雲宗", "萬劍宗", "太虛訣"],
    )
    def test_genuine_names(self, term):
        assert term in extract_terms(_varied(term))


class TestRejected:
    def test_right_edge_of_a_longer_name(self):
        # 苍云剑 is only ever the start of 苍云剑宗
        assert "苍云剑" not in extract_terms(_varied("苍云剑宗"))

    def test_a_title_is_not_a_hall(self):
        corpus = "".join(f"「公主殿下，第{i}次了。」\n" for i in range(8))
        assert "公主殿" not in extract_terms(corpus)

    def test_a_doubled_suffix(self):
        corpus = "".join(f"羽神宗宗主說，第{i}次。眾人見過羽神宗的弟子。\n" for i in range(8))
        assert "羽神宗宗" not in extract_terms(corpus)

    @pytest.mark.parametrize("phrase", ["越階煉丹", "登上巔峰"])
    def test_a_phrase_ending_in_a_word(self, phrase):
        assert phrase not in extract_terms(_varied(phrase))

    @pytest.mark.parametrize("phrase", ["教室門", "父親教", "天元城"])
    def test_suffixes_outside_tier_a(self, phrase):
        assert phrase not in extract_terms(_varied(phrase))

    def test_a_phrase_containing_a_person(self):
        assert "看宋城" not in extract_terms(_varied("看宋城"), persons=["宋城"])

    def test_an_undetected_person(self):
        corpus = "".join(f"蘇衛國說道，第{i}次。蘇衛國笑了。\n" for i in range(5))
        assert "蘇衛國" not in extract_terms(corpus)

    def test_the_six_great_sects(self):
        assert "六大神宗" not in extract_terms(_varied("六大神宗"))

    def test_a_longer_term_around_a_more_frequent_one(self):
        corpus = _varied("九陰訣", 24) + _varied("修鍊九陰訣", 8)
        found = extract_terms(corpus)
        assert "九陰訣" in found
        assert "修鍊九陰訣" not in found

    def test_infrequent(self):
        assert extract_terms(_varied("羽神宗", times=3)) == {}


class TestKindAndReading:
    @pytest.mark.parametrize(
        "term, kind",
        [("羽神宗", KIND_ORG), ("天行盟", KIND_ORG), ("凝魂丹", KIND_ITEM), ("太虛訣", KIND_ITEM),
         ("黑炎劍", KIND_ITEM), ("立政殿", KIND_PLACE), ("聖祖山脈", KIND_PLACE),
         ("苍云剑宗", KIND_ORG)],
    )
    def test_kind(self, term, kind):
        assert term_kind(term) == kind

    def test_reading_is_plain_han_viet(self):
        assert term_reading("青雲宗") == "Thanh Vân Tông"


class TestTermsReply:
    AUTO = {"無相神宗": "Vô Tương Thần Tông", "大乾國": "Đại Kiền Quốc", "大神宗": "Đại Thần Tông"}

    def test_corrections_are_accepted(self):
        reply = "無相神宗 | Vô Tướng Thần Tông\n大乾國 | Đại Càn Quốc"
        renderings, rejected = parse_terms_reply(reply, list(self.AUTO), self.AUTO, western=False)
        assert renderings == {"無相神宗": "Vô Tướng Thần Tông", "大乾國": "Đại Càn Quốc"}
        assert rejected == set()

    def test_a_translation_is_refused_in_a_chinese_novel(self):
        reply = "無相神宗 | Tông môn Vô Tướng\n大乾國 | Nước Đại Càn Hùng Mạnh"
        renderings, _ = parse_terms_reply(reply, list(self.AUTO), self.AUTO, western=False)
        assert renderings == {}

    def test_a_dash_rejects(self):
        _, rejected = parse_terms_reply("大神宗 | -", list(self.AUTO), self.AUTO, western=False)
        assert rejected == {"大神宗"}

    def test_a_western_novel_accepts_a_vietnamese_name(self):
        renderings, _ = parse_terms_reply(
            "執政宮 | Cung Chấp chính", ["執政宮"], {}, western=True
        )
        assert renderings == {"執政宮": "Cung Chấp chính"}

    def test_names_not_asked_are_ignored(self):
        renderings, _ = parse_terms_reply("羽神宗 | Vũ Thần Tông", ["大神宗"], {}, western=False)
        assert renderings == {}
