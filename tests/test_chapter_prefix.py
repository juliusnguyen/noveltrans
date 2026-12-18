"""Feature 141 — the text before each chapter line of the description's index.

Only chapter lines get it: the intro, the closing commentary and the notes between
chapters keep their own titles. It is a per-novel setting, defaulting to "Tóm tắt: ".
"""

from __future__ import annotations

from noveltrans.tts.merge import MergeSegment
from noveltrans.tts.video import fit_video_description
from noveltrans.video_settings import (
    CHAPTER_PREFIX_MAX,
    DEFAULT_CHAPTER_PREFIX,
    chapter_prefixed,
    clean_chapter_prefix,
    prefixed_short_label,
)


def test_default_is_summary_prefix():
    assert DEFAULT_CHAPTER_PREFIX == "Tóm tắt: "


def test_clean_keeps_one_line_and_caps_length():
    assert clean_chapter_prefix("Tóm\ntắt:\t") == "Tóm tắt: "
    assert len(clean_chapter_prefix("x" * 100)) == CHAPTER_PREFIX_MAX
    assert clean_chapter_prefix(None) == ""


def test_prefix_gets_a_separator_when_it_has_none():
    assert chapter_prefixed("Tóm tắt:", "Chương 1") == "Tóm tắt: Chương 1"
    assert chapter_prefixed("Tóm tắt: ", "Chương 1") == "Tóm tắt: Chương 1"
    assert chapter_prefixed("", "Chương 1") == "Chương 1"


def test_short_label_without_a_number_is_just_the_prefix():
    assert prefixed_short_label("Tóm tắt: ", "C.12") == "Tóm tắt: C.12"
    assert prefixed_short_label("Tóm tắt: ", "") == "Tóm tắt:"
    assert prefixed_short_label("", "C.12") == "C.12"


def _seg(title, seconds=60.0, **kw):
    return MergeSegment(path="", seconds=seconds, title=title, **kw)


def _description(prefix):
    segments = [
        _seg("Giới thiệu", 40.0, speaker="Fox Novel"),
        _seg("Chương 1: Mở đầu"),
        _seg("Bình luận về: Chương 1", 25.0, kind="note"),
        _seg("Chương 2: Tiếp"),
        _seg("Bình luận của kênh", 150.0, speaker="Fox Novel"),
    ]
    text, _dropped = fit_video_description(
        segments, original_title="Original", vn_title="Truyện", original_author="A",
        vn_author="", total_chapters=2, chapter_prefix=prefix,
    )
    return text


def test_only_chapter_lines_get_the_prefix():
    lines = _description("Tóm tắt: ").splitlines()
    index = lines[lines.index("Mục lục chương:") + 1:]
    assert index[0] == "0:00 Giới thiệu"
    assert index[1] == "0:40 Tóm tắt: Chương 1: Mở đầu"
    assert index[2] == "1:40 Bình luận về: Chương 1"  # a note keeps its own title
    assert index[3] == "2:05 Tóm tắt: Chương 2: Tiếp"
    assert index[4] == "3:05 Bình luận của kênh"


def test_empty_prefix_leaves_the_index_as_before():
    lines = _description("").splitlines()
    assert "1:40 Bình luận về: Chương 1" in lines
    assert "0:40 Chương 1: Mở đầu" in lines


def test_prefix_does_not_change_the_chapter_count_check():
    from noveltrans.tts.description import indexed_chapter_count

    assert indexed_chapter_count(_description("Tóm tắt: ")) == 2


def test_config_stores_the_prefix_and_defaults_to_it(tmp_path):
    from PySide6.QtCore import QSettings

    from noveltrans.config import AppConfig

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    assert config.video_chapter_prefix == "Tóm tắt: "
    config.video_chapter_prefix = "Tóm tắt: "
    assert config.video_chapter_prefix == "Tóm tắt: "  # the trailing space survives
    config.video_chapter_prefix = ""
    assert config.video_chapter_prefix == ""


def test_prefix_is_a_per_novel_workflow_setting():
    from noveltrans import video_settings

    assert "video_chapter_prefix" in video_settings.WORKFLOW_KEYS


def test_tab_saves_the_prefix_for_this_novel(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings

    from noveltrans.config import AppConfig
    from noveltrans.gui.tab_video import VideoTab

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    config.library_dir = tmp_path / "library"
    tab = VideoTab(config)
    resynced = []
    monkeypatch.setattr(tab, "_resync_descriptions_and_report", lambda: resynced.append(1))
    monkeypatch.setattr(tab, "_refresh_video_list", lambda: None)

    class _Project:
        saved = {}

        def save_video_settings(self, values):
            self.saved.update(values)

    tab.project = _Project()
    tab._video_settings = {}
    tab.chapter_prefix_edit.setText("Review: ")
    tab._on_chapter_prefix_edited()
    assert tab._chapter_prefix() == "Review: "
    assert _Project.saved == {"video_chapter_prefix": "Review: "}
    assert resynced == [1]  # rendered parts' descriptions follow at once
    # like the other workflow settings, the last value used becomes the habit for new novels
    assert config.video_chapter_prefix == "Review: "
    tab.project = None
    tab.shutdown()
