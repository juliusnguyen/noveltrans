"""Giọng nhân bản (voice clones) for VieNeu — feature 139.

VieNeu's default v3turbo backend clones a voice from a few seconds of audio, no transcript
needed: `encode_reference(wav)` → `(speaker_emb[192], codes[T, 16])`, and
`infer(text, voice={"speaker_emb": …, "codes": …})` reads with it. That dict has the same
shape as one entry of vieneu's own `voices_v3_turbo.json`, so a saved clone is used exactly
like a preset.

Clones live app-wide (not per library or novel) under `~/.noveltrans/voices/<hex8>/`:

    voice.json      metadata + speaker_emb + codes (format 1)
    reference.wav   the normalised sample, kept to re-enroll if vieneu's format changes
    demo.mp3        PREVIEW_TEXT read in this voice (demo.wav without ffmpeg), for ▶ Nghe

A clone's voice id is `clone:<hex8>` and never changes: it is stored in the config, in each
chapter's `audio_voice` and in audio file names, so renaming only edits `name`. The id's
`:` is not used on disk (Windows forbids it).

Pure: no Qt, no model. The engine side is in `tts/vieneu.py`, the dialog in
`gui/voice_clone_dialog.py`.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from noveltrans.errors import TtsError

logger = logging.getLogger(__name__)

CLONE_PREFIX = "clone:"
FORMAT = 1
REF_MIN_SECONDS = 3.0  # shorter samples clone poorly; refused
REF_MAX_USED = 8.0  # vieneu uses only the first 8 s (after trimming silence)
REF_KEEP_SECONDS = 12.0  # how much of the source is kept as reference.wav
NAME_MAX = 60
EMB_DIM = 192
CODE_BOOKS = 16

VOICE_FILE = "voice.json"
REFERENCE_FILE = "reference.wav"


def voices_dir() -> Path:
    """Where the clones live. A function (not a constant) so tests can redirect it."""
    from noveltrans.storage.state import DEFAULT_STATE_DIR

    return DEFAULT_STATE_DIR / "voices"


def is_clone_id(voice_id: str | None) -> bool:
    return bool(voice_id) and str(voice_id).startswith(CLONE_PREFIX)


def new_voice_id() -> str:
    return CLONE_PREFIX + uuid.uuid4().hex[:8]


def _folder(voice_id: str) -> Path:
    key = voice_id[len(CLONE_PREFIX):] if is_clone_id(voice_id) else voice_id
    if not key or not key.isalnum():  # never let an id walk out of the voices folder
        raise TtsError(f"Mã giọng nhân bản không hợp lệ: {voice_id!r}")
    return voices_dir() / key


@dataclass(frozen=True)
class CustomVoice:
    id: str
    name: str
    created: str
    ref_seconds: float
    denoise: bool
    vieneu_version: str
    folder: Path

    @property
    def label(self) -> str:
        return f"🎙 {self.name} (giọng nhân bản)"

    @property
    def reference_path(self) -> Path:
        return self.folder / REFERENCE_FILE

    @property
    def demo_path(self) -> Path | None:
        for name in ("demo.mp3", "demo.wav"):
            path = self.folder / name
            if path.is_file() and path.stat().st_size > 0:
                return path
        return None


def _read_json(folder: Path) -> dict:
    data = json.loads((folder / VOICE_FILE).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not is_clone_id(data.get("id")):
        raise ValueError("not a voice file")
    return data


def _from_json(data: dict, folder: Path) -> CustomVoice:
    return CustomVoice(
        id=str(data["id"]),
        name=str(data.get("name") or data["id"]),
        created=str(data.get("created") or ""),
        ref_seconds=float(data.get("ref_seconds") or 0.0),
        denoise=bool(data.get("denoise", True)),
        vieneu_version=str(data.get("vieneu_version") or ""),
        folder=folder,
    )


def list_custom_voices() -> list[CustomVoice]:
    """Every readable clone, oldest first. A broken folder is skipped (and logged)."""
    root = voices_dir()
    if not root.is_dir():
        return []
    out = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            out.append(_from_json(_read_json(folder), folder))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Bỏ qua giọng nhân bản hỏng %s: %s", folder, exc)
    return sorted(out, key=lambda v: (v.created, v.id))


# voice id -> (voice.json mtime, the voice): table cells ask for a clone's name on every
# repaint, so the file is re-read only when it changed (a rename rewrites it).
_CACHE: dict[str, tuple[int, CustomVoice]] = {}


def get_custom_voice(voice_id: str) -> CustomVoice | None:
    if not is_clone_id(voice_id):
        return None
    try:
        folder = _folder(voice_id)
        stamp = (folder / VOICE_FILE).stat().st_mtime_ns
    except (OSError, TtsError):
        _CACHE.pop(voice_id, None)
        return None
    hit = _CACHE.get(voice_id)
    if hit and hit[0] == stamp and hit[1].folder == folder:
        return hit[1]
    try:
        data = _read_json(folder)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if data.get("id") != voice_id:
        return None
    voice = _from_json(data, folder)
    _CACHE[voice_id] = (stamp, voice)
    return voice


def voice_entries() -> list[tuple[str, str]]:
    """(label, voice id) of every clone, for the voice lists."""
    return [(v.label, v.id) for v in list_custom_voices()]


def load_voice_ref(voice_id: str) -> dict:
    """The clone as vieneu's voice dict: {"speaker_emb": float32[192], "codes": int64[T, 16]}."""
    try:
        data = _read_json(_folder(voice_id))
        emb = np.asarray(data["speaker_emb"], dtype=np.float32)
        codes = np.asarray(data["codes"], dtype=np.int64)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise TtsError(f"Không đọc được giọng nhân bản {voice_id}: {exc}") from exc
    if emb.shape != (EMB_DIM,) or codes.ndim != 2 or codes.shape[1] != CODE_BOOKS or not len(codes):
        raise TtsError(
            f"Giọng nhân bản {voice_id} sai định dạng "
            f"(speaker_emb {emb.shape}, codes {codes.shape})."
        )
    try:  # vieneu drops the encoder's trailing pad frame from its own presets; do the same
        from vieneu_utils.core_utils import strip_encoder_pad_frame

        codes = np.asarray(strip_encoder_pad_frame(codes), dtype=np.int64)
    except Exception:  # noqa: BLE001 — an optional nicety, never a reason to fail
        pass
    return {"speaker_emb": emb, "codes": codes}


