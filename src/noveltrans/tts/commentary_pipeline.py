"""Make a part's intro and channel commentary: summarise, write, voice (feature 140).

`prepare_part_commentary` runs before the part is rendered. Everything it can reuse it
does: chapter summaries are cached in the project DB by text hash, the scripts and audio
are sidecars beside the video checked against the manifest's hashes, and a script the
user edited by hand is always kept. The LLM and the TTS are passed in as callables, so
this module needs neither a network nor a model to be tested.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from noveltrans.errors import NovelTransError
from noveltrans.tts import commentary as C

logger = logging.getLogger(__name__)

# Above this share of chapters failing to summarise, the part fails (its commentary would
# be built on too little); below it, those chapters are left out of the digest.
MAX_FAILED_SHARE = 0.3


class CommentaryError(NovelTransError):
    """The intro or commentary of a part could not be made."""


Complete = Callable[[str], str]
Narrate = Callable[[str, Path], float]  # (script, wav path) -> seconds; writes the cues


def _ask(complete: Complete, prompt: str, clean, check, what: str) -> str:
    """One LLM call, cleaned and checked; one retry telling the model what was wrong."""
    reason = ""
    for attempt in range(2):
        try:
            raw = complete(prompt + (C.retry_hint(reason) if attempt else ""))
        except NovelTransError as exc:
            reason = str(exc)
            continue
        except Exception as exc:  # noqa: BLE001 — engine/library-specific errors
            reason = repr(exc)
            continue
        text = clean(raw)
        ok, reason = check(text)
        if ok:
            return text
    raise CommentaryError(f"AI không viết được {what}: {reason}")


def summarise_chapters(project, chapters, *, novel_title: str, complete: Complete,
                       progress: Callable[[str], None], cancelled: Callable[[], bool],
                       engine_label: str = "", refresh: set[int] = frozenset()
                       ) -> list[tuple[str, str]]:
    """[(chapter label, summary)] for `chapters`, from the DB cache or the LLM."""
    return [(label, summary) for _idx, label, summary in summarise_indexed(
        project, chapters, novel_title=novel_title, complete=complete, progress=progress,
        cancelled=cancelled, engine_label=engine_label, refresh=refresh)]


def summarise_indexed(project, chapters, *, novel_title: str, complete: Complete,
                      progress: Callable[[str], None], cancelled: Callable[[], bool],
                      engine_label: str = "", refresh: set[int] = frozenset()
                      ) -> list[tuple[int, str, str]]:
    """[(chapter idx, label, summary)] — chapters that failed are left out."""
    from noveltrans.models import AUDIO_SOURCE_ORIGINAL

    out: list[tuple[int, str, str]] = []
    failed = 0
    for n, chapter in enumerate(chapters, 1):
        if cancelled():
            raise CommentaryError("Đã dừng theo yêu cầu.")
        title, text = chapter.audio_source_text()
        label = title or f"Chương {chapter.index + 1}"
        key = chapter.audio_fingerprint()
        summary = (None if chapter.index in refresh
                   else project.chapter_summary(key, C.PROMPT_VERSION))
        if summary is None:
            progress(f"📝 Tóm tắt chương {n}/{len(chapters)}: {label}")
            prompt = C.build_chapter_summary_prompt(
                novel_title, label, text,
                original_language=chapter.audio_source == AUDIO_SOURCE_ORIGINAL,
            )
            try:
                summary = _ask(complete, prompt, C.clean_summary,
                               lambda s: C.validate_script(s, (40, 1200)), f"tóm tắt {label}")
            except CommentaryError as exc:
                logger.warning("%s", exc)
                failed += 1
                continue
            project.save_chapter_summary(key, C.PROMPT_VERSION, summary, engine_label)
        out.append((chapter.index, label, summary))
    if not out or failed > MAX_FAILED_SHARE * len(chapters):
        raise CommentaryError(
            f"AI không tóm tắt được {failed}/{len(chapters)} chương — kiểm tra engine AI.")
    return out


def build_digest(summaries: list[tuple[str, str]], *, novel_title: str, complete: Complete,
                 progress: Callable[[str], None]) -> str:
    """The part's summaries as one text, condensed group by group while it is too long."""
    lines = [f"{label}: {summary}" for label, summary in summaries]
    level = 0
    while sum(len(x) + 1 for x in lines) > C.REDUCE_INPUT_CHARS and len(lines) > 1 and level < 4:
        level += 1
        groups = [lines[i:i + C.REDUCE_GROUP] for i in range(0, len(lines), C.REDUCE_GROUP)]
        merged = []
        for g, group in enumerate(groups, 1):
            progress(f"📝 Gộp tóm tắt {g}/{len(groups)}")
            merged.append(_ask(
                complete, C.build_group_summary_prompt(novel_title, group), C.clean_summary,
                lambda s: C.validate_script(s, (80, 2000)), "bản tóm tắt gộp"))
        lines = merged
    return "\n".join(lines)


