"""The VTuber video layout: the avatar narrating beside a livestream-style chat box.

The alternative to the music-player layout (`player_skin.py`). Layers, back to front:

  * the backdrop — the chosen photo filling the frame, blurred and dimmed like a room
    behind a streamer, a "LIVE" badge top-left, the chat panel on the right (dark, rounded,
    with its header), and the donation QR card bottom-right, under the chat, when set
    up. Baked once (`build_vtuber_skin`), static;
  * the logo disc beside the QR card (the player's vinyl, spinning unless the quality
    preset turns that off);
  * the avatar (`tts/avatar.py`), centred in the space left of the chat, standing on the
    bottom edge. Rendered frame by frame in Python from the narration's loudness — mouth,
    head bob, nods and glances at sentence ends — and piped to ffmpeg as raw RGBA;
  * the ASS track (`build_vtuber_ass`): the novel and chapter titles top-left, and the chat.

The chat is the narration subtitles pushed up: when a cue starts, it arrives at the bottom
of the chat as a message from a random viewer nickname (`assets/chat_nicknames.txt`)
and the older messages slide up to make room;
the oldest scroll out of the top. A new chapter arrives as a system line. libass advances
lines by exactly the font size, so every message's height is known in advance and each
interval between two arrivals is one event per visible message, moved by `\\move`.
"""

from __future__ import annotations

import functools
import math
import random
import re
import zlib
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from noveltrans.tts.player_skin import (
    DEFAULT_PHOTO_FOCUS,
    DEFAULT_PHOTO_ZOOM,
    _cover_fit,
    load_photo,
)
from noveltrans.tts.thumbnail import _wrap_title

CHAT_NAME = "Người kể chuyện"  # the sender when no nickname list can be read
NICKNAMES_FILE = "chat_nicknames.txt"  # bundled list (assets/): who the messages come from
CHAT_HEADER = "Trò chuyện trực tiếp"
LIVE_TEXT = "LIVE"
_LIVE_RED = (230, 38, 52)
_PANEL = (16, 14, 26, 196)
# Sender names get one of these, fixed per name, like a live chat's username colours.
_NAME_COLOURS = (
    (255, 196, 92), (126, 214, 255), (255, 138, 160), (156, 230, 140), (205, 160, 255),
    (255, 170, 110), (110, 230, 210), (240, 220, 110), (255, 150, 220), (170, 190, 255),
)
_TEXT_RGB = (240, 238, 246)
_SYSTEM_RGB = (170, 200, 255)  # chapter lines: soft blue
_SCROLL_MS = 220  # how long the push-up takes
_MAX_MSG_LINES = 10  # a very long cue is cut (with an ellipsis) at this many lines
# libass renders the bold name from the regular TTF, a little wider than Pillow measures.
_BOLD_SLACK = 1.08
# Before the novel's name, on screen and in the YouTube title, as streamers tag a stream.
READING_TAG = "【READING】"


