"""The VTuber layout (138): the avatar driven by the audio, and the chat of subtitles."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import replace
import subprocess
import sys
import time
from importlib import resources
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from noveltrans.tts import avatar, video
from noveltrans.tts.subtitles import Cue
from noveltrans.tts.merge import MergeSegment
from noveltrans.tts.vtuber import (
    CHAT_NAME,
    ChatMessage,
    VtuberLayout,
    ass_font,
    assign_nicknames,
    build_vtuber_ass,
    chat_messages,
    layout_message,
    load_nicknames,
    name_colour,
)

ASSETS = Path(video.__file__).parent / "assets"
FONT = ASSETS / "NotoSans-Regular.ttf"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


# -- layout -------------------------------------------------------------------


@pytest.mark.parametrize("size", [(1920, 1080), (1280, 720)])
@pytest.mark.parametrize("has_qr", [False, True])
def test_layout_keeps_the_parts_apart_and_inside_the_frame(size, has_qr):
    w, h = size
    lay = VtuberLayout.of(w, h, has_qr=has_qr)
    assert 0 <= lay.chat_x and lay.chat_x + lay.chat_w <= w
    assert lay.chat_y + lay.chat_h <= h
    # the avatar stands on the bottom edge, left of the chat
    assert lay.avatar_y + lay.avatar_size == h
    assert lay.avatar_x >= 0 and lay.avatar_x + lay.avatar_size <= lay.chat_x
    # messages stay inside the panel, below its header
    assert lay.chat_x < lay.msg_x0 < lay.msg_x1 < lay.chat_x + lay.chat_w
    assert lay.chat_y + lay.header_h < lay.msg_top < lay.msg_bottom < lay.chat_y + lay.chat_h
    # titles stop before the chat
    assert lay.title_x + lay.title_w <= lay.chat_x
    # the logo disc (and the QR card beside it) sit under the chat, inside its width
    chat_bottom = lay.chat_y + lay.chat_h
    assert chat_bottom < lay.vinyl_y and lay.vinyl_y + lay.vinyl_size < h
    assert lay.chat_x <= lay.vinyl_x
    right = lay.vinyl_x + lay.vinyl_size
    if has_qr:
        assert lay.qr_y == lay.vinyl_y and lay.qr_h == lay.vinyl_size  # one level row
        assert lay.qr_x >= right
        right = lay.qr_x + lay.qr_w
    else:
        assert lay.qr_w == lay.qr_h == 0
    assert right <= lay.chat_x + lay.chat_w
    # centred under the panel
    assert abs((lay.vinyl_x - lay.chat_x) - (lay.chat_x + lay.chat_w - right)) <= 1


# -- chat text -----------------------------------------------------------------


TEXT = ("Đêm ấy, trăng treo lơ lửng trên đỉnh núi, gió thổi qua rừng trúc nghe xào xạc, "
        "chàng thiếu niên lặng lẽ lật từng trang sách cũ.")


def test_layout_message_keeps_every_word_and_fits_the_width():
    font = ass_font(FONT, 36)
    lines = layout_message(ChatMessage(0, TEXT), font, 500)
    assert " ".join(lines).split() == TEXT.split()
    assert len(lines) > 1
    name_w = font.getlength(CHAT_NAME + "  ") * 1.08
    assert name_w + font.getlength(lines[0]) <= 500
    assert all(font.getlength(line) <= 500 for line in lines[1:])


def test_layout_message_cuts_a_very_long_cue():
    font = ass_font(FONT, 36)
    lines = layout_message(ChatMessage(0, TEXT * 10), font, 300)
    assert len(lines) == 10 and lines[-1].endswith("…")


def test_ass_font_measures_smaller_than_the_line_height():
    # libass draws size N as a line N px tall, so the em is smaller than N
    assert ass_font(FONT, 40).size < 40


def test_the_bundled_nicknames_are_100_distinct_names():
    names = load_nicknames()
    assert len(names) == 100 and len(set(names)) == 100
    assert all(name and "{" not in name for name in names)
    # about the same width, so every message's text starts at about the same place
    font = ass_font(FONT, VtuberLayout.of(1920, 1080).chat_font_px)
    widths = [font.getlength(n) for n in names]
    assert max(widths) < 1.5 * min(widths)


def test_an_unreadable_nickname_list_falls_back_to_the_narrator(tmp_path):
    assert load_nicknames(tmp_path / "missing.txt") == [CHAT_NAME]
    (tmp_path / "n.txt").write_text("# only a comment\n\n", encoding="utf-8")
    assert load_nicknames(tmp_path / "n.txt") == [CHAT_NAME]


def test_nicknames_are_random_never_twice_in_a_row_and_repeatable():
    msgs = [ChatMessage(float(i), f"Câu {i}.") for i in range(300)]
    msgs.insert(5, ChatMessage(4.5, "Chương 2", system=True))
    names = load_nicknames()
    a = assign_nicknames(msgs, names, seed=1)
    senders = [m.name for m in a if not m.system]
    assert all(x != y for x, y in zip(senders, senders[1:]))
    assert len(set(senders)) > 80  # spread over the list, not a handful
    assert next(m for m in a if m.system).name == ""
    assert [m.name for m in assign_nicknames(msgs, names, seed=1)] == [m.name for m in a]
    assert [m.name for m in assign_nicknames(msgs, names, seed=2)] != [m.name for m in a]
    assert assign_nicknames(msgs[:3], ["Một"], seed=0)[2].name == "Một"  # one name: repeats


def test_a_sender_keeps_its_colour():
    assert name_colour("sói_lạc_bầy") == name_colour("sói_lạc_bầy")
    assert len({name_colour(n) for n in load_nicknames()}) > 5


def test_the_chat_shows_each_sender_in_its_colour():
    msg = ChatMessage(1.0, "Xin chào.", name="MèoMậpĐọcTruyện")
    line = [ln for ln in _ass([msg]).splitlines() if ln.startswith("Dialogue: 1,")][0]
    r, g, b = name_colour("MèoMậpĐọcTruyện")
    assert f"\\c&H{b:02X}{g:02X}{r:02X}&\\b1}}MèoMậpĐọcTruyện" in line


def test_chat_messages_put_the_chapter_line_before_its_first_sentence():
    segs = [MergeSegment(Path("a"), 10.0, "Chương 1"), MergeSegment(Path("b"), 5.0, "Chương 2")]
    cues = [Cue(0.0, 2.0, "Câu một."), Cue(10.0, 12.0, "Câu hai."), Cue(12.5, 13.0, "  ")]
    msgs = chat_messages(segs, cues)
    assert all(m.name for m in msgs if not m.system)
    msgs = [replace(m, name="") for m in msgs]
    assert [(m.start, m.text, m.system) for m in msgs] == [
        (0.0, "Chương 1", True), (0.0, "Câu một.", False),
        (10.0, "Chương 2", True), (10.0, "Câu hai.", False),
    ]


def _chat_events(ass: str) -> list[tuple[float, float, int, int, str]]:
    """(start, end, from_y, to_y, text) of every chat event."""
    out = []
    for line in ass.splitlines():
        if not line.startswith("Dialogue: 1,"):
            continue
        parts = line.split(",", 9)
        t0, t1 = (sum(float(x) * k for x, k in zip(p.split(":"), (3600, 60, 1)))
                  for p in parts[1:3])
        m = re.search(r"\\move\(\d+,(-?\d+),\d+,(-?\d+),", parts[9])
        out.append((t0, t1, int(m.group(1)), int(m.group(2)), parts[9]))
    return out


def _ass(messages, total=60.0, **kw):
    return build_vtuber_ass(messages, [(0.0, total, "Chương 1")], "Tên truyện", total,
                            width=1920, height=1080, font_name="Noto Sans", font_file=FONT, **kw)


def test_chat_pushes_older_messages_up_by_the_new_ones_height():
    lay = VtuberLayout.of(1920, 1080)
    msgs = [ChatMessage(1.0, "Câu ngắn."), ChatMessage(3.0, TEXT)]
    ev = _chat_events(_ass(msgs))
    first = [e for e in ev if e[0] == 1.0]
    assert len(first) == 1
    t0, t1, y_from, y_to, _ = first[0]
    assert t1 == 3.0 and y_to == lay.msg_bottom - lay.chat_font_px  # one line, at the bottom
    assert y_from > lay.msg_bottom  # slides in from below
    second = sorted((e for e in ev if e[0] == 3.0), key=lambda e: e[3])
    assert len(second) == 2
    font = ass_font(FONT, lay.chat_font_px)
    n_new = len(layout_message(msgs[1], font, lay.msg_x1 - lay.msg_x0))
    old, new = second
    assert new[3] == lay.msg_bottom - n_new * lay.chat_font_px
    # the old one moves from where it was by exactly the new message's height plus the gap
    assert old[2] == y_to and old[3] == y_to - n_new * lay.chat_font_px - lay.msg_gap
    assert all("\\clip(" in e[4] for e in ev)


def test_chat_drops_messages_that_scrolled_out_of_the_top():
    lay = VtuberLayout.of(1920, 1080)
    msgs = [ChatMessage(float(i), f"Tin nhắn số {i}.") for i in range(60)]
    ev = _chat_events(_ass(msgs, total=70.0))
    last = [e for e in ev if e[0] == 59.0]
    per_msg = lay.chat_font_px + lay.msg_gap
    fits = (lay.msg_bottom - lay.msg_top) // per_msg + 1
    assert len(last) <= fits + 1
    assert all(e[3] + lay.chat_font_px > lay.msg_top for e in last)
    assert len(ev) < 60 * (fits + 2)


def test_chat_text_cannot_inject_ass_overrides():
    ass = _ass([ChatMessage(1.0, "Xin {\\b1} chào\nbạn")])
    line = [line for line in ass.splitlines() if line.startswith("Dialogue: 1,")][0]
    assert "{\\b1} chào" not in line and "(\\b1) chào bạn" in line


# -- the avatar ----------------------------------------------------------------


def _envelope(fps: int, pattern: list[tuple[float, float]]) -> np.ndarray:
    """A loudness track from (seconds, level) runs, with a little syllable wobble."""
    parts = []
    for secs, level in pattern:
        n = int(round(secs * fps))
        wobble = 0.25 * np.abs(np.sin(np.arange(n) * 1.3)) if level else 0
        parts.append(np.full(n, level, np.float32) * (0.75 + wobble))
    return np.concatenate(parts).astype(np.float32)


def test_performer_reacts_at_sentence_ends_only():
    fps = 25
    runs = [(0.5, 0), (3.0, 0.9), (0.5, 0), (3.0, 0.9), (0.1, 0), (2.0, 0.9), (5.0, 0)]
    level = _envelope(fps, runs)
    at = np.cumsum([int(round(s * fps)) for s, _ in runs])  # frame where each run ends
    # the 0.5 s pauses and the final silence qualify; the 0.1 s breath does not
    allowed = {int(at[1]), int(at[3]), int(at[5])}
    for seed in range(12):
        perf = avatar.AvatarPerformer(level, fps, seed=seed)
        starts = sorted(perf.events)
        assert set(starts) <= allowed
        assert all(b - a >= perf.COOLDOWN * fps for a, b in zip(starts, starts[1:]))
        # the long silence at the end is always a glance, never a nod
        assert perf.events.get(int(at[5]), ("glance",))[0] == "glance"
    assert any(avatar.AvatarPerformer(level, fps, seed=s).events for s in range(12))
    poses = list(perf.poses())
    assert len(poses) == level.size
    assert poses[-1].mOpen < 0.02  # mouth shut in the closing silence
    assert max(p.mOpen for p in poses[25:100]) > 0.5  # and open while speaking
    assert not perf.talking[-1] and perf.talking[50]


def test_motion_is_deterministic_for_a_seed():
    level = _envelope(25, [(1, 0), (4, 0.8), (1, 0)])
    a = [p.ay for p in avatar.AvatarPerformer(level, 25, seed=3).poses()]
    b = [p.ay for p in avatar.AvatarPerformer(level, 25, seed=3).poses()]
    assert a == b


def test_renderer_draws_the_avatar_and_opens_the_mouth():
    r = avatar.AvatarRenderer(256, cell=16)
    rest = avatar.Pose()
    closed = np.asarray(r.render(rest)).astype(int)
    assert closed.shape == (256, 256, 4)
    assert (closed[..., 3] > 0).mean() > 0.2  # the figure covers a good part of the box
    rest.mOpen = 1.0
    opened = np.asarray(r.render(rest)).astype(int)
    changed = np.argwhere(np.abs(opened - closed).sum(-1) > 30)
    assert changed.size
    # only around the mouth (canvas ~470..560 x 400..460, at a quarter scale)
    ys, xs = changed[:, 0], changed[:, 1]
    assert ys.min() >= 95 and ys.max() <= 120 and xs.min() >= 110 and xs.max() <= 145


def test_renderer_matches_the_exact_inverse_warp():
    """The mesh renderer solves the warp only at grid vertices; it must stay close to the
    per-pixel inverse warp of the reference rig (`design/avatar/rig.py`)."""
    r = avatar.AvatarRenderer(1024)
    m = avatar.Motion(seed=3)
    for _ in range(60):
        p = m.step(1 / 25, talking=True, mouth=0.0)
    fast = np.asarray(r.render(p)).astype(np.float32) / 255

    L = r.L
    face = L["body"].copy()
    avatar.over(face, L["forehead"])
    patch, at = r._eyes(p)
    face_img = avatar.to_image(face)
    face_img.alpha_composite(patch, at)
    face = avatar.premul(np.asarray(face_img))
    gy, gx = np.mgrid[0:1024, 0:1024].astype(np.float32)
    sx, sy = avatar.invert(avatar.body_fwd(p, r.depth), gx, gy)
    exact = avatar.sample(face, sx, sy)
    for name, (root, length, gain, depth) in avatar.HAIR_PARTS.items():
        src = L["bangs"] if name == "bangs" else L[name]
        hx, hy = avatar.invert(avatar.hair_fwd(p, name, root, length, gain, depth), gx, gy)
        avatar.over(exact, avatar.sample(src, hx, hy))
    fast_pm = fast[..., :3] * fast[..., 3:4]
    diff = np.abs(fast_pm - exact[..., :3]).mean() * 255
    assert diff < 1.0


@needs_ffmpeg
def test_speech_envelope_follows_the_audio(tmp_path):
    wav = tmp_path / "tone.wav"
    # 1 s of tone, 1 s of silence, 1 s of tone
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         "sine=frequency=220:duration=3:sample_rate=24000",
         "-af", "volume='if(between(t,1,2),0,0.5)':eval=frame", str(wav)], check=True)
    level = avatar.speech_envelope(wav, 25)
    assert abs(level.size - 75) <= 2
    assert level[5:20].mean() > 0.8 and level[30:45].max() < 0.05 and level[55:70].mean() > 0.8


# -- the render ----------------------------------------------------------------


def test_vtuber_render_speed_is_capped_by_the_avatar():
    high = video.video_preset("high")
    assert video.render_speed(high, True, video.LAYOUT_VTUBER) < video.render_speed(high, True)
    fast = video.video_preset("fast")
    assert (video.render_speed(fast, True, video.LAYOUT_VTUBER)
            > video.render_speed(high, True, video.LAYOUT_VTUBER))


def test_config_layout_reads_unknown_values_as_the_default():
    from noveltrans.config import AppConfig

    cfg = AppConfig()
    assert cfg.video_layout == video.LAYOUT_VTUBER  # the default
    cfg.video_layout = video.LAYOUT_PLAYER
    assert cfg.video_layout == video.LAYOUT_PLAYER
    cfg.video_layout = "hologram"
    assert cfg.video_layout == video.LAYOUT_VTUBER


def test_layout_is_a_workflow_setting():
    from noveltrans import video_settings

    assert "video_layout" in video_settings.WORKFLOW_KEYS


@needs_ffmpeg
def test_run_ffmpeg_streams_a_feeder_into_stdin(tmp_path):
    out = tmp_path / "out.png"

    def feed(stdin):
        stdin.write(bytes([255, 0, 0, 255]) * 16 * 16)

    video._run_ffmpeg(
        ["ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "16x16", "-i", "pipe:0",
         "-frames:v", "1", str(out)],
        tmp_path / "err.txt", None, 1e18, "test", feed=feed)
    assert Image.open(out).convert("RGB").getpixel((8, 8))[0] > 240


@needs_ffmpeg
def test_run_ffmpeg_reports_a_failing_feeder(tmp_path):
    def feed(stdin):
        raise RuntimeError("avatar exploded")

    with pytest.raises(video.TtsError, match="avatar exploded"):
        video._run_ffmpeg(
            ["ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "16x16",
             "-i", "pipe:0", str(tmp_path / "out.mp4")],
            tmp_path / "err.txt", None, 1e18, "test", feed=feed)


@needs_ffmpeg
def test_vtuber_preview_frame(tmp_path):
    bg = tmp_path / "bg.png"
    Image.new("RGB", (800, 600), (40, 90, 160)).save(bg)
    out = tmp_path / "preview.png"
    with video.font_dir_context() as fd:
        video.render_preview_frame(bg, out, fd, "Tên truyện", "Chương 1: Mở đầu",
                                   width=640, height=360, layout=video.LAYOUT_VTUBER)
    img = Image.open(out).convert("RGB")
    assert img.size == (640, 360)
    lay = VtuberLayout.of(640, 360)
    # the avatar is drawn over the backdrop: the face is skin-coloured, not the blue
    cx = lay.avatar_x + lay.avatar_size // 2
    cy = lay.avatar_y + int(lay.avatar_size * 0.4)
    r, g, b = img.getpixel((cx, cy))
    assert r > b
    # the logo disc under the chat: its dark rim, not the blue backdrop
    r, g, b = img.getpixel((lay.vinyl_x + lay.vinyl_size // 2, lay.vinyl_y + lay.vinyl_size // 8))
    assert max(r, g, b) < 90 and b - r < 20


@needs_ffmpeg
def test_render_video_vtuber_end_to_end(tmp_path):
    from noveltrans.tts.subtitles import write_cues

    wav = tmp_path / "ch1.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         "sine=frequency=200:duration=3:sample_rate=24000",
         "-af", "volume='if(between(t,1.4,1.8),0,0.6)':eval=frame", str(wav)], check=True)
    write_cues(wav, [Cue(0.1, 1.4, "Câu thứ nhất."), Cue(1.8, 2.9, "Câu thứ hai.")],
               seconds=3.0)
    bg = tmp_path / "bg.png"
    Image.new("RGB", (640, 360), (90, 60, 40)).save(bg)
    out = tmp_path / "part.mp4"
    with video.font_dir_context() as fd:
        video.render_video([MergeSegment(wav, 3.0, "Chương 1")], bg, out, fd, "Tên truyện",
                           width=640, height=360, fps=10, layout=video.LAYOUT_VTUBER)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0",
         str(out)], capture_output=True, text=True, check=True).stdout.split()
    assert sorted(probe) == ["audio", "video"]
    assert out.with_suffix(".srt").read_text(encoding="utf-8").count("-->") == 2
    assert out.with_suffix(".txt").is_file()
    assert not list(tmp_path.glob("noveltrans-vtuber-*"))


# -- expressions and emote bubbles ---------------------------------------------


@pytest.mark.parametrize("text, mood", [
    ("Bỗng nhiên, từ phía xa vọng lại một tiếng sói tru dài.", "surprised"),
    ("Cẩn thận!", "surprised"),
    ("Nàng bật khóc.", "sad"),
    ("Hắn thở dài.", "sad"),
    ("Cậu là ai?", "curious"),
    ("Haha, thật thú vị.", "smile"),
    ("Hôm nay vui quá!", "smile"),  # a happy exclamation smiles, it is not a surprise
    ("Tôi buồn ngủ quá.", ""),  # sleepy is not sad
    ("Trời tối dần.", ""),
    ("Bỗng nhiên hắn khóc.", "surprised"),  # surprise wins over sadness
])
def test_expression_for_reads_the_mood_of_a_line(text, mood):
    assert avatar.expression_for(text) == mood


def test_plan_expressions_follows_the_lines():
    cues = [Cue(0.0, 3.0, "Xin chào, hôm nay mình rất vui!"), Cue(3.4, 7.0, "Trời tối dần."),
            Cue(7.4, 10.0, "Bỗng nhiên có tiếng động."), Cue(10.4, 13.0, "Hắn thở dài."),
            Cue(13.4, 17.0, "Rốt cuộc là ai đứng sau chuyện này?")]
    plan = avatar.plan_expressions(cues, seed=1, idle_smile=0.0)
    assert [e for _s, _d, e in plan] == ["smile", "surprised", "sad", "curious"]
    starts = {e: (s, d) for s, d, e in plan}
    assert starts["surprised"][0] == pytest.approx(7.7)
    assert starts["curious"][0] == pytest.approx(17.0 - 1.4)  # near the "?" at the end
    # back to back: each one ends where the next begins, never overlapping
    assert all(a[0] + a[1] <= b[0] + 1e-9 for a, b in zip(plan, plan[1:]))
    assert all(1.0 <= d <= 5.0 for _s, d, _e in plan)


def test_plan_expressions_thins_out_a_run_of_the_same_mood():
    cues = [Cue(i * 4.0, i * 4.0 + 3.0, f"Câu hỏi số {i}?") for i in range(40)]
    plan = avatar.plan_expressions(cues, seed=3)
    assert 5 < len(plan) < 35


def test_an_expression_fades_in_holds_and_fades_out():
    m = avatar.Motion(seed=1, random_motions=False)
    m.express("sad", 2.0)
    poses = [m.step(1 / 25) for _ in range(100)]  # 4 s
    assert poses[0].expr == "sad" and poses[0].expr_w < 0.5
    assert poses[40].expr_w > 0.95 and poses[40].expr_mouth > 0.9
    assert poses[-1].expr == "" and poses[-1].expr_w < 0.01
    # no blink while the expression shows
    assert all(p.eye_open == 1.0 for p in poses[5:50])


def test_the_expression_mouth_gives_way_to_talking():
    m = avatar.Motion(seed=1, random_motions=False)
    m.express("smile", 5.0)
    for _ in range(40):
        p = m.step(1 / 25, talking=True, mouth=0.7)
    assert p.expr_w > 0.95 and p.expr_mouth < 0.05


def test_a_new_expression_waits_for_the_old_one_to_fade():
    m = avatar.Motion(seed=1, random_motions=False)
    m.express("smile", 5.0)
    for _ in range(30):
        m.step(1 / 25)
    m.express("surprised", 3.0)
    p = m.step(1 / 25)
    assert p.expr == "smile"  # fading out first, never two faces mixed
    for _ in range(25):
        p = m.step(1 / 25)
    assert p.expr == "surprised"


def test_performer_plays_planned_expressions():
    level = _envelope(25, [(1, 0), (3, 0.8), (2, 0)])
    perf = avatar.AvatarPerformer(level, 25, seed=1, expressions=[(1.2, 2.0, "curious")])
    poses = list(perf.poses())
    assert poses[25].expr == "" and poses[50].expr == "curious"


def test_renderer_draws_the_expression_and_its_bubble_behind_the_head():
    r = avatar.AvatarRenderer(256)
    neutral = np.asarray(r.render(avatar.Pose())).astype(int)
    sad = np.asarray(r.render(avatar.Pose(expr="sad", expr_w=1.0, expr_mouth=1.0,
                                          expr_age=1.0))).astype(int)
    changed = np.abs(sad - neutral).sum(-1) > 40
    # the face changed (eyes and brows, mouth) ...
    assert changed[70:120, 100:155].any()
    # ... and the bubble appeared above-right of the head, where the canvas was empty
    bx, by = (round(v * 256 / 1024) for v in avatar.BUBBLE_AT)
    assert neutral[by, bx + 10, 3] == 0 and sad[by, bx + 10, 3] == 255


@pytest.mark.parametrize("expr", avatar.EXPRESSIONS)
def test_emote_bubbles(expr):
    b = avatar.emote_bubble(expr, 120)
    assert b.size == (120, 120) and b.mode == "RGBA"
    a = np.asarray(b)
    assert a[..., 3].mean() > 40  # a bubble, not an empty square
    # the symbol is coloured (not only white bubble and dark outline)
    rgb = a[a[..., 3] > 250][:, :3].astype(int)
    assert (rgb.max(1) - rgb.min(1) > 80).any()


# -- title: wrapping, 【READING】, default layout ------------------------------


def _font(px=45):
    from noveltrans.tts.vtuber import ass_font
    return ass_font(Path(str(resources.files("noveltrans.tts") / "assets" / "NotoSans-Regular.ttf")), px)


def test_wrap_title_fits_two_lines_and_ellipsises_the_rest():
    from noveltrans.tts.vtuber import wrap_title
    f = _font()
    long = "Ta Là Phản Diện Sao? Nhưng Nữ Chính Đều Là Ái Phi Của Ta, " * 4
    lines = wrap_title(f, long, 600, indent=150)
    assert len(lines) == 2 and lines[1].endswith("…")
    assert f.getlength(lines[0]) <= 450 and f.getlength(lines[1]) <= 600
    assert wrap_title(f, "Toàn Chức Pháp Sư", 600) == ["Toàn Chức Pháp Sư"]
    assert wrap_title(f, "", 600) == []


def test_vtuber_ass_wraps_a_long_novel_title_and_moves_the_chapter_down():
    from noveltrans.tts.vtuber import VtuberLayout, build_vtuber_ass
    font_file = Path(str(resources.files("noveltrans.tts") / "assets" / "NotoSans-Regular.ttf"))

    def ass(title):
        return build_vtuber_ass([], [(0.0, 5.0, "Chương 1")], title, 5.0, width=1920, height=1080,
                                font_name="Noto Sans", font_file=font_file, has_qr=False)

    lay = VtuberLayout.of(1920, 1080)
    short, long = ass("Toàn Chức Pháp Sư"), ass("Ta Là Phản Diện Sao? Nhưng Nữ Chính Đều Là "
                                                 "Ái Phi Của Ta, Hệ Thống Bắt Ta Phải Cưới Hết")
    assert "READING" in short and "\\p1" in short  # drawn 【】 brackets
    assert "\\N" not in short and long.count("\\N") == 1
    pad = round(1080 * 0.006)
    assert f",{lay.chapter_y + 2 * pad})" in short
    assert f",{lay.chapter_y + lay.novel_font_px + 2 * pad})" in long
    # one libass box (BorderStyle 4) around the whole title, not a hand-measured one
    assert ",4," in next(line for line in short.splitlines() if line.startswith("Style: Novel"))


def test_upload_title_gets_the_reading_tag_for_vtuber_videos():
    from noveltrans.tts.video import LAYOUT_VTUBER, build_upload_title
    assert build_upload_title("Truyện A", 3, "name_first") == "Truyện A - Phần 3"
    assert build_upload_title("Truyện A", 3, "name_first", LAYOUT_VTUBER) == "【READING】Truyện A - Phần 3"
    assert build_upload_title("Truyện A", 3, "part_first", LAYOUT_VTUBER) == "【READING】Phần 3 - Truyện A"
    assert build_upload_title("Truyện A", None, layout=LAYOUT_VTUBER) == "【READING】Truyện A"


def test_renaming_keeps_the_reading_tag():
    from noveltrans.rename import is_generated_title, retitle, title_name
    assert retitle("【READING】Cũ - Phần 2", "Mới", ["Cũ"]) == "【READING】Mới - Phần 2"
    assert retitle("【READING】Cũ", "Mới", ["Cũ"]) == "【READING】Mới"
    assert is_generated_title("【READING】Cũ - Phần 2", "Mới", ["Cũ"])
    assert title_name("【READING】Cũ - Phần 2") == "Cũ"


def test_vtuber_is_the_default_layout():
    from noveltrans.tts.video import DEFAULT_VIDEO_LAYOUT, LAYOUT_VTUBER
    assert DEFAULT_VIDEO_LAYOUT == LAYOUT_VTUBER


@pytest.mark.parametrize("family", ["Roboto", "Noto Sans", "Montserrat"])
def test_ass_font_measures_at_the_libass_em(family):
    """libass scales a font by its OS/2 win line height; Roboto's differs from its hhea
    height far less than Noto Sans', which left the title backing too short in Roboto."""
    from noveltrans.tts.video import font_file_for
    from noveltrans.tts.vtuber import _win_height, ass_font
    path = Path(str(resources.files("noveltrans.tts") / "assets" / font_file_for(family)))
    win = _win_height(path)
    assert 1.0 < win < 1.7
    assert ass_font(path, 60).size == round(60 / win)


