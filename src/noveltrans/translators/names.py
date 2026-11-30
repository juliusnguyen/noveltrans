"""Hán-Việt name glossary for the Google engine.

Google Translate renders Chinese proper names as pinyin ("Fu Qingci"), while
Vietnamese novel-reading convention is Sino-Vietnamese ("Phó Thanh Từ").
This module detects recurring character names in the *original* Chinese text
(surname + 1-2 chars) and replaces them with their Hán-Việt reading BEFORE
the text is sent to Google, so names come back consistent and correct.

Character readings come from data/hanviet.json (Unihan kVietnamese merged
with the translation-community phienam list, which wins on conflicts).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib import resources

# Common Chinese surnames, simplified + traditional forms.
_SINGLE_SURNAMES = (
    "王李张張刘劉陈陳杨楊黄赵趙吴吳周徐孙孫马馬朱胡郭何高林罗羅郑鄭梁谢謝宋唐许許韩韓冯馮"
    "邓鄧曹彭曾肖田董袁潘于蒋蔣蔡余杜叶葉程苏蘇魏吕呂丁任沈姚卢盧姜崔钟鍾谭譚陆陸汪范範金"
    "石廖贾賈夏韦韋傅方白邹鄒孟熊秦邱江尹薛闫段雷侯龙龍史陶黎贺賀顾顧毛郝龚龔邵万萬钱錢严"
    "嚴覃武戴莫孔向汤湯温溫裴席蓝藍季骆駱耿聂聶焦岳纪紀童柏牧遲迟楚顏颜苗凌霍虞柳祁俞雲云"
    "容景寧宁蒙桑仇甘慕连連庄莊温司艾洛池滕安路谷婁娄封燕楼樓宫宮池"
)
_DOUBLE_SURNAMES = (
    "欧阳", "歐陽", "司马", "司馬", "上官", "慕容", "南宫", "南宮", "东方", "東方",
    "独孤", "獨孤", "司徒", "诸葛", "諸葛", "皇甫", "尉迟", "尉遲", "令狐", "轩辕", "軒轅",
)

# Characters whose reading AS A SURNAME differs from their ordinary reading. Applied only
# to the first character of a name, so 任何 ("any") keeps its ordinary "nhâm" while the
# surname 任 becomes "Nhậm".
#
# Grown from evidence, not from a dictionary sweep: each entry below is a surname that
# actually occurs in real novels and whose ordinary reading is demonstrably wrong for a
# person. 尹 and 任 were added after a reader reported the protagonist of one novel coming
# out as "Duẫn Chí Bình" — the surname 尹 is Doãn (measured: 19078 occurrences as a surname
# across the reporting library; the novel's own translations already said "Doãn" 14364
# times against 350 for "Duẫn").
_SURNAME_READING_OVERRIDES = {
    "沈": "thẩm",
    "单": "thiện",
    "單": "thiện",
    "解": "giải",
    "曾": "tăng",
    "查": "tra",
    "李": "lý",     # the table reads "lí"; Vietnamese writes the surname Lý (nhà Lý, Lý Bạch).
                    # Measured in the reporting library: the engines' own output used
                    # "Lý Mạc Sầu" 3881 times against 19 for "Lí" — the glossary was
                    # substituting a spelling the engine then corrected back.
    "尹": "doãn",   # ordinary reading duẫn; the surname is Doãn (Doãn Chí Bình)
    "任": "nhậm",   # ordinary reading nhâm; the surname is Nhậm (Nhậm Ngã Hành)
    "区": "âu",     # ordinary reading khu; the surname is Âu
    "區": "âu",
    "缪": "mậu",    # ordinary reading mâu; the surname is Mậu
    "繆": "mậu",
}

# Function/grammar characters that never appear inside given names. A candidate
# whose given part contains one of these is a phrase, not a person.
_FUNCTION_CHARS = set(
    "的了不是在有就都也還还沒没著着來来去這这那個个們们把被向於于與与和跟為为"
    "會会能可要當当從从對对上下裏里外前後后中間间到出入起過过再又或而且但如果"
    "因所以什麼么怎樣样已經经曾即使得地你我他她它咱您誰谁很太最更些每次回件事"
    "時时候讓让給给收拾接站坐走跑飛飞開开關关說说話话道問问答叫喊聽听見见知覺觉"
    # 死 (feature 119): 萬死 from 臣萬死 / 萬死不辭 was learnt as a person (66x in one novel).
    # 死 is never part of a given name; it was the only detected candidate containing it.
    "自己死"
)

# Kinship/title words: 傅先生 is "Mr. Fu", not a given name.
_TITLE_WORDS = {
    "先生", "小姐", "太太", "夫人", "女士", "少爺", "少爷", "老爺", "老爷",
    "爺爺", "爷爷", "奶奶", "媽媽", "妈妈", "爸爸", "哥哥", "姐姐", "弟弟",
    "妹妹", "叔叔", "阿姨", "老師", "老师", "醫生", "医生", "總裁", "总裁",
    "董事", "秘書", "秘书", "老板", "老闆", "師傅", "师傅", "大人", "公子",
    "姑娘", "嫂子", "大哥", "大姐", "老頭", "老头", "老太", "氏",
    # single-char kinship/title suffixes: 傅家 "nhà họ Phó", 江母 "mẹ Giang"…
    "家", "母", "父", "總", "总", "姨", "叔", "嫂", "哥", "姐", "少",
}

# Characters that precede measure/duration phrases (一張臉, 那段時間…).
_DETERMINER_CHARS = set("一二三四五六七八九十兩两幾几那這这半每整成數数")

# Surnames that are far more often a preposition/adverb than a family name: 于 (对于, 至于,
# 集…于一身), 向 (看向, 走向), 连/連 (连…都). Feature 118: a reader got "khí chất và dung mạo
# Vu Nhất" for 灵动于一身的气质 — 于一 had been learnt as a person and substituted before
# translation. Measured over a 20-novel library, the detector produced 147 candidates starting
# with these four characters and NOT ONE was a person: even the plausible-looking ones were a
# preposition in front of someone else's name (对于暖暖 "as for Noãn Noãn", 忠于大启 "loyal to
# Đại Khải", 看向簡攸 "looked at Giản Du").
#
# They are not removed from the surname list, which would make a real 于谦 undetectable;
# instead a candidate starting with one of them must pass `_is_function_word_phrase`.
# Rejected alternatives: accepting only 3-character names (still lets 于暖暖, 于大启, 向簡攸,
# 向日葵 through) and requiring a punctuation preceder (連 opens clauses; 于暖暖 never follows
# punctuation). Known survivor: 連人帶 (from 連人帶馬, 2 novels) — left to the review dialog.
DETECTOR_VERSION = 5  # bump whenever extract_names starts rejecting what it used to accept
                      # (2: feature 118, 于/向/连; 3: feature 119, 方/萬/万; 4: feature 120 —
                      # western novels gain surname-less names, and every list records how
                      # many chapters it was detected over; 5: feature 121 — Tier A
                      # place/sect/item terms, and 帕 for 帕蘭特)
_FUNCTION_WORD_SURNAMES = set("于向连連")

# How many times more often the given part must appear WITHOUT the surname before the pair is
# taken to be "preposition + word". 于暖暖 ~985x, 于大启 ~80x, 向簡攸 ~52x; among the library's
# top 100 genuine names (all surnames) not one reaches 3x.
_STANDS_ALONE_RATIO = 3

# Surnames that are also the LAST character of everyday words: 方 (对方, 双方, 地方, 前方…) and
# 萬/万 (数万, 十万, 上万…). Feature 119: 方一 from 被對方一眼看穿 and 萬人 from 數萬人 were
# substituted as "Phương Nhất" / "Vạn Nhân". Measured over a 20-novel library: 50 detected
# candidates — 11 real people (方佟, 方鈺, 萬奇柳, 万乐安…), 7 proper nouns (萬法, 万年县…), 31 junk.
#
# 118's `_FUNCTION_WORD_SURNAMES` rule is NOT reused: these are common real surnames, and its
# stands-alone ratio does not separate them (方視 45x, 萬劍 63x vs junk 萬死 21x) — it would
# lose 方視, 方兄, 方某 and 萬師叔. What does separate them is the character BEFORE the candidate:
# see `_is_word_tail`. Real names measured at most 0.29 bound (方視, 7 hits), junk 0.5–1.0; of
# all 603 candidates with 30+ hits, any surname, 600 are below 0.1. Result: 30 of 31 junk
# removed, no real name or proper noun lost. Known survivor: 万字 (author's notes, 今天万字) —
# left to the review dialog.
_WORD_TAIL_SURNAMES = set("方萬万")
_WAN = set("萬万")
_NUMERAL_PRECEDERS = set("一二三四五六七八九十百千萬万億亿兩两幾几數数多余餘來来上")
_BOUND_PRECEDER_SHARE = 0.5
_BOUND_PRECEDER_MIN_FREQ = 100  # jieba freq for preceder+surname to count as a word (对方)


@lru_cache(maxsize=1)
def _word_freq() -> dict:
    """jieba's built-in word-frequency dictionary (simplified Chinese)."""
    import jieba

    jieba.initialize()
    return jieba.dt.FREQ