@dataclass(frozen=True)
class VtuberLayout:
    """Pixel geometry of the VTuber layout, proportional to the output size."""

    width: int
    height: int
    margin: int
    # chat panel
    chat_x: int
    chat_y: int
    chat_w: int
    chat_h: int
    chat_radius: int
    header_h: int
    chat_pad: int
    chat_font_px: int
    # message area inside the panel (messages are clipped to it)
    msg_x0: int
    msg_x1: int
    msg_top: int
    msg_bottom: int
    msg_gap: int
    # avatar (square, bottom-aligned)
    avatar_x: int
    avatar_y: int
    avatar_size: int
    # LIVE badge and titles, top-left
    badge_x: int
    badge_y: int
    badge_w: int
    badge_h: int
    title_x: int
    novel_y: int
    chapter_y: int
    novel_font_px: int
    chapter_font_px: int
    title_w: int
    # bottom-right, under the chat, as in the player: the logo disc and the QR card
    vinyl_x: int
    vinyl_y: int
    vinyl_size: int
    has_qr: bool
    qr_x: int
    qr_y: int
    qr_w: int
    qr_h: int

    @classmethod
    def of(cls, width: int, height: int, *, has_qr: bool = False) -> VtuberLayout:
        m = round(height * 0.03)
        chat_w = round(width * 0.30)
        chat_x = width - m - chat_w
        chat_y = m
        # Under the chat, one row as in the player: the logo disc and (when set up) the
        # QR card, the same height, centred under the panel.
        row_h = round(height * 0.2)
        qr_h = row_h if has_qr else 0
        qr_w = round(qr_h * 251 / 300) if has_qr else 0  # the player card's proportions
        row_gap = round(width * 0.025) if has_qr else 0
        row_x = chat_x + (chat_w - (row_h + row_gap + qr_w)) // 2
        row_y = height - m - row_h
        chat_h = row_y - round(height * 0.02) - chat_y
        header_h = round(height * 0.068)
        pad = round(height * 0.022)
        avatar = round(height * 0.9)
        left_w = chat_x  # the space left of the chat
        badge_h = round(height * 0.044)
        badge_w = round(badge_h * 2.1)
        novel_px = round(height * 0.042)  # ASS sizes: line heights, the em is ~3/4 of it
        chapter_px = round(height * 0.036)
        return cls(
            width=width, height=height, margin=m,
            chat_x=chat_x, chat_y=chat_y, chat_w=chat_w, chat_h=chat_h,
            chat_radius=round(height * 0.018), header_h=header_h, chat_pad=pad,
            chat_font_px=max(12, round(height * 0.034)),
            msg_x0=chat_x + pad, msg_x1=chat_x + chat_w - pad,
            msg_top=chat_y + header_h + round(pad * 0.5),
            msg_bottom=chat_y + chat_h - pad,
            msg_gap=round(height * 0.012),
            avatar_x=(left_w - avatar) // 2, avatar_y=height - avatar, avatar_size=avatar,
            badge_x=m, badge_y=m, badge_w=badge_w, badge_h=badge_h,
            title_x=m + badge_w + round(height * 0.012),
            novel_y=m + (badge_h - novel_px) // 2,
            chapter_y=m + badge_h + round(height * 0.012),
            novel_font_px=novel_px, chapter_font_px=chapter_px,
            title_w=chat_x - 2 * m - badge_w,
            vinyl_x=row_x, vinyl_y=row_y, vinyl_size=row_h,
            has_qr=has_qr,
            qr_x=row_x + row_h + row_gap if has_qr else 0, qr_y=row_y if has_qr else 0,
            qr_w=qr_w, qr_h=qr_h,
        )


# -- the static backdrop -------------------------------------------------------


