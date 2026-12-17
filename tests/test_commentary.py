"""Feature 140 — intro and channel commentary for each video part.

The pure pieces (prompts, clean-up, validation, manifest), the pipeline's caching rules
with a fake LLM and a fake narrator, and the places the extra segments touch: the
VTuber chat, the YouTube description and its chapter count.
"""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.storage.project import NovelProject
from noveltrans.tts import commentary as C
from noveltrans.tts.commentary_pipeline import (
    CommentaryError,
    build_digest,
    prepare_part_commentary,
)
from noveltrans.tts.merge import MergeSegment

INTRO_BODY = ("Ở phần này, Lâm Phong rời làng nhỏ để bước vào tông môn. " * 6).strip()
OUTRO_BODY = ("Phần này cho thấy Lâm Phong trưởng thành qua từng thử thách, các bạn ạ. " * 30).strip()


# ------------------------------------------------------------------ pure helpers


def test_clean_script_strips_markdown_labels_and_links():
    raw = (
        "**Lời giới thiệu:** \n\n"
        "# Tiêu đề\n- Lâm Phong lên núi.\n- Gặp sư phụ 😀 tại https://x.vn\n\n"
        "Đoạn hai."
    )
    out = C.clean_script(raw)
    assert "**" not in out and "#" not in out and "http" not in out and "😀" not in out
    assert "Lâm Phong lên núi. Gặp sư phụ" in out
    assert out.endswith("Đoạn hai.")
    assert "Lời giới thiệu" not in out


def test_clean_script_unwraps_whole_quote():
    assert C.clean_script("“Một câu duy nhất ở đây.”") == "Một câu duy nhất ở đây."


@pytest.mark.parametrize("text, ok", [
    ("", False),
    ("ngắn", False),
    ("x" * 5000, False),
    ("Lâm Phong 林峰 lên núi. " * 30, False),  # CJK left over
    ("Lâm Phong gặp [TÊN NHÂN VẬT] ở chân núi. " * 20, False),  # template placeholder
    (INTRO_BODY, True),
])
def test_validate_script(text, ok):
    assert C.validate_script(text, C.INTRO_CHARS)[0] is ok


def test_fixed_intro_opening_uses_real_numbers():
    line = C.fixed_intro_opening("Fox Novel", "Kiếm Lai", 3, 21, 30)
    assert "phần 3" in line and "chương 21 đến chương 30" in line and "Fox Novel" in line
    assert "chương 5." in C.fixed_intro_opening("K", "T", None, 5, 5)


def test_clip_chapter_text_keeps_head_and_tail():
    text = "A" * 7000 + "B" * 3000
    out = C.clip_chapter_text(text)
    assert len(out) < 8100 and out.startswith("A") and out.endswith("B")


def test_description_overview_is_short_and_whole_sentences():
    out = C.description_overview(INTRO_BODY)
    assert 0 < len(out) <= C.OVERVIEW_MAX
    assert out.endswith(".")


def test_manifest_round_trip_and_rendered_only(tmp_path):
    out = tmp_path / "p" / "p.mp4"
    assert C.read_manifest(out) is None
    out.parent.mkdir()
    for key in ("intro", "outro"):
        (out.parent / f"p.{key}.wav").write_bytes(b"x")
    m = C.CommentaryManifest(
        source_hash="s", intro=C.Piece(C.INTRO_TITLE, "h", "p.intro.wav", "k", 40.0),
        outro=C.Piece(C.OUTRO_TITLE, "h", "p.outro.wav", "k", 150.0), overview="o",
    )
    C.write_manifest(out, m)
    assert C.read_manifest(out) == m
    intro, outro = C.commentary_segments(out, speaker="Fox Novel")
    assert (intro.title, intro.seconds, intro.speaker) == (C.INTRO_TITLE, 40.0, "Fox Novel")
    assert outro.seconds == 150.0
    assert C.commentary_segments(out, rendered_only=True) == (None, None)
    C.set_in_video(out, True)
    assert C.commentary_segments(out, rendered_only=True)[0] is not None


def test_broken_manifest_reads_as_absent(tmp_path):
    out = tmp_path / "p.mp4"
    (tmp_path / "p.commentary.json").write_text("{nope", encoding="utf-8")
    assert C.read_manifest(out) is None
    assert C.commentary_segments(out) == (None, None)


# ------------------------------------------------------------------ pipeline