def _intro_body(script: str) -> str:
    """The intro without the app's fixed opening line (its first paragraph)."""
    return script.split("\n\n", 1)[1] if "\n\n" in script else script


def cached_summaries(project, chapters) -> list[tuple[int, str, str | None]]:
    """[(chapter idx, label, summary or None)] from the DB cache only — no LLM."""
    out = []
    for chapter in chapters:
        title, _text = chapter.audio_source_text()
        out.append((chapter.index, title or f"Chương {chapter.index + 1}",
                    project.chapter_summary(chapter.audio_fingerprint(), C.PROMPT_VERSION)))
    return out


def read_scripts(out_path: Path) -> dict[str, str]:
    """{"intro": text, "outro": text} as saved beside the part ("" when missing)."""
    out = {}
    for key in C.SCRIPT_KEYS:
        path = C.sidecar(out_path, f".{key}.txt")
        out[key] = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    return out


def save_script(out_path: Path, key: str, text: str) -> None:
    """Save a (hand-edited) script. Its hash then differs from the AI's, so it is kept."""
    path = C.sidecar(out_path, f".{key}.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")
    manifest = C.read_manifest(out_path)
    if manifest is not None and key == "intro":
        manifest.overview = C.description_overview(_intro_body(text.strip()))
        C.write_manifest(out_path, manifest)


def write_part_scripts(
    project, chapters, out_path: Path, *, novel_title: str, channel: str,
    part_num: int | None, complete: Complete,
    progress: Callable[[str], None] = lambda _m: None,
    cancelled: Callable[[], bool] = lambda: False,
    engine_label: str = "", model_label: str = "",
    rewrite: tuple[str, ...] = (), refresh_chapters: tuple[int, ...] = (),
) -> dict[str, str]:
    """Write (or keep) the part's intro and commentary scripts; no audio.

    A script is (re)written when it is missing, when it was AI-written for other chapter
    text, or when its key is in `rewrite` (the preview's "Viết lại"). A hand-edited one is
    otherwise always kept. `refresh_chapters` (chapter idx) are summarised again even when
    cached. Returns {"intro": …, "outro": …}."""
    out_path = Path(out_path)
    chapters = list(chapters)
    old = C.read_manifest(out_path) or C.CommentaryManifest()
    src_hash = C.source_hash([c.audio_fingerprint() for c in chapters])
    first, last = chapters[0].index + 1, chapters[-1].index + 1
    fresh = old.source_hash == src_hash and old.prompt_version == C.PROMPT_VERSION

    scripts = read_scripts(out_path)
    to_write = []
    for key in C.SCRIPT_KEYS:
        current = scripts[key]
        edited = bool(current) and C.sha1(current) != getattr(old, key).generated_hash
        if key in rewrite or not current or not (edited or fresh):
            to_write.append(key)

    manifest = C.CommentaryManifest(
        source_hash=src_hash, engine=engine_label or old.engine,
        model=model_label or old.model, intro=old.intro, outro=old.outro,
        overview=old.overview, in_video=old.in_video,
    )
    if to_write or refresh_chapters:
        summaries = summarise_chapters(project, chapters, novel_title=novel_title,
                                       complete=complete, progress=progress,
                                       cancelled=cancelled, engine_label=engine_label,
                                       refresh=set(refresh_chapters))
    if to_write:
        digest = build_digest(summaries, novel_title=novel_title, complete=complete,
                              progress=progress)
        for key in to_write:
            if cancelled():
                raise CommentaryError("Đã dừng theo yêu cầu.")
            if key == "intro":
                progress("✍️ Viết lời giới thiệu…")
                body = _ask(complete, C.build_intro_prompt(
                    novel_title=novel_title, channel=channel, digest=digest),
                    C.clean_script, lambda s: C.validate_script(s, C.INTRO_CHARS),
                    "lời giới thiệu")
                opening = C.fixed_intro_opening(channel, novel_title, part_num, first, last)
                script = f"{opening}\n\n{body}"
            else:
                progress("✍️ Viết lời bình luận của kênh…")
                script = _ask(complete, C.build_outro_prompt(
                    novel_title=novel_title, channel=channel, digest=digest),
                    C.clean_script, lambda s: C.validate_script(s, C.OUTRO_CHARS),
                    "lời bình luận")
            path = C.sidecar(out_path, f".{key}.txt")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(script + "\n", encoding="utf-8")
            scripts[key] = script
            setattr(manifest, key, C.Piece(title=C.TITLES[key], generated_hash=C.sha1(script)))
    manifest.overview = C.description_overview(_intro_body(scripts["intro"]))
    C.write_manifest(out_path, manifest)
    return scripts