def _shadow(base: Image.Image, box, radius: int, blur: int, alpha: int) -> None:
    """A soft dark shadow under a rounded box (x0, y0, x1, y1), composited in place."""
    x0, y0, x1, y1 = box
    pad = blur * 3
    sh = Image.new("RGBA", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((pad, pad, pad + x1 - x0, pad + y1 - y0),
                                         radius=radius, fill=(0, 0, 0, alpha))
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    base.alpha_composite(sh, (x0 - pad, y0 - pad + round(blur * 0.4)))


def build_vtuber_skin(
    image_path: Path, out_path: Path, *, width: int, height: int, font_path: Path,
    photo_focus=DEFAULT_PHOTO_FOCUS, photo_zoom: float = DEFAULT_PHOTO_ZOOM,
    qr_card: Path | None = None,
) -> Path:
    """Bake the backdrop: blurred, dimmed photo; LIVE badge; chat panel; QR card."""
    lay = VtuberLayout.of(width, height, has_qr=qr_card is not None)
    photo = _cover_fit(load_photo(image_path), width, height, focus=photo_focus, zoom=photo_zoom)
    photo = photo.filter(ImageFilter.GaussianBlur(max(1, round(height * 0.006))))
    skin = Image.blend(photo, Image.new("RGB", (width, height), (10, 8, 18)), 0.38).convert("RGBA")

    # chat panel, with a soft shadow, its header and a hairline under it
    box = (lay.chat_x, lay.chat_y, lay.chat_x + lay.chat_w, lay.chat_y + lay.chat_h)
    _shadow(skin, box, lay.chat_radius, round(height * 0.014), 120)
    panel = Image.new("RGBA", skin.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(panel)
    d.rounded_rectangle(box, radius=lay.chat_radius, fill=_PANEL)
    head_font = ImageFont.truetype(str(font_path), round(height * 0.024))
    hy = lay.chat_y + (lay.header_h - round(height * 0.024)) // 2 - round(height * 0.004)
    dot_r = round(height * 0.007)
    dot_cy = lay.chat_y + lay.header_h // 2
    d.ellipse((lay.msg_x0, dot_cy - dot_r, lay.msg_x0 + 2 * dot_r, dot_cy + dot_r),
              fill=_LIVE_RED + (255,))
    d.text((lay.msg_x0 + 3 * dot_r, hy), CHAT_HEADER, font=head_font, fill=(235, 232, 245, 255))
    line_y = lay.chat_y + lay.header_h
    d.line((lay.chat_x + 1, line_y, lay.chat_x + lay.chat_w - 2, line_y),
           fill=(255, 255, 255, 40), width=max(1, round(height * 0.0014)))
    skin.alpha_composite(panel)

    # LIVE badge
    d = ImageDraw.Draw(skin)
    bx, by = lay.badge_x, lay.badge_y
    d.rounded_rectangle((bx, by, bx + lay.badge_w, by + lay.badge_h),
                        radius=round(lay.badge_h * 0.22), fill=_LIVE_RED + (255,))
    badge_font = ImageFont.truetype(str(font_path), round(lay.badge_h * 0.55))
    tw = badge_font.getlength(LIVE_TEXT)
    asc, desc = badge_font.getmetrics()
    d.text((bx + (lay.badge_w - tw) / 2, by + (lay.badge_h - asc - desc) / 2), LIVE_TEXT,
           font=badge_font, fill=(255, 255, 255, 255))

    if qr_card is not None:
        card = Image.open(qr_card).convert("RGBA")
        qbox = (lay.qr_x, lay.qr_y, lay.qr_x + lay.qr_w, lay.qr_y + lay.qr_h)
        _shadow(skin, qbox, round(lay.qr_h * 0.08), round(height * 0.012), 110)
        skin.alpha_composite(card, (lay.qr_x, lay.qr_y))

    skin.convert("RGB").save(out_path)
    return Path(out_path)


# -- the chat and titles (ASS) -------------------------------------------------


@dataclass(frozen=True)
class ChatMessage:
    """One chat line: a narration cue (sent by `name`) or a chapter announcement."""

    start: float
    text: str
    system: bool = False
    name: str = ""  # the sender; "" means CHAT_NAME


def _win_height(font_file: Path) -> float | None:
    """(usWinAscent + usWinDescent) / unitsPerEm of a TrueType/OpenType file, read from its
    OS/2 and head tables; None when they cannot be read."""
    import struct

    try:
        data = Path(font_file).read_bytes()
        tables = {}
        for i in range(struct.unpack_from(">H", data, 4)[0]):
            tag, _sum, offset, _len = struct.unpack_from(">4sIII", data, 12 + 16 * i)
            tables[tag] = offset
        upm = struct.unpack_from(">H", data, tables[b"head"] + 18)[0]
        asc, desc = struct.unpack_from(">HH", data, tables[b"OS/2"] + 74)
        return (asc + desc) / upm if upm and asc + desc else None
    except (OSError, KeyError, struct.error):
        return None


@functools.lru_cache(maxsize=64)
def ass_font(font_file: Path, size: int):
    """A Pillow font that measures text as libass draws it at ASS font size `size`.

    libass scales a font so that its Windows line height (OS/2 usWinAscent +
    usWinDescent) equals the size, so the em is `size / win_height`: 25-40% smaller than
    Pillow at the same number, depending on the font. Measuring at that em makes the chat
    wrap at the panel's edge and the title backing fit its text, whatever the font."""
    win = _win_height(font_file)
    if win is None:  # Pillow's (hhea) line height: close for most fonts
        probe = ImageFont.truetype(str(font_file), 100)
        asc, desc = probe.getmetrics()
        win = (asc + desc) / 100
    return ImageFont.truetype(str(font_file), max(6, round(size / win)))


def _ass_time(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _colour(rgb: tuple[int, int, int], alpha: int = 0) -> str:
    r, g, b = rgb
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


def _tag_colour(rgb: tuple[int, int, int]) -> str:
    """A colour for an inline `\\c` override: `&HBBGGRR&` (no alpha byte, closed)."""
    r, g, b = rgb
    return f"&H{b:02X}{g:02X}{r:02X}&"


def _clean(text: str) -> str:
    """One line of plain text, safe inside an ASS event (no override braces, no breaks)."""
    text = " ".join((text or "").replace("{", "(").replace("}", ")").split())
    return text.rstrip("\\")


def wrap_title(font, text: str, max_width: float, max_lines: int = 2,
               indent: float = 0.0) -> list[str]:
    """`text` word-wrapped to `max_width`, at most `max_lines` lines (the first one
    `indent` px shorter); the last line ends in "…" when the rest does not fit. A word
    longer than a line is cut with "…"."""
    lines: list[str] = []
    words = text.split()
    while words and len(lines) < max_lines:
        room = max_width - (indent if not lines else 0.0)
        line = words.pop(0)
        while words and font.getlength(line + " " + words[0]) <= room:
            line += " " + words.pop(0)
        if len(lines) == max_lines - 1 and words:
            line = line + " " + " ".join(words)
            words = []
        lines.append(_ellipsise(font, line, room))
    return lines


def _reading_tag(font, px: int, tag: str = READING_TAG) -> tuple[str, float]:
    """(ASS text, width px) of the stream tag before the novel's name — 【READING】 by
    default, the user's own text if set ("" = none). A 【…】 tag has its brackets drawn
    as vector shapes (\\p1) around the word, sized to the line: the bundled fonts have
    no 【】. Any other tag is written as plain text."""
    tag = (tag or "").strip()
    if not tag:
        return "", 0.0
    match = re.fullmatch(r"【(.+)】", tag)
    if match is None:
        text = _clean(tag) + " "
        return text, font.getlength(text)
    word = _clean(match.group(1))
    h = px * 0.80  # bracket height: about cap height + descender
    w = px * 0.24
    t = h * 0.16  # flange thickness at the ends

    def bracket(left: bool) -> str:
        # outer edge straight, inner edge bulging in, thick flat flanges at top and bottom
        pts = [(0, 0), (w, 0), (w, t), (w * 0.45, h * 0.30), (w * 0.45, h * 0.70), (w, h - t),
               (w, h), (0, h)]
        if not left:
            pts = [(w - x, y) for x, y in pts]
        path = "m {} {} ".format(*map(round, pts[0])) + "l " + " ".join(
            f"{round(x)} {round(y)}" for x, y in pts[1:])
        return "{\\p1}" + path + "{\\p0}"

    gap = "{\\fscx40} {\\fscx100}"
    text = bracket(True) + gap + word + gap + bracket(False) + " "
    width = 2 * w + font.getlength(word) + font.getlength(" ") * 1.8
    return text, width


def _ellipsise(font, text: str, max_width: float) -> str:
    if font.getlength(text) <= max_width:
        return text
    while text and font.getlength(text + "…") > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


def load_nicknames(path: Path | None = None) -> list[str]:
    """The chat senders: one nickname per line of `assets/chat_nicknames.txt`.

    Blank lines and `#` comments are skipped, duplicates dropped. An unreadable or empty
    file falls back to the single narrator name, so a render never fails on it."""
    if path is None:
        path = Path(str(resources.files("noveltrans.tts") / "assets" / NICKNAMES_FILE))
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return [CHAT_NAME]
    names = [_clean(line) for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return list(dict.fromkeys(n for n in names if n)) or [CHAT_NAME]


def name_colour(name: str) -> tuple[int, int, int]:
    """The colour of a sender's name: picked by the name, so it is the same everywhere."""
    return _NAME_COLOURS[zlib.crc32(name.encode("utf-8")) % len(_NAME_COLOURS)]


def assign_nicknames(messages: list[ChatMessage], nicknames: list[str],
                     seed: int = 0) -> list[ChatMessage]:
    """Give every narration message a random sender, never the same twice in a row.
    A message that already has a sender (the channel's own intro and commentary) keeps it.

    Seeded, so re-rendering the same part gives the same chat."""
    rng = random.Random(seed)
    out, last = [], None
    for m in messages:
        if m.system or m.name:
            out.append(m)
            continue
        pool = [n for n in nicknames if n != last] or nicknames
        last = rng.choice(pool)
        out.append(replace(m, name=last))
    return out


def layout_message(msg: ChatMessage, font, width: int, name: str = CHAT_NAME) -> list[str]:
    """Wrap a message into chat lines (plain text; the first starts after the name).

    Narration lines read "Name  text…"; the name takes room on the first line only, so
    the text is wrapped as if the name were part of it and the name is cut off again.
    """
    text = _clean(msg.text)
    if msg.system:
        lines = _wrap_title(text, font, width) or [""]
    else:
        prefix = _clean(msg.name or name) + "  "
        # the name is drawn bold: measure it a little wider than the regular font says
        pad_w = font.getlength(prefix) * _BOLD_SLACK
        # a placeholder word as wide as the name stands in for it while wrapping
        n = max(1, math.ceil(pad_w / max(1.0, font.getlength("M"))))
        lines = _wrap_title("M" * n + " " + text, font, width) or [""]
        lines[0] = lines[0][n:].lstrip()
    if len(lines) > _MAX_MSG_LINES:
        lines = lines[:_MAX_MSG_LINES]
        lines[-1] = _ellipsise(font, lines[-1] + " …", width)
    return lines


def _message_text(msg: ChatMessage, lines: list[str], name: str) -> str:
    body = "\\N".join(lines)
    if msg.system:
        return f"{{\\c{_tag_colour(_SYSTEM_RGB)}\\i1}}{body}"
    sender = _clean(msg.name or name)
    return (f"{{\\c{_tag_colour(name_colour(sender))}\\b1}}{sender}"
            f"{{\\b0\\c{_tag_colour(_TEXT_RGB)}}}  {body}")


def chat_messages(segments, cues, nicknames: list[str] | None = None) -> list[ChatMessage]:
    """Chapter announcements at each chapter start plus one message per narration cue,
    each sent by a random nickname (`load_nicknames()` unless given). The draw is seeded
    by the part's chapter titles, so the same part always gets the same chat. Cues inside
    a segment with a `speaker` (the channel's intro and commentary) are sent by it."""
    out, t = [], 0.0
    spans = []  # (start, end, speaker) of segments spoken by someone named
    for seg in segments:
        title = (getattr(seg, "title", "") or "").strip()
        if title:
            out.append(ChatMessage(t, title, system=True))
        speaker = (getattr(seg, "speaker", "") or "").strip()
        if speaker:
            spans.append((t, t + float(seg.seconds), speaker))
        t += float(seg.seconds)

    def sender(start: float) -> str:
        return next((who for a, b, who in spans if a <= start < b), "")

    out.extend(ChatMessage(c.start, c.text, name=sender(c.start))
               for c in cues if _clean(c.text))
    # stable: at the same instant the chapter line comes before its first sentence
    out.sort(key=lambda m: (m.start, not m.system))
    seed = zlib.crc32("\n".join(getattr(s, "title", "") or "" for s in segments).encode("utf-8"))
    return assign_nicknames(out, nicknames if nicknames is not None else load_nicknames(), seed)


def build_vtuber_ass(
    messages: list[ChatMessage],
    chapters: list[tuple[float, float, str]],
    novel_title: str,
    total: float,
    *,
    width: int,
    height: int,
    font_name: str,
    font_file: Path,
    has_qr: bool = False,
    name: str = CHAT_NAME,
    title_tag: str = READING_TAG,
) -> str:
    """The ASS document: titles top-left and the scrolling chat.

    `chapters` are (start, end, title) for the title line. Each message is visible from
    its own start until it scrolls out of the top of the chat; in every interval between
    two arrivals the visible ones are one event each, sliding up by the new message's
    height (plus a gap) at the interval's start.
    """
    lay = VtuberLayout.of(width, height, has_qr=has_qr)
    fs = lay.chat_font_px
    font = ass_font(font_file, fs)
    msg_w = lay.msg_x1 - lay.msg_x0
    head = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        # titles sit on translucent boxes (BorderStyle 3: the outline is the box padding)
        # the novel title: BorderStyle 4 = one box (BackColour) around the whole event,
        # both lines and the drawn brackets, padded by the outline width; the glyph
        # outline itself is transparent
        f"Style: Novel,{font_name},{lay.novel_font_px},&H00FFFFFF,&H00FFFFFF,&HFF000000,"
        f"&H70100C18,1,0,0,0,100,100,0,0,4,{round(height * 0.009)},0,7,0,0,0,1\n"
        f"Style: Chapter,{font_name},{lay.chapter_font_px},&H00F0E8F6,&H00FFFFFF,&H80100C18,"
        f"&H80100C18,0,0,0,0,100,100,0,0,3,{round(height * 0.006)},0,7,0,0,0,1\n"
        f"Style: Chat,{font_name},{fs},{_colour(_TEXT_RGB)},&H00FFFFFF,&H00000000,"
        f"&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events: list[str] = []
    end_all = max(total, 0.01)

    novel_font = ass_font(font_file, lay.novel_font_px)
    chap_font = ass_font(font_file, lay.chapter_font_px)
    # the novel's name beside the LIVE badge, wrapped onto a second line when it is long;
    # the chapter title moves down below it
    tag, tag_w = _reading_tag(novel_font, lay.novel_font_px, title_tag)
    novel = wrap_title(novel_font, _clean(novel_title), lay.title_w * 0.92, indent=tag_w)
    pad = round(height * 0.006)
    line_h = lay.novel_font_px
    if novel:
        events.append(f"Dialogue: 0,{_ass_time(0)},{_ass_time(end_all)},Novel,,0,0,0,,"
                      f"{{\\pos({lay.title_x + pad},{lay.novel_y})}}{tag}" + "\\N".join(novel))
    # below the title's box (its padding is wider than the chapter's)
    chapter_y = lay.chapter_y + (len(novel) - 1) * line_h + pad if novel else lay.chapter_y
    for start, end, title in chapters:
        t = _ellipsise(chap_font, _clean(title), lay.title_w * 0.92)
        if t and end > start:
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Chapter,,0,0,0,,"
                          f"{{\\fad(300,300)\\pos({lay.badge_x + pad},{chapter_y + pad})}}{t}")

    clip = f"\\clip({lay.msg_x0 - 2},{lay.msg_top},{lay.msg_x1 + 2},{lay.msg_bottom})"
    laid = [(m, layout_message(m, font, msg_w, name)) for m in messages]
    heights = [len(lines) * fs for _m, lines in laid]
    area = lay.msg_bottom - lay.msg_top
    x = lay.msg_x0
    scroll = _SCROLL_MS
    for k, (msg, _lines) in enumerate(laid):
        t0 = msg.start
        t1 = laid[k + 1][0].start if k + 1 < len(laid) else end_all
        if t1 <= t0:
            continue  # superseded at the same instant: only the last one shows
        top = lay.msg_bottom - heights[k]
        j = k
        while j >= 0 and top + heights[j] > lay.msg_top:
            new_top = top
            old_top = top + heights[k] + lay.msg_gap if j < k else lay.msg_bottom + lay.msg_gap
            move = f"\\move({x},{old_top},{x},{new_top},0,{scroll})"
            fade = "\\fad(150,0)" if j == k else ""
            events.append(
                f"Dialogue: 1,{_ass_time(t0)},{_ass_time(t1)},Chat,,0,0,0,,"
                f"{{{move}{clip}{fade}}}{_message_text(laid[j][0], laid[j][1], name)}")
            j -= 1
            if j >= 0:
                top -= heights[j] + lay.msg_gap
        if area <= 0:
            break
    return head + "\n".join(events) + "\n"


# -- the ffmpeg graph ----------------------------------------------------------


def vtuber_filtergraph(width: int, height: int, subs_path: Path, font_dir: Path,
                       has_qr: bool = False, spin_vinyl: bool = True,
                       spin_seconds: float = 8.0) -> str:
    """Inputs: 0 = the skin (looped), 2 = the avatar (RGBA), 3 = the logo disc (looped).

    The video ends with the avatar's frames (`endall`): they run as long as the audio, and
    if the app dies mid-render ffmpeg stops instead of finishing with a frozen avatar.

    The disc is overlaid (rotated in place when `spin_vinyl`, as in the player), then the
    avatar, then the ASS is burned."""
    lay = VtuberLayout.of(width, height, has_qr=has_qr)
    subs = str(subs_path).replace("\\", "/").replace(":", r"\:")
    fonts = str(font_dir).replace("\\", "/").replace(":", r"\:")
    if spin_vinyl:
        disc = (f"[3:v]format=rgba,rotate=a='2*PI*t/{spin_seconds}':fillcolor=none:"
                f"ow=iw:oh=ih[vin];[0:v][vin]overlay={lay.vinyl_x}:{lay.vinyl_y}[s0];")
    else:
        disc = f"[0:v][3:v]overlay={lay.vinyl_x}:{lay.vinyl_y}[s0];"
    return (
        f"{disc}"
        f"[s0][2:v]overlay={lay.avatar_x}:{lay.avatar_y}:eof_action=endall[s1];"
        f"[s1]subtitles='{subs}':fontsdir='{fonts}'[v]"
    )