@pytest.fixture
def project(library_dir) -> NovelProject:
    meta = NovelMeta(url="https://example.com/n/140", site="example", title="测试")
    refs = [ChapterRef(index=i, title=f"第{i + 1}章", url=f"https://example.com/{i}")
            for i in range(3)]
    project = NovelProject.create(library_dir, meta, refs)
    for idx in range(3):
        project.save_content(idx, f"原文{idx}。")
        project.save_translation(idx, f"Chương {idx + 1}", f"Bản dịch chương {idx + 1}.",
                                 "vi", "Google")
    yield project
    project.close()


class FakeLLM:
    def __init__(self, fail_summaries: int = 0):
        self.prompts: list[str] = []
        self.fail_summaries = fail_summaries

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if prompt.startswith("Tóm tắt chương"):
            if self.fail_summaries:
                self.fail_summaries -= 1
                return "Xin lỗi, tôi không thể giúp với yêu cầu này."
            return "Lâm Phong lên núi bái sư, gặp sư huynh và vượt qua thử thách đầu tiên."
        if "lời giới thiệu" in prompt:
            return INTRO_BODY
        return OUTRO_BODY

    def count(self, prefix: str) -> int:
        return sum(1 for p in self.prompts if p.startswith(prefix))


def _write_wav(path: Path, seconds: float = 1.0) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * int(8000 * seconds))


class FakeNarrator:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, script: str, wav: Path) -> float:
        self.calls.append(script)
        _write_wav(wav)
        return 1.0 + len(self.calls)


def _prepare(project, out, llm, narrator, **kw):
    return prepare_part_commentary(
        project, project.chapters(), out, novel_title="Kiếm Lai", channel="Fox Novel",
        part_num=2, voice="Ngọc Lan", audio_settings=kw.pop("settings", {"speed": 1.0}),
        complete=llm, narrate=narrator, **kw,
    )


