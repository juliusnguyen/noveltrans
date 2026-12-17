"""The channel's short notes between chapters (feature 140, "Bình luận chương").

Optional, off by default: after every N chapters of a part the channel says a few words
(30–45 s by default; Settings sets the target) about what just happened — the original commentary YouTube looks for, spread
through the video rather than only at its ends. Written by the video tab's AI engine
from the same cached chapter summaries as the intro/outro, voiced in the part's voice,
and rendered as an extra segment right after the group's last chapter.

When the part also has the closing commentary, the last group gets no note: the outro
follows immediately and covers it.

Pure: grouping, prompt, the per-part manifest, segment helpers. Sidecars beside the
part's video (`<stem>` = the .mp4 without its extension):

    <stem>.note-<a>-<b>.txt / .wav      one note (chapters a..b, 1-based), cues beside
    <stem>.notes.json                   the manifest
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from noveltrans.tts import commentary as C

PROMPT_VERSION = 1
MANIFEST_VERSION = 1
NOTE_KIND = "note"
# 20-40 s at ~15 chars/s, with slack either side.
NOTE_TARGET_SECONDS = (30, 45)  # the default target; Settings can change it
# What notes written before the target was recorded aimed at: an old manifest reads as
# this, so its AI notes are not taken for stale just because the default moved.
LEGACY_TARGET_SECONDS = (20, 40)
NOTE_SECONDS_RANGE = (5, 300)
WORDS_PER_SECOND = 2.8  # spoken Vietnamese at speed 1.0, for the prompt's word count


def clamp_target(target) -> tuple[int, int]:
    """A (min, max) seconds target within `NOTE_SECONDS_RANGE`, min ≤ max."""
    try:
        lo, hi = (int(round(float(x))) for x in target)
    except (TypeError, ValueError):
        return NOTE_TARGET_SECONDS
    low, high = NOTE_SECONDS_RANGE
    lo, hi = max(low, min(lo, high)), max(low, min(hi, high))
    return (lo, hi) if lo <= hi else (hi, lo)


def note_chars(target) -> tuple[int, int]:
    """The accepted note length in characters for a seconds target (≈15 chars/s, with
    slack either side — 20–40 s gives 240–750)."""
    lo, hi = clamp_target(target)
    return int(lo * C.CHARS_PER_SECOND * 0.8), int(hi * C.CHARS_PER_SECOND * 1.25)


def target_label(target) -> str:
    lo, hi = clamp_target(target)
    return f"{lo} giây" if lo == hi else f"{lo}–{hi} giây"
MAX_EVERY = 50
# How a note is titled — on screen while it plays, and as its own line in the
# description index when the "mốc bình luận" option is on.
NOTE_INDEX_PREFIX = "Bình luận về: "


def note_title(first: int, last: int) -> str:
    """'Bình luận chương 5' / 'Bình luận chương 5–7' (1-based chapter numbers)."""
    span = f"{first}" if first == last else f"{first}–{last}"
    return f"Bình luận chương {span}"


def note_index_title(group: list) -> str:
    """'Bình luận về: Chương 5: Tên chương' (one chapter) or 'Bình luận về: Chương 5–7'."""
    from noveltrans.tts.merge import chapter_marker_title

    if len(group) == 1:
        return NOTE_INDEX_PREFIX + chapter_marker_title(group[0])
    return f"{NOTE_INDEX_PREFIX}Chương {group[0].index + 1}–{group[-1].index + 1}"


def is_note_title(title: str) -> bool:
    return (title or "").startswith(NOTE_INDEX_PREFIX)


def note_key(first: int, last: int) -> str:
    return f"note-{first}-{last}"


def plan_groups(chapters: list, every: int, *, skip_last: bool) -> list[list]:
    """`chapters` cut into runs of `every`, each to be followed by a note. The last run is
    dropped when `skip_last` (the closing commentary follows it anyway)."""
    every = max(1, min(int(every or 1), MAX_EVERY))
    groups = [chapters[i:i + every] for i in range(0, len(chapters), every)]
    if skip_last and groups:
        groups.pop()
    return groups


def build_note_prompt(*, novel_title: str, channel: str, span: str, digest: str,
                      previous: list[str], target=NOTE_TARGET_SECONDS) -> str:
    lo, hi = clamp_target(target)
    words_lo, words_hi = round(lo * WORDS_PER_SECOND), round(hi * WORDS_PER_SECOND)
    words = f"{words_lo}" if words_lo == words_hi else f"{words_lo}–{words_hi}"
    avoid = ""
    if previous:
        joined = "; ".join(f"“{p}”" for p in previous)
        avoid = f" Các lời bình trước đã mở đầu bằng: {joined} — hãy mở đầu khác đi."
    return (
        f"Bạn là người dẫn của kênh đọc truyện “{channel}”. Người nghe vừa nghe xong "
        f"{span} của truyện “{novel_title}”. Viết một lời bình khoảng {words} từ (khoảng "
        f"{target_label(target)} đọc) chen giữa video: cảm nhận của kênh về diễn biến vừa xảy ra, chỉ "
        "ra MỘT chi tiết hoặc nhân vật đáng chú ý và vì sao nó hay, rồi một câu gợi tò "
        "mò để nghe tiếp. Xưng “mình”, gọi người nghe là “các bạn”. Không chào hỏi, không "
        "nhắc tên kênh, không kể lại toàn bộ chương, không đoán diễn biến sau, không bịa "
        f"chi tiết ngoài tóm tắt.{avoid} {C._SPOKEN}\n\n"
        f"--- TÓM TẮT ---\n{digest}\n--- HẾT ---\n\n{C._ONLY}"
    )


def opening_words(text: str, n: int = 6) -> str:
    return " ".join((text or "").split()[:n])


# ------------------------------------------------------------------ manifest


@dataclass
class Note:
    first: int = 0  # 1-based chapter numbers the note follows
    last: int = 0
    title: str = ""
    source_hash: str = ""  # the group's chapter fingerprints
    generated_hash: str = ""  # sha1 of the text as the AI wrote it (edits differ)
    audio: str = ""
    audio_key: str = ""
    seconds: float = 0.0
    video_seconds: float = 0.0  # its length in the rendered .mp4 (see commentary.Piece)

    @property
    def key(self) -> str:
        return note_key(self.first, self.last)


@dataclass
class NotesManifest:
    version: int = MANIFEST_VERSION
    prompt_version: int = PROMPT_VERSION
    every: int = 1
    notes: list[Note] = field(default_factory=list)
    in_video: bool = False
    target: list[int] = field(default_factory=lambda: list(NOTE_TARGET_SECONDS))  # seconds


def script_path(out_path: Path, note: Note) -> Path:
    return C.sidecar(out_path, f".{note.key}.txt")


def wav_path(out_path: Path, note: Note) -> Path:
    return C.sidecar(out_path, f".{note.key}.wav")


def read_note_text(out_path: Path, note: Note) -> str:
    path = script_path(out_path, note)
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def read_notes_manifest(out_path: Path) -> NotesManifest | None:
    """The part's notes manifest, or None. Never raises."""
    try:
        data = json.loads(C.sidecar(out_path, ".notes.json").read_text(encoding="utf-8"))
        return NotesManifest(
            version=int(data.get("version", 0)),
            prompt_version=int(data.get("prompt_version", 0)),
            every=int(data.get("every", 1)),
            notes=[Note(**{k: v for k, v in n.items() if k in Note.__dataclass_fields__})
                   for n in data.get("notes") or []],
            in_video=bool(data.get("in_video", False)),
            target=list(clamp_target(data.get("target") or LEGACY_TARGET_SECONDS)),
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def write_notes_manifest(out_path: Path, manifest: NotesManifest) -> None:
    path = C.sidecar(out_path, ".notes.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(manifest), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def set_notes_in_video(out_path: Path, value: bool) -> None:
    """Record whether the freshly rendered video holds the notes (and their lengths)."""
    manifest = read_notes_manifest(out_path)
    if manifest is None:
        return
    manifest.in_video = value
    for note in manifest.notes:
        note.video_seconds = note.seconds if value else 0.0
    write_notes_manifest(out_path, manifest)


def note_segment(out_path: Path, note: Note, speaker: str = "", *, rendered: bool = False):
    from noveltrans.tts.merge import MergeSegment

    seconds = note.video_seconds if rendered else note.seconds
    return MergeSegment(path=wav_path(out_path, note), seconds=seconds, title=note.title,
                        speaker=speaker, kind=NOTE_KIND)


def rendered_notes(out_path: Path | None) -> dict[int, Note]:
    """{last chapter number (1-based): Note} of the notes inside the part's rendered
    video (their `video_seconds` is the length in it) — {} when it has none."""
    if out_path is None:
        return {}
    manifest = read_notes_manifest(out_path)
    if manifest is None or not manifest.in_video:
        return {}
    return {n.last: n for n in manifest.notes if n.video_seconds > 0}


def described_segments(chapter_segments: list, chapters: list, notes: dict[int, Note], *,
                       in_index: bool) -> list:
    """The description's segments for a part's chapters (one segment per chapter, same
    order as `chapters`) plus its rendered `notes`: each note as its own
    'Bình luận về: …' line when `in_index`, else added to its chapter's time."""
    from noveltrans.tts.merge import MergeSegment

    by_number = {c.index + 1: c for c in chapters}
    out = []
    for seg, chapter in zip(chapter_segments, chapters, strict=True):
        note = notes.get(chapter.index + 1)
        if note is None:
            out.append(seg)
        elif in_index:
            group = [by_number[n] for n in range(note.first, note.last + 1) if n in by_number]
            out += [seg, MergeSegment(path="", seconds=note.video_seconds,
                                      title=note_index_title(group or [chapter]),
                                      kind=NOTE_KIND)]
        else:
            out.append(replace(seg, seconds=seg.seconds + note.video_seconds))
    return out


def interleave(segments: list, notes: dict[int, object], numbers: list[int]) -> list:
    """`segments` (one per chapter, numbered by `numbers`) with each note placed right
    after the chapter whose number keys it."""
    out = []
    for seg, number in zip(segments, numbers, strict=True):
        out.append(seg)
        if number in notes:
            out.append(notes[number])
    return out


def fold_notes(segments: list) -> list:
    """The notes' time added to the chapter before each — for the description index, which
    lists chapters (and the intro/outro), not every short note."""
    out: list = []
    for seg in segments:
        if getattr(seg, "kind", "") == NOTE_KIND and out:
            out[-1] = replace(out[-1], seconds=out[-1].seconds + seg.seconds)
        elif getattr(seg, "kind", "") != NOTE_KIND:
            out.append(seg)
    return out


def sidecar_wav(out_path: Path, key: str) -> Path:
    """`<stem>.<key>.wav` for a note key such as "note-5-6"."""
    return C.sidecar(out_path, f".{key}.wav")
