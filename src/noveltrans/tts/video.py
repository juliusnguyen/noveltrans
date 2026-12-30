"""Render per-chapter audio into a video: background image + audio + burned-in titles.

A close cousin of `tts/merge.py` — it reuses that module's chapter selection
(`plan_merge_windows`), segment type (`MergeSegment`), concat list, and the ffmpeg
Popen/poll/cancel/deadline pattern. What's new here:

  * `build_ass_subtitles` — an ASS subtitle document that shows the novel title for the
    whole video plus the current chapter title, timed to each chapter's audio boundary.
  * `build_youtube_description` — a companion text file where each chapter is a clickable
    YouTube timestamp (`0:00`, `2:05`, …), so viewers can jump to a chapter.
  * `render_video` — bakes three `player_skin` layers (the static skin: pastel gradient +
    the chosen photo framed on the left + an empty progress track; a vinyl disc labelled
    with the bundled logo; a playhead dot), then the ffmpeg call loops them and animates:
    the vinyl spins, an audio-driven bar spectrum plays, the playhead slides along the
    track with real progress, the chapter audio is muxed, the ASS titles are burned, and it
    ends when the audio ends.

The builders are pure (no ffmpeg) so they unit-test without a render; only `render_video`
shells out. Chapter title text is Vietnamese; the bundled Noto Sans font (assets/) renders
its tone marks. A video made from the *original* Chinese audio would show CJK titles as
boxes — the bundled font is Latin/Vietnamese only (documented limit).
"""

from __future__ import annotations

import errno
import functools
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import IO
from contextlib import contextmanager
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path

from noveltrans.errors import TtsError
from noveltrans.tts.convert import probe_duration
from noveltrans.runtime_env import no_console_kwargs
from noveltrans.tts.convert import ffmpeg_available  # used here (nvenc_available) and re-exported
from noveltrans.tts.subtitles import part_cues, part_srt
from noveltrans.tts.description import (  # noqa: F401 (re-exported for video callers)
    YOUTUBE_DESCRIPTION_CHAR_LIMIT,
    fit_description,
)
from noveltrans.tts.player_skin import (
    DEFAULT_PHOTO_FOCUS,
    DEFAULT_PHOTO_ZOOM,
    PlayerLayout,
    build_knob,
    build_player_skin,
    build_qr_card,
    build_vinyl,
)
# The same greedy, metrics-based word wrap the cover art uses — one wrap for both, so a
# title breaks the same way on the thumbnail and in the video.
from noveltrans.tts.thumbnail import _wrap_title

# Reused verbatim from merge — the selection, segment type, concat list, and cancel.
from noveltrans.tts.merge import (  # noqa: F401
    MergeCancelled,
    MergeSegment,
    MergeWindow,
    _batch_window_end,
    _terminate,
    build_concat_list,
    chapter_marker_title,
    disabled_chapter_numbers,
    plan_merge_windows,
)

FONT_NAME = "Noto Sans"  # the bundled TTF's internal family name (assets/NotoSans-Regular.ttf)
VINYL_LABEL = "vinyl_label.png"  # bundled logo used as the record's centre label (assets/)
QR_CARD_FONT = "Montserrat-Regular.ttf"  # bundled font for the bank name / account line
# One vinyl revolution every N seconds. A real 33⅓rpm record spins ~1.8s/rev, which
# strobes at video frame rates; a slower turn reads calmly as "playing".
_VINYL_SPIN_SECONDS = 8.0

# Quality/speed presets for the video export. Lower fidelity → faster encode. `speed` is the
# approximate encode rate (× real time) on Apple Silicon — measured for "high" (~3×), scaled
# for the rest — used only to show a render-time estimate before starting. `spin_vinyl=False`
# drops the per-frame rotate (the biggest filter cost), so the disc is static.
# `speed` values are measured on Apple Silicon (high ~3.0×, fast ~10.6×, fastest ~17.1×
# realtime), rounded down a touch so the shown estimate is conservative under thermal load.
VIDEO_QUALITY_PRESETS: dict[str, dict] = {
    "high":        {"width": 1920, "height": 1080, "fps": 25, "spin_vinyl": True,  "speed": 3.0},
    # Full 1080p but with a static disc — dropping the per-frame rotate (the biggest filter
    # cost) makes it markedly faster than "high" while keeping the resolution.
    "high_static": {"width": 1920, "height": 1080, "fps": 25, "spin_vinyl": False, "speed": 5.0},
    "fast":        {"width": 1280, "height": 720,  "fps": 25, "spin_vinyl": True,  "speed": 9.0},
    "fastest":     {"width": 1280, "height": 720,  "fps": 15, "spin_vinyl": False, "speed": 15.0},
}
DEFAULT_VIDEO_QUALITY = "high"


def video_preset(key: str) -> dict:
    """Return the preset params for `key`, falling back to the default if unknown."""
    return VIDEO_QUALITY_PRESETS.get(key, VIDEO_QUALITY_PRESETS[DEFAULT_VIDEO_QUALITY])


# Video layouts. "player" is the original music-player skin; "vtuber" puts the narrating
# avatar beside a livestream-style chat that shows the narration (see `tts/vtuber.py`).
LAYOUT_PLAYER = "player"
LAYOUT_VTUBER = "vtuber"
VIDEO_LAYOUTS: dict[str, str] = {
    LAYOUT_PLAYER: "Máy phát nhạc",
    LAYOUT_VTUBER: "VTuber (avatar + khung chat)",
}
DEFAULT_VIDEO_LAYOUT = LAYOUT_VTUBER
# The VTuber layout's avatar is drawn in Python, frame by frame, alongside the encode; it
# is the bottleneck. Measured on Apple Silicon at 1080p (avatar at half the frame rate).
_VTUBER_SPEED = 2.5


# Leaving the visualizer out saves ~10-12% of the render on the CPU encoder (measured at
# 1080p; more on a GPU encoder, where the filters are the bottleneck). Deliberately the
# smallest of the measured gains, so the estimate stays conservative.
_NO_BARS_SPEEDUP = 1.12


def render_speed(preset: dict, show_bars: bool = True, layout: str = LAYOUT_PLAYER) -> float:
    """The preset's encode rate (× real time), adjusted for the visualizer being off.

    The VTuber layout has neither vinyl nor bars; its avatar sets the pace instead, so the
    rate is the slower of the encode and `_VTUBER_SPEED` (scaled for a smaller frame).
    """
    if layout == LAYOUT_VTUBER:
        pixels = preset["width"] * preset["height"] / (1920 * 1080)
        return min(preset["speed"] * _NO_BARS_SPEEDUP, _VTUBER_SPEED / max(pixels, 0.25))
    return preset["speed"] * (1.0 if show_bars else _NO_BARS_SPEEDUP)


# Encoder choice for the final render, independent of the quality preset above (resolution/
# fps/vinyl-spin vs codec are orthogonal). `libx264` is the original CPU behaviour, unchanged.
# `h264_nvenc` needs an NVIDIA GPU + driver — see `nvenc_available()`. NVENC's presets are
# named p1-p7 (not libx264's "veryfast"), and its rate control defaults to a fixed bitrate,
# so `-cq` is added for a quality target closer to libx264's default CRF behaviour.
VIDEO_ENCODERS: dict[str, list[str]] = {
    "libx264": ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"],
    "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "23", "-pix_fmt", "yuv420p"],
}
DEFAULT_VIDEO_ENCODER = "libx264"


def video_encoder_args(key: str) -> list[str]:
    """Return the ffmpeg codec args for `key`, falling back to the CPU default if unknown."""
    return VIDEO_ENCODERS.get(key, VIDEO_ENCODERS[DEFAULT_VIDEO_ENCODER])


