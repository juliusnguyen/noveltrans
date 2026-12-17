"""Feature 140 — the channel's short notes after every N chapters ("Bình luận chương").

The pure helpers (grouping, interleaving, folding into the description), the pipeline's
caching rules with a fake LLM and narrator, the render order in `VideoWorker`, and the
tab / preview-window plumbing.
"""

from __future__ import annotations

import wave
from pathlib import Path

import pytest

from noveltrans.models import ChapterRef, NovelMeta
from noveltrans.storage.project import NovelProject
from noveltrans.tts import chapter_notes as N
from noveltrans.tts import commentary as C
from noveltrans.tts.commentary_pipeline import (
    CommentaryError,
    prepare_part_notes,
    write_part_notes,
)
from noveltrans.tts.merge import MergeSegment

NOTE_BODY = ("Chương vừa rồi mình rất thích cách Lâm Phong giữ bình tĩnh trước sư huynh. "
             * 6).strip()  # ~460 characters: inside the default 30–45 s bounds
VOICE = "Ngọc Lan"


def _wav(path: Path, seconds: float = 0.5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * int(8000 * seconds))


# ------------------------------------------------------------------ pure helpers


class _Ch:
    def __init__(self, index):
        self.index = index


def test_plan_groups_chunks_and_skips_the_last():
    chapters = [_Ch(i) for i in range(5)]
    groups = N.plan_groups(chapters, 2, skip_last=False)
    assert [[c.index for c in g] for g in groups] == [[0, 1], [2, 3], [4]]
    assert len(N.plan_groups(chapters, 2, skip_last=True)) == 2
    assert len(N.plan_groups(chapters, 0, skip_last=False)) == 5  # clamped to 1
    assert N.plan_groups([_Ch(0)], 1, skip_last=True) == []


def test_note_title_and_key():
    assert N.note_title(5, 5) == "Bình luận chương 5"
    assert N.note_title(5, 7) == "Bình luận chương 5–7"
    assert N.note_key(5, 7) == "note-5-7"


def test_interleave_and_fold_notes():
    chapters = [MergeSegment(path="", seconds=10.0, title=f"C{i}") for i in (1, 2, 3)]
    note = MergeSegment(path="", seconds=3.0, title="Bình luận chương 2", kind=N.NOTE_KIND)
    mixed = N.interleave(chapters, {2: note}, [1, 2, 3])
    assert [s.title for s in mixed] == ["C1", "C2", "Bình luận chương 2", "C3"]
    folded = N.fold_notes(mixed)
    assert [s.title for s in folded] == ["C1", "C2", "C3"]
    assert [s.seconds for s in folded] == [10.0, 13.0, 10.0]


def test_prompt_asks_for_a_short_spoken_note():
    prompt = N.build_note_prompt(novel_title="Kiếm Lai", channel="Fox Novel",
                                 span="chương 3", digest="Chương 3: …",
                                 previous=["Chương vừa rồi mình rất"])
    assert "chương 3" in prompt and "30–45 giây" in prompt
    assert "mở đầu khác đi" in prompt


def test_rendered_notes_follow_the_render(tmp_path):
    out = tmp_path / "p" / "p.mp4"
    assert N.rendered_notes(out) == {}
    N.write_notes_manifest(out, N.NotesManifest(notes=[
        N.Note(first=1, last=2, title="x", seconds=25.0)]))
    assert N.rendered_notes(out) == {}  # not in the video yet
    N.set_notes_in_video(out, True)
    assert {k: n.video_seconds for k, n in N.rendered_notes(out).items()} == {2: 25.0}
    N.set_notes_in_video(out, False)
    assert N.rendered_notes(out) == {}


def test_broken_notes_manifest_reads_as_absent(tmp_path):
    (tmp_path / "p.notes.json").write_text("{nope", encoding="utf-8")
    assert N.read_notes_manifest(tmp_path / "p.mp4") is None


# ------------------------------------------------------------------ pipeline