@lru_cache(maxsize=1)
def _to_simplified():
    from opencc import OpenCC

    return OpenCC("t2s").convert


def _is_common_word(word: str, min_freq: int) -> bool:
    """True if `word` is an ordinary Chinese vocabulary word, not a name."""
    return (_word_freq().get(_to_simplified()(word)) or 0) >= min_freq

_CJK = r"一-鿿"
_NAME_RE = re.compile(
    "(" + "|".join(_DOUBLE_SURNAMES) + f"|[{re.escape(_SINGLE_SURNAMES)}])([{_CJK}]{{1,2}})"
)


@lru_cache(maxsize=1)
def hanviet_table() -> dict[str, str]:
    data = resources.files("noveltrans.translators").joinpath("data/hanviet.json")
    return json.loads(data.read_text(encoding="utf-8"))


def to_hanviet(name: str, as_name: bool = True) -> str | None:
    """'傅清詞' -> 'Phó Thanh Từ'; None if any character has no known reading."""
    table = hanviet_table()
    syllables: list[str] = []
    for i, char in enumerate(name):
        reading = None
        if as_name and i == 0:
            reading = _SURNAME_READING_OVERRIDES.get(char)
        reading = reading or table.get(char)
        if not reading:
            return None
        syllables.append(reading.capitalize())
    return " ".join(syllables)


