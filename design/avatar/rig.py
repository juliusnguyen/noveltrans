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


@dataclass
class State:
    t: float
    mouth: int = 0  # 0 closed, 1 half, 2 open
    blink: float = 0.0  # 0 open .. 1 closed; drawn closed from 0.35
    gaze: tuple[float, float] = (0.0, 0.0)  # -1..1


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
        return f


class Idle:
    """Random blinks and glances, reproducible from a seed."""

    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)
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
        f = rig.render(State(t, fake_mouth(t), idle.blink(t), idle.gaze(t)))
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
