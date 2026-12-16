"""Live2D-style 2D rig for the avatar, rendered frame by frame.

A video has no mouse, so instead of following the cursor the eyes glance at random
targets; the long hair and the bangs sway; the eyes blink at random intervals; the
mouth takes one of three states (0 closed, 1 half, 2 open) from the caller, e.g.
from the audio level.

Layers come from make_rig_layers.py (all RGBA, master size, pixel-registered).
Draw order: body, forehead, eye whites, irises (clipped to the sclera), closed
eyes, mouth, bangs, long hair.

    rig.py preview <rig_dir> <out.mp4> [--seconds 10] [--size 512]
"""

from __future__ import annotations

import argparse
import math
import random
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

# Sway, in master pixels and seconds.
HAIR_TOP, HAIR_BOTTOM = 330, 800  # no sway at the top, full sway at the bottom
HAIR_AMP, HAIR_PERIOD, HAIR_WAVE = 5.0, 3.4, 0.010  # wave: phase per pixel down the hair
BANGS_TOP, BANGS_BOTTOM = 228, 330
BANGS_AMP, BANGS_PERIOD = 1.2, 2.9
# Gaze range of the irises, master pixels.
GAZE_X, GAZE_Y = 4.0, 1.5

# Head and body motion (2.5D, one front view: small angles only).
HEAD_CX, HEAD_CY = 512.0, 290.0  # centre of the head (mask included)
HEAD_RX, HEAD_RY = 240.0, 300.0  # head region; motion fades out beyond it
YAW_R = 175.0  # radius of the cylinder the face is wrapped on for yaw
YAW_MAX = math.radians(5.0)
NECK_PIVOT = (512.0, 500.0)  # head roll pivot
NECK_TOP, NECK_BOTTOM = 470.0, 525.0  # head motion fades to none across the neck
ROLL_MAX = math.radians(2.0)
HIP_PIVOT = (512.0, 1010.0)  # body sway pivot
SWAY_MAX = math.radians(0.6)
BREATH_AMP, BREATH_PERIOD = 1.8, 4.2  # px the shoulders rise; seconds
BREATH_TOP, BREATH_BOTTOM = 420.0, 900.0  # full rise above, none below


def load(path: Path) -> np.ndarray:
    """Premultiplied float RGBA, so warping never pulls in the keyed-out colour."""
    a = np.asarray(Image.open(path).convert("RGBA"), dtype=np.float32) / 255.0
    a[..., :3] *= a[..., 3:4]
    return a


def over(dst: np.ndarray, src: np.ndarray, k: float = 1.0) -> None:
    """In-place premultiplied src-over, with an extra opacity k."""
    if k <= 0:
        return
    s = src * k if k < 1 else src
    dst *= 1 - s[..., 3:4]
    dst += s


def shift_rows(layer: np.ndarray, dx: np.ndarray, y0: int, y1: int) -> np.ndarray:
    """Shift rows y0..y1 horizontally by dx[y] (fractional, linear interpolation)."""
    out = layer.copy()
    h, w, _ = layer.shape
    rows = layer[y0:y1]
    xs = np.arange(w, dtype=np.float32)[None, :] - dx[y0:y1, None]
    x0 = np.floor(xs).astype(np.int32)
    t = (xs - x0)[..., None]
    x0c = np.clip(x0, 0, w - 1)
    x1c = np.clip(x0 + 1, 0, w - 1)
    r = np.arange(y1 - y0)[:, None]
    out[y0:y1] = rows[r, x0c] * (1 - t) + rows[r, x1c] * t
    return out


def smoothstep(e0: float, e1: float, x: np.ndarray) -> np.ndarray:
    u = np.clip((x - e0) / (e1 - e0), 0, 1)
    return u * u * (3 - 2 * u)