def extract_names(corpus: str, min_count: int = 5) -> dict[str, int]:
    """Find recurring surname+given-name strings in Chinese text.

    Returns {name: count}. For every recurring surname+char pair we accept the
    longer 2-char given name (林城安 over 林城) only when the third character
    follows the pair in >=80% of its occurrences — otherwise that character is
    just whatever happens to follow the name (a verb, a particle, …).
    """
    pair_counts: dict[str, int] = {}
    ext_counts: dict[str, int] = {}
    preceding: dict[str, dict[str, int]] = {}
    for match in _NAME_RE.finditer(corpus):
        surname, given = match.group(1), match.group(2)
        base = surname + given[0]
        pair_counts[base] = pair_counts.get(base, 0) + 1
        prev = corpus[match.start() - 1] if match.start() > 0 else ""
        preceding.setdefault(base, {})
        preceding[base][prev] = preceding[base].get(prev, 0) + 1
        if len(given) == 2:
            full = surname + given
            ext_counts[full] = ext_counts.get(full, 0) + 1

    names: dict[str, int] = {}
    for base, base_count in pair_counts.items():
        if base_count < min_count:
            continue
        # a real name is preceded by varied context; a phrase like 一段時間 or
        # 立馬會意 is dominated by one specific CJK character before it
        prev_counts = preceding.get(base, {})
        if prev_counts:
            top_prev, top_count = max(prev_counts.items(), key=lambda kv: kv[1])
            if re.match(f"[{_CJK}]", top_prev or "") and top_count > 0.5 * base_count:
                continue
            # measure-word patterns: 一張臉, 那段時間 — determiners dominate
            determiner_count = sum(
                c for prev, c in prev_counts.items() if prev in _DETERMINER_CHARS
            )
            if determiner_count > 0.6 * base_count:
                continue

        extensions = {n: c for n, c in ext_counts.items() if n.startswith(base)}
        best, best_count = (
            max(extensions.items(), key=lambda kv: kv[1]) if extensions else (None, 0)
        )
        candidate, count = (
            (best, best_count)
            if best is not None and best_count >= 0.8 * base_count
            else (base, base_count)
        )

        given_part = candidate[2:] if candidate[:2] in _DOUBLE_SURNAMES else candidate[1:]
        if any(char in _FUNCTION_CHARS for char in given_part):
            continue
        if given_part in _TITLE_WORDS:
            continue
        if candidate[0] in _FUNCTION_WORD_SURNAMES and _is_function_word_phrase(
            corpus, candidate, given_part
        ):
            continue
        if candidate[0] in _WORD_TAIL_SURNAMES and _is_word_tail(corpus, candidate):
            continue
        # Ordinary vocabulary whose first char happens to be a surname (安全, 高興, 許多…).
        #
        # ONLY for two-character candidates. A longer one has already had to survive the
        # 80%-extension test, the varied-preceder test and the varied-follower test, and
        # that is stronger evidence than a dictionary lookup — which actively misleads
        # here, because a FAMOUS person is a dictionary entry. 尹志平 scores 367 and was
        # being discarded as ordinary vocabulary while the purely fictional 郭靖 (score 0)
        # passed: the better known the character, the more likely they were dropped.
        # Measured over the reporting library, restricting this gate recovers 54 real
        # names (李莫愁 ×3931, 張無忌 ×1790, 朱元璋 ×1149, 歐陽鋒 ×704…) and lets through
        # 4 non-names, none of them appearing more than 11 times — which the review
        # dialog exists to untick.
        #
        # Trusting jieba's own `nr` (person-name) tag instead was tried and measured to be
        # WORSE: it tags 武功, 熊貓, 王八 and 謝謝 as person names, which would substitute
        # invented names over ordinary words throughout a novel.
        if len(candidate) <= 2 and _is_common_word(candidate, min_freq=50):
            continue
        if len(given_part) >= 2 and _is_common_word(given_part, min_freq=200):
            continue
        # fragment of a longer fixed unit: 傅氏集(團), 溫文爾(雅) — a real name
        # is followed by varied text, a fragment always by the same character
        if _dominant_follower(corpus, candidate):
            continue
        names[candidate] = count
    return names