def test_prepare_writes_scripts_audio_and_manifest(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    llm, narrator = FakeLLM(), FakeNarrator()
    intro, outro = _prepare(project, out, llm, narrator)
    assert (intro.title, outro.title) == (C.INTRO_TITLE, C.OUTRO_TITLE)
    assert intro.speaker == outro.speaker == "Fox Novel"
    script = (out.parent / "part.intro.txt").read_text(encoding="utf-8")
    assert script.startswith("Chào mừng các bạn đến với kênh Fox Novel. Đây là phần 2")
    assert "chương 1 đến chương 3" in script
    assert (out.parent / "part.outro.txt").read_text(encoding="utf-8").strip() == OUTRO_BODY
    m = C.read_manifest(out)
    assert m.overview and m.intro.seconds > 0 and m.outro.seconds > 0
    assert llm.count("Tóm tắt chương") == 3
    assert len(narrator.calls) == 2


def test_second_run_reuses_everything(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, FakeLLM(), FakeNarrator())
    llm, narrator = FakeLLM(), FakeNarrator()
    _prepare(project, out, llm, narrator)
    assert llm.prompts == [] and narrator.calls == []


def test_summaries_are_cached_across_parts(project, tmp_path):
    _prepare(project, tmp_path / "a" / "a.mp4", FakeLLM(), FakeNarrator())
    llm = FakeLLM()
    _prepare(project, tmp_path / "b" / "b.mp4", llm, FakeNarrator())
    assert llm.count("Tóm tắt chương") == 0
    assert len(llm.prompts) == 2  # intro + outro only


def test_changed_chapter_rewrites_unedited_scripts(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, FakeLLM(), FakeNarrator())
    project.edit_translation(1, text="Bản dịch đã sửa của chương 2.")
    llm = FakeLLM()
    _prepare(project, out, llm, FakeNarrator())
    assert llm.count("Tóm tắt chương") == 1  # only the edited chapter
    assert len(llm.prompts) == 3


def test_hand_edited_script_is_kept_and_revoiced(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, FakeLLM(), FakeNarrator())
    edited = "Lời bình do chính tôi viết lại cho phần này. " * 40
    (out.parent / "part.outro.txt").write_text(edited, encoding="utf-8")
    project.save_translation(0, "Chương 1", "Nội dung khác hẳn.", "vi", "Google")
    llm, narrator = FakeLLM(), FakeNarrator()
    _prepare(project, out, llm, narrator)
    assert (out.parent / "part.outro.txt").read_text(encoding="utf-8") == edited
    assert narrator.calls[-1] == edited.strip()
    assert not any("bình luận riêng" in p for p in llm.prompts)  # outro not re-asked


def test_new_voice_settings_revoice_without_llm(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, FakeLLM(), FakeNarrator())
    llm, narrator = FakeLLM(), FakeNarrator()
    _prepare(project, out, llm, narrator, settings={"speed": 1.2})
    assert llm.prompts == [] and len(narrator.calls) == 2


def test_bad_outro_retries_then_fails(project, tmp_path):
    def llm(prompt: str) -> str:
        if prompt.startswith("Tóm tắt chương"):
            return "Lâm Phong lên núi bái sư và vượt qua thử thách đầu tiên của tông môn."
        return INTRO_BODY if "lời giới thiệu" in prompt else "Quá ngắn."
    calls = []

    def counting(prompt):
        calls.append(prompt)
        return llm(prompt)

    with pytest.raises(CommentaryError, match="lời bình luận"):
        _prepare(project, tmp_path / "p" / "p.mp4", counting, FakeNarrator())
    outro_calls = [p for p in calls if "bình luận riêng" in p]
    assert len(outro_calls) == 2 and "LƯU Ý" in outro_calls[1]


def test_too_many_failed_summaries_fail_the_part(project, tmp_path):
    with pytest.raises(CommentaryError, match="tóm tắt"):
        _prepare(project, tmp_path / "p" / "p.mp4", FakeLLM(fail_summaries=6), FakeNarrator())


def test_digest_is_condensed_when_too_long():
    summaries = [(f"Chương {i}", "Sự kiện dài dòng của chương. " * 20) for i in range(40)]
    llm_calls = []

    def llm(prompt):
        llm_calls.append(prompt)
        return "Gộp: Lâm Phong trải qua nhiều sự kiện trong các chương này. " * 3

    digest = build_digest(summaries, novel_title="T", complete=llm, progress=lambda _m: None)
    assert len(llm_calls) == 2 and len(digest) < C.REDUCE_INPUT_CHARS


# ------------------------------------------------------------------ where they show up


def test_chat_sends_commentary_lines_as_channel():
    from noveltrans.tts.subtitles import Cue
    from noveltrans.tts.vtuber import chat_messages

    segs = [
        MergeSegment(Path("i.wav"), 10.0, C.INTRO_TITLE, speaker="Fox Novel"),
        MergeSegment(Path("c.wav"), 20.0, "Chương 1"),
        MergeSegment(Path("o.wav"), 10.0, C.OUTRO_TITLE, speaker="Fox Novel"),
    ]
    cues = [Cue(1, 2, "Chào mừng"), Cue(12, 13, "Truyện"), Cue(31, 32, "Bình luận")]
    msgs = [m for m in chat_messages(segs, cues, ["Ana", "Bob"]) if not m.system]
    assert msgs[0].name == "Fox Novel" and msgs[2].name == "Fox Novel"
    assert msgs[1].name in ("Ana", "Bob")


def test_description_overview_and_count():
    from noveltrans.tts.description import indexed_chapter_count
    from noveltrans.tts.video import fit_video_description

    segs = [
        MergeSegment(Path(""), 45.0, C.INTRO_TITLE),
        MergeSegment(Path(""), 600.0, "Chương 1: Lên núi"),
        MergeSegment(Path(""), 600.0, "Chương 2: Bái sư"),
        MergeSegment(Path(""), 150.0, C.OUTRO_TITLE),
    ]
    text, dropped = fit_video_description(
        segs, original_title="测试", vn_title="Kiếm Lai", original_author="A",
        vn_author="", total_chapters=2, overview="Lâm Phong lên núi.", has_commentary=True,
    )
    assert dropped == 0
    assert "Nội dung phần này: Lâm Phong lên núi." in text
    assert "0:00 Giới thiệu" in text and "0:45 Chương 1: Lên núi" in text
    assert "20:45 Bình luận của kênh" in text
    assert indexed_chapter_count(text) == 2


def test_description_without_commentary_unchanged():
    from noveltrans.tts.video import fit_video_description

    segs = [MergeSegment(Path(""), 60.0, "Chương 1")]
    kw = dict(original_title="a", vn_title="b", original_author="c", vn_author="",
              total_chapters=1)
    assert fit_video_description(segs, **kw) == fit_video_description(
        segs, overview="", has_commentary=False, **kw)


def test_chapter_summary_cache_in_db(project):
    assert project.chapter_summary("h", 1) is None
    project.save_chapter_summary("h", 1, "tóm tắt", "claude")
    assert project.chapter_summary("h", 1) == "tóm tắt"
    assert project.chapter_summary("h", 2) is None


def test_manifest_json_is_readable(tmp_path):
    out = tmp_path / "x.mp4"
    C.write_manifest(out, C.CommentaryManifest(overview="ổn"))
    data = json.loads((tmp_path / "x.commentary.json").read_text(encoding="utf-8"))
    assert data["overview"] == "ổn" and data["version"] == C.MANIFEST_VERSION


# ------------------------------------------------------------------ preview building blocks


def test_rewrite_one_piece_keeps_the_other(project, tmp_path):
    from noveltrans.tts.commentary_pipeline import read_scripts, write_part_scripts

    out = tmp_path / "part" / "part.mp4"
    kw = dict(novel_title="Kiếm Lai", channel="Fox Novel", part_num=1)
    write_part_scripts(project, project.chapters(), out, complete=FakeLLM(), **kw)
    before = read_scripts(out)
    llm = FakeLLM()
    write_part_scripts(project, project.chapters(), out, complete=llm, rewrite=("outro",), **kw)
    assert len(llm.prompts) == 1 and "bình luận riêng" in llm.prompts[0]
    assert read_scripts(out)["intro"] == before["intro"]


def test_refresh_chapters_resummarises_only_those(project, tmp_path):
    from noveltrans.tts.commentary_pipeline import write_part_scripts

    out = tmp_path / "part" / "part.mp4"
    kw = dict(novel_title="Kiếm Lai", channel="Fox Novel", part_num=1)
    write_part_scripts(project, project.chapters(), out, complete=FakeLLM(), **kw)
    llm = FakeLLM()
    write_part_scripts(project, project.chapters(), out, complete=llm,
                       refresh_chapters=(2,), **kw)
    assert llm.count("Tóm tắt chương") == 1 and len(llm.prompts) == 1


def test_saved_edit_survives_chapter_change_and_updates_overview(project, tmp_path):
    from noveltrans.tts.commentary_pipeline import read_scripts, save_script, write_part_scripts

    out = tmp_path / "part" / "part.mp4"
    kw = dict(novel_title="Kiếm Lai", channel="Fox Novel", part_num=1)
    write_part_scripts(project, project.chapters(), out, complete=FakeLLM(), **kw)
    mine = "Câu mở đầu.\n\nĐoạn giới thiệu do tôi viết lại hoàn toàn cho phần này."
    save_script(out, "intro", mine)
    assert C.read_manifest(out).overview.startswith("Đoạn giới thiệu do tôi")
    project.edit_translation(0, text="Nội dung mới hẳn.")
    write_part_scripts(project, project.chapters(), out, complete=FakeLLM(), **kw)
    assert read_scripts(out)["intro"] == mine


def test_narrate_piece_reuses_unchanged_audio(project, tmp_path):
    from noveltrans.tts.commentary_pipeline import narrate_piece, write_part_scripts

    out = tmp_path / "part" / "part.mp4"
    write_part_scripts(project, project.chapters(), out, complete=FakeLLM(),
                       novel_title="K", channel="F", part_num=1)
    narrator = FakeNarrator()
    for _ in range(2):
        wav = narrate_piece(out, "intro", voice="v", audio_settings={}, narrate=narrator)
    assert wav.is_file() and len(narrator.calls) == 1
    assert C.read_manifest(out).intro.seconds > 0


def test_narrate_piece_without_script_fails(tmp_path):
    from noveltrans.tts.commentary_pipeline import narrate_piece

    with pytest.raises(CommentaryError, match="Chưa có"):
        narrate_piece(tmp_path / "p.mp4", "outro", voice="v", audio_settings={},
                      narrate=FakeNarrator())


def test_cached_summaries_reads_db_only(project, tmp_path):
    from noveltrans.tts.commentary_pipeline import cached_summaries, write_part_scripts

    assert [s for _i, _l, s in cached_summaries(project, project.chapters())] == [None] * 3
    write_part_scripts(project, project.chapters(), tmp_path / "p" / "p.mp4",
                       complete=FakeLLM(), novel_title="K", channel="F", part_num=1)
    rows = cached_summaries(project, project.chapters())
    assert [i for i, _l, _s in rows] == [0, 1, 2] and all(s for _i, _l, s in rows)


def test_description_keeps_the_rendered_length_after_a_revoice(project, tmp_path):
    from noveltrans.tts.commentary_pipeline import narrate_piece, save_script

    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, FakeLLM(), FakeNarrator())
    C.set_in_video(out, True)
    rendered = C.commentary_segments(out, rendered_only=True)[0].seconds
    save_script(out, "intro", "Bản sửa.\n\nMột đoạn giới thiệu khác hẳn cho phần này.")
    narrator = FakeNarrator()
    narrator.calls = ["x"] * 5  # a different length than the rendered take
    narrate_piece(out, "intro", voice="Ngọc Lan", audio_settings={"speed": 1.0},
                  narrate=narrator)
    assert C.read_manifest(out).intro.seconds != rendered
    assert C.commentary_segments(out, rendered_only=True)[0].seconds == rendered
    C.set_in_video(out, True)  # the next render picks up the new take
    assert C.commentary_segments(out, rendered_only=True)[0].seconds != rendered