def validate_name(name: str, exclude_id: str | None = None) -> str | None:
    """A Vietnamese error message for a bad clone name, or None when it is fine."""
    name = (name or "").strip()
    if not name:
        return "Hãy đặt tên cho giọng."
    if len(name) > NAME_MAX:
        return f"Tên giọng dài quá (tối đa {NAME_MAX} ký tự)."
    for voice in list_custom_voices():
        if voice.id != exclude_id and voice.name.casefold() == name.casefold():
            return f"Đã có giọng nhân bản tên “{voice.name}”."
    return None


def _write_json(folder: Path, data: dict) -> None:
    tmp = folder / (VOICE_FILE + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, folder / VOICE_FILE)


def save_custom_voice(
    voice_id: str, name: str, speaker_emb, codes, reference_wav: Path | None,
    demo: Path | None = None, **meta,
) -> CustomVoice:
    """Store a new clone; returns it. `meta` adds fields to voice.json (source_name, …)."""
    error = validate_name(name, exclude_id=voice_id)
    if error:
        raise TtsError(error)
    emb = np.asarray(speaker_emb, dtype=np.float32).reshape(-1)
    codes = np.asarray(codes, dtype=np.int64)
    if emb.shape != (EMB_DIM,) or codes.ndim != 2 or codes.shape[1] != CODE_BOOKS or not len(codes):
        raise TtsError(f"Kết quả nhân bản sai định dạng (speaker_emb {emb.shape}, codes {codes.shape}).")
    folder = _folder(voice_id)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        if reference_wav is not None:
            shutil.copyfile(reference_wav, folder / REFERENCE_FILE)
        if demo is not None and Path(demo).is_file():
            shutil.copyfile(demo, folder / f"demo{Path(demo).suffix.lower()}")
        data = {
            "format": FORMAT, "id": voice_id, "name": name.strip(),
            "created": datetime.now().isoformat(timespec="seconds"),
            "engine": "v3turbo", "denoise": True,
            **meta,
            "speaker_emb": [round(float(v), 6) for v in emb],
            "codes": codes.tolist(),
        }
        _write_json(folder, data)
    except OSError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise TtsError(f"Không lưu được giọng nhân bản: {exc}") from exc
    return _from_json(data, folder)


def rename_custom_voice(voice_id: str, new_name: str) -> CustomVoice:
    """Rename a clone. Its id (and so every chapter read with it) is unchanged."""
    error = validate_name(new_name, exclude_id=voice_id)
    if error:
        raise TtsError(error)
    folder = _folder(voice_id)
    try:
        data = _read_json(folder)
        data["name"] = new_name.strip()
        _write_json(folder, data)
    except (OSError, ValueError) as exc:
        raise TtsError(f"Không đổi tên được giọng nhân bản: {exc}") from exc
    return _from_json(data, folder)


def delete_custom_voice(voice_id: str) -> None:
    """Remove a clone's folder. Chapters already read with it keep their audio."""
    folder = _folder(voice_id)
    if folder.is_dir():
        shutil.rmtree(folder)