def narrate_piece(out_path: Path, key: str, *, voice: str, audio_settings: dict,
                  narrate: Narrate, progress: Callable[[str], None] = lambda _m: None
                  ) -> Path:
    """Voice the saved `key` script into `<stem>.<key>.wav` (reused when the script,
    voice and settings are unchanged) and record it in the manifest."""
    out_path = Path(out_path)
    label = "lời giới thiệu" if key == "intro" else "lời bình luận"
    script = read_scripts(out_path)[key]
    if not script:
        raise CommentaryError(f"Chưa có {label} để đọc.")
    manifest = C.read_manifest(out_path) or C.CommentaryManifest()
    piece: C.Piece = getattr(manifest, key)
    piece.title = C.TITLES[key]
    akey = C.audio_key(script, voice, audio_settings)
    wav = C.sidecar(out_path, f".{key}.wav")
    if piece.audio_key == akey and wav.is_file() and piece.seconds > 0:
        return wav
    progress(f"🎙️ Đọc {label}…")
    try:
        seconds = narrate(script, wav)
    except NovelTransError as exc:
        raise CommentaryError(f"Không đọc được {label}: {exc}") from exc
    piece.audio, piece.audio_key, piece.seconds = wav.name, akey, round(float(seconds), 3)
    C.write_manifest(out_path, manifest)
    return wav


def prepare_part_commentary(
    project, chapters, out_path: Path, *, novel_title: str, channel: str,
    part_num: int | None, voice: str, audio_settings: dict,
    complete: Complete, narrate: Narrate,
    progress: Callable[[str], None] = lambda _m: None,
    cancelled: Callable[[], bool] = lambda: False,
    engine_label: str = "", model_label: str = "",
):
    """Make (or reuse) the part's intro and commentary; returns their MergeSegments
    (intro, outro), whose `speaker` is the channel."""
    write_part_scripts(
        project, chapters, out_path, novel_title=novel_title, channel=channel,
        part_num=part_num, complete=complete, progress=progress, cancelled=cancelled,
        engine_label=engine_label, model_label=model_label,
    )
    for key in C.SCRIPT_KEYS:
        if cancelled():
            raise CommentaryError("Đã dừng theo yêu cầu.")
        narrate_piece(out_path, key, voice=voice, audio_settings=audio_settings,
                      narrate=narrate, progress=progress)
    return C.commentary_segments(out_path, speaker=channel)