@functools.lru_cache(maxsize=1)
def nvenc_available() -> bool:
    """True if this machine can actually encode with NVENC right now.

    Not just "is h264_nvenc listed in `ffmpeg -encoders`" — a universal ffmpeg build lists
    it regardless of hardware, but the encoder still fails at runtime with no NVIDIA driver
    present (e.g. "Cannot load nvcuda.dll"). Runs a real, sub-second encode instead. Cached
    for the process lifetime — the answer can't change while the app is running.
    """
    if not ffmpeg_available():
        return False
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "nullsrc=s=256x256:d=0.1",
             "-c:v", "h264_nvenc", "-f", "null", "-"],
            capture_output=True,
            timeout=15,
            **no_console_kwargs(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


# Selectable title fonts — all bundled in assets/ (OFL, full Vietnamese coverage). libass
# resolves a style by its `family` name among the TTFs in `fontsdir`, so `family` MUST equal
# the TTF's name-table family (guarded by a test). `noto_sans`'s family == FONT_NAME, so the
# default keeps the original behaviour.
VIDEO_FONTS: dict[str, dict[str, str]] = {
    "noto_sans":  {"label": "Noto Sans (mặc định)", "file": "NotoSans-Regular.ttf",       "family": "Noto Sans"},
    "be_vietnam": {"label": "Be Vietnam Pro",        "file": "BeVietnamPro-Regular.ttf",    "family": "Be Vietnam Pro"},
    "nunito":     {"label": "Nunito (bo tròn)",      "file": "Nunito-Regular.ttf",          "family": "Nunito"},
    "montserrat": {"label": "Montserrat",            "file": "Montserrat-Regular.ttf",      "family": "Montserrat"},
    "roboto":     {"label": "Roboto",                "file": "Roboto-Regular.ttf",          "family": "Roboto"},
    "museomoderno": {"label": "MuseoModerno (hiện đại)", "file": "MuseoModerno-Regular.ttf", "family": "MuseoModerno"},
    "lora":       {"label": "Lora (serif)",          "file": "Lora-Regular.ttf",            "family": "Lora"},
    "noto_serif": {"label": "Noto Serif (serif)",    "file": "NotoSerif-Regular.ttf",       "family": "Noto Serif"},
    "playfair":   {"label": "Playfair Display (serif)", "file": "PlayfairDisplay-Regular.ttf", "family": "Playfair Display"},
    "pacifico":   {"label": "Pacifico (chữ viết)",   "file": "Pacifico-Regular.ttf",        "family": "Pacifico"},
    "dancing_script": {"label": "Dancing Script (chữ viết)", "file": "DancingScript-Regular.ttf", "family": "Dancing Script"},
    "sedgwick_ave": {"label": "Sedgwick Ave (chữ viết)", "file": "SedgwickAve-Regular.ttf", "family": "Sedgwick Ave"},
    "amatic_sc":  {"label": "Amatic SC (mảnh)",      "file": "AmaticSC-Regular.ttf",        "family": "Amatic SC"},
}
DEFAULT_VIDEO_FONT = "noto_sans"


def video_font(key: str) -> dict[str, str]:
    """Return the font descriptor for `key`, falling back to the default if unknown."""
    return VIDEO_FONTS.get(key, VIDEO_FONTS[DEFAULT_VIDEO_FONT])


@contextmanager
def font_dir_context():
    """Yield a real filesystem path to the bundled-font directory.

    Uses importlib.resources so it works both from source and inside the frozen .app,
    where the asset may be extracted from an archive. ffmpeg/libass need a real path.
    """
    with resources.as_file(resources.files("noveltrans.tts").joinpath("assets")) as p:
        yield p


# -- audio duration probing ---------------------------------------------------

# Moved to `convert.py` so the audio downloader can probe durations without
# importing the video stack. Kept as a name here: this module and its tests use it.
_probe_duration = probe_duration


def _with_real_durations(segments: list[MergeSegment]) -> list[MergeSegment]:
    """Return `segments` with each `seconds` set to the file's actual duration.

    The subtitle/timestamp timing must match the audio the video actually plays — the
    stored `audio_seconds` can be 0 (audio made before durations were tracked) or stale,
    which would collapse the subtitle events to zero length and make them invisible.
    Falls back to the stored value when a probe fails.
    """
    timed = []
    for seg in segments:
        probed = _probe_duration(seg.path)
        timed.append(replace(seg, seconds=probed) if probed > 0 else seg)
    return timed


# -- timing helpers -----------------------------------------------------------

def _ass_time(total_seconds: float) -> str:
    """Format seconds as an ASS timestamp `H:MM:SS.cc` (centiseconds)."""
    cs = int(round(total_seconds * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _yt_timestamp(total_seconds: float) -> str:
    """Format seconds as a YouTube description timestamp: `M:SS` (or `H:MM:SS` past 1h)."""
    total = int(total_seconds)  # YouTube timestamps are whole seconds
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# -- ASS subtitle document ----------------------------------------------------

_ASS_STYLES = (
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
    "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
    "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    # Colours are ASS &HAABBGGRR. The player's "now playing" block: the Novel title is the
    # muted 'album' line, the Chapter title the bold 'track' line. Alignment 8 (top-center) +
    # MarginL≈right-column-start frames both into the right column (over the gradient, not the
    # photo). The palette adapts to the backdrop: dark text + no outline over a light skin;
    # light text + a dark outline over a dark chosen background (see `_text_palette`).
    "Style: Novel,{font},{nsize},{npri},&H000000FF,{ocol},&H00000000,"
    "0,0,0,0,100,100,0,0,1,{ow},1,8,{mL},{mR},{nmargin},1\n"
    "Style: Chapter,{font},{csize},{cpri},&H000000FF,{ocol},&H30000000,"
    "1,0,0,0,100,100,0,0,1,{ow},1,8,{mL},{mR},{cmargin},1\n"
    # Narration (feature 041, optional). Alignment 2 = bottom-centre, the only region of
    # the frame that is empty at every resolution: the photo ends at 65.8% of the height
    # and the progress track sits at 72%, so growing upward from a 6% bottom margin gives
    # ~3 lines of clearance. Always white with a heavy outline and a shadow — unlike the
    # title block it cannot adapt to the backdrop, because it spans the full width and
    # crosses whatever the user's gradient happens to be doing.
    "Style: Sub,{font},{ssize},&H00FFFFFF,&H000000FF,&H00101010,&H80000000,"
    "0,0,0,0,100,100,0,0,1,{sow},2,2,{smL},{smR},{smargin},1\n"
)

# Below this backdrop luminance (0..255) the titles flip to light-on-dark.
_TEXT_LUMA_THRESHOLD = 140


def _ass_colour(rgb: tuple[int, int, int], alpha: int = 0) -> str:
    """An ASS colour literal `&HAABBGGRR` from an (r, g, b) tuple."""
    r, g, b = rgb
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


# Dark text + white(unused, outline 0) over the light pastel skin — the original look.
_LIGHT_BG_TEXT = {"npri": "&H00A06B8A", "cpri": "&H00502A55", "ocol": "&H00FFFFFF", "ow": 0}
# Light text + a dark outline so it reads over a dark/mid chosen background.
_DARK_BG_TEXT = {
    "npri": _ass_colour((214, 202, 230)),  # soft light lavender (album line)
    "cpri": _ass_colour((246, 246, 250)),  # near-white (track line)
    "ocol": _ass_colour((18, 16, 26)),     # dark edge for legibility on mid-tones
    "ow": 2,
}


def _text_palette(bg_color: tuple[int, int, int] | None) -> dict:
    """Pick the title colour palette for a backdrop: light-on-dark when `bg_color` is dark,
    else the default dark-on-light. `None` (default gradient) always uses dark-on-light."""
    if bg_color is None:
        return _LIGHT_BG_TEXT
    r, g, b = bg_color
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    return _DARK_BG_TEXT if luma < _TEXT_LUMA_THRESHOLD else _LIGHT_BG_TEXT

# WrapStyle 0 = smart auto-wrapping: a long title breaks onto balanced lines that fit within
# the right column (PlayResX − MarginL − MarginR), so it never overflows the frame or spills
# left onto the photo. (Was 2 = no wrapping, which let long chapter titles run off-frame.)
# We still emit hard breaks as `\N` in `_escape_ass`, which break under any wrap style.
_ASS_HEADER = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n"
    "WrapStyle: 0\n"
    "ScaledBorderAndShadow: yes\n"
    "PlayResX: {w}\n"
    "PlayResY: {h}\n\n"
)

_ASS_EVENTS_HEADER = (
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)

_TRAILING_BACKSLASH = re.compile(r"\\+$")

# Every chapter title fades in and out so the change of chapter reads as a transition.
# Kept as a constant, not inlined: a backslash cannot appear inside an f-string expression
# on the Python this ships against.
_CHAPTER_FADE = "{\\fad(400,400)}"


def sub_font_px(height: int) -> int:
    """Burned-narration font size — ~4.2% of the frame height (45 px at 1080p).

    The conventional subtitle proportion. Kept as a function so the tests can assert the
    layout clears the progress track at any resolution rather than pinning a 1080p number.
    """
    return max(12, round(height * 0.042))


def sub_margin_v(height: int) -> int:
    """Distance from the bottom of the frame to the narration block."""
    return round(height * 0.06)


def _escape_ass(text: str) -> str:
    """Make arbitrary title text safe inside an ASS Dialogue Text field.

    `{`/`}` open/close ASS override blocks and a literal newline ends the event, so a
    stray one in a chapter title would corrupt the line or inject a tag. Commas are safe
    — Text is the final field, so libass takes the rest of the line verbatim.
    """
    text = text.replace("{", "(").replace("}", ")")
    text = text.replace("\r\n", "\\N").replace("\r", "\\N").replace("\n", "\\N")
    return _TRAILING_BACKSLASH.sub("", text)  # a lone trailing backslash is meaningless


# -- fitting a title into the player's title block ----------------------------

# The "now playing" titles are laid out in a fixed box (`PlayerLayout`), so a long chapter
# name has to be made to fit rather than allowed to grow into the visualizer bars below it.
_TITLE_MIN_SCALE = 0.62    # never shrink a title below this fraction of its layout size
_TITLE_SHRINK_STEP = 0.06  # try the layout size, then 94%, 88%, … of it
# The album line may now wrap onto a second line rather than ellipsising a long novel
# title — see `build_ass_subtitles`, which pushes the chapter title (and its band) down
# by exactly the extra line when this happens, so the two can never overlap.
_NOVEL_MAX_LINES = 2
# libass synthesises the Chapter style's bold from the same regular TTF we measure with,
# which renders a little wider than Pillow reports — wrap against a slightly narrower box
# so a fitted line cannot come out one pixel too long and get re-wrapped by libass.
_TITLE_WIDTH_SLACK = 0.94
_ELLIPSIS = "…"

# User-facing multiplier on the novel title's BASE size (before `fit_title` ever shrinks
# it) — raising it gives a long title more headroom before it hits `_TITLE_MIN_SCALE` and
# gets ellipsised. Same bounds as the thumbnail's own text-scale controls.
DEFAULT_TITLE_SCALE = 1.0
MIN_TITLE_SCALE = 0.5
MAX_TITLE_SCALE = 2.0


def font_file_for(family: str) -> str:
    """The bundled TTF whose name-table family is `family` (the default font's if unknown).

    `build_ass_subtitles` is given a family name (that is what libass resolves a style by),
    but measuring text needs the file itself.
    """
    for spec in VIDEO_FONTS.values():
        if spec["family"] == family:
            return spec["file"]
    return VIDEO_FONTS[DEFAULT_VIDEO_FONT]["file"]


@functools.lru_cache(maxsize=64)
def _title_font(font_path: str, size_px: int):
    """A cached Pillow font — a part can hold hundreds of chapters, each measured."""
    from PIL import ImageFont

    return ImageFont.truetype(font_path, size_px)


def _ellipsise(font, text: str, max_width: int) -> str:
    """`text` trimmed until it plus an ellipsis fits `max_width`."""
    if font.getlength(text) <= max_width:
        return text
    trimmed = text
    while trimmed and font.getlength(trimmed + _ELLIPSIS) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed.rstrip() + _ELLIPSIS) if trimmed.strip() else _ELLIPSIS


def fit_title(
    text: str,
    font_path: Path | str | None,
    base_px: int,
    max_width: int,
    max_height: int | None = None,
    *,
    max_lines: int | None = None,
) -> tuple[list[str], int]:
    """Lay `text` out inside `max_width` × `max_height`, returning `(lines, font_px)`.

    Shrinks before it truncates: the layout size is tried first, then progressively smaller
    ones down to `_TITLE_MIN_SCALE`, taking the first that wraps inside the box. Only if
    even the smallest does not fit is the text cut and ellipsised — so "Chương 1234: …"
    stays whole and merely gets smaller, and can never run over the bars below it.

    With no `font_path` (or an unreadable one) the text is returned as a single unmeasured
    line at `base_px`, i.e. exactly the pre-fitting behaviour.
    """
    if font_path is None:
        # No measurable font: hand the title back untouched (hard breaks and all) so the
        # caller emits exactly what it did before fitting existed.
        return ([text], base_px) if (text or "").strip() else ([], base_px)
    # A title's own line breaks are honoured — each is wrapped on its own, so an author's
    # break survives and only the overflow is re-wrapped.
    paragraphs = [" ".join(part.split()) for part in re.split(r"[\r\n]+", text or "")]
    paragraphs = [part for part in paragraphs if part]
    if not paragraphs:
        return [], base_px
    budget = max(1, int(max_width * _TITLE_WIDTH_SLACK))
    floor = max(8, round(base_px * _TITLE_MIN_SCALE))
    step = max(1, round(base_px * _TITLE_SHRINK_STEP))
    sizes = list(range(base_px, floor, -step)) + [floor]
    fallback = None
    for size in sizes:
        try:
            font = _title_font(str(font_path), size)
        except (OSError, ImportError):
            return [" ".join(paragraphs)], base_px  # unreadable font — leave it alone
        lines = [line for part in paragraphs for line in _wrap_title(part, font, budget)]
        ascent, descent = font.getmetrics()
        line_h = ascent + descent
        fits = all(font.getlength(line) <= budget for line in lines)
        if max_lines is not None:
            fits = fits and len(lines) <= max_lines
        if max_height is not None:
            fits = fits and len(lines) * line_h <= max_height
        if fits:
            return lines, size
        fallback = (font, lines, line_h)
    # Even the smallest size overflows: keep the lines the box holds, ellipsise the last.
    font, lines, line_h = fallback
    keep = len(lines)
    if max_lines is not None:
        keep = min(keep, max_lines)
    if max_height is not None:
        keep = min(keep, max(1, max_height // line_h))
    kept = lines[:keep]
    tail = " ".join(lines[keep - 1:])  # the last kept line plus everything dropped
    kept[-1] = _ellipsise(font, tail, budget)
    return kept, floor


def _title_event_text(lines: list[str], size_px: int, base_px: int, prefix: str = "") -> str:
    """One ASS Text field for a fitted title: overrides, then the lines joined by `\\N`.

    The `\\fs` override is emitted ONLY when the fit shrank the title, so a title that
    needs no shrinking produces exactly the bytes it did before fitting existed.
    """
    override = prefix
    if size_px != base_px:
        # Fold \fs into the caller's override block when there is one (`{\fad(…)\fs42}`),
        # so an event never carries two adjacent blocks.
        override = f"{prefix[:-1]}\\fs{size_px}}}" if prefix.endswith("}") \
            else f"{prefix}{{\\fs{size_px}}}"
    return override + "\\N".join(_escape_ass(line) for line in lines)


def build_ass_subtitles(
    segments: list[MergeSegment],
    novel_title: str,
    *,
    width: int = 1920,
    height: int = 1080,
    font_name: str = FONT_NAME,
    bg_color: tuple[int, int, int] | None = None,
    narration=None,
    font_file: Path | None = None,
    show_bars: bool = True,
    title_scale: float = DEFAULT_TITLE_SCALE,
) -> str:
    """An ASS document: the novel title for the whole video + one event per chapter.

    Chapter events are timed by the cumulative sum of `MergeSegment.seconds` — the same
    offset math as merge's chapter markers, so titles change exactly at the audio
    boundaries. Each chapter title fades in/out (`\\fad`) so it changes smoothly; the
    novel title stays solid the whole video. Both titles form the player's "now playing"
    block in the right column (`PlayerLayout` fixes the placement): the novel title is the
    muted album line above, the chapter title the bold track line below it. The title colours
    follow `bg_color` — light-on-dark over a dark chosen background, dark-on-light otherwise.

    `narration`, when given, is a list of `subtitles.Cue` already in PART time (see
    `subtitles.part_cues`); each becomes a bottom-centre event in the `Sub` style. Passing
    `None` — the default — produces byte-identical output to before feature 041, so the
    burned-in option cannot change a video nobody asked to change.

    `font_file` is the TTF behind `font_name`; given one, every title is measured and
    FITTED to the block it belongs in — wrapped at the column width and shrunk (never
    below `_TITLE_MIN_SCALE`, then ellipsised) so a long chapter name stops at the top of
    the visualizer bars instead of running over them. `show_bars=False` frees the bars'
    strip, so the chapter title gets that much more room. Without `font_file` the titles
    are emitted unmeasured, exactly as before.

    `title_scale` raises or lowers the novel title's BASE size before fitting even starts
    (1.0 = the original layout) — see `PlayerLayout.of`.
    """
    lay = PlayerLayout.of(width, height, title_scale=title_scale)
    palette = _text_palette(bg_color)
    total = sum(s.seconds for s in segments)
    # The album line may wrap onto a second line before it resorts to an ellipsis (a title
    # that fits at the layout size is never wrapped just because it COULD be — `fit_title`
    # only reaches for the second line when one isn't enough). When it does wrap, the
    # chapter title — and the band it fits into — are pushed down by exactly that extra
    # line, computed here BEFORE the styles block is written, since MarginV is fixed per
    # style for the whole document.
    novel_lines, novel_px = fit_title(
        novel_title, font_file, lay.novel_font_px, lay.text_width, max_lines=_NOVEL_MAX_LINES
    )
    chapter_margin_v = lay.chapter_margin_v
    chapter_band = lay.chapter_band_h(show_bars)
    if font_file is not None and len(novel_lines) > 1:
        try:
            ascent, descent = _title_font(str(font_file), novel_px).getmetrics()
        except (OSError, ImportError):
            pass
        else:
            extra = (len(novel_lines) - 1) * (ascent + descent)
            chapter_margin_v += extra
            chapter_band = max(0, chapter_band - extra)
    out = [
        _ASS_HEADER.format(w=width, h=height),
        _ASS_STYLES.format(
            font=font_name, nsize=lay.novel_font_px, csize=lay.chapter_font_px,
            mL=lay.text_margin_l, mR=lay.text_margin_r,
            nmargin=lay.novel_margin_v, cmargin=chapter_margin_v,
            npri=palette["npri"], cpri=palette["cpri"],
            ocol=palette["ocol"], ow=palette["ow"],
            ssize=sub_font_px(height), sow=max(2, round(height * 0.0035)),
            smL=round(width * 0.08), smR=round(width * 0.08),
            smargin=sub_margin_v(height),
        ),
        "\n",
        _ASS_EVENTS_HEADER,
    ]
    out.append(
        f"Dialogue: 0,{_ass_time(0)},{_ass_time(total)},Novel,,0,0,0,,"
        f"{_title_event_text(novel_lines, novel_px, lay.novel_font_px)}\n"
    )
    start = 0.0
    for seg in segments:
        end = start + seg.seconds
        # The \fad override is added OUTSIDE the escaped title, so a title's own braces
        # (already neutralised by _escape_ass) can't break out of or corrupt the fade.
        lines, size_px = fit_title(
            seg.title, font_file, lay.chapter_font_px, lay.text_width, chapter_band
        )
        out.append(
            f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Chapter,,0,0,0,,"
            f"{_title_event_text(lines, size_px, lay.chapter_font_px, _CHAPTER_FADE)}\n"
        )
        start = end

    for cue in narration or []:
        text = _escape_ass((cue.text or "").strip())
        if not text:
            continue  # a chunk can clean down to nothing — see feature 038
        out.append(
            f"Dialogue: 0,{_ass_time(cue.start)},{_ass_time(cue.end)},Sub,,0,0,0,,{text}\n"
        )
    return "".join(out)


# -- YouTube description ------------------------------------------------------

def build_youtube_description(
    segments: list[MergeSegment], novel_title: str, *, max_chars: int | None = None
) -> str:
    """A YouTube description whose chapter timestamps become clickable jump markers.

    YouTube turns a description into video chapters when it finds timestamps that start
    at `0:00`, ascend, and number at least 3 — so the first chapter here is always `0:00`.
    Each line is `<timestamp> <chapter title>`; the title header lines above are ignored
    by YouTube's parser but read nicely for a human.

    Capped to YouTube's 5000 characters like the richer builder below. It writes to the
    same `.txt` path `_write_metadata` does and is normally overwritten by it — but if a
    render succeeds and the metadata pass then fails, this is the description the upload
    reads, so it must not be the one that overflows.
    """
    header = [novel_title.strip(), "", "Mục lục chương:"] if novel_title.strip() \
        else ["Mục lục chương:"]
    text, _dropped = fit_description(
        header, _chapter_timestamp_lines(segments), [], max_chars=max_chars
    )
    return text


# -- rich per-part title & description (feature 025) --------------------------

DEFAULT_VIDEO_CREDIT = "Fox Novel"


# The source edition's on-disk marker. The site's own audio releases already carry it
# (`exports/audio/nguon-0007-….mp3`, written by `AudioDownloadWorker`); this is the same
# idea one level up. It exists because a chapter window and a source window are keyed by
# two different number spaces — chapter number vs `SourceAudio.index` — so rendering both
# under one name made "chương 1-10" and "phần 1-10 của bản nguồn" the same folder, the same
# .mp4, and the same `<stem>.upload.json` (which holds a live YouTube video id).
SOURCE_EDITION_MARKER = "nguon"


def edition_slug(slug: str, *, source_audio: bool = False) -> str:
    """The slug this EDITION's parts are named after. The only place the marker is spelled.

    Chapter audio keeps the plain slug, unchanged and forever: it already names every part
    folder and every `.upload.json` on disk, so moving it would strand published videos.
    Only the source edition is namespaced, which is why this feature needed no migration.
    """
    return f"{slug}-{SOURCE_EDITION_MARKER}" if source_audio else slug


def video_part_name(
    slug: str, first_num: int, last_num: int, *,
    whole_novel: bool = False, source_audio: bool = False,
) -> str:
    """The output file name for one part video — the single source of truth for naming.

    A single whole-novel video is just `{slug}.mp4`; every windowed part is
    `{slug}-{first:04d}-{last:04d}.mp4`. The GUI uses this to tell which parts already exist.

    `source_audio` selects the edition (see `edition_slug`). The two editions must never
    produce the same name: their numbers mean different things, and every sidecar — the
    thumbnail, the description, the "đã tạo" tick, the upload record — is keyed off this.
    """
    slug = edition_slug(slug, source_audio=source_audio)
    if whole_novel:
        return f"{slug}.mp4"
    return f"{slug}-{first_num:04d}-{last_num:04d}.mp4"


def video_part_dir_name(
    slug: str, first_num: int, last_num: int, *,
    whole_novel: bool = False, source_audio: bool = False,
) -> str:
    """The per-part output SUBFOLDER name — one folder per video.

    Each part video and its sidecars (`.title.txt` / `.txt` / `.tags.txt` / `.jpg`) live in
    their own folder so a single part can be uploaded without picking it out from among all
    the other parts. The folder name is just the part's file stem (`video_part_name` minus
    the `.mp4`).
    """
    return Path(
        video_part_name(
            slug, first_num, last_num,
            whole_novel=whole_novel, source_audio=source_audio,
        )
    ).stem


def resolve_part_video(
    video_dir: Path, slug: str, first_num: int, last_num: int, *,
    whole_novel: bool = False, source_audio: bool = False,
) -> Path:
    """The .mp4 path a window's part lives at — the one lookup every caller shares.

    In order: the per-part folder (`video_dir/<stem>/<stem>.mp4`) if its video exists; the
    pre-per-folder flat file; then, for the chapter edition only, a part folder marked as
    having a chapter inserted (feature 104) whose span contains the window. That last one
    exists because the planner trims a window to its voiced chapters: until a chapter
    inserted at a part's edge has audio, the window is one chapter narrower than the
    folder, and without this the part would read as never rendered and invite a
    duplicate render and upload. Otherwise the per-folder path, where a render would go.
    """
    name = video_part_name(
        slug, first_num, last_num, whole_novel=whole_novel, source_audio=source_audio,
    )
    video_dir = Path(video_dir)
    per_folder = video_dir / Path(name).stem / name
    if per_folder.is_file():
        return per_folder
    legacy = video_dir / name
    if legacy.is_file():
        return legacy
    if not whole_novel and not source_audio:
        from noveltrans.video_inserts import marked_part_covering

        marked = marked_part_covering(video_dir, slug, first_num, last_num)
        if marked is not None:
            return marked
    return per_folder


_COMMITTED_SUFFIX_RE = re.compile(r"^(\d+)-(\d+)$")


def discover_committed_video_windows(
    video_dir: Path, slug: str, *, source_audio: bool = False
) -> dict[int, int]:
    """Already-"đã tạo" batch windows on disk for this novel, as `{first_num: last_num}`.

    A window counts as committed once a real render exists for it, or the user manually
    ticked it "đã tạo" (see `noveltrans.video_state`) — either way, the user has treated
    that exact chapter span as finished. `plan_locked_video_windows` uses this to freeze a
    part that was rendered before translation caught up (e.g. only 8 of a 10-chapter
    batch existed yet), instead of silently growing it once more chapters arrive — new
    chapters start the *next* part instead of retroactively swelling an already-"đã tạo"
    one out from under an already-uploaded video.

    Only the modern per-part-subfolder layout is scanned (`video_dir/<stem>/<stem>.mp4`,
    written by every render since feature 026) — legacy flat single-folder renders predate
    the per-folder change entirely and are read-compatible for display purposes only, not
    reconsidered here as commit points.

    Scoped to ONE edition (`source_audio`, see `edition_slug`): a rendered chapter part is
    not a commit point for the source edition's grid, and vice versa — their numbers mean
    different things. `iter_rendered_part_dirs` enforces that; see its docstring.
    """
    from noveltrans.video_state import effective_created

    return {
        first_num: last_num
        for part_dir, first_num, last_num in iter_rendered_part_dirs(
            video_dir, slug, source_audio=source_audio
        )
        if effective_created(part_dir / f"{part_dir.name}.mp4")
    }


def iter_rendered_part_dirs(video_dir: Path, slug: str, *, source_audio: bool = False):
    """`(part_dir, first_num, last_num)` for every per-part subfolder of ONE edition.

    The shared scan behind `discover_committed_video_windows` and the video tab's
    description resync. It yields folders and their chapter spans only — whether a part
    counts as "đã tạo" (a real render vs. a manual tick) is the caller's question, and the
    two callers answer it differently: freezing a batch window needs the manual tick to
    count, while rewriting a stale `.txt` needs a file that actually exists.

    The two editions partition cleanly here with no extra filtering, which is the whole
    reason the marker is a slug SUFFIX rather than a separate directory: the scan is
    `{slug}-` followed by digits-dash-digits, so a source folder (`{slug}-nguon-0001-0010`,
    remainder `nguon-0001-0010`) simply fails the regex during a chapter scan, and a chapter
    folder fails the prefix during a source scan. A novel whose own slug happens to end in
    `-nguon` is still safe: the extra segment leaves the remainder non-numeric either way.
    """
    slug = edition_slug(slug, source_audio=source_audio)
    video_dir = Path(video_dir)
    if not video_dir.is_dir():
        return
    prefix = f"{slug}-"
    for entry in sorted(video_dir.iterdir()):
        if not entry.is_dir() or not entry.name.startswith(prefix):
            continue
        m = _COMMITTED_SUFFIX_RE.match(entry.name[len(prefix):])
        if m:
            yield entry, int(m.group(1)), int(m.group(2))


def plan_locked_video_windows(
    chapters: list, voice: str, batch: int, committed: dict[int, int]
) -> list[tuple[int, MergeWindow]]:
    """Batch-mode `MergeWindow`s for video export, each paired with its true part number.

    Identical to `plan_merge_windows(..., mode="batch")` when `committed` is empty — same
    grid, same windows (including feature 098's "a disabled chapter doesn't occupy a
    slot" rule — see `_batch_window_end`). The difference: a window whose start chapter
    is a key in `committed` (from `discover_committed_video_windows`) is frozen to that
    window's already-committed span instead of being computed fresh. Chapters that arrive
    after a part was committed start the *next* part instead of retroactively growing one
    that may already be uploaded — see feature 058's follow-up discussion.

    A committed span is a fact about the past — a real render on disk, or an explicit
    manual split/merge — and is NEVER recomputed, resized, or filtered by `enabled`: a
    chapter disabled after its part was already rendered cannot retroactively edit that
    video. Only the NOT-yet-committed stretches of the sequence are computed fresh from
    the current enabled set, and a fresh window is never allowed to walk PAST an upcoming
    committed span's start (`_batch_window_end`'s `max_num` argument is capped at it) —
    otherwise a disabled chapter earlier in the novel could shift the walk past a frozen
    span without ever landing on it.

    Part numbers can no longer be `(first_num - 1) // batch + 1` once a window deviates
    from the fixed grid — they're this window's 1-based position in the *entire* novel's
    sequence instead, counted here from chapter 1 regardless of what range the caller
    actually wants rendered, so a single re-rendered part still gets its true number (the
    same reason `merge.part_number` avoids "position in the list being rendered").
    """
    avail = sorted(
        (c for c in chapters if c.enabled and c.audio_path and c.audio_voice == voice),
        key=lambda c: c.index,
    )
    if not avail:
        return []
    size = int(batch or 0)
    if size < 1:
        raise ValueError("batch size must be >= 1")
    max_num = avail[-1].index + 1
    disabled_numbers = disabled_chapter_numbers(chapters)
    frozen = sorted(committed.items())

    result: list[tuple[int, MergeWindow]] = []
    lo = 1
    part_num = 0
    fi = 0
    while lo <= max_num:
        upcoming = frozen[fi] if fi < len(frozen) else None
        if upcoming is not None and upcoming[0] <= lo:
            hi = upcoming[1]
            fi += 1
        else:
            limit = min(max_num, upcoming[0] - 1) if upcoming is not None else max_num
            hi = _batch_window_end(lo, size, limit, disabled_numbers)
        sel = [c for c in avail if lo <= c.index + 1 <= hi]
        part_num += 1
        if sel:
            result.append((part_num, MergeWindow(sel[0].index + 1, sel[-1].index + 1, sel)))
        lo = hi + 1
    return result


# Which way round the video title reads. A fixed choice rather than a free template: the
# rename resync (`rename.resync_title_sidecars`) has to recognise a generated title to
# rewrite it, and two known shapes stay recognisable where a template would not.
TITLE_ORDERS = ("name_first", "part_first")
DEFAULT_TITLE_ORDER = "part_first"  # "Phần N - {tên}" (117)


def build_upload_title(
    vn_title: str, part_num: int | None, order: str = DEFAULT_TITLE_ORDER,
    layout: str = LAYOUT_PLAYER, tag: str | None = None,
) -> str:
    """The video title: `{vn_title} - Phần {N}`, or `Phần {N} - {vn_title}` when `order` is
    "part_first"; just `vn_title` for a whole-novel video. A VTuber-layout video starts
    with the stream tag, `【READING】{title}` (`vtuber.READING_TAG`).

    `part_num is None` means the single video covers the whole novel (no part split), so
    there is no "Phần N" to place. An unrecognised `order` reads as the default.
    `tag` replaces 【READING】 (the setting "Tiền tố tiêu đề"; "" = no tag).
    """
    vn_title = (vn_title or "").strip()
    tag = title_prefix(tag) if layout == LAYOUT_VTUBER else ""
    if part_num is None:
        return f"{tag}{vn_title}"
    if order not in TITLE_ORDERS:
        order = DEFAULT_TITLE_ORDER
    if order == "part_first":
        return f"{tag}Phần {part_num} - {vn_title}"
    return f"{tag}{vn_title} - Phần {part_num}"


def title_prefix(tag: str | None) -> str:
    """The stream tag as it goes before a title: 【READING】 when `tag` is None, nothing
    when it is "", and a custom tag followed by a space unless it ends in a bracket
    ("【REVIEW】Truyện A", "[Review] Truyện A", "Review | Truyện A")."""
    from noveltrans.tts.vtuber import READING_TAG

    tag = READING_TAG if tag is None else (tag or "").strip()
    if not tag:
        return ""
    return tag if tag[-1] in "】]）)」』" else tag + " "


def _tag_kw(title_tag: str | None) -> dict:
    return {} if title_tag is None else {"title_tag": title_tag}


def _is_chapter(seg: MergeSegment) -> bool:
    """A chapter's own segment — not the intro, the closing commentary, a note between
    chapters (feature 140), which keep their titles as they are."""
    from noveltrans.tts.commentary import COMMENTARY_TITLES

    return seg.kind == "" and not seg.speaker and seg.title not in COMMENTARY_TITLES


def _chapter_timestamp_lines(segments: list[MergeSegment], prefix: str = "") -> list[str]:
    """`<timestamp> <title>` lines for the chapter table; first is always `0:00`. The
    `prefix` (feature 141) goes before each chapter's line only."""
    from noveltrans.video_settings import chapter_prefixed

    lines = []
    start = 0.0
    for seg in segments:
        title = chapter_prefixed(prefix, seg.title) if _is_chapter(seg) else seg.title
        lines.append(f"{_yt_timestamp(start)} {title}")
        start += seg.seconds
    return lines


def fit_video_description(
    segments: list[MergeSegment],
    *,
    original_title: str,
    vn_title: str,
    original_author: str,
    vn_author: str,
    total_chapters: int,
    credit: str = DEFAULT_VIDEO_CREDIT,
    max_chars: int | None = None,
    overview: str = "",
    has_commentary: bool = False,
    notes_every: int = 0,
    chapter_prefix: str = "",
) -> tuple[str, int]:
    """`(description, chapters dropped from the index)` — the capped primary builder.

    `overview` (a sentence or two from the part's intro) and `has_commentary` add a short
    "what this part is about / ends with the channel's commentary" block (feature 140);
    `notes_every` > 0 says the video also has the channel's notes after every N chapters.

    Same output as `build_video_description` (which is the plain-string wrapper over this),
    plus how many chapters had to be lopped off the index to fit YouTube's 5000-character
    budget. Callers that can surface that — the video tab's parts table — use this one; the
    render worker discards it. See `tts/description.py` for the fitting rules.
    """
    return fit_description(
        [
            *description_header_lines(
                original_title=original_title, vn_title=vn_title,
                original_author=original_author, vn_author=vn_author,
            ),
            f"Số chương: {total_chapters}",
            *_commentary_lines(overview, has_commentary, notes_every),
            "",
            "Mục lục chương:",
        ],
        _chapter_timestamp_lines(segments, chapter_prefix),
        ["", f"Tạo bởi: {credit}"],
        max_chars=max_chars,
    )


_COMMENTARY_WHAT = (
    "phần phân tích, đánh giá và bình luận của kênh về diễn biến cũng như những điểm "
    "hay của truyện."
)


def _commentary_lines(overview: str, has_commentary: bool, notes_every: int = 0) -> list[str]:
    lines = []
    if (overview or "").strip():
        lines += ["", f"Nội dung phần này: {overview.strip()}"]
    every = "mỗi chương" if notes_every == 1 else f"mỗi {notes_every} chương"
    if notes_every > 0 and has_commentary:
        sentence = f"Sau {every} và ở cuối video đều có {_COMMENTARY_WHAT}"
    elif notes_every > 0:
        sentence = f"Sau {every} đều có {_COMMENTARY_WHAT}"
    elif has_commentary:
        sentence = f"Cuối video có {_COMMENTARY_WHAT}"
    else:
        return lines
    return lines + ([] if lines else [""]) + [sentence]


def description_header_lines(
    *, original_title: str, vn_title: str, original_author: str, vn_author: str
) -> list[str]:
    """The `Tên truyện:` / `Tác giả:` pair at the top of a description.

    Shared so the AI-shortened form can put back exactly the same two lines when there's
    budget left over, rather than growing a second, subtly different spelling of them.

    The `Tác giả:` line drops the trailing quoted Vietnamese clause when `vn_author` is
    empty (older projects translated before the field existed), rather than printing empty
    quotes.
    """
    original_title = (original_title or "").strip()
    vn_title = (vn_title or "").strip()
    original_author = (original_author or "").strip()
    vn_author = (vn_author or "").strip()

    author_line = (
        f'Tác giả: {original_author} "{vn_author}"' if vn_author
        else f"Tác giả: {original_author}"
    )
    return [f'Tên truyện: {original_title} — "{vn_title}"', author_line]


def build_video_description(
    segments: list[MergeSegment],
    *,
    original_title: str,
    vn_title: str,
    original_author: str,
    vn_author: str,
    total_chapters: int,
    credit: str = DEFAULT_VIDEO_CREDIT,
    max_chars: int | None = None,
) -> str:
    """A YouTube description for one part: header block + clickable chapter table + credit.

    Shape (see 025.00-PROMPT.md)::

        Tên truyện: {original_title} — "{vn_title}"
        Tác giả: {original_author} "{vn_author}"
        Số chương: {total_chapters}

        Mục lục chương:
        0:00 {ch1}
        ...

        Tạo bởi: {credit}

    The `Tác giả:` line drops the trailing quoted Vietnamese clause when `vn_author` is empty
    (older projects translated before the field existed), rather than printing empty quotes.
    Chapter timestamps come from the cumulative `MergeSegment.seconds`, so pass segments that
    already carry real durations (the caller runs `_with_real_durations` first).

    The chapter table is trimmed (with a `… còn N chương nữa` line) when a part gathers more
    chapters than YouTube's 5000-character description budget can hold — the header block and
    the credit line always survive. Use `fit_video_description` to learn how many were cut.
    """
    return fit_video_description(
        segments,
        original_title=original_title,
        vn_title=vn_title,
        original_author=original_author,
        vn_author=vn_author,
        total_chapters=total_chapters,
        credit=credit,
        max_chars=max_chars,
    )[0]


# -- the ffmpeg render --------------------------------------------------------

@contextmanager
def _unfinished_output(out_path: Path) -> Iterator[Path]:
    """The file to encode into; it becomes `out_path` only once the encode succeeded.

    ffmpeg outlives the app when the app is killed or crashes, and closes its file neatly,
    so a half-made video under the real name looked finished: the parts list showed it as
    created and a batch run skipped it. The suffix is not `.mp4`, so nothing picks it up.

    A leftover is unlinked rather than overwritten: an orphaned ffmpeg may still be
    writing to it, and two encoders in one file corrupt it.
    """
    work = out_path.with_name(out_path.stem + ".rendering")
    work.unlink(missing_ok=True)
    try:
        yield work
    except BaseException:
        work.unlink(missing_ok=True)
        raise
    try:
        os.replace(work, out_path)
    except OSError as exc:  # e.g. the old video is open in a player on Windows
        raise TtsError(
            f"Đã dựng xong nhưng không ghi đè được {out_path.name} ({exc}). "
            f"Video mới nằm ở {work} — đóng chương trình đang mở video cũ rồi đổi tên "
            "file này thành .mp4."
        ) from exc


def _run_ffmpeg(
    cmd: list[str],
    err_file: Path,
    cancelled: Callable[[], bool] | None,
    deadline: float,
    what: str,
    feed: Callable[[IO[bytes]], None] | None = None,
) -> None:
    """Run one ffmpeg command, polling for cancel/deadline. Raises on failure.

    stderr goes to a file (not a pipe) so a chatty ffmpeg can't fill a pipe buffer and
    deadlock while we poll — the same pattern as merge_chapters.

    `feed`, when given, writes ffmpeg's stdin from a thread (the VTuber layout streams the
    avatar frames this way) and the stream is closed when it returns. A cancel or timeout
    kills ffmpeg, which breaks the pipe and ends the feeder; an error raised by the
    feeder itself is re-raised here.
    """
    feed_error: list[BaseException] = []
    with open(err_file, "w", encoding="utf-8") as err:
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE if feed else None,
                stdout=subprocess.DEVNULL, stderr=err, **no_console_kwargs()
            )
        except FileNotFoundError as exc:
            raise TtsError("Không tìm thấy ffmpeg — cài ffmpeg để tạo video.") from exc
        feeder = None
        if feed is not None:
            def _feed() -> None:
                try:
                    feed(proc.stdin)
                except BrokenPipeError:
                    pass  # ffmpeg went away (cancel, error): its own exit code says why
                except OSError as exc:
                    if exc.errno != errno.EINVAL:  # EINVAL: a broken pipe on Windows
                        feed_error.append(exc)
                        _terminate(proc)
                except BaseException as exc:  # noqa: BLE001 — reported by the poller
                    feed_error.append(exc)
                    _terminate(proc)
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            feeder = threading.Thread(target=_feed, name="ffmpeg-feed", daemon=True)
            feeder.start()
        try:
            while True:
                try:
                    proc.wait(timeout=0.3)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled is not None and cancelled():
                        _terminate(proc)
                        raise MergeCancelled()
                    if time.monotonic() > deadline:
                        _terminate(proc)
                        raise TtsError(f"ffmpeg quá thời gian khi {what} — thử lô nhỏ hơn.")
        finally:
            if feeder is not None:
                feeder.join(timeout=10)
    if feed_error:
        raise TtsError(f"Lỗi khi dựng avatar ({what}): {feed_error[0]}") from feed_error[0]
    if proc.returncode != 0:
        detail = err_file.read_text(encoding="utf-8", errors="replace").strip()[-300:]
        raise TtsError(f"ffmpeg trả lỗi (mã {proc.returncode}) khi {what}: {detail}")


# All chapter PCM is normalised to this before concatenation, so the raw byte stream is
# uniform (a hard requirement for headerless concat) regardless of each file's own format.
_PCM_RATE = 48000
_PCM_ARGS = ("-f", "s16le", "-ac", "1", "-ar", str(_PCM_RATE))


def _concat_audio(
    paths: list[Path | str],
    audio_file: Path,
    err_file: Path,
    cancelled: Callable[[], bool] | None,
    deadline: float,
) -> None:
    """Concatenate chapter audio into one AAC track WITHOUT the concat demuxer.

    Why not `-f concat`: that demuxer accumulates each input's timestamps, and (at least
    in the ffmpeg build shipped here) overflows a signed 32-bit sample counter at
    2**31 / 48000 Hz ≈ 12.4 hours — past which it emits a wrapped, non-monotonic DTS and
    the muxer simply stops advancing, silently truncating any longer "toàn bộ" video to
    ~12.4h. Instead we decode each file independently to raw 48 kHz mono PCM (headerless,
    so it carries no timestamps at all) and stream the samples into a single encoder that
    stamps one fresh monotonic timeline — correct for any total length.

    The decoders run one at a time, each writing straight into the encoder's stdin, so the
    encoder consumes concurrently and the pipe never deadlocks. Honours cancel/deadline.
    """
    with open(err_file, "w", encoding="utf-8") as err:
        try:
            enc = subprocess.Popen(
                ["ffmpeg", "-y", *_PCM_ARGS, "-i", "pipe:0",
                 "-c:a", "aac", "-b:a", "96k", str(audio_file)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err,
                **no_console_kwargs(),
            )
        except FileNotFoundError as exc:
            raise TtsError("Không tìm thấy ffmpeg — cài ffmpeg để tạo video.") from exc

        def _poll(proc: subprocess.Popen, *others: subprocess.Popen) -> None:
            """Wait for `proc`, tearing everything down on cancel/deadline."""
            while True:
                try:
                    proc.wait(timeout=0.3)
                    return
                except subprocess.TimeoutExpired:
                    if cancelled is not None and cancelled():
                        for p in (proc, *others):
                            _terminate(p)
                        raise MergeCancelled()
                    if time.monotonic() > deadline:
                        for p in (proc, *others):
                            _terminate(p)
                        raise TtsError("ffmpeg quá thời gian khi ghép âm thanh — thử lô nhỏ hơn.")

        try:
            for path in paths:
                if enc.poll() is not None:
                    break  # encoder exited early (e.g. disk full) — reported below
                dec = subprocess.Popen(
                    ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), *_PCM_ARGS, "pipe:1"],
                    stdout=enc.stdin, stderr=subprocess.DEVNULL,
                    **no_console_kwargs(),
                )
                _poll(dec, enc)
                if dec.returncode != 0:
                    _terminate(enc)
                    raise TtsError(
                        f"ffmpeg không giải mã được audio chương ({Path(path).name}) khi ghép."
                    )
            if enc.stdin:
                enc.stdin.close()  # EOF → the encoder finalises the file
            _poll(enc)
        finally:
            if enc.stdin and not enc.stdin.closed:
                enc.stdin.close()

    if enc.returncode != 0:
        detail = err_file.read_text(encoding="utf-8", errors="replace").strip()[-300:]
        raise TtsError(f"ffmpeg trả lỗi (mã {enc.returncode}) khi ghép âm thanh: {detail}")


@dataclass(frozen=True)
class QrOverlay:
    """A donation QR card shown beside the spinning logo on every video.

    `image` is the QR code itself (any square-ish crop of it); `bank_name` and `account` are
    printed under it. The card is baked once per render into the static skin.
    """

    image: Path
    bank_name: str
    account: str


def load_qr_overlay(image: str, bank_name: str, account: str) -> QrOverlay | None:
    """Build the QR overlay from the saved settings, or None when it is not set up.

    None when no image path is saved or the file is gone — a stale path must not break every
    render; the video simply goes out without the card.
    """
    image = (image or "").strip()
    if not image or not Path(image).is_file():
        return None
    return QrOverlay(Path(image), (bank_name or "").strip(), (account or "").strip())


def _bake_qr_card(overlay: QrOverlay, lay: PlayerLayout, font_dir: Path, tmp_dir: Path) -> Path:
    """Render the QR card PNG at the exact box the layout reserved for it."""
    return build_qr_card(
        overlay.image, tmp_dir / "qr_card.png",
        width=lay.qr_w, height=lay.qr_h,
        bank_name=overlay.bank_name, account=overlay.account,
        font_path=font_dir / QR_CARD_FONT,
    )


def _filtergraph(width: int, height: int, subs_path: Path, font_dir: Path,
                 total_seconds: float, spin_vinyl: bool = True,
                 viz_audio: str = "1:a", show_bars: bool = True,
                 has_qr: bool = False) -> str:
    """Overlay the animated bits onto the pre-baked player artwork.

    Inputs: 0 = the static skin (`build_player_skin`: gradient, framed photo, empty
    progress track), 1 = the audio, 2 = the vinyl disc, 3 = the playhead knob. `viz_audio`
    names the stream that drives the bars — a real render passes a SECOND copy of the same
    audio file (see `render_video`) so the bars never freeze on a long video. Here we add
    the moving parts:
      * the vinyl (input 2): when `spin_vinyl`, `rotate`d by an angle that grows with time
        so it spins in place (`ow=iw:oh=ih` keeps the frame; `fillcolor=none` keeps corners
        clear); otherwise overlaid statically — skipping the per-frame rotate, the single
        biggest filter cost, for a much faster encode;
      * the `showfreqs` bar spectrum (from `viz_audio`) in the right column (purple, so
        it reads over the light skin — no `rate=` option, it animates at the output `-r`);
        dropped entirely when `show_bars` is False, which also hands the strip it occupied
        to the chapter title (see `build_ass_subtitles`);
      * the playhead knob (input 3) slid along the track, its x a linear function of
        `t / total` so it tracks real playback progress;
      * the burned-in ASS titles.
    `has_qr` must match the skin: it positions the disc inside the QR-card row (the card
    itself is static, baked into the skin, so it is not an input here).
    """
    lay = PlayerLayout.of(width, height, has_qr=has_qr)
    subs = str(subs_path).replace("\\", "/").replace(":", r"\:")
    fonts = str(font_dir).replace("\\", "/").replace(":", r"\:")
    total = max(total_seconds, 0.001)  # guard the knob's t/total against a zero divide
    knob_x = f"{lay.track_x}+(t/{total})*{lay.track_w}-{lay.knob_half}"
    knob_y = lay.track_y - lay.knob_half
    if spin_vinyl:
        vinyl = (
            f"[2:v]format=rgba,rotate=a='2*PI*t/{_VINYL_SPIN_SECONDS}':fillcolor=none:"
            f"ow=iw:oh=ih[vin];"
            f"[0:v][vin]overlay={lay.vinyl_x}:{lay.vinyl_y}[s1];"
        )
    else:
        vinyl = f"[0:v][2:v]overlay={lay.vinyl_x}:{lay.vinyl_y}[s1];"  # static, no rotate
    if show_bars:
        bars = (
            f"[{viz_audio}]showfreqs=s={lay.bars_w}x{lay.bars_h}:mode=bar:ascale=sqrt:"
            f"fscale=log:win_size=2048:colors=0x8a52c8[viz];"
        )
        over_bars = f"[s1][viz]overlay={lay.bars_x}:{lay.bars_y}[s2];"
    else:
        bars, over_bars = "", ""  # no visualiser: the vinyl base goes straight to the knob
    knob_in = "[s1]" if not show_bars else "[s2]"
    return (
        f"{bars}"
        f"{vinyl}"
        f"{over_bars}"
        f"{knob_in}[3:v]overlay=x='{knob_x}':y={knob_y}[s3];"
        f"[s3]subtitles='{subs}':fontsdir='{fonts}'[v]"
    )


def _write_sidecars(segments: list[MergeSegment], out_path: Path, novel_title: str) -> None:
    """The `.srt` and `.txt` written beside every rendered video, whatever its layout."""
    # Companion subtitle track, timed from the TTS run itself (feature 040). Written
    # only when some chapter in this part actually has cues: an empty .srt beside a
    # video is worse than none, because it looks like subtitles that failed rather
    # than audio recorded before cues existed.
    srt, _covered, _total = part_srt(segments)
    if srt.strip():
        out_path.with_suffix(".srt").write_text(srt, encoding="utf-8")

    # Companion YouTube description with clickable chapter timestamps.
    out_path.with_suffix(".txt").write_text(
        build_youtube_description(segments, novel_title), encoding="utf-8"
    )


def _chapter_spans(segments: list[MergeSegment]) -> list[tuple[float, float, str]]:
    spans, t = [], 0.0
    for seg in segments:
        spans.append((t, t + seg.seconds, seg.title))
        t += seg.seconds
    return spans


def _avatar_stride(fps: int) -> int:
    """Draw the avatar on twos (every other frame, like hand-drawn anime) at 20 fps and
    up: it halves the bottleneck and still reads as smooth."""
    return 2 if fps >= 20 else 1


def _vtuber_inputs(skin: Path, fps: int, avatar_size: int,
                   avatar_fps: float) -> tuple[list[str], list[str]]:
    """Inputs 0 (the looped skin) and 2 (raw RGBA avatar frames on stdin) around input 1."""
    return ["-loop", "1", "-framerate", str(fps), "-i", str(skin)], [
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{avatar_size}x{avatar_size}",
        "-framerate", f"{avatar_fps:g}", "-i", "pipe:0"]


def _render_vtuber(
    segments: list[MergeSegment], image_path: Path, out_path: Path, font_dir: Path,
    novel_title: str, *, total: float, width: int, height: int, fps: int, font_name: str,
    encoder: str, photo_focus, photo_zoom: float, qr_overlay: QrOverlay | None,
    cancelled: Callable[[], bool] | None, deadline: float, spin_vinyl: bool = True,
    title_tag: str | None = None,
) -> None:
    """Encode the VTuber layout (see `tts/vtuber.py`) into `out_path`.

    The audio's loudness envelope is computed first (one decode pass); then ffmpeg reads
    the static skin, the audio and the avatar frames, which a feeder thread renders
    from the envelope and writes to its stdin while it encodes.
    """
    from noveltrans.tts.avatar import (
        AvatarPerformer, AvatarRenderer, plan_expressions, speech_envelope,
    )
    from noveltrans.tts.vtuber import (
        VtuberLayout, build_vtuber_ass, build_vtuber_skin, chat_messages, vtuber_filtergraph,
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="noveltrans-vtuber-"))
    subs_file = tmp_dir / "chat.ass"
    audio_file = tmp_dir / "audio.m4a"
    skin_file = tmp_dir / "skin.png"
    vinyl_file = tmp_dir / "vinyl.png"
    err_file = tmp_dir / "err.txt"
    qr_file = tmp_dir / "qr_card.png"
    try:
        has_qr = qr_overlay is not None
        lay = VtuberLayout.of(width, height, has_qr=has_qr)
        build_vinyl(font_dir / VINYL_LABEL, vinyl_file, size=lay.vinyl_size)
        cues = part_cues(segments)[0]
        subs_file.write_text(
            build_vtuber_ass(chat_messages(segments, cues), _chapter_spans(segments),
                             novel_title, total, width=width, height=height,
                             font_name=font_name, font_file=font_dir / font_file_for(font_name),
                             has_qr=has_qr, **_tag_kw(title_tag)),
            encoding="utf-8")
        qr_card = None
        if has_qr:
            qr_card = build_qr_card(qr_overlay.image, qr_file, width=lay.qr_w, height=lay.qr_h,
                                    bank_name=qr_overlay.bank_name, account=qr_overlay.account,
                                    font_path=font_dir / QR_CARD_FONT)
        build_vtuber_skin(image_path, skin_file, width=width, height=height,
                          font_path=font_dir / font_file_for(font_name),
                          photo_focus=photo_focus, photo_zoom=photo_zoom, qr_card=qr_card)
        _concat_audio([s.path for s in segments], audio_file, err_file, cancelled, deadline)

        stride = _avatar_stride(fps)
        level = speech_envelope(audio_file, fps, cancelled)
        if cancelled is not None and cancelled():
            raise MergeCancelled()

        def feed(stdin) -> None:
            renderer = AvatarRenderer(lay.avatar_size)
            moods = plan_expressions(cues)
            for i, pose in enumerate(AvatarPerformer(level, fps, expressions=moods).poses()):
                if i % stride == 0:
                    stdin.write(renderer.render(pose).tobytes())

        def _encode_cmd(enc: str, work: Path) -> list[str]:
            skin_in, avatar_in = _vtuber_inputs(skin_file, fps, lay.avatar_size, fps / stride)
            return [
                "ffmpeg", "-y", *skin_in, "-i", str(audio_file), *avatar_in,
                "-loop", "1", "-framerate", str(fps), "-i", str(vinyl_file),
                "-filter_complex",
                vtuber_filtergraph(width, height, subs_file, font_dir, has_qr=has_qr,
                                   spin_vinyl=spin_vinyl, spin_seconds=_VINYL_SPIN_SECONDS),
                "-map", "[v]", "-map", "1:a",
                *video_encoder_args(enc), "-r", str(fps),
                "-c:a", "copy", "-shortest", "-f", "mp4", str(work),
            ]

        with _unfinished_output(out_path) as work:
            try:
                _run_ffmpeg(_encode_cmd(encoder, work), err_file, cancelled, deadline,
                            "tạo video VTuber", feed=feed)
            except TtsError:
                if encoder == DEFAULT_VIDEO_ENCODER:
                    raise
                work.unlink(missing_ok=True)
                _run_ffmpeg(_encode_cmd(DEFAULT_VIDEO_ENCODER, work), err_file, cancelled,
                            deadline, "tạo video VTuber (đã thử lại bằng CPU sau khi GPU lỗi)",
                            feed=feed)
    finally:
        for f in (subs_file, audio_file, skin_file, vinyl_file, qr_file, err_file):
            f.unlink(missing_ok=True)
        tmp_dir.rmdir()


