"""Feature 136 — nghe thử giọng VieNeu from pre-recorded clips shipped with the app.

The clips are the contract: every voice in PRESET_VOICES has one, no clip is left over from a
removed voice, and they sit inside the package so PyInstaller's collect_data_files ships them.
"""

from __future__ import annotations

import json
from pathlib import Path

from noveltrans.gui import voice_preview_dialog as mod
from noveltrans.gui.voice_preview_dialog import VoicePreviewDialog
from noveltrans.tts import voice_demos
from noveltrans.tts.vieneu import PRESET_VOICES

PRESET_IDS = [vid for _label, vid in PRESET_VOICES]


class TestDemoFiles:
    def test_every_preset_voice_has_a_clip(self):
        missing = [vid for vid in PRESET_IDS if not voice_demos.has_demo(vid)]
        assert missing == []

    def test_no_clip_is_left_over_from_a_removed_voice(self):
        stored = {p.stem for p in voice_demos.DEMO_DIR.glob("*.mp3")}
        assert stored == set(PRESET_IDS)

    def test_clips_ship_inside_the_package(self):
        package = Path(voice_demos.__file__).resolve().parent
        assert voice_demos.DEMO_DIR.resolve().is_relative_to(package)

    def test_unknown_voice_has_no_clip(self):
        assert not voice_demos.has_demo("Không Có Giọng Này")

    def test_an_empty_clip_counts_as_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(voice_demos, "DEMO_DIR", tmp_path)
        (tmp_path / "Trúc Ly.mp3").write_bytes(b"")
        assert not voice_demos.has_demo("Trúc Ly")
        (tmp_path / "Trúc Ly.mp3").write_bytes(b"ID3")
        assert voice_demos.has_demo("Trúc Ly")


class TestVoiceList:
    def test_preset_list_matches_the_bundled_vieneu_json(self):
        import vieneu
        from vieneu.v3turbo import sorted_voices, voice_label

        data = json.loads(
            (Path(vieneu.__file__).parent / "assets" / "voices_v3_turbo.json").read_text(
                encoding="utf-8"
            )
        )
        expected = [(voice_label(n, v), n) for n, v in sorted_voices(data["presets"])]
        assert PRESET_VOICES == expected

    def test_featured_voices_come_first_and_are_starred(self):
        assert PRESET_VOICES[0][0].startswith("⭐ ")
        assert all(label.startswith("⭐ ") for label, _ in PRESET_VOICES[:5])


class TestDialog:
    VOICES = [("Hải Đăng — Nam", "Hải Đăng"), ("Trúc Ly — Nữ", "Trúc Ly")]

    def test_every_voice_has_its_own_play_button_and_current_is_selected(self, qapp):
        dialog = VoicePreviewDialog(self.VOICES, "Trúc Ly")
        assert dialog.table.rowCount() == 2
        assert set(dialog._buttons) == {"Hải Đăng", "Trúc Ly"}
        assert dialog.table.currentRow() == 1

    def test_every_preset_has_an_enabled_play_button(self, qapp):
        dialog = VoicePreviewDialog(PRESET_VOICES, "")
        assert all(b.isEnabled() for b in dialog._buttons.values())
        assert all(b.text() == "▶ Nghe" for b in dialog._buttons.values())

    def test_a_voice_without_a_clip_is_disabled_and_says_so(self, qapp, tmp_path, monkeypatch):
        monkeypatch.setattr(voice_demos, "DEMO_DIR", tmp_path)
        dialog = VoicePreviewDialog(self.VOICES, "")
        assert not dialog._buttons["Trúc Ly"].isEnabled()
        dialog._play("Trúc Ly")
        assert "Chưa có file" in dialog.status.text()

    def test_play_uses_the_bundled_clip(self, qapp, monkeypatch):
        played = []
        monkeypatch.setattr(mod.QMediaPlayer, "play", lambda self: played.append(True))
        dialog = VoicePreviewDialog(PRESET_VOICES, "")
        dialog._play("Hải Đăng")
        assert played == [True]
        assert dialog.status.text() == "Đang phát: Hải Đăng"
        assert dialog._player.source().toLocalFile() == str(voice_demos.demo_path("Hải Đăng"))

    def test_choose_returns_the_selected_voice(self, qapp):
        dialog = VoicePreviewDialog(self.VOICES, "Trúc Ly")
        dialog.table.selectRow(0)
        dialog._choose_selected()
        assert dialog.selected_voice == "Hải Đăng"