@pytest.fixture
def project(library_dir) -> NovelProject:
    meta = NovelMeta(url="https://example.com/n/141", site="example", title="测试")
    refs = [ChapterRef(index=i, title=f"第{i + 1}章", url=f"https://example.com/{i}")
            for i in range(4)]
    project = NovelProject.create(library_dir, meta, refs)
    for idx in range(4):
        project.save_content(idx, f"原文{idx}。")
        project.save_translation(idx, f"Chương {idx + 1}", f"Bản dịch chương {idx + 1}.",
                                 "vi", "Google")
    yield project
    project.close()


class NoteLLM:
    def __init__(self, fail_after: int | None = None):
        self.prompts: list[str] = []
        self.fail_after = fail_after

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if prompt.startswith("Tóm tắt chương"):
            return "Lâm Phong lên núi bái sư, gặp sư huynh và vượt qua thử thách đầu tiên."
        notes = self.count("Bạn là người dẫn")
        if self.fail_after is not None and notes > self.fail_after:
            return "ngắn"
        return NOTE_BODY

    def count(self, prefix: str) -> int:
        return sum(1 for p in self.prompts if p.startswith(prefix))


class FakeNarrator:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, script: str, wav: Path) -> float:
        self.calls.append(script)
        _wav(wav)
        return 20.0 + len(self.calls)


def _prepare(project, out, llm, narrator, every=1, skip_last=True):
    return prepare_part_notes(
        project, project.chapters(), out, every=every, skip_last=skip_last,
        novel_title="Kiếm Lai", channel="Fox Novel", voice=VOICE,
        audio_settings={"speed": 1.0}, complete=llm, narrate=narrator)