def make_narrator(engine, settings: dict, cancelled: Callable[[], bool]) -> Narrate:
    """A `Narrate` over a loaded TtsEngine: the same text clean-up, gaps, volume and
    tempo as chapter audio (`AudioWorker`), with the cues written beside the WAV."""
    from noveltrans.tts.convert import apply_tempo, ffmpeg_available
    from noveltrans.tts.subtitles import scale_cues, write_cues

    def narrate(script: str, wav: Path) -> float:
        cues: list = []
        raw = engine.synthesize_chapter(
            "", script, wav, cancelled=cancelled,
            clean=settings.get("clean", True),
            clean_extra_remove=settings.get("clean_extra_remove", ""),
            gap_seconds=settings.get("gap_seconds"),
            volume=settings.get("volume", 1.0),
            cues_out=cues,
        )
        seconds = raw
        speed = float(settings.get("speed", 1.0) or 1.0)
        if speed != 1.0 and ffmpeg_available():
            apply_tempo(wav, speed)
            seconds = raw / speed
        if cues:
            factor = seconds / raw if raw > 0 else 1.0
            write_cues(wav, scale_cues(cues, factor), seconds=seconds)
        return seconds

    return narrate


# ------------------------------------------------------------------ notes between chapters


def plan_part_notes(chapters, out_path: Path, *, every: int, skip_last: bool,
                    rewrite: tuple[str, ...] = (), target=None):
    """(manifest, [(note, chapter group, source hash)] still to be written) — no AI. The
    manifest lists the part's notes for `every`, carrying over each one's hashes and
    audio; a note to be written keeps its old source hash until it is, so a run that
    fails halfway does not make a stale note look current."""
    from noveltrans.tts import chapter_notes as N

    out_path = Path(out_path)
    chapters = list(chapters)
    old = N.read_notes_manifest(out_path) or N.NotesManifest()
    old_by_key = {n.key: n for n in old.notes}
    # None (a listen in the preview) keeps the target the notes were written for
    target = list(N.clamp_target(target if target is not None else old.target))
    manifest = N.NotesManifest(every=every, in_video=old.in_video, target=target)
    pending = []
    for group in N.plan_groups(chapters, every, skip_last=skip_last):
        first, last = group[0].index + 1, group[-1].index + 1
        src = C.source_hash([c.audio_fingerprint() for c in group])
        prev = old_by_key.get(N.note_key(first, last))
        note = N.Note(first=first, last=last, title=N.note_index_title(group),
                      source_hash=src)
        if prev is not None:
            note.generated_hash, note.audio = prev.generated_hash, prev.audio
            note.audio_key, note.seconds = prev.audio_key, prev.seconds
            note.video_seconds = prev.video_seconds
        text = N.read_note_text(out_path, note)
        edited = bool(text) and C.sha1(text) != note.generated_hash
        # a new length target rewrites the AI's notes too (hand-edited ones are kept)
        fresh = (prev is not None and prev.source_hash == src
                 and old.prompt_version == N.PROMPT_VERSION
                 and list(old.target) == target)
        if note.key in rewrite or not text or not (edited or fresh):
            note.source_hash = prev.source_hash if prev is not None else ""
            pending.append((note, group, src))
        manifest.notes.append(note)
    return manifest, pending


def write_part_notes(
    project, chapters, out_path: Path, *, every: int, skip_last: bool, novel_title: str,
    channel: str, complete: Complete,
    progress: Callable[[str], None] = lambda _m: None,
    cancelled: Callable[[], bool] = lambda: False,
    engine_label: str = "", rewrite: tuple[str, ...] = (), target=None,
) -> list:
    """Write (or keep) the part's notes between chapters; no audio. Returns the
    manifest's `Note`s in order. Same rules as the intro/outro: a hand-edited note is
    kept, an AI one is rewritten when its chapters' text changed, `rewrite` (note keys)
    forces it."""
    from noveltrans.tts import chapter_notes as N

    out_path = Path(out_path)
    chapters = list(chapters)
    manifest, pending = plan_part_notes(chapters, out_path, every=every,
                                        skip_last=skip_last, rewrite=rewrite,
                                        target=N.NOTE_TARGET_SECONDS if target is None
                                        else target)
    bounds = N.note_chars(manifest.target)
    if pending:
        summaries = {idx: summary for idx, _label, summary in summarise_indexed(
            project, chapters, novel_title=novel_title, complete=complete,
            progress=progress, cancelled=cancelled, engine_label=engine_label)}
        waiting = {note.key for note, _group, _src in pending}
        previous = [N.opening_words(N.read_note_text(out_path, n)) for n in manifest.notes
                    if n.key not in waiting]
        for n, (note, group, src) in enumerate(pending, 1):
            if cancelled():
                raise CommentaryError("Đã dừng theo yêu cầu.")
            lines = [f"{_label(c)}: {summaries[c.index]}" for c in group
                     if summaries.get(c.index)]
            if not lines:
                raise CommentaryError(
                    f"Chưa tóm tắt được chương để viết {_what(note)}.")
            span = (f"chương {note.first}" if note.first == note.last
                    else f"chương {note.first} đến chương {note.last}")
            progress(f"✍️ Viết {_what(note)} ({n}/{len(pending)})…")
            text = _ask(complete, N.build_note_prompt(
                novel_title=novel_title, channel=channel, span=span,
                digest="\n".join(lines), previous=previous[-3:],
                target=manifest.target),
                C.clean_script, lambda s: C.validate_script(s, bounds),
                _what(note))
            previous.append(N.opening_words(text))
            path = N.script_path(out_path, note)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + "\n", encoding="utf-8")
            note.generated_hash, note.source_hash = C.sha1(text), src
            N.write_notes_manifest(out_path, manifest)  # a later failure keeps this one
    N.write_notes_manifest(out_path, manifest)
    return manifest.notes