# -- an interrupted render never looks finished ----------------------------------


def test_unfinished_output_replaces_the_video_only_on_success(tmp_path):
    out = tmp_path / "part.mp4"
    out.write_bytes(b"old")
    with pytest.raises(video.MergeCancelled):
        with video._unfinished_output(out) as work:
            work.write_bytes(b"half")
            raise video.MergeCancelled()
    assert out.read_bytes() == b"old" and list(tmp_path.iterdir()) == [out]

    with video._unfinished_output(out) as work:
        assert work.suffix != ".mp4"
        work.write_bytes(b"new")
    assert out.read_bytes() == b"new" and list(tmp_path.iterdir()) == [out]


def test_unfinished_output_does_not_share_a_file_with_an_orphaned_encoder(tmp_path):
    out = tmp_path / "part.mp4"
    with (tmp_path / "part.rendering").open("wb") as orphan:
        with video._unfinished_output(out) as work:
            work.write_bytes(b"new")
            orphan.write(b"stale frames")
            orphan.flush()
    assert out.read_bytes() == b"new"


@needs_ffmpeg
def test_run_ffmpeg_reports_a_feeder_value_error(tmp_path):
    """It used to be taken for a closed pipe, leaving a frozen avatar and no message."""
    def feed(stdin):
        stdin.write(bytes(16 * 16 * 4))
        raise ValueError("bad pose")

    with pytest.raises(video.TtsError, match="bad pose"):
        video._run_ffmpeg(
            ["ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "16x16",
             "-i", "pipe:0", str(tmp_path / "out.mp4")],
            tmp_path / "err.txt", None, 1e18, "test", feed=feed)


