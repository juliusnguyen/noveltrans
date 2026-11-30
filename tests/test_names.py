from noveltrans.translators.names import (
    apply_glossary,
    build_glossary,
    extract_names,
    to_hanviet,
)


class TestToHanviet:
    def test_basic_names(self):
        assert to_hanviet("傅清詞") == "Phó Thanh Từ"
        assert to_hanviet("江妤") == "Giang Dư"
        assert to_hanviet("林城安") == "Lâm Thành An"

    def test_surname_override(self):
        # 沈 reads "trầm" in general text but "Thẩm" as a surname
        assert to_hanviet("沈月") == "Thẩm Nguyệt"
        assert to_hanviet("沈月", as_name=False) == "Trầm Nguyệt"

    def test_unknown_char_returns_none(self):
        assert to_hanviet("傅") is None


class TestExtractNames:
    def test_finds_recurring_names(self):
        # the char after the name varies, as in real prose
        corpus = "江妤看着他。江妤走了。江妤說。江妤笑了。江妤哭了。江妤回家。"
        names = extract_names(corpus, min_count=5)
        assert "江妤" in names
        assert all(not n.startswith("江妤") or n == "江妤" for n in names)

    def test_longer_name_wins_when_third_char_is_stable(self):
        corpus = "林城安笑了。林城安走了。林城安說。林城安來。林城安去。"
        names = extract_names(corpus, min_count=5)
        assert "林城安" in names
        assert "林城" not in names

    def test_verb_after_name_not_absorbed(self):
        # 看 follows the name only 2/6 times -> not part of the name
        corpus = "江妤看他。江妤看她。江妤走。江妤說。江妤來。江妤去。"
        names = extract_names(corpus, min_count=5)
        assert "江妤" in names
        assert "江妤看" not in names

    def test_infrequent_names_skipped(self):
        names = extract_names("江妤來了。江妤走了。", min_count=5)
        assert names == {}

    def test_double_surname(self):
        corpus = "歐陽雪來了。歐陽雪走了。歐陽雪說。歐陽雪笑。歐陽雪哭。"
        assert "歐陽雪" in extract_names(corpus, min_count=5)


class TestGlossary:
    def test_build_and_apply(self):
        corpus = (
            "傅清詞看着江妤。傅清詞走了，江妤說。傅清詞笑，江妤哭。"
            "傅清詞回頭，江妤點頭。傅清詞離開。江妤微笑。傅清詞坐。江妤站。"
        )
        glossary = build_glossary(corpus, min_count=5)
        assert glossary["傅清詞"] == "Phó Thanh Từ"
        assert glossary["江妤"] == "Giang Dư"

        replaced = apply_glossary("傅清詞牽着江妤的手。", glossary)
        assert replaced == "Phó Thanh Từ牽着Giang Dư的手。"

    def test_common_words_not_treated_as_names(self):
        # 安全/高興/謝謝 start with surname chars but are ordinary vocabulary
        corpus = "安全第一。很安全。不安全。要安全。真安全。都安全。" \
                 "高興地說。很高興。不高興。真高興。太高興。也高興。"
        glossary = build_glossary(corpus, min_count=5)
        assert "安全" not in glossary
        assert "高興" not in glossary

    def test_measure_word_phrases_rejected(self):
        corpus = "一張臉。那張臉。這張臉。一張臉。那張臉。半張臉。"
        assert "張臉" not in build_glossary(corpus, min_count=5)

    def test_longest_name_replaced_first(self):
        glossary = {"林城": "Lâm Thành", "林城安": "Lâm Thành An"}
        assert apply_glossary("林城安在林城。", glossary) == "Lâm Thành An在Lâm Thành。"