def _is_function_word_phrase(corpus: str, candidate: str, given_part: str) -> bool:
    """True if `candidate` (starting with 于/向/连/連) is a preposition + word, not a person.

    * the given part stands on its own far more often than after the surname — the word
      after a preposition is ordinary vocabulary or another character's name (于一, 于暖暖);
    * the given part holds a numeral/determiner (連成一, 于两人);
    * the whole candidate is dictionary vocabulary at any length (向日葵, 連軸轉). The
      famous-person reason for exempting 3-character candidates from that gate does not
      apply: no genuine person with these surnames turned up in the measured library.
    """
    with_surname = corpus.count(candidate)
    alone = corpus.count(given_part) - with_surname
    if alone >= _STANDS_ALONE_RATIO * with_surname:
        return True
    if any(char in _DETERMINER_CHARS for char in given_part):
        return True
    return _is_common_word(candidate, min_freq=1)


def _is_word_tail(corpus: str, candidate: str) -> bool:
    """True if `candidate` (starting with 方/萬/万) is mostly the END of a word, not a surname.

    An occurrence is "bound" when the preceding character forms a word with the surname
    (對方|一眼, 前方|看去, 想方|設法) or, for 萬/万, is a numeral (數萬|隻, 十万|啊).
    """
    surname = candidate[0]
    total = bound = 0
    start = corpus.find(candidate)
    while start != -1:
        total += 1
        prev = corpus[start - 1] if start else ""
        if prev and (
            (surname in _WAN and (prev in _NUMERAL_PRECEDERS or prev.isdigit()))
            or _is_common_word(prev + surname, min_freq=_BOUND_PRECEDER_MIN_FREQ)
        ):
            bound += 1
        start = corpus.find(candidate, start + len(candidate))
    return bool(total) and bound >= _BOUND_PRECEDER_SHARE * total