def render_video(
    segments: list[MergeSegment],
    image_path: Path,
    out_path: Path,
    font_dir: Path,
    novel_title: str,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: int = 25,
    spin_vinyl: bool = True,
    font_name: str = FONT_NAME,
    bg_color: tuple[int, int, int] | None = None,
    burn_subtitles: bool = False,
    show_bars: bool = True,
    title_scale: float = DEFAULT_TITLE_SCALE,
    encoder: str = DEFAULT_VIDEO_ENCODER,
    photo_focus: tuple[float, float] = DEFAULT_PHOTO_FOCUS,
    photo_zoom: float = DEFAULT_PHOTO_ZOOM,
    qr_overlay: QrOverlay | None = None,
    layout: str = LAYOUT_PLAYER,
    cancelled: Callable[[], bool] | None = None,
    title_tag: str | None = None,  # VTuber stream tag; None → 【READING】, "" → none
) -> Path:
    """Render `segments` into an MP4 at `out_path`; also write the YouTube description.

    `layout=LAYOUT_VTUBER` renders the VTuber layout instead (`_render_vtuber`): the avatar
    narrating beside a chat box of the narration, the logo disc and QR card under the chat
    (`spin_vinyl` still turns the disc). `bg_color`, `burn_subtitles`, `show_bars` and
    `title_scale` belong to the player and are ignored.

    `qr_overlay`, when given, adds the donation QR card beside the logo disc (see
    `QrOverlay`); `None` keeps the layout without it.

    The `image_path` is framed on the LEFT of a "music player" skin (pastel gradient); on
    the RIGHT: a spinning vinyl (its centre label is the bundled logo), the novel + chapter
    titles as the "now playing" text (chapter fading on change), an audio-driven bar
    spectrum, and a real progress bar whose playhead slides with playback. The concatenated
    chapter audio plays and `-shortest` ends the video with it. A `<out>.txt` description
    with clickable timestamps is written next to the video. `encoder` picks the codec
    (`libx264` CPU, or `h264_nvenc` on a supported NVIDIA GPU — see `nvenc_available()`);
    if a non-default encoder fails partway through, the render is retried once with
    `libx264` before raising. `show_bars=False` leaves the spectrum out — a little faster
    and a noticeably smaller file, and the chapter title then gets the bars' strip to wrap
    into. `photo_focus` / `photo_zoom` frame the image inside the small photo box (see
    `player_skin.cover_crop`); the defaults are the centre crop. Raises TtsError on ffmpeg
    failure, MergeCancelled if cancelled.
    """
    if not segments:
        raise TtsError("Không có chương nào có audio để tạo video.")
    if cancelled is not None and cancelled():
        raise MergeCancelled()

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="noveltrans-video-"))
    subs_file = tmp_dir / "subs.ass"
    audio_file = tmp_dir / "audio.m4a"
    skin_file = tmp_dir / "skin.png"
    vinyl_file = tmp_dir / "vinyl.png"
    knob_file = tmp_dir / "knob.png"
    err_file = tmp_dir / "err.txt"
    qr_file = tmp_dir / "qr_card.png"

    # Time the titles by the audio the video actually plays, not the (possibly 0/stale)
    # stored durations — otherwise the subtitle events collapse to zero length.
    segments = _with_real_durations(segments)
    total = sum(s.seconds for s in segments)
    # The waveform makes this motion video (not a still), so the encode is slower than
    # 019's stillimage pass — give it more headroom.
    deadline = time.monotonic() + max(3600, int(total) * 6)

    if layout == LAYOUT_VTUBER:
        tmp_dir.rmdir()
        _render_vtuber(segments, image_path, out_path, font_dir, novel_title, total=total,
                       width=width, height=height, fps=fps, font_name=font_name,
                       encoder=encoder, photo_focus=photo_focus, photo_zoom=photo_zoom,
                       qr_overlay=qr_overlay, spin_vinyl=spin_vinyl, cancelled=cancelled,
                       deadline=time.monotonic() + max(3600, int(total) * 8),
                       title_tag=title_tag)
        _write_sidecars(segments, out_path, novel_title)
        return out_path

    try:
        # Shared with the .srt sidecar below, deliberately: one definition of where each
        # chapter starts, so a burned line can never disagree with the sidecar line.
        narration = part_cues(segments)[0] if burn_subtitles else None
        subs_file.write_text(
            build_ass_subtitles(segments, novel_title, width=width, height=height,
                                narration=narration,
                                font_name=font_name, bg_color=bg_color,
                                font_file=font_dir / font_file_for(font_name),
                                show_bars=show_bars, title_scale=title_scale),
            encoding="utf-8",
        )
        # Bake the three artwork layers once; ffmpeg loops each and animates them: the
        # static skin (backdrop), the vinyl disc (spun), and the playhead knob (slid).
        has_qr = qr_overlay is not None
        lay = PlayerLayout.of(width, height, title_scale=title_scale, has_qr=has_qr)
        qr_card = _bake_qr_card(qr_overlay, lay, font_dir, tmp_dir) if has_qr else None
        build_player_skin(image_path, skin_file, width=width, height=height, bg_color=bg_color,
                          photo_focus=photo_focus, photo_zoom=photo_zoom, qr_card=qr_card)
        build_vinyl(font_dir / VINYL_LABEL, vinyl_file, size=lay.vinyl_size)
        build_knob(knob_file, radius=lay.knob_r)

        # 1) Concatenate the per-chapter audio into one AAC track (mixed WAV/MP3 inputs ok).
        #    NOT via the concat demuxer — its 32-bit timestamp counter overflows at ~12.4h
        #    and would truncate a full-novel video; _concat_audio decodes per file instead.
        _concat_audio([s.path for s in segments], audio_file, err_file, cancelled, deadline)

        # 2) Loop the skin/vinyl/knob, spin the vinyl + slide the playhead + draw the bars,
        #    burn the titles, mux the audio, end with it. No -tune stillimage: it animates.
        #    The audio file is opened TWICE on purpose: input 1 is copied to the output,
        #    input 4 feeds `showfreqs`. Sharing one input for both raced on long renders —
        #    the `-c:a copy` side drains packets far ahead of the (much slower) video, and
        #    somewhere past ~40 minutes the visualiser branch stopped getting frames, so
        #    `overlay` repeated its last bars frame for the rest of the video (bars alive
        #    at the start, frozen from the middle on). A second demuxer decouples them: the
        #    bars read the file at their own pace. Cost is one extra AAC decode of a local
        #    file — negligible next to the video encode.
        def _encode_cmd(enc: str, work: Path) -> list[str]:
            # Input 4 exists only to feed the bars, so it is opened only when they are on.
            viz_input = ["-i", str(audio_file)] if show_bars else []
            return [
                "ffmpeg", "-y",
                "-loop", "1", "-framerate", str(fps), "-i", str(skin_file),
                "-i", str(audio_file),
                "-loop", "1", "-i", str(vinyl_file),
                "-loop", "1", "-i", str(knob_file),
                *viz_input,  # 4: same audio again, only to drive the bars
                "-filter_complex", _filtergraph(width, height, subs_file, font_dir, total,
                                                spin_vinyl, viz_audio="4:a",
                                                show_bars=show_bars, has_qr=has_qr),
                "-map", "[v]", "-map", "1:a",
                *video_encoder_args(enc), "-r", str(fps),
                "-c:a", "copy", "-shortest", "-f", "mp4", str(work),
            ]

        with _unfinished_output(out_path) as work:
            try:
                _run_ffmpeg(_encode_cmd(encoder, work), err_file, cancelled, deadline,
                            "tạo video")
            except TtsError:
                # A GPU encoder can fail mid-run (driver hiccup, VRAM contention with another
                # GPU app, NVENC session limit) even though it passed the capability check —
                # one retry on CPU beats losing the whole render.
                if encoder == DEFAULT_VIDEO_ENCODER:
                    raise
                work.unlink(missing_ok=True)
                _run_ffmpeg(
                    _encode_cmd(DEFAULT_VIDEO_ENCODER, work), err_file, cancelled, deadline,
                    "tạo video (đã thử lại bằng CPU sau khi GPU lỗi)",
                )

        _write_sidecars(segments, out_path, novel_title)
        return out_path
    finally:
        for f in (subs_file, audio_file, skin_file, vinyl_file, knob_file, qr_file, err_file):
            f.unlink(missing_ok=True)
        tmp_dir.rmdir()