_KILLED_RENDER = """
import sys
from pathlib import Path
from noveltrans.tts import video
from noveltrans.tts.merge import MergeSegment
wav, bg, out, fonts = map(Path, sys.argv[1:])
video.render_video([MergeSegment(path=wav, seconds=120, title="C1")], bg, out, fonts, "T",
                   width=640, height=360, fps=15, layout=video.LAYOUT_VTUBER)
"""


@needs_ffmpeg
@pytest.mark.skipif(sys.platform == "win32", reason="kills with SIGKILL")
def test_killing_the_app_mid_render_leaves_no_video(tmp_path):
    wav, bg, out = tmp_path / "a.wav", tmp_path / "bg.png", tmp_path / "part" / "part.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=220:duration=120:sample_rate=24000", str(wav)], check=True)
    Image.new("RGB", (800, 600), (40, 90, 160)).save(bg)
    work = out.with_name("part.rendering")
    app = subprocess.Popen([sys.executable, "-c", _KILLED_RENDER, str(wav), str(bg),
                            str(out), str(ASSETS)], env={**os.environ, "TMPDIR": str(tmp_path)})
    try:
        deadline = time.monotonic() + 60
        while not work.exists() and app.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert work.exists(), "the render never started"
        time.sleep(0.5)
        assert app.poll() is None, "the render finished before it could be killed"
    finally:
        app.kill()
        app.wait()
    # the orphaned ffmpeg stops with the avatar frames, far short of the 120 s of audio
    def seconds() -> float:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", str(work)], capture_output=True, text=True)
        return float(r.stdout) if r.returncode == 0 and r.stdout.strip() else 0.0

    deadline = time.monotonic() + 30
    while not (length := seconds()) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert 0 < length < 110
    assert not out.exists()