def _what(note) -> str:
    """'bình luận chương 5' — for progress and error messages."""
    from noveltrans.tts import chapter_notes as N

    return N.note_title(note.first, note.last).lower()


def _label(chapter) -> str:
    title, _text = chapter.audio_source_text()
    return title or f"Chương {chapter.index + 1}"


def narrate_notes(out_path: Path, *, voice: str, audio_settings: dict, narrate: Narrate,
                  progress: Callable[[str], None] = lambda _m: None,
                  cancelled: Callable[[], bool] = lambda: False,
                  only: tuple[str, ...] = ()) -> None:
    """Voice every note (or the keys in `only`) whose audio is missing or stale."""
    from noveltrans.tts import chapter_notes as N

    out_path = Path(out_path)
    manifest = N.read_notes_manifest(out_path)
    if manifest is None:
        return
    for note in manifest.notes:
        if only and note.key not in only:
            continue
        if cancelled():
            raise CommentaryError("Đã dừng theo yêu cầu.")
        text = N.read_note_text(out_path, note)
        if not text:
            raise CommentaryError(f"Chưa có {_what(note)} để đọc.")
        akey = C.audio_key(text, voice, audio_settings)
        wav = N.wav_path(out_path, note)
        if note.audio_key == akey and wav.is_file() and note.seconds > 0:
            continue
        progress(f"🎙️ Đọc {_what(note)}…")
        try:
            seconds = narrate(text, wav)
        except NovelTransError as exc:
            raise CommentaryError(f"Không đọc được {_what(note)}: {exc}") from exc
        note.audio, note.audio_key, note.seconds = wav.name, akey, round(float(seconds), 3)
        N.write_notes_manifest(out_path, manifest)


def prepare_part_notes(
    project, chapters, out_path: Path, *, every: int, skip_last: bool, novel_title: str,
    channel: str, voice: str, audio_settings: dict, complete: Complete, narrate: Narrate,
    progress: Callable[[str], None] = lambda _m: None,
    cancelled: Callable[[], bool] = lambda: False, engine_label: str = "",
    target=None,
) -> dict[int, object]:
    """Make (or reuse) the part's notes; returns {last chapter number: MergeSegment}."""
    from noveltrans.tts import chapter_notes as N

    notes = write_part_notes(
        project, chapters, out_path, every=every, skip_last=skip_last,
        novel_title=novel_title, channel=channel, complete=complete, progress=progress,
        cancelled=cancelled, engine_label=engine_label, target=target)
    narrate_notes(out_path, voice=voice, audio_settings=audio_settings, narrate=narrate,
                  progress=progress, cancelled=cancelled)
    manifest = N.read_notes_manifest(out_path)
    by_key = {n.key: n for n in (manifest.notes if manifest else [])}
    return {n.last: N.note_segment(out_path, by_key[n.key], speaker=channel)
            for n in notes if n.key in by_key}
