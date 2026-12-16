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
                       engine_label: str = "") -> list[tuple[str, str]]:
    """[(chapter label, summary)] for `chapters`, from the DB cache or the LLM."""
    from noveltrans.models import AUDIO_SOURCE_ORIGINAL

    out: list[tuple[str, str]] = []
    failed = 0
    for n, chapter in enumerate(chapters, 1):
        if cancelled():
            raise CommentaryError("Đã dừng theo yêu cầu.")
        title, text = chapter.audio_source_text()
        label = title or f"Chương {chapter.index + 1}"
        key = chapter.audio_fingerprint()
        summary = project.chapter_summary(key, C.PROMPT_VERSION)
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
        out.append((label, summary))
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
    out_path = Path(out_path)
    chapters = list(chapters)
    old = C.read_manifest(out_path) or C.CommentaryManifest()
    src_hash = C.source_hash([c.audio_fingerprint() for c in chapters])
    first, last = chapters[0].index + 1, chapters[-1].index + 1

    # Which scripts must be (re)written: missing, or AI-written for other chapter text.
    plans = {"intro": (C.INTRO_TITLE, old.intro), "outro": (C.OUTRO_TITLE, old.outro)}
    scripts: dict[str, str] = {}
    to_write = []
    for key, (_title, piece) in plans.items():
        path = C.sidecar(out_path, f".{key}.txt")
        current = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        edited = bool(current) and C.sha1(current) != piece.generated_hash
        fresh = (old.source_hash == src_hash and old.prompt_version == C.PROMPT_VERSION)
        if current and (edited or fresh):
            scripts[key] = current
        else:
            to_write.append(key)

    manifest = C.CommentaryManifest(source_hash=src_hash, engine=engine_label, model=model_label,
                                    intro=old.intro, outro=old.outro, overview=old.overview)
    if to_write:
        summaries = summarise_chapters(project, chapters, novel_title=novel_title,
                                       complete=complete, progress=progress,
                                       cancelled=cancelled, engine_label=engine_label)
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
                manifest.overview = C.description_overview(body)
            else:
                progress("✍️ Viết lời bình luận của kênh…")
                script = _ask(complete, C.build_outro_prompt(
                    novel_title=novel_title, channel=channel, digest=digest),
                    C.clean_script, lambda s: C.validate_script(s, C.OUTRO_CHARS),
                    "lời bình luận")
            C.sidecar(out_path, f".{key}.txt").parent.mkdir(parents=True, exist_ok=True)
            C.sidecar(out_path, f".{key}.txt").write_text(script + "\n", encoding="utf-8")
            scripts[key] = script
            setattr(manifest, key, C.Piece(title=plans[key][0], generated_hash=C.sha1(script)))
    if not manifest.overview:
        intro = scripts["intro"]
        body = intro.split("\n\n", 1)[1] if "\n\n" in intro else intro
        manifest.overview = C.description_overview(body)

    # Voice them (reusing audio made from the same script, voice and settings).
    for key, label in (("intro", "lời giới thiệu"), ("outro", "lời bình luận")):
        if cancelled():
            raise CommentaryError("Đã dừng theo yêu cầu.")
        piece: C.Piece = getattr(manifest, key)
        piece.title = plans[key][0]
        akey = C.audio_key(scripts[key], voice, audio_settings)
        wav = C.sidecar(out_path, f".{key}.wav")
        if piece.audio_key == akey and wav.is_file() and piece.seconds > 0:
            continue
        progress(f"🎙️ Đọc {label}…")
        try:
            seconds = narrate(scripts[key], wav)
        except NovelTransError as exc:
            raise CommentaryError(f"Không đọc được {label}: {exc}") from exc
        piece.audio, piece.audio_key, piece.seconds = wav.name, akey, round(float(seconds), 3)
    C.write_manifest(out_path, manifest)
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