# -- preview frame ------------------------------------------------------------

_PREVIEW_TOTAL = 3.0   # synthetic "video length" (s) so the playhead sits partway along
_PREVIEW_GRAB_T = 1.0  # grab the frame at t=1s (knob ~1/3 across; rotate/bars settled)
_PREVIEW_FPS = 25


def render_preview_frame(
    image_path: Path,
    out_png: Path,
    font_dir: Path,
    novel_title: str,
    sample_chapter_title: str,
    *,
    width: int = 1920,
    height: int = 1080,
    spin_vinyl: bool = True,
    show_bars: bool = True,
    title_scale: float = DEFAULT_TITLE_SCALE,
    font_name: str = FONT_NAME,
    bg_color: tuple[int, int, int] | None = None,
    photo_focus: tuple[float, float] = DEFAULT_PHOTO_FOCUS,
    photo_zoom: float = DEFAULT_PHOTO_ZOOM,
    qr_overlay: QrOverlay | None = None,
    layout: str = LAYOUT_PLAYER,
    cancelled: Callable[[], bool] | None = None,
    title_tag: str | None = None,
) -> Path:
    """Render ONE still PNG of the music-player video — a fast preview, no encode/audio.

    `layout=LAYOUT_VTUBER` previews the VTuber layout instead (`_render_vtuber_preview`).

    Bakes the same skin/vinyl/knob and reuses the exact `_filtergraph` as a real render, so
    the preview is WYSIWYG (layout, photo, titles, font). Needs no chapter audio: a short
    pink-noise `lavfi` source drives `showfreqs` so the bars look alive (silence would render
    empty), and a single frame is grabbed at `_PREVIEW_GRAB_T` with a synthetic total so the
    playhead sits partway along the track. `photo_focus` / `photo_zoom` frame the small
    photo exactly as `render_video` does. Raises TtsError on ffmpeg failure.
    """
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    if layout == LAYOUT_VTUBER:
        return _render_vtuber_preview(
            image_path, out_png, font_dir, novel_title, sample_chapter_title, width=width,
            height=height, font_name=font_name, photo_focus=photo_focus,
            photo_zoom=photo_zoom, qr_overlay=qr_overlay, spin_vinyl=spin_vinyl,
            cancelled=cancelled, title_tag=title_tag)
    tmp_dir = Path(tempfile.mkdtemp(prefix="noveltrans-preview-"))
    subs_file = tmp_dir / "subs.ass"
    skin_file = tmp_dir / "skin.png"
    vinyl_file = tmp_dir / "vinyl.png"
    knob_file = tmp_dir / "knob.png"
    qr_file = tmp_dir / "qr_card.png"
    err_file = tmp_dir / "err.txt"
    deadline = time.monotonic() + 120

    try:
        has_qr = qr_overlay is not None
        lay = PlayerLayout.of(width, height, title_scale=title_scale, has_qr=has_qr)
        qr_card = _bake_qr_card(qr_overlay, lay, font_dir, tmp_dir) if has_qr else None
        # One synthetic chapter spanning the whole preview so both titles show at grab time.
        sample = [MergeSegment(path="", seconds=_PREVIEW_TOTAL, title=sample_chapter_title)]
        subs_file.write_text(
            build_ass_subtitles(sample, novel_title, width=width, height=height,
                                font_name=font_name, bg_color=bg_color,
                                font_file=font_dir / font_file_for(font_name),
                                show_bars=show_bars, title_scale=title_scale),
            encoding="utf-8",
        )
        build_player_skin(image_path, skin_file, width=width, height=height, bg_color=bg_color,
                          photo_focus=photo_focus, photo_zoom=photo_zoom, qr_card=qr_card)
        build_vinyl(font_dir / VINYL_LABEL, vinyl_file, size=lay.vinyl_size)
        build_knob(knob_file, radius=lay.knob_r)

        _run_ffmpeg(
            ["ffmpeg", "-y",
             "-loop", "1", "-framerate", str(_PREVIEW_FPS), "-i", str(skin_file),
             "-f", "lavfi", "-t", "2",
             "-i", f"anoisesrc=color=pink:amplitude=0.5:sample_rate={_PCM_RATE}",
             "-loop", "1", "-i", str(vinyl_file),
             "-loop", "1", "-i", str(knob_file),
             "-filter_complex",
             _filtergraph(width, height, subs_file, font_dir, _PREVIEW_TOTAL, spin_vinyl,
                          show_bars=show_bars, has_qr=has_qr),
             "-map", "[v]", "-ss", str(_PREVIEW_GRAB_T), "-frames:v", "1", "-update", "1",
             str(out_png)],
            err_file, cancelled, deadline, "tạo ảnh xem trước",
        )
        return out_png
    finally:
        for f in (subs_file, skin_file, vinyl_file, knob_file, qr_file, err_file):
            f.unlink(missing_ok=True)
        tmp_dir.rmdir()


