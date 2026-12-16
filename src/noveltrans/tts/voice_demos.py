"""Nghe thử giọng VieNeu: pre-recorded demo clip for each voice, shipped with the app.

Every voice in `PRESET_VOICES` has one MP3 in `voice_demos/`, all reading the same sentence
(`PREVIEW_TEXT`), so voices are compared on identical text. The clips are recorded once with the
bundled engine and packaged with the app, so ▶ plays instantly and needs no model, no network
and no ffmpeg at play time.

Regenerate them when the voice list changes (new vieneu version, new preset):

    python -m noveltrans.tts --out src/noveltrans/tts/voice_demos --text "$(python -c \
        'from noveltrans.tts.voice_demos import PREVIEW_TEXT; print(PREVIEW_TEXT)')"

A voice with no clip yields `has_demo() == False`, and the dialog disables its ▶ instead of
rendering on the spot.

Pure: no Qt, no model. The dialog is in `gui/voice_preview_dialog.py`.
"""

from __future__ import annotations

from pathlib import Path

# The same sentence for every voice. Changing it means regenerating every clip.
PREVIEW_TEXT = (
    "Giang Dư nhìn vết bầm tím trên cổ tay, trong đầu hiện ra cảnh hôm nay. "
    "Phó Thanh Từ khẽ cau mày, giọng nói trầm xuống: đừng để bị thương thêm lần nữa."
)

DEMO_DIR = Path(__file__).resolve().parent / "voice_demos"


def demo_path(voice_id: str) -> Path:
    """Where the clip for `voice_id` is. The file may not exist; check `has_demo`."""
    return DEMO_DIR / f"{voice_id}.mp3"


def has_demo(voice_id: str) -> bool:
    path = demo_path(voice_id)
    return path.is_file() and path.stat().st_size > 0


def demo_for(voice_id: str) -> Path | None:
    """The clip ▶ Nghe plays for `voice_id`, or None: a preset's bundled MP3, or a voice
    clone's own demo (read when it was created, see `tts/custom_voices.py`)."""
    from noveltrans.tts import custom_voices

    if custom_voices.is_clone_id(voice_id):
        voice = custom_voices.get_custom_voice(voice_id)
        return voice.demo_path if voice else None
    return demo_path(voice_id) if has_demo(voice_id) else None