def _dominant_follower(corpus: str, candidate: str) -> bool:
    """True if one CJK character follows `candidate` in >=80% of occurrences."""
    followers: dict[str, int] = {}
    total = 0
    start = corpus.find(candidate)
    while start != -1:
        end = start + len(candidate)
        follower = corpus[end] if end < len(corpus) else ""
        followers[follower] = followers.get(follower, 0) + 1
        total += 1
        start = corpus.find(candidate, end)
    if not total:
        return False
    top_char, top_count = max(followers.items(), key=lambda kv: kv[1])
    return bool(re.match(f"[{_CJK}]", top_char or "")) and top_count >= 0.8 * total


def detect_names(
    corpus: str, min_count: int = 5, *, foreign: bool = False
) -> list[tuple[str, str, int]]:
    """`(chinese, hán-việt or "", count)` for every recurring name, in count order.

    Deliberately keeps the names `to_hanviet` could not convert, which `build_glossary`
    drops on the floor. A name is dropped whole when even one character has no reading
    (`to_hanviet` returns None), so a common given-name character missing from the table
    silently costs the whole name — and the user can never see that it happened.

    The review list built on this shows those names with an empty reading so they can be
    filled in by hand, which is why this returns them rather than filtering.
    """
    counts = extract_names(corpus, min_count)
    if foreign:
        # Feature 120: a novel opted in to Latin names also gets the transliterations the
        # surname detector cannot see (梵拉, 西恩斯). Their Hán-Việt reading is still the
        # machine's proposal; the Latin one is asked for separately and kept in `latin`.
        #
        # Only for a novel that is western-set on the evidence: in Chinese-setting novels the
        # run detector finds brands (特斯拉, 勞斯萊斯) and profanity (尼瑪). Measured share of
        # name occurrences that are transliterations: the western novel 79%, a mixed-setting
        # one 8%, every Chinese novel ≤1.3%.
        from noveltrans.translators.foreign_names import (
            SUGGEST_SHARE,
            extract_foreign_names,
            foreign_share,
        )

        runs: dict[str, int] = {}
        for name, count in extract_foreign_names(corpus, min_count).items():
            if not any(name in known or known in name for known in (*counts, *runs)):
                runs[name] = count
        if runs and foreign_share({**counts, **runs}) >= SUGGEST_SHARE:
            counts.update(runs)
    return [
        (name, to_hanviet(name) or "", count)
        for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def build_glossary(corpus: str, min_count: int = 5) -> dict[str, str]:
    """{chinese_name: 'Hán Việt'} for every convertible recurring name."""
    return {
        name: reading for name, reading, _count in detect_names(corpus, min_count) if reading
    }


def apply_glossary(text: str, glossary: dict[str, str]) -> str:
    """Replace Chinese names with their Hán-Việt reading, longest names first."""
    for name in sorted(glossary, key=len, reverse=True):
        text = text.replace(name, glossary[name])
    return text