class TestFamousNamesAreNotDroppedAsVocabulary:
    """Feature 086 — the dictionary gate was discarding names for being well known.

    `_is_common_word` asks jieba's frequency dictionary, and a REAL historical person is a
    dictionary entry: 尹志平 scores 367 and was rejected as ordinary vocabulary, while the
    purely fictional 郭靖 (score 0) passed. The better known the character, the more likely
    they were dropped — and in the reporting novel that was the protagonist, 14847 times.
    """

    def _corpus(self, name: str, times: int = 40) -> str:
        # varied context on both sides, so the preceder/follower gates do not fire
        return "".join(f"「{name}說道，這是第{i}次了。」\n那天晚上，{name}走了。\n" for i in range(times))

    def test_a_famous_three_character_name_is_kept(self):
        from noveltrans.translators.names import extract_names

        assert "尹志平" in extract_names(self._corpus("尹志平"))

    def test_a_fictional_name_still_works(self):
        from noveltrans.translators.names import extract_names

        assert "郭靖" in extract_names(self._corpus("郭靖"))

    def test_ordinary_two_character_vocabulary_is_still_rejected(self):
        """The gate still does its job where it was aimed: 安全 ("safety"), 高興 ("happy")
        and 任何 ("any") all begin with a surname and none of them is a person."""
        from noveltrans.translators.names import extract_names

        for word in ("安全", "高興", "任何"):
            assert word not in extract_names(self._corpus(word)), word

    def test_jiebas_own_person_tag_is_not_trusted(self):
        """Measured and rejected as the fix: jieba tags 武功 ("martial arts"), 熊貓
        ("panda") and 謝謝 ("thank you") as person names, so believing it would substitute
        invented names over ordinary words throughout a novel."""
        from noveltrans.translators.names import extract_names

        for word in ("武功", "熊貓", "謝謝"):
            assert word not in extract_names(self._corpus(word)), word


class TestSurnameReadings:
    def test_the_surname_reading_wins_over_the_ordinary_one(self):
        from noveltrans.translators.names import to_hanviet

        # Reported: the protagonist came out as "Duẫn Chí Bình"; 尹 as a surname is Doãn.
        assert to_hanviet("尹志平") == "Doãn Chí Bình"
        assert to_hanviet("任我行") == "Nhậm Ngã Hành"
        # 李 is written Lý in Vietnamese; the table's "lí" was being corrected by the
        # engines anyway (measured 3881 uses of "Lý Mạc Sầu" against 19 of "Lí").
        assert to_hanviet("李莫愁") == "Lý Mạc Sầu"

    def test_it_applies_only_to_the_first_character(self):
        from noveltrans.translators.names import to_hanviet

        # 任 inside a word keeps its ordinary reading — the override is positional.
        assert to_hanviet("任何", as_name=False) == "Nhâm Hà"


class TestFunctionWordSurnames:
    """Feature 118 — 于 / 向 / 连 / 連 are a preposition far more often than a surname.

    Reported: 灵动于一身的气质 came out as "khí chất và dung mạo Vu Nhất", because 于一 had been
    learnt as a person and substituted before translation.
    """

    SENTENCE = "当然，苍瑶最出名的不仅仅是可爱与灵动于一身的气质与容貌"

    def _filler(self, word: str, times: int) -> str:
        # the given part used on its own, as in real prose
        return "".join(f"第{i}天，{word}出现了。" for i in range(times))

    def test_the_reported_sentence_is_left_alone(self):
        corpus = (
            self.SENTENCE + "。急于一时。处于一种状态。不至于一直这样。等于一个笑话。"
            "集万千宠爱于一身。" + "".join(f"他第{i}次看了一眼，一个人走了。" for i in range(20))
        )
        assert "于一" not in extract_names(corpus)
        assert apply_glossary(self.SENTENCE, build_glossary(corpus)) == self.SENTENCE

    def test_a_preposition_before_another_name_is_not_a_name(self):
        corpus = (
            "对于暖暖来说。至于暖暖呢。属于暖暖的。关于暖暖的事。终于暖暖笑了。"
            + self._filler("暖暖", 30)
        )
        assert "于暖暖" not in extract_names(corpus)

    def test_towards_a_name_is_not_a_name(self):
        corpus = (
            "他看向簡攸。她走向簡攸。眾人望向簡攸。轉向簡攸說。衝向簡攸。"
            + self._filler("簡攸", 30)
        )
        assert "向簡攸" not in extract_names(corpus)

    def test_vocabulary_and_numerals_are_rejected(self):
        corpus_of = TestFamousNamesAreNotDroppedAsVocabulary()._corpus
        for word in ("向日葵", "連成一", "连一"):
            assert word not in extract_names(corpus_of(word)), word

    def test_a_genuine_yu_name_is_kept(self):
        corpus_of = TestFamousNamesAreNotDroppedAsVocabulary()._corpus
        assert "于谦" in extract_names(corpus_of("于谦"))
        assert "于子瑜" in extract_names(corpus_of("于子瑜"))

    def test_the_rule_is_limited_to_function_word_surnames(self):
        """江白 has a very common given character, but 江 is not a preposition."""
        corpus = (
            TestFamousNamesAreNotDroppedAsVocabulary()._corpus("江白")
            + "".join(f"白天{i}，雪白的墙。" for i in range(80))
        )
        assert "江白" in extract_names(corpus)


