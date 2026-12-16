"""Feature 140 — `VideoWorker` wraps each part in its intro and channel commentary.

The AI, the voice and ffmpeg are stubbed: what is checked is the order of the segments
handed to the renderer, that a failure stops the run before any encode, and that the
manifest records whether the video really contains the commentary.
"""

from __future__ import annotations

import wave
from pathlib import Path

import pytest

from noveltrans.storage.project import NovelProject
from noveltrans.tts import commentary as C
from noveltrans.tts.commentary_pipeline import CommentaryError
from noveltrans.tts.merge import MergeSegment

VOICE = "Ngọc Lan"


def _wav(path: Path, seconds: float = 0.5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * int(8000 * seconds))


@pytest.fixture
def project_path(library_dir, sample_meta, sample_refs) -> Path:
    project = NovelProject.create(library_dir, sample_meta, sample_refs[:2])
    for idx in range(2):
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

    def complete(self, prompt: str) -> str:  # never reached: the pipeline is stubbed
        raise AssertionError


@pytest.fixture
def stubs(monkeypatch):
    rendered: list[list[MergeSegment]] = []
    prepared: list[Path] = []

    def fake_render(segments, image_path, out_path, *a, **k):
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"mp4")
        rendered.append(list(segments))

    def fake_prepare(project, chapters, out_path, **kw):
        prepared.append(Path(out_path))
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        stem = out_path.stem
        for key in ("intro", "outro"):
            _wav(out_path.parent / f"{stem}.{key}.wav")
        C.write_manifest(out_path, C.CommentaryManifest(
            intro=C.Piece(C.INTRO_TITLE, "h", f"{stem}.intro.wav", "k", 0.5),
            outro=C.Piece(C.OUTRO_TITLE, "h", f"{stem}.outro.wav", "k", 0.5),
            overview="Một phần mở đầu đầy hứa hẹn.",
        ))
        return C.commentary_segments(out_path, speaker=kw["channel"])

    monkeypatch.setattr("noveltrans.tts.video.render_video", fake_render)
    monkeypatch.setattr(
        "noveltrans.tts.commentary_pipeline.prepare_part_commentary", fake_prepare)
    monkeypatch.setattr("noveltrans.translators.get_translator",
                        lambda *a, **k: _Translator())
    return rendered, prepared


def _worker(tmp_path, project_path, **kw):
    from noveltrans.gui.workers import VideoWorker

    image = tmp_path / "bg.png"
    image.write_bytes(b"img")
    kw.setdefault("ai_params", {"engine_name": "claude", "model": "m"})
    return VideoWorker(project_path, voice=VOICE, mode="all", image_path=image,
                       credit="Fox Novel", **kw)


def _run(worker):
    failures, done = [], []
    worker.failed.connect(failures.append)
    worker.finished_ok.connect(done.append)
    worker.run()
    return failures, done


def test_segments_are_wrapped_in_intro_and_commentary(qapp, tmp_path, project_path, stubs):
    rendered, prepared = stubs
    failures, done = _run(_worker(tmp_path, project_path, commentary=True))
    assert failures == [] and done == [1]
    titles = [s.title for s in rendered[0]]
    assert titles[0] == C.INTRO_TITLE and titles[-1] == C.OUTRO_TITLE
    assert len(titles) == 4
    assert rendered[0][0].speaker == "Fox Novel"
    out = prepared[0]
    assert C.read_manifest(out).in_video is True
    desc = (out.parent / f"{out.stem}.txt").read_text(encoding="utf-8")
    assert "Nội dung phần này: Một phần mở đầu đầy hứa hẹn." in desc
    assert "0:00 Giới thiệu" in desc


def test_ai_failure_stops_before_any_render(qapp, tmp_path, project_path, stubs, monkeypatch):
    rendered, _prepared = stubs

    def boom(*a, **k):
        raise CommentaryError("AI không viết được lời bình luận: quá ngắn")

    monkeypatch.setattr("noveltrans.tts.commentary_pipeline.prepare_part_commentary", boom)
    failures, done = _run(_worker(tmp_path, project_path, commentary=True))
    assert rendered == [] and done == []
    assert "lời bình luận" in failures[0] and "Toàn bộ" in failures[0]


def test_missing_ai_engine_is_reported(qapp, tmp_path, project_path, stubs):
    rendered, _ = stubs
    failures, _ = _run(_worker(tmp_path, project_path, commentary=True, ai_params={}))
    assert rendered == [] and "engine AI" in failures[0]


def test_off_renders_plain_and_marks_old_manifest(qapp, tmp_path, project_path, stubs):
    rendered, prepared = stubs
    _run(_worker(tmp_path, project_path, commentary=True))
    out = prepared[0]
    rendered.clear()
    failures, _ = _run(_worker(tmp_path, project_path, commentary=False))
    assert failures == []
    assert [s.title for s in rendered[0]] == ["Chương 1", "Chương 2"]
    assert len(prepared) == 1
    assert C.read_manifest(out).in_video is False
    assert C.commentary_segments(out, rendered_only=True) == (None, None)


# ------------------------------------------------------------------ the video tab


def _tab(tmp_path):
    from PySide6.QtCore import QSettings

    from noveltrans.config import AppConfig
    from noveltrans.gui.tab_video import VideoTab

    config = AppConfig()
    config._s = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    config.library_dir = tmp_path / "library"
    return VideoTab(config), config


