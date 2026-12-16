"""Voice clones (feature 139): storage, the engine, the reference sample, the worker, the
dialogs. No real model is loaded: vieneu is a MagicMock."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf

from noveltrans.errors import TtsError
from noveltrans.tts import custom_voices, get_tts_engine
from noveltrans.tts.convert import ffmpeg_available, prepare_reference_audio

EMB = np.linspace(-1, 1, 192).astype(np.float32)
CODES = np.arange(20 * 16, dtype=np.int64).reshape(20, 16) % 1000


def _save(name="Giọng thử", demo=None):
    return custom_voices.save_custom_voice(
        custom_voices.new_voice_id(), name, EMB, CODES, None, demo, source_name="a.wav")


def _wav(path: Path, seconds: float, sr: int = 44100, channels: int = 2) -> Path:
    t = np.arange(int(seconds * sr)) / sr
    tone = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    sf.write(str(path), np.stack([tone] * channels, axis=1) if channels > 1 else tone, sr)
    return path


# -- storage ----------------------------------------------------------------------


def test_save_and_load_a_clone(_isolate_custom_voices):
    voice = _save()
    assert voice.id.startswith("clone:") and ":" not in voice.folder.name
    assert voice.folder.parent == _isolate_custom_voices
    assert voice.label == "🎙 Giọng thử (giọng nhân bản)"
    ref = custom_voices.load_voice_ref(voice.id)
    assert ref["speaker_emb"].dtype == np.float32 and ref["speaker_emb"].shape == (192,)
    np.testing.assert_allclose(ref["speaker_emb"], EMB, atol=1e-6)
    assert ref["codes"].dtype == np.int64 and ref["codes"].shape[1] == 16
    assert custom_voices.voice_entries() == [(voice.label, voice.id)]
    data = json.loads((voice.folder / "voice.json").read_text(encoding="utf-8"))
    assert data["format"] == 1 and data["source_name"] == "a.wav"


def test_broken_folders_are_skipped(_isolate_custom_voices):
    good = _save()
    (_isolate_custom_voices / "deadbeef").mkdir()
    (_isolate_custom_voices / "deadbeef" / "voice.json").write_text("{not json", encoding="utf-8")
    (_isolate_custom_voices / "cafe0000").mkdir()  # no voice.json at all
    assert [v.id for v in custom_voices.list_custom_voices()] == [good.id]


def test_rename_keeps_the_id_and_refuses_bad_names():
    a, b = _save("Một"), _save("Hai")
    renamed = custom_voices.rename_custom_voice(a.id, "Ba")
    assert renamed.id == a.id and custom_voices.get_custom_voice(a.id).name == "Ba"
    with pytest.raises(TtsError, match="Đã có"):
        custom_voices.rename_custom_voice(a.id, "hai")  # case-insensitive clash with b
    with pytest.raises(TtsError, match="đặt tên"):
        custom_voices.rename_custom_voice(b.id, "   ")
    assert custom_voices.validate_name("x" * 61)


def test_delete_removes_the_voice():
    voice = _save()
    custom_voices.delete_custom_voice(voice.id)
    assert custom_voices.get_custom_voice(voice.id) is None
    assert not voice.folder.exists()


def test_load_voice_ref_reports_missing_and_malformed_clones():
    with pytest.raises(TtsError, match="Không đọc được"):
        custom_voices.load_voice_ref("clone:00000000")
    voice = _save()
    data = json.loads((voice.folder / "voice.json").read_text(encoding="utf-8"))
    data["speaker_emb"] = data["speaker_emb"][:100]
    (voice.folder / "voice.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(TtsError, match="sai định dạng"):
        custom_voices.load_voice_ref(voice.id)


def test_ids_cannot_escape_the_voices_folder():
    with pytest.raises(TtsError):
        custom_voices.load_voice_ref("clone:../../etc")
    assert custom_voices.get_custom_voice("clone:../x") is None


def test_demo_for_routes_clones_to_their_own_demo(tmp_path):
    from noveltrans.tts.voice_demos import demo_for

    demo = tmp_path / "demo.mp3"
    demo.write_bytes(b"ID3fake")
    with_demo, without = _save("Có demo", demo), _save("Không demo")
    assert demo_for(with_demo.id) == with_demo.folder / "demo.mp3"
    assert demo_for(without.id) is None
    assert demo_for("clone:00000000") is None


# -- the reference sample -----------------------------------------------------------


@pytest.mark.parametrize("use_ffmpeg", [False, True])
def test_prepare_reference_audio(tmp_path, monkeypatch, use_ffmpeg):
    if use_ffmpeg and not ffmpeg_available():
        pytest.skip("no ffmpeg")
    if not use_ffmpeg:
        monkeypatch.setattr("noveltrans.tts.convert.ffmpeg_available", lambda: False)
    src = _wav(tmp_path / "src.wav", 20.0)
    out = tmp_path / "ref.wav"
    seconds = prepare_reference_audio(src, out, start=5.0, max_seconds=12.0)
    info = sf.info(str(out))
    assert info.channels == 1 and info.samplerate == 48000
    assert seconds == pytest.approx(12.0, abs=0.05)
    assert prepare_reference_audio(src, out, start=17.0) == pytest.approx(3.0, abs=0.05)


def test_prepare_reference_audio_without_ffmpeg_refuses_unreadable_files(tmp_path, monkeypatch):
    monkeypatch.setattr("noveltrans.tts.convert.ffmpeg_available", lambda: False)
    bad = tmp_path / "clip.m4a"
    bad.write_bytes(b"not audio")
    with pytest.raises(TtsError, match="cần ffmpeg"):
        prepare_reference_audio(bad, tmp_path / "ref.wav")


# -- the engine ------------------------------------------------------------------------


def _engine(voice="", default_voice="Ngọc Huyền"):
    mock_tts = MagicMock()
    mock_tts.list_preset_voices.return_value = [("Ngọc Huyền", "Ngọc Huyền"), ("Adam", "Adam")]
    mock_tts._default_voice = default_voice
    mock_tts.encode_reference.return_value = (EMB, CODES)
    mock_tts.infer.return_value = np.zeros(480, np.float32)
    module = MagicMock()
    module.Vieneu.return_value = mock_tts
    engine = get_tts_engine("vieneu", voice=voice, style="doc_truyen")
    with patch.dict(sys.modules, {"vieneu": module}):
        engine.load()
    return engine, mock_tts


def test_a_clone_is_passed_to_infer_as_a_voice_dict():
    voice = _save()
    engine, tts = _engine(voice.id)
    assert engine.voice == voice.id and engine.voice_notice == ""  # not "unavailable"
    engine.synthesize("xin chào")
    kwargs = tts.infer.call_args.kwargs
    assert kwargs["voice"]["speaker_emb"].shape == (192,)
    assert kwargs["voice"]["codes"].shape[1] == 16
    assert "style" not in kwargs  # the clone carries its own style


def test_a_missing_clone_falls_back_to_a_preset_with_a_notice():
    voice = _save("Đã xoá")
    custom_voices.delete_custom_voice(voice.id)
    engine, tts = _engine(voice.id)
    assert engine.voice == "Ngọc Huyền" and "không còn" in engine.voice_notice
    engine.synthesize("xin chào")
    assert tts.infer.call_args.kwargs["voice"] == "Ngọc Huyền"


def test_list_voices_has_presets_then_clones():
    voice = _save()
    engine = get_tts_engine("vieneu")
    before = engine.list_voices()
    assert before[-1] == (voice.label, voice.id) and not before[0][1].startswith("clone:")
    loaded, _ = _engine()
    assert loaded.list_voices()[-1] == (voice.label, voice.id)


def test_enroll_returns_the_embedding_and_codes(tmp_path):
    engine, tts = _engine()
    emb, codes = engine.enroll(tmp_path / "ref.wav", denoise=False)
    assert emb.shape == (192,) and codes.shape == (20, 16)
    tts.encode_reference.assert_called_once_with(str(tmp_path / "ref.wav"), denoise=False)


def test_enroll_reports_failures(tmp_path):
    engine, tts = _engine()
    tts.encode_reference.side_effect = RuntimeError("boom")
    with pytest.raises(TtsError, match="Không nhân bản được giọng: boom"):
        engine.enroll(tmp_path / "ref.wav")
    tts.encode_reference.side_effect = None
    tts.encode_reference.return_value = (np.ones(10), CODES)
    with pytest.raises(TtsError, match="sai định dạng"):
        engine.enroll(tmp_path / "ref.wav")


# -- the worker ------------------------------------------------------------------------


class _FakeEngine:
    def __init__(self, fail_enroll=False, fail_demo=False):
        self.fail_enroll, self.fail_demo = fail_enroll, fail_demo
        self.ref = None

    def load(self):
        pass

    def enroll(self, ref, denoise=True):
        if self.fail_enroll:
            raise TtsError("Không nhân bản được giọng: hỏng")
        return EMB, CODES

    def use_voice_ref(self, ref):
        self.ref = ref

    def synthesize(self, text):
        if self.fail_demo:
            raise TtsError("demo hỏng")
        return np.zeros(4800, np.float32)

    def save_wav(self, samples, path):
        sf.write(str(path), samples, 48000)


def _run_worker(tmp_path, engine, seconds=6.0, name="Giọng mới"):
    from noveltrans.gui.workers import CloneVoiceWorker

    src = _wav(tmp_path / "sample.wav", seconds)
    worker = CloneVoiceWorker(src, name)
    got = {"done": [], "failed": [], "progress": []}
    worker.done.connect(got["done"].append)
    worker.failed.connect(got["failed"].append)
    worker.progress.connect(got["progress"].append)
    with patch("noveltrans.tts.get_tts_engine", return_value=engine):
        worker.run()
    return got


def test_worker_makes_a_voice_with_its_demo(qapp, tmp_path):
    got = _run_worker(tmp_path, _FakeEngine())
    assert not got["failed"] and len(got["done"]) == 1
    voice = custom_voices.get_custom_voice(got["done"][0])
    assert voice.name == "Giọng mới" and voice.reference_path.is_file()
    assert voice.demo_path is not None and 5.5 < voice.ref_seconds < 6.5
    assert any("trích đặc trưng" in p for p in got["progress"])


def test_worker_keeps_the_voice_when_only_the_demo_fails(qapp, tmp_path):
    got = _run_worker(tmp_path, _FakeEngine(fail_demo=True))
    voice = custom_voices.get_custom_voice(got["done"][0])
    assert voice is not None and voice.demo_path is None


def test_worker_failures_leave_nothing_behind(qapp, tmp_path):
    got = _run_worker(tmp_path, _FakeEngine(fail_enroll=True))
    assert got["failed"] == ["Không nhân bản được giọng: hỏng"] and not got["done"]
    assert custom_voices.list_custom_voices() == []


def test_worker_refuses_a_too_short_sample(qapp, tmp_path):
    got = _run_worker(tmp_path, _FakeEngine(), seconds=2.0)
    assert "quá ngắn" in got["failed"][0] and custom_voices.list_custom_voices() == []


# -- dialogs and labels --------------------------------------------------------------


def test_clone_dialog_needs_a_name_a_file_and_consent(qapp, tmp_path):
    from noveltrans.gui.voice_clone_dialog import VoiceCloneDialog

    _save("Đã có")
    dialog = VoiceCloneDialog()
    assert not dialog.create_button.isEnabled()
    dialog.set_source(_wav(tmp_path / "s.wav", 5.0))
    dialog.name_edit.setText("Giọng A")
    assert not dialog.create_button.isEnabled()  # consent missing
    dialog.consent_check.setChecked(True)
    assert dialog.create_button.isEnabled()
    dialog.name_edit.setText("đã có")  # taken
    assert not dialog.create_button.isEnabled() and "Đã có" in dialog.status.text()


def test_voice_picker_lists_clones_with_rename_and_delete(qapp, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from noveltrans.gui.voice_preview_dialog import VoicePreviewDialog

    demo = tmp_path / "demo.mp3"
    demo.write_bytes(b"ID3fake")
    voice = _save("Clone A", demo)
    presets = [("Ngọc Huyền", "Ngọc Huyền")]
    dialog = VoicePreviewDialog(presets + [("cũ", "clone:stale000")], "Ngọc Huyền")
    assert dialog.table.rowCount() == 2  # the stale clone row is replaced by the live list
    assert dialog._buttons[voice.id].isEnabled()
    assert not dialog.delete_button.isEnabled()  # a preset is selected
    dialog.table.selectRow(1)
    assert dialog.rename_button.isEnabled() and dialog.delete_button.isEnabled()
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        dialog._delete_clone()
    assert dialog.voices_changed and dialog.table.rowCount() == 1
    assert custom_voices.get_custom_voice(voice.id) is None


def test_audio_source_label_names_clones():
    from noveltrans.gui.widgets import audio_source_label

    voice = _save("Anh Minh")
    assert audio_source_label(voice.id) == "🎙 Anh Minh (giọng nhân bản)"
    assert audio_source_label("clone:00000000") == "🎙 (giọng nhân bản đã xoá)"
    assert audio_source_label("Ngọc Huyền", {"Ngọc Huyền": "⭐ Ngọc Huyền"}) == "⭐ Ngọc Huyền"


def test_clone_worker_runs_as_a_thread(qapp, tmp_path):
    """Regression: an attribute named `start` hid QThread.start(), so “Tạo giọng” crashed."""
    from PySide6.QtCore import Qt

    from noveltrans.gui.workers import CloneVoiceWorker

    src = _wav(tmp_path / "sample.wav", 5.0)
    worker = CloneVoiceWorker(src, "Giọng thread", start=1.0)
    assert callable(worker.start) and worker.start_at == 1.0
    done = []
    worker.done.connect(done.append, type=Qt.ConnectionType.DirectConnection)
    with patch("noveltrans.tts.get_tts_engine", return_value=_FakeEngine()):
        worker.start()
        assert worker.wait(20000)
    assert len(done) == 1


def test_the_chapter_table_shows_a_clones_name_not_its_id():
    from noveltrans.gui.widgets import voice_display_name

    voice = _save("Anh Minh")
    assert voice_display_name(voice.id) == "🎙 Anh Minh"
    custom_voices.rename_custom_voice(voice.id, "Anh Minh 2")
    assert voice_display_name(voice.id) == "🎙 Anh Minh 2"  # the cache notices the rename
    custom_voices.delete_custom_voice(voice.id)
    assert voice_display_name(voice.id) == "🎙 (giọng đã xoá)"
    assert voice_display_name("Ngọc Huyền") == "Ngọc Huyền" and voice_display_name("") == ""
