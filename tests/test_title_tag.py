"""Feature 140 — the VTuber stream tag is a setting, and the description's commentary
sentence follows what the video holds."""

from __future__ import annotations

import pytest

from noveltrans.tts.video import LAYOUT_VTUBER, _commentary_lines, build_upload_title, title_prefix


@pytest.mark.parametrize("tag, expected", [
    (None, "【READING】"),
    ("", ""),
    ("  ", ""),
    ("【REVIEW】", "【REVIEW】"),
    ("[Review]", "[Review]"),
    ("Review |", "Review | "),
])
def test_title_prefix(tag, expected):
    assert title_prefix(tag) == expected


def test_upload_title_uses_the_custom_tag():
    assert build_upload_title("Truyện A", 3, "part_first", LAYOUT_VTUBER, "【REVIEW】") == \
        "【REVIEW】Phần 3 - Truyện A"
    assert build_upload_title("Truyện A", 3, "part_first", LAYOUT_VTUBER, "") == \
        "Phần 3 - Truyện A"
    assert build_upload_title("Truyện A", None, layout=LAYOUT_VTUBER, tag="Review |") == \
        "Review | Truyện A"
    # the music-player layout never has a tag
    assert build_upload_title("Truyện A", 3, "part_first", tag="【REVIEW】") == "Phần 3 - Truyện A"


class _Font:
    def getlength(self, text: str) -> float:
        return float(len(text))


def test_video_tag_draws_brackets_or_plain_text():
    from noveltrans.tts.vtuber import _reading_tag

    bracketed, width = _reading_tag(_Font(), 40, "【REVIEW】")
    assert "REVIEW" in bracketed and "\\p1" in bracketed and width > 0
    plain, width = _reading_tag(_Font(), 40, "Review {x}")
    assert plain == "Review (x) " and width == len(plain)
    assert _reading_tag(_Font(), 40, "") == ("", 0.0)
    assert "READING" in _reading_tag(_Font(), 40)[0]


def test_rename_keeps_a_registered_custom_tag():
    from noveltrans.rename import register_title_tag, retitle, title_name

    register_title_tag("Review |")
    assert retitle("Review | Cũ - Phần 2", "Mới", ["Cũ"]) == "Review | Mới - Phần 2"
    assert title_name("Review | Cũ - Phần 2") == "Cũ"
    assert retitle("【REVIEW】Cũ", "Mới", ["Cũ"]) == "【REVIEW】Mới"


def test_config_remembers_earlier_tags(tmp_path):
    from PySide6.QtCore import QSettings

    from noveltrans.config import AppConfig

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    assert config.video_title_tag == "【READING】"
    config.video_title_tag = "Review |"
    config.video_title_tag = ""
    assert config.video_title_tag == ""
    assert config.video_title_tags_used == ["【READING】", "Review |"]


@pytest.mark.parametrize("commentary, every, expected", [
    (True, 1, "Sau mỗi chương và ở cuối video đều có phần phân tích, đánh giá và bình luận "
              "của kênh về diễn biến cũng như những điểm hay của truyện."),
    (True, 3, "Sau mỗi 3 chương và ở cuối video đều có phần phân tích"),
    (False, 1, "Sau mỗi chương đều có phần phân tích"),
    (True, 0, "Cuối video có phần phân tích, đánh giá và bình luận của kênh"),
])
def test_commentary_sentence_follows_the_video(commentary, every, expected):
    lines = _commentary_lines("", commentary, every)
    assert lines[0] == "" and lines[1].startswith(expected)


def test_no_commentary_no_sentence():
    assert _commentary_lines("", False, 0) == []
    assert _commentary_lines("Tóm tắt.", False, 0) == ["", "Nội dung phần này: Tóm tắt."]