def test_tab_option_is_on_by_default(qapp, tmp_path):
    tab, config = _tab(tmp_path)
    assert config.video_commentary is True
    assert tab.commentary_check.isChecked()
    assert tab._commentary_on("Ngọc Lan") is True
    tab.shutdown()


def test_tab_never_adds_commentary_to_the_source_edition(qapp, tmp_path):
    from noveltrans.gui.tab_video import SOURCE_AUDIO_KEY

    tab, _ = _tab(tmp_path)
    assert tab._commentary_on(SOURCE_AUDIO_KEY) is False
    tab.shutdown()


def test_tab_requires_a_writing_ai_engine(qapp, tmp_path):
    from noveltrans.config import LLM_ENGINES

    tab, _ = _tab(tmp_path)
    index = tab.ai_engine_combo.findData(next(iter(LLM_ENGINES)))
    tab.ai_engine_combo.setCurrentIndex(index)
    assert tab._commentary_problem() == ""
    other = next((i for i in range(tab.ai_engine_combo.count())
                  if tab.ai_engine_combo.itemData(i) not in LLM_ENGINES), None)
    if other is not None:
        tab.ai_engine_combo.setCurrentIndex(other)
        assert "engine AI" in tab._commentary_problem()
    tab.shutdown()


def test_tab_confirm_note_follows_the_checkbox(qapp, tmp_path):
    tab, _ = _tab(tmp_path)
    assert "bình luận của kênh" in tab._commentary_note()
    tab.commentary_check.setChecked(False)
    assert tab._commentary_note() == ""
    tab.shutdown()


# ------------------------------------------------------------------ the preview window


class _WritingTranslator:
    supports_completion = True

    def complete(self, prompt: str) -> str:
        if prompt.startswith("Tóm tắt chương"):
            return "Lâm Phong lên núi bái sư và vượt qua thử thách đầu tiên của tông môn."
        if "lời giới thiệu" in prompt:
            return "Ở phần này, Lâm Phong rời làng để vào tông môn tu luyện. " * 6
        return "Phần này cho thấy Lâm Phong trưởng thành qua từng thử thách, các bạn ạ. " * 30


def test_preview_worker_writes_scripts(qapp, tmp_path, project_path, monkeypatch):
    from noveltrans.gui.workers import CommentaryPreviewWorker

    monkeypatch.setattr("noveltrans.translators.get_translator",
                        lambda *a, **k: _WritingTranslator())
    out = tmp_path / "part" / "part.mp4"
    worker = CommentaryPreviewWorker(
        project_path, [0, 1], out, job="scripts", novel_title="K", channel="Fox Novel",
        part_num=3, ai_params={"engine_name": "claude"})
    got, failures = [], []
    worker.scripts_ready.connect(got.append)
    worker.failed.connect(failures.append)
    worker.run()
    assert failures == []
    assert got[0]["intro"].startswith("Chào mừng các bạn đến với kênh Fox Novel. Đây là phần 3")
    assert (out.parent / "part.outro.txt").is_file()


def test_preview_worker_reports_missing_engine(qapp, tmp_path, project_path):
    from noveltrans.gui.workers import CommentaryPreviewWorker

    worker = CommentaryPreviewWorker(
        project_path, [0, 1], tmp_path / "p.mp4", job="scripts", novel_title="K",
        channel="F", part_num=1, ai_params={})
    failures = []
    worker.failed.connect(failures.append)
    worker.run()
    assert "engine AI" in failures[0]


def test_dialog_loads_edits_and_saves(qapp, tmp_path, project_path):
    from noveltrans.gui.commentary_dialog import CommentaryDialog
    from noveltrans.tts.commentary_pipeline import read_scripts

    project = NovelProject.open(project_path)
    out = tmp_path / "part" / "part.mp4"
    dialog = CommentaryDialog(
        project, project.chapters(), out, title="Phần 1", novel_title="K",
        channel="F", part_num=1, ai_params={}, voice=VOICE, tts_settings={"speed": 1.0})
    assert dialog.summary_table.rowCount() == 2
    assert "chưa tóm tắt" in dialog.summary_table.item(0, 1).text()
    assert not dialog.save_button.isEnabled()
    assert not dialog.listen_buttons["intro"].isEnabled()
    dialog.editors["outro"].setPlainText("Lời bình của tôi.")
    assert dialog.save_button.isEnabled() and "chưa lưu" in dialog.notes["outro"].text()
    dialog._save()
    assert read_scripts(out)["outro"] == "Lời bình của tôi."
    assert not dialog.save_button.isEnabled()
    dialog._on_scripts_ready({"intro": "Giới thiệu.", "outro": "Bình luận."})
    assert dialog.editors["intro"].toPlainText() == "Giới thiệu."
    assert not dialog._dirty("intro")
    project.close()


def test_length_note_flags_off_target():
    from noveltrans.gui.commentary_dialog import length_note

    assert "⚠️" not in length_note("a" * 2250, (120, 180))  # 150 s
    assert "⚠️" in length_note("a" * 300, (120, 180))
    assert "mục tiêu 30–60 giây" in length_note("a" * 600, (30, 60))