def sample(img: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinear sample of a premultiplied RGBA image; outside is transparent."""
    h, w, _ = img.shape
    x0 = np.floor(sx).astype(np.int32)
    y0 = np.floor(sy).astype(np.int32)
    tx = (sx - x0)[..., None]
    ty = (sy - y0)[..., None]
    pad = np.zeros((h + 2, w + 2, 4), dtype=img.dtype)
    pad[1:-1, 1:-1] = img
    x0p = np.clip(x0 + 1, 0, w + 1)
    x1p = np.clip(x0 + 2, 0, w + 1)
    y0p = np.clip(y0 + 1, 0, h + 1)
    y1p = np.clip(y0 + 2, 0, h + 1)
    top = pad[y0p, x0p] * (1 - tx) + pad[y0p, x1p] * tx
    bot = pad[y1p, x0p] * (1 - tx) + pad[y1p, x1p] * tx
    return top * (1 - ty) + bot * ty


@dataclass
class State:
    t: float
    mouth: int = 0  # 0 closed, 1 half, 2 open
    blink: float = 0.0  # 0 open .. 1 closed; drawn closed from 0.35
    gaze: tuple[float, float] = (0.0, 0.0)  # -1..1
    yaw: float = 0.0  # -1..1, head turn (positive: towards the viewer's right)
    roll: float = 0.0  # -1..1, head tilt
    sway: float = 0.0  # -1..1, upper body lean
    breath: float = 0.0  # -1..1, chest and shoulders down..up


class Rig:
    def __init__(self, rig_dir: Path):
        d = Path(rig_dir)
        names = ["body", "forehead", "eye_white", "iris", "eyes_closed",
                 "mouth_half", "mouth_open", "bangs", "hair"]
        self.L = {n: load(d / f"{n}.png") for n in names}
        self.sclera = np.asarray(Image.open(d / "sclera.png"), dtype=np.float32)[..., None] / 255.0
        self.h, self.w, _ = self.L["body"].shape
        ys = np.arange(self.h, dtype=np.float32)
        self.hair_w = np.clip((ys - HAIR_TOP) / (HAIR_BOTTOM - HAIR_TOP), 0, 1) ** 1.5
        self.bangs_w = np.clip((ys - BANGS_TOP) / (BANGS_BOTTOM - BANGS_TOP), 0, 1)
        self.ys = ys
        gy, gx = np.mgrid[0:self.h, 0:self.w].astype(np.float32)
        self.gx, self.gy = gx, gy
        # How much of the head motion each pixel follows: all of it inside the head
        # region, none below the neck, so the neck bends instead of tearing.
        e = np.hypot((gx - HEAD_CX) / HEAD_RX, (gy - HEAD_CY) / HEAD_RY)
        self.head_w = (1 - smoothstep(1.0, 1.35, e)) * (1 - smoothstep(NECK_TOP, NECK_BOTTOM, gy))
        self.breath_w = 1 - smoothstep(BREATH_TOP, BREATH_BOTTOM, gy)

    def warp(self, f: np.ndarray, s: State) -> np.ndarray:
        """Head yaw and roll, then body sway and breathing, as one inverse map."""
        if not (s.yaw or s.roll or s.sway or s.breath):
            return f
        x, y = self.gx, self.gy
        # Body (applied last, so inverted first): breathing lifts the upper body,
        # the sway rotates everything around the hips.
        y = y + BREATH_AMP * s.breath * self.breath_w
        a = -SWAY_MAX * s.sway
        px, py = HIP_PIVOT
        x, y = (px + (x - px) * math.cos(a) - (y - py) * math.sin(a),
                py + (x - px) * math.sin(a) + (y - py) * math.cos(a))
        # Head roll around the neck, weighted.
        w = self.head_w
        a = -ROLL_MAX * s.roll
        px, py = NECK_PIVOT
        rx = px + (x - px) * math.cos(a) - (y - py) * math.sin(a)
        ry = py + (x - px) * math.sin(a) + (y - py) * math.cos(a)
        x, y = x + (rx - x) * w, y + (ry - y) * w
        # Head yaw: the face is wrapped on a vertical cylinder and turned, so the
        # features slide towards the turn while the outline stays put.
        th = YAW_MAX * s.yaw
        u = np.clip((x - HEAD_CX) / YAW_R, -1, 1)
        ux = HEAD_CX + YAW_R * np.sin(np.arcsin(u) - th)
        inside = 1 - smoothstep(0.85, 1.0, np.abs((x - HEAD_CX) / YAW_R))
        x = x + (ux - x) * w * inside
        return sample(f, x, y)

    def render(self, s: State) -> np.ndarray:
        L = self.L
        f = L["body"].copy()
        over(f, L["forehead"])
        over(f, L["eye_white"])
        # Irises: whole-pixel shift is enough at this scale (a few pixels of travel).
        gx = int(round(s.gaze[0] * GAZE_X))
        gy = int(round(s.gaze[1] * GAZE_Y))
        iris = np.roll(L["iris"], (gy, gx), axis=(0, 1)) * self.sclera
        over(f, iris)
        # Snap instead of cross-fading: a 50% mix shows both eyes at once (ghosting).
        if s.blink >= 0.35:
            over(f, L["eyes_closed"])
        if s.mouth == 1:
            over(f, L["mouth_half"])
        elif s.mouth == 2:
            over(f, L["mouth_open"])
        ph = 2 * math.pi * s.t
        bdx = BANGS_AMP * self.bangs_w * math.sin(ph / BANGS_PERIOD + 0.7)
        over(f, shift_rows(L["bangs"], bdx, BANGS_TOP, BANGS_BOTTOM + 8))
        hdx = HAIR_AMP * self.hair_w * (
            np.sin(ph / HAIR_PERIOD - self.ys * HAIR_WAVE)
            + 0.3 * np.sin(ph / (HAIR_PERIOD * 0.53) - self.ys * HAIR_WAVE * 1.7 + 1.3))
        over(f, shift_rows(L["hair"], hdx, HAIR_TOP, self.h))
        return self.warp(f, s)


def drift(t: float, periods: tuple[float, ...], phases: tuple[float, ...]) -> float:
    """Slow, non-repeating looking wobble in about -1..1."""
    return sum(math.sin(2 * math.pi * t / p + q) for p, q in zip(periods, phases)) / len(periods) * 1.6


class Idle:
    """Random blinks, glances and head/body motion, reproducible from a seed.
    Call motion() once per frame, in order: the head follows the gaze with lag."""

    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)
        self.head_follow = 0.0
        self.last_t = 0.0
        self.next_blink = self.rng.uniform(1.0, 3.0)
        self.gaze_from = self.gaze_to = (0.0, 0.0)
        self.gaze_t0, self.next_gaze = 0.0, self.rng.uniform(1.5, 3.5)

    def blink(self, t: float) -> float:
        dur = 0.18
        if t > self.next_blink + dur:
            self.next_blink = t + self.rng.uniform(2.5, 6.0)
            if self.rng.random() < 0.15:  # sometimes a double blink
                self.next_blink = t + 0.25
        u = (t - self.next_blink) / dur
        return 0.0 if not 0 <= u <= 1 else math.sin(math.pi * u) ** 0.6

    def _eased(self, t: float) -> tuple[float, float]:
        u = min(1.0, max(0.0, (t - self.gaze_t0) / 0.22))  # quick saccade
        e = u * u * (3 - 2 * u)
        return tuple(a + (b - a) * e for a, b in zip(self.gaze_from, self.gaze_to))

    def gaze(self, t: float) -> tuple[float, float]:
        if t >= self.next_gaze:
            self.gaze_from = self._eased(t)
            # Mostly back at the viewer, sometimes a glance aside.
            self.gaze_to = (0.0, 0.0) if self.rng.random() < 0.45 else (
                self.rng.uniform(-1, 1), self.rng.uniform(-0.6, 0.6))
            self.gaze_t0, self.next_gaze = t, t + self.rng.uniform(1.2, 3.5)
        return self._eased(t)

    def motion(self, t: float) -> dict:
        gx, _ = self.gaze(t)
        # The head turns after the eyes, slower (about 0.5 s time constant).
        dt = max(0.0, t - self.last_t)
        self.last_t = t
        self.head_follow += (gx - self.head_follow) * (1 - math.exp(-dt / 0.5))
        yaw = 0.55 * self.head_follow + 0.45 * drift(t, (9.7, 6.1), (0.3, 2.0))
        roll = 0.7 * drift(t, (11.3, 7.4), (1.1, 4.2)) - 0.3 * yaw
        sway = drift(t, (13.1, 8.9), (2.5, 0.4))
        breath = math.sin(2 * math.pi * t / BREATH_PERIOD)
        return {"yaw": max(-1, min(1, yaw)), "roll": max(-1, min(1, roll)),
                "sway": max(-1, min(1, sway)), "breath": breath}


def fake_mouth(t: float) -> int:
    """Talking-like mouth pattern for the preview (the video will use the audio)."""
    syll = 0.5 + 0.5 * math.sin(2 * math.pi * 4.3 * t) * math.sin(2 * math.pi * 0.9 * t + 1)
    pause = math.sin(2 * math.pi * 0.23 * t) > 0.75
    if pause:
        return 0
    return 2 if syll > 0.7 else 1 if syll > 0.35 else 0


def preview(rig_dir: Path, out: Path, seconds: float, size: int, fps: int = 30) -> None:
    rig, idle = Rig(rig_dir), Idle()
    bg = np.zeros((rig.h, rig.w, 3), dtype=np.float32)
    bg[:] = (0.13, 0.13, 0.2)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{size}x{size}", "-r", str(fps), "-i", "-",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for i in range(int(seconds * fps)):
        t = i / fps
        f = rig.render(State(t, fake_mouth(t), idle.blink(t), idle.gaze(t), **idle.motion(t)))
        rgb = bg * (1 - f[..., 3:4]) + f[..., :3]
        img = Image.fromarray((np.clip(rgb, 0, 1) * 255).astype(np.uint8))
        proc.stdin.write(img.resize((size, size), Image.LANCZOS).tobytes())
    proc.stdin.close()
    proc.wait()
    print("wrote", out)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("preview")
    v.add_argument("rig_dir", type=Path)
    v.add_argument("out", type=Path)
    v.add_argument("--seconds", type=float, default=10)
    v.add_argument("--size", type=int, default=512)
    a = p.parse_args()
    preview(a.rig_dir, a.out, a.seconds, a.size)


if __name__ == "__main__":
    main()