def test_prepare_writes_one_note_per_group(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    llm, narrator = NoteLLM(), FakeNarrator()
    segments = _prepare(project, out, llm, narrator, every=1, skip_last=True)
    assert sorted(segments) == [1, 2, 3]  # no note after the last chapter (outro follows)
    seg = segments[2]
    assert seg.title == "Bình luận về: Chương 2"
    assert (seg.speaker, seg.kind) == ("Fox Novel", "note")
    assert seg.seconds > 0 and Path(seg.path).is_file()
    assert (out.parent / "part.note-2-2.txt").read_text(encoding="utf-8").strip() == NOTE_BODY
    assert llm.count("Tóm tắt chương") == 4
    assert len(narrator.calls) == 3
    assert "mở đầu khác đi" in llm.prompts[-1]  # later notes avoid the same opening


def test_groups_of_two_without_outro(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    segments = _prepare(project, out, NoteLLM(), FakeNarrator(), every=2, skip_last=False)
    assert sorted(segments) == [2, 4]
    assert segments[4].title == "Bình luận về: Chương 3–4"


def test_second_run_reuses_everything(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, NoteLLM(), FakeNarrator())
    llm, narrator = NoteLLM(), FakeNarrator()
    _prepare(project, out, llm, narrator)
    assert llm.prompts == [] and narrator.calls == []


def test_changed_chapter_rewrites_only_its_note(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, NoteLLM(), FakeNarrator())
    project.edit_translation(1, text="Bản dịch đã sửa của chương 2.")
    llm, narrator = NoteLLM(), FakeNarrator()
    _prepare(project, out, llm, narrator)
    assert llm.count("Tóm tắt chương") == 1
    assert llm.count("Bạn là người dẫn") == 1
    assert narrator.calls == []  # same text → same audio key → reused


def test_hand_edited_note_is_kept(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, NoteLLM(), FakeNarrator())
    mine = "Lời bình chương hai do chính mình viết, các bạn thấy sao? " * 5
    (out.parent / "part.note-2-2.txt").write_text(mine, encoding="utf-8")
    project.edit_translation(1, text="Bản dịch đã sửa của chương 2.")
    llm, narrator = NoteLLM(), FakeNarrator()
    _prepare(project, out, llm, narrator)
    assert llm.count("Bạn là người dẫn") == 0
    assert narrator.calls == [mine.strip()]


def test_rewrite_forces_one_note(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, NoteLLM(), FakeNarrator())
    llm = NoteLLM()
    write_part_notes(project, project.chapters(), out, every=1, skip_last=True,
                     novel_title="K", channel="F", complete=llm, rewrite=("note-1-1",))
    assert llm.count("Bạn là người dẫn") == 1 and "chương 1" in llm.prompts[-1]


def test_a_failure_halfway_keeps_the_written_notes(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    with pytest.raises(CommentaryError):
        write_part_notes(project, project.chapters(), out, every=1, skip_last=True,
                         novel_title="K", channel="F", complete=NoteLLM(fail_after=1))
    llm = NoteLLM()
    write_part_notes(project, project.chapters(), out, every=1, skip_last=True,
                     novel_title="K", channel="F", complete=llm)
    assert llm.count("Bạn là người dẫn") == 2  # only the two never written


# ------------------------------------------------------------------ the render


@pytest.fixture
def project_path(library_dir, sample_meta, sample_refs) -> Path:
    project = NovelProject.create(library_dir, sample_meta, sample_refs[:3])
    for idx in range(3):
        project.save_content(idx, f"原文{idx}。")
        project.save_translation(idx, f"Chương {idx + 1}", f"Bản dịch {idx}.", "vi", "Google")
        rel = f"exports/audio/{idx + 1:04d}.wav"
        _wav(project.path / rel)
        project.save_audio(idx, rel, VOICE, 0.5, "translated",
                           text_hash=project.chapter(idx).audio_fingerprint(True))
    path = project.path
    project.close()
    return path


class _Translator:
    supports_completion = True

    def complete(self, prompt: str) -> str:
        if prompt.startswith("Tóm tắt chương"):
            return "Lâm Phong lên núi bái sư, gặp sư huynh và vượt qua thử thách đầu tiên."
        return NOTE_BODY


@pytest.fixture
def render_stubs(monkeypatch):
    rendered: list[list[MergeSegment]] = []

    def fake_render(segments, image_path, out_path, *a, **k):
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"mp4")
        rendered.append(list(segments))

    class _Narrator:
        def __init__(self, *a, **k):
            self.audio_settings = {"speed": 1.0}

        def narrate(self, script, wav):
            _wav(wav)
            return 0.5

        def release(self):
            pass

    monkeypatch.setattr("noveltrans.tts.video.render_video", fake_render)
    monkeypatch.setattr("noveltrans.gui.workers.LazyNarrator", _Narrator)
    monkeypatch.setattr("noveltrans.translators.get_translator",
                        lambda *a, **k: _Translator())
    return rendered


def _run_worker(tmp_path, project_path, **kw):
    from noveltrans.gui.workers import VideoWorker

    image = tmp_path / "bg.png"
    image.write_bytes(b"img")
    worker = VideoWorker(project_path, voice=VOICE, mode="all", image_path=image,
                         credit="Fox Novel", ai_params={"engine_name": "claude"}, **kw)
    failures, files = [], []
    worker.failed.connect(failures.append)
    worker.file_done.connect(files.append)
    worker.run()
    return failures, files


def test_worker_puts_notes_after_their_chapters(qapp, tmp_path, project_path, render_stubs):
    failures, files = _run_worker(tmp_path, project_path, chapter_notes=True, notes_every=1)
    assert failures == []
    segs = render_stubs[0]
    kinds = [s.kind for s in segs]
    assert kinds == ["", "note", "", "note", "", "note"]  # no outro → the last one too
    assert segs[1].speaker == "Fox Novel" and segs[1].title.startswith("Bình luận về: ")
    out = Path(files[0])
    assert {k: n.video_seconds for k, n in N.rendered_notes(out).items()} == \
        {1: 0.5, 2: 0.5, 3: 0.5}
    desc = (out.parent / f"{out.stem}.txt").read_text(encoding="utf-8")
    assert "Bình luận về" not in desc  # folded into the chapters in the index


def test_worker_without_notes_marks_them_out_of_the_video(qapp, tmp_path, project_path,
                                                          render_stubs):
    _f, files = _run_worker(tmp_path, project_path, chapter_notes=True, notes_every=2)
    assert len(render_stubs[0]) == 5
    _run_worker(tmp_path, project_path)
    assert all(s.kind == "" for s in render_stubs[1])
    assert N.rendered_notes(Path(files[0])) == {}


# ------------------------------------------------------------------ tab / preview


def _tab(tmp_path):
    from PySide6.QtCore import QSettings

    from noveltrans.config import AppConfig
    from noveltrans.gui.tab_video import VideoTab

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    config.library_dir = tmp_path / "library"
    return VideoTab(config), config


def test_tab_notes_are_off_by_default_and_follow_the_box(qapp, tmp_path):
    tab, config = _tab(tmp_path)
    assert config.video_chapter_notes is False and config.video_chapter_notes_every == 1
    assert not tab.notes_check.isChecked() and not tab.notes_every.isEnabled()
    assert tab._notes_on("Ngọc Lan") is False
    tab.commentary_check.setChecked(False)
    assert tab._commentary_note() == ""
    tab.notes_check.setChecked(True)
    tab.notes_every.setValue(3)
    assert tab.notes_every.isEnabled() and tab._notes_on("Ngọc Lan")
    assert "Sau mỗi 3 chương" in tab._commentary_note()
    tab.shutdown()


def test_tab_never_adds_notes_to_the_source_edition(qapp, tmp_path):
    from noveltrans.gui.tab_video import SOURCE_AUDIO_KEY

    tab, _ = _tab(tmp_path)
    tab.notes_check.setChecked(True)
    assert tab._notes_on(SOURCE_AUDIO_KEY) is False
    tab.shutdown()


def test_preview_worker_writes_notes_only(qapp, tmp_path, project_path, monkeypatch):
    from noveltrans.gui.workers import CommentaryPreviewWorker

    monkeypatch.setattr("noveltrans.translators.get_translator",
                        lambda *a, **k: _Translator())
    out = tmp_path / "part" / "part.mp4"
    worker = CommentaryPreviewWorker(
        project_path, [0, 1, 2], out, job="scripts", novel_title="K", channel="F",
        part_num=1, ai_params={"engine_name": "claude"}, with_commentary=False,
        notes_every=2, notes_skip_last=False)
    got, failures = [], []
    worker.scripts_ready.connect(got.append)
    worker.failed.connect(failures.append)
    worker.run()
    assert failures == []
    assert got[0]["note-1-2"] == NOTE_BODY and got[0]["note-3-3"] == NOTE_BODY
    assert got[0]["intro"] == "" and not (out.parent / "part.intro.txt").exists()


def test_preview_worker_reads_a_hand_written_note(qapp, tmp_path, project_path,
                                                  monkeypatch):
    from noveltrans.gui.workers import CommentaryPreviewWorker

    class _Narrator:
        def __init__(self, *a, **k):
            self.audio_settings = {"speed": 1.0}

        def narrate(self, script, wav):
            _wav(wav)
            return 0.5

        def release(self):
            pass

    monkeypatch.setattr("noveltrans.gui.workers.LazyNarrator", _Narrator)
    out = tmp_path / "part" / "part.mp4"
    out.parent.mkdir(parents=True)
    (out.parent / "part.note-1-1.txt").write_text("Lời bình tự viết.", encoding="utf-8")
    worker = CommentaryPreviewWorker(
        project_path, [0, 1, 2], out, job="narrate", key="note-1-1", novel_title="K",
        channel="F", part_num=1, voice=VOICE, notes_every=1, notes_skip_last=True)
    got, failures = [], []
    worker.audio_ready.connect(lambda k, w: got.append((k, w)))
    worker.failed.connect(failures.append)
    worker.run()
    assert failures == []
    assert got == [("note-1-1", str(out.parent / "part.note-1-1.wav"))]
    assert N.read_notes_manifest(out).notes[0].seconds == 0.5


def test_dialog_shows_a_tab_of_notes(qapp, tmp_path, project_path):
    from noveltrans.gui.commentary_dialog import CommentaryDialog

    project = NovelProject.open(project_path)
    out = tmp_path / "part" / "part.mp4"
    out.parent.mkdir(parents=True)
    (out.parent / "part.note-1-1.txt").write_text("Bình chương một.", encoding="utf-8")
    dialog = CommentaryDialog(
        project, project.chapters(), out, title="Phần 1", novel_title="K", channel="F",
        part_num=1, ai_params={}, voice=VOICE, tts_settings={"speed": 1.0},
        notes_every=1, with_commentary=True)
    assert dialog.tabs is not None and dialog.tabs.count() == 2
    assert [k for k, _t in dialog.note_plan] == ["note-1-1", "note-2-2"]
    assert dialog.editors["note-1-1"].toPlainText() == "Bình chương một."
    assert "mục tiêu 30–45 giây" in dialog.notes["note-2-2"].text() or \
        "Chưa có" in dialog.notes["note-2-2"].text()
    dialog.editors["note-2-2"].setPlainText("Bình chương hai.")
    dialog._save()
    assert (out.parent / "part.note-2-2.txt").read_text(encoding="utf-8").strip() == \
        "Bình chương hai."
    project.close()


def test_dialog_without_notes_has_no_tabs(qapp, tmp_path, project_path):
    from noveltrans.gui.commentary_dialog import CommentaryDialog

    project = NovelProject.open(project_path)
    dialog = CommentaryDialog(
        project, project.chapters(), tmp_path / "p" / "p.mp4", title="Phần 1",
        novel_title="K", channel="F", part_num=1, ai_params={}, voice=VOICE,
        tts_settings={})
    assert dialog.tabs is None and set(dialog.editors) == {"intro", "outro"}
    project.close()


def test_scripts_sidecar_names_match_the_dialog(tmp_path):
    note = N.Note(first=3, last=4)
    assert N.script_path(tmp_path / "p.mp4", note) == C.sidecar(tmp_path / "p.mp4",
                                                                ".note-3-4.txt")


# ------------------------------------------------------------------ notes in the index


def test_described_segments_folds_or_lists_notes():
    chapters = [_Ch(i) for i in range(3)]
    for c in chapters:
        c.title, c.translated_title = f"第{c.index + 1}章", f"Chương {c.index + 1}: Tên"
    segs = [MergeSegment(path="", seconds=10.0, title=f"Chương {i}: Tên") for i in (1, 2, 3)]
    notes = {2: N.Note(first=1, last=2, video_seconds=4.0)}
    folded = N.described_segments(segs, chapters, notes, in_index=False)
    assert [s.seconds for s in folded] == [10.0, 14.0, 10.0]
    listed = N.described_segments(segs, chapters, notes, in_index=True)
    assert [s.title for s in listed][2] == "Bình luận về: Chương 1–2"
    assert [s.seconds for s in listed] == [10.0, 10.0, 4.0, 10.0]


def test_note_lines_are_not_counted_as_chapters():
    from noveltrans.tts.description import fit_description, indexed_chapter_count

    lines = ["0:00 Chương 1: A", "0:10 Bình luận về: Chương 1: A", "0:20 Chương 2: B"]
    text, _ = fit_description(["Tên truyện: x", "Mục lục chương:"], lines, ["Tạo bởi: y"])
    assert indexed_chapter_count(text) == 2
    # cut to fit: the "còn N chương nữa" marker counts chapters only
    many = []
    for i in range(1, 200):
        many += [f"{i}:00 Chương {i}: " + "x" * 30, f"{i}:30 Bình luận về: Chương {i}"]
    text, dropped = fit_description(["Tên truyện: x", "Mục lục chương:"], many,
                                    ["Tạo bởi: y"])
    assert dropped and indexed_chapter_count(text) == 199


def test_worker_lists_notes_in_the_index_when_asked(qapp, tmp_path, project_path,
                                                    render_stubs):
    _f, files = _run_worker(tmp_path, project_path, chapter_notes=True, notes_every=1,
                            notes_in_index=True)
    out = Path(files[0])
    desc = (out.parent / f"{out.stem}.txt").read_text(encoding="utf-8")
    index = [line for line in desc.splitlines() if line[:1].isdigit()]
    assert len(index) == 6
    kinds = ["note" if "Bình luận về: " in line else "chapter" for line in index]
    assert kinds == ["chapter", "note"] * 3  # each note right after its chapter


def test_tab_option_rewrites_rendered_descriptions(qapp, tmp_path, project_path,
                                                   render_stubs):
    from types import SimpleNamespace

    tab, config = _tab(tmp_path)
    assert config.video_notes_in_index is False and not tab.notes_index_check.isChecked()
    _f, files = _run_worker(tmp_path, project_path, chapter_notes=True, notes_every=1)
    out = Path(files[0])
    project = NovelProject.open(project_path)
    tab.project = project
    window = SimpleNamespace(first_num=1, last_num=3, chapters=project.chapters())
    plain = tab._part_segments(window, out)
    assert len(plain) == 3 and all(s.kind == "" for s in plain)
    tab.notes_index_check.setChecked(True)
    listed = tab._part_segments(window, out)
    assert [s.kind for s in listed] == ["", "note", "", "note", "", "note"]
    assert listed[1].title.startswith("Bình luận về: ")
    tab.project = None
    project.close()
    tab.shutdown()


# ------------------------------------------------------------------ length target (Settings)


def test_target_clamps_and_sets_the_bounds():
    assert N.clamp_target((40, 20)) == (20, 40)
    assert N.clamp_target((1, 999)) == N.NOTE_SECONDS_RANGE
    assert N.clamp_target("nope") == N.NOTE_TARGET_SECONDS
    assert N.note_chars((20, 40)) == (240, 750)
    assert N.note_chars((60, 60)) == (720, 1125)
    assert N.target_label((30, 30)) == "30 giây"


def test_prompt_follows_the_target():
    prompt = N.build_note_prompt(novel_title="K", channel="F", span="chương 1",
                                 digest="…", previous=[], target=(60, 90))
    assert "168–252 từ" in prompt and "60–90 giây" in prompt


def test_old_manifest_reads_the_default_target(tmp_path):
    import json

    path = tmp_path / "p.notes.json"
    path.write_text(json.dumps({"version": 1, "prompt_version": 1, "notes": []}),
                    encoding="utf-8")
    # written before targets were recorded: read as what they aimed at, not the new default
    assert N.read_notes_manifest(tmp_path / "p.mp4").target == [20, 40]


def test_new_target_rewrites_ai_notes_but_keeps_hand_edits(project, tmp_path):
    out = tmp_path / "part" / "part.mp4"
    _prepare(project, out, NoteLLM(), FakeNarrator())
    mine = "Lời bình chương hai do chính mình viết, các bạn thấy sao? " * 5
    (out.parent / "part.note-2-2.txt").write_text(mine, encoding="utf-8")
    llm = NoteLLM()
    write_part_notes(project, project.chapters(), out, every=1, skip_last=True,
                     novel_title="K", channel="F", complete=llm, target=(15, 50))
    assert llm.count("Bạn là người dẫn") == 2  # notes 1 and 3; the edited 2 is kept
    assert "15–50 giây" in llm.prompts[-1]
    assert N.read_notes_manifest(out).target == [15, 50]
    llm = NoteLLM()
    write_part_notes(project, project.chapters(), out, every=1, skip_last=True,
                     novel_title="K", channel="F", complete=llm, target=(15, 50))
    assert llm.prompts == []


def test_config_note_seconds(tmp_path):
    from PySide6.QtCore import QSettings

    from noveltrans.config import AppConfig

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    assert config.video_note_seconds == (30, 45)
    config.video_note_seconds = (90, 30)
    assert config.video_note_seconds == (30, 90)


def test_tab_confirm_note_shows_the_target(qapp, tmp_path):
    tab, config = _tab(tmp_path)
    config.video_note_seconds = (45, 45)
    tab.notes_check.setChecked(True)
    assert "~45 giây" in tab._commentary_note()
    tab.shutdown()