# Sample chat for the VTuber preview: what the narration looks like as it scrolls by.
_VTUBER_PREVIEW_LINES = (
    "Đêm ấy, trăng treo lơ lửng trên đỉnh núi, gió thổi qua rừng trúc nghe xào xạc.",
    "Chàng thiếu niên ngồi bên đống lửa, lặng lẽ lật từng trang sách cũ.",
    "Bỗng nhiên, từ phía xa vọng lại một tiếng sói tru dài.",
)


def _render_vtuber_preview(
    image_path: Path, out_png: Path, font_dir: Path, novel_title: str,
    sample_chapter_title: str, *, width: int, height: int, font_name: str, photo_focus,
    photo_zoom: float, qr_overlay: QrOverlay | None, cancelled: Callable[[], bool] | None,
    spin_vinyl: bool = True, title_tag: str | None = None,
) -> Path:
    """One still of the VTuber layout: the skin, the avatar mid-sentence, a sample chat."""
    from noveltrans.tts.avatar import AvatarRenderer, Motion
    from noveltrans.tts.vtuber import (
        ChatMessage, VtuberLayout, assign_nicknames, build_vtuber_ass, build_vtuber_skin,
        load_nicknames, vtuber_filtergraph,
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="noveltrans-preview-"))
    subs_file = tmp_dir / "chat.ass"
    skin_file = tmp_dir / "skin.png"
    avatar_file = tmp_dir / "avatar.png"
    vinyl_file = tmp_dir / "vinyl.png"
    qr_file = tmp_dir / "qr_card.png"
    err_file = tmp_dir / "err.txt"
    try:
        has_qr = qr_overlay is not None
        lay = VtuberLayout.of(width, height, has_qr=has_qr)
        build_vinyl(font_dir / VINYL_LABEL, vinyl_file, size=lay.vinyl_size)
        messages = assign_nicknames(
            [ChatMessage(0.0, sample_chapter_title, system=True)] + [
                ChatMessage(0.1 + 0.15 * i, line)
                for i, line in enumerate(_VTUBER_PREVIEW_LINES)],
            load_nicknames(), seed=7)
        subs_file.write_text(
            build_vtuber_ass(messages, [(0.0, _PREVIEW_TOTAL, sample_chapter_title)],
                             novel_title, _PREVIEW_TOTAL, width=width, height=height,
                             font_name=font_name, font_file=font_dir / font_file_for(font_name),
                             has_qr=has_qr, **_tag_kw(title_tag)),
            encoding="utf-8")
        qr_card = None
        if has_qr:
            qr_card = build_qr_card(qr_overlay.image, qr_file, width=lay.qr_w, height=lay.qr_h,
                                    bank_name=qr_overlay.bank_name, account=qr_overlay.account,
                                    font_path=font_dir / QR_CARD_FONT)
        build_vtuber_skin(image_path, skin_file, width=width, height=height,
                          font_path=font_dir / font_file_for(font_name),
                          photo_focus=photo_focus, photo_zoom=photo_zoom, qr_card=qr_card)
        motion = Motion(seed=5, random_motions=False)
        motion.express("smile", 10.0)  # show off an expression and its emote bubble
        for _ in range(30):  # settle into a natural pose
            pose = motion.step(1 / 25, talking=False, mouth=0.0)
        AvatarRenderer(lay.avatar_size).render(pose).save(avatar_file)
        _run_ffmpeg(
            ["ffmpeg", "-y", "-loop", "1", "-framerate", str(_PREVIEW_FPS), "-i", str(skin_file),
             "-f", "lavfi", "-t", "2", "-i", "anullsrc",
             "-loop", "1", "-framerate", str(_PREVIEW_FPS), "-i", str(avatar_file),
             "-loop", "1", "-framerate", str(_PREVIEW_FPS), "-i", str(vinyl_file),
             "-filter_complex",
             vtuber_filtergraph(width, height, subs_file, font_dir, has_qr=has_qr,
                                spin_vinyl=spin_vinyl, spin_seconds=_VINYL_SPIN_SECONDS),
             "-map", "[v]", "-ss", str(_PREVIEW_GRAB_T), "-frames:v", "1", "-update", "1",
             str(out_png)],
            err_file, cancelled, time.monotonic() + 120, "tạo ảnh xem trước",
        )
        return out_png
    finally:
        for f in (subs_file, skin_file, avatar_file, vinyl_file, qr_file, err_file):
            f.unlink(missing_ok=True)
        tmp_dir.rmdir()