class TestWordTailSurnames:
    """Feature 119 — 方 / 萬 / 万 learnt from the END of a word: 對方|一眼, 前方|看去, 數萬|人.

    Every fixture is built from real sentences in the measured library. Feature 118's rule
    (adding these to `_FUNCTION_WORD_SURNAMES`) was rejected: it loses 方視, 方兄, 方某 and
    萬師叔 — exactly the real-name cases kept below.
    """

    JUNK = {
        "方一": "他被對方一眼看穿。前方一隊人馬出現。下方一片漆黑。打對方一個措手不及。"
                "心裡有個地方一直隱隱作痛。上方一道光。",
        "方看": "他朝前方看去。她向下方看了一眼。眾人朝後方看去。不讓對方看出心思。"
                "到地方看看。眾人朝前方看了過去。",
        "方之": "對方之所以沒有發怒。視察完其他地方之後。對方之前傳言最多。本就是落落大方之人。"
                "身處北方之人。與南方之人不同。",
        "方設": "他們想方設法提高佃租。在水利的地方設下貢獻碑。在最穩妥的地方設伏。"
                "掉入對方設好的局。兩人想方設法攪黃婚事。又想方設法地恢復。",
        "萬隻": "幾萬隻角羊才有一隻。買下了數萬隻狂戰妖靈。至少也有十多萬隻了。上萬隻黑風妖。"
                "千萬隻妖靈。一萬隻黑風妖。",
        "萬人": "幾十萬人當中也不見得。足以容納數萬人觀戰。朝廷出動上萬人。之前兩萬人圍剿。"
                "足足百萬人的大城。千萬人之中。",
        "萬死": "「臣萬死！」薛舜德頓時跪下。「奴婢萬死！」高士林連忙道。「屬下萬死！」布衣少女說。"
                "「臣罪該萬死。」「微臣萬死！」晚輩萬死不辭。",
        "万啊": "他就赚了四十万啊！十万啊！那可是一千万啊！也剩不下一千万啊！一百多万啊！",
    }

    def test_word_endings_are_not_names(self):
        for name, corpus in self.JUNK.items():
            assert name not in extract_names(corpus), name

    def test_the_sentence_is_left_alone(self):
        sentence = "他被對方一眼看穿。"
        corpus = self.JUNK["方一"]
        assert apply_glossary(sentence, build_glossary(corpus)) == sentence

    def test_real_names_are_kept(self):
        corpus_of = TestFamousNamesAreNotDroppedAsVocabulary()._corpus
        cases = {
            # a few occurrences sit after a word-forming char, still a name
            "方佟": corpus_of("方佟") + "只見方佟笑了。這方佟一眼。我叫方佟！",
            "方鈺": corpus_of("方鈺") + "對方鈺說。這方鈺。",
            # a minor character with 2 of 7 occurrences bound — the closest real case measured
            "方視": "他叫方視，是博爾首的人。//方視臉都綠了。//方視自己也懵了。紛紛向方視道喜。"
                    "對方視也這麼了解。齊刷刷看向方視。只見方視渾身顫抖。",
            "方兄": "“方兄厲害厲害！”“方兄，沒必要……”這位方兄怎麼沒去。“對，就是方兄！”"
                    "“方兄請。”“方兄！”",
            "萬奇柳": corpus_of("萬奇柳"),
            "万乐安": corpus_of("万乐安"),
            "萬師叔": corpus_of("萬師叔"),
        }
        for name, corpus in cases.items():
            assert name in extract_names(corpus), name


class TestForeignDetection:
    """Feature 120 — Latin mode also finds transliterations with no Chinese surname."""

    def _corpus(self) -> str:
        return "".join(f"「梵拉陛下，第{i}次了。」\n那天，江妤看着梵拉走了。\n" for i in range(12))

    def test_foreign_mode_adds_surnameless_names(self):
        from noveltrans.translators.names import detect_names

        found = {name: reading for name, reading, _c in detect_names(self._corpus(), foreign=True)}
        assert found.get("梵拉") == "Phạm Lạp"

    def test_without_foreign_mode_nothing_changes(self):
        from noveltrans.translators.names import detect_names

        assert "梵拉" not in {n for n, _r, _c in detect_names(self._corpus())}
