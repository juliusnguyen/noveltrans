"""Live2D-style 2D rig for the avatar, rendered frame by frame.

The motion model is a port of the nano-banana-live2d skill's web runtime
(EvoLinkAI/Awesome-Nano-Banana-3-usecases-library,
skills/nano-banana-live2d/assets/viewer/runtime.js):

- Parameters (head turn ax, nod ay, tilt az in degrees, body sway bx, twist bz,
  gaze ebx/eby) ease towards their targets every frame at the runtime's rates.
- Idle targets are the runtime's slow sines; glances jump to random targets.
- bodyXform: the body bends rather than rotates (the shift grows with the square
  of the height above the bottom edge), breathes (chest rises and widens), and
  twists (one side widens while the other narrows).
- headXform: 2.5D turn by depth, strongest at the face centre (bulge); the head
  rides on the neck; hanging hair keeps pointing down when the head tilts.
- hairSwing: one damped spring per hair part, driven by head and body velocity,
  plus a faint travelling wave, so the hair lags and settles instead of waving
  on its own.

Differences, because these layers come from edit-cuts rather than separate parts:
the head is not a layer of its own, so the body layer follows the head above the
chin and the body below the neck, and a smooth depth map stands in for per-part
depths (glasses and eyes 0.55, mouth 0.5, mask 0.25, face 0). Deformation is an
inverse warp of the raster (fixed-point inverse of the forward transforms)
instead of a WebGL mesh. A video has no pointer, so it always runs in idle mode.

    rig.py preview <rig_dir> <out.mp4> [--seconds 15] [--size 720]
"""

from __future__ import annotations

import argparse
import math
import random
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

W = H = 1024.0
# Landmarks, master pixels (the runtime's rig.json `landmarks`).
HC = (512.0, 330.0)  # head centre
RX, RY = 130.0, 150.0  # face radii
PV = (512.0, 480.0)  # head pivot (neck)
NECK_Y = 470.0
NECK_TOP = NECK_Y - 450 * 0.06  # runtime: neckY - head.h * 0.06
HEAD_W0, HEAD_W1 = 462.0, 505.0  # body layer: head above, body below, blended between
EYES = {"L": (457.0, 343.0, 55.0, 40.0), "R": (567.0, 333.0, 60.0, 40.0)}  # cx, cy, w, h
BACK_HAIR = (300.0, 500.0)  # root y, length
FRONT_HAIR = (228.0, 100.0)
# Tuning (runtime `tuning` and settings, 1 = default).
TURN, BREATH, HAIR_SWING, PHYSICS = 1.0, 1.0, 1.0, 1.0
# The irises here are large for the eye, so gaze travel is scaled down from the
# runtime's 0.2 / 0.22 of the eye box.
GAZE_KX, GAZE_KY = 0.12, 0.10

RATE = {"ax": 7, "ay": 7, "az": 6, "bx": 4, "bz": 4, "ebx": 16, "eby": 16}


def load(path: Path) -> np.ndarray:
    """Premultiplied float RGBA, so warping never pulls in the keyed-out colour."""
    a = np.asarray(Image.open(path).convert("RGBA"), dtype=np.float32) / 255.0
    a[..., :3] *= a[..., 3:4]
    return a


def over(dst: np.ndarray, src: np.ndarray) -> None:
    """In-place premultiplied src-over."""
    dst *= 1 - src[..., 3:4]
    dst += src


def smoothstep(e0: float, e1: float, x):
    u = np.clip((x - e0) / (e1 - e0), 0, 1)
    return u * u * (3 - 2 * u)


def sample(img: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinear sample of a premultiplied RGBA image; outside is transparent."""
    h, w, _ = img.shape
    pad = np.zeros((h + 2, w + 2, 4), dtype=img.dtype)
    pad[1:-1, 1:-1] = img
    x0 = np.floor(sx).astype(np.int32)
    y0 = np.floor(sy).astype(np.int32)
    tx = (sx - x0)[..., None]
    ty = (sy - y0)[..., None]
    xa, xb = np.clip(x0 + 1, 0, w + 1), np.clip(x0 + 2, 0, w + 1)
    ya, yb = np.clip(y0 + 1, 0, h + 1), np.clip(y0 + 2, 0, h + 1)
    top = pad[ya, xa] * (1 - tx) + pad[ya, xb] * tx
    bot = pad[yb, xa] * (1 - tx) + pad[yb, xb] * tx
    return top * (1 - ty) + bot * ty


# ------------------------------------------------------------------ parameters


@dataclass
class Spring:
    k: float
    c: float
    x: float = 0.0
    v: float = 0.0

    def step(self, target: float, dt: float, force: float = 0.0) -> None:
        a = -self.k * (self.x - target) - self.c * self.v + force
        self.v += a * dt
        self.x += self.v * dt


@dataclass
class Pose:
    t: float = 0.0
    ax: float = 0.0
    ay: float = 0.0
    az: float = 0.0  # degrees
    bx: float = 0.0
    bz: float = 0.0
    ebx: float = 0.0
    eby: float = 0.0
    breath: float = 0.0  # 0..1
    blink: bool = False
    mouth: int = 0  # 0 closed, 1 half, 2 open
    hair_back: float = 0.0  # spring positions
    hair_front: float = 0.0
    hair_y: float = 0.0


@dataclass
class Motion:
    """Idle controller: the runtime's idle targets, easing, blinking and springs."""

    seed: int = 7
    P: dict = field(default_factory=lambda: {k: 0.0 for k in RATE})
    t: float = 0.0

    def __post_init__(self):
        self.rng = random.Random(self.seed)
        self.look = {"next": 0.0, "x": 0.0, "y": 0.0}
        self.blink = {"next": 2.0, "t": -1.0}
        self.prev = {k: 0.0 for k in ("ax", "ay", "bx", "bz")}
        self.hairS = Spring(42, 5.5)
        self.hairY = Spring(60, 7)
        # every swinging part has its own spring, so strands never move in lockstep
        self.back = Spring(30 * 0.94, 4.2)
        self.front = Spring(46 * 1.07, 5.5)

    def step(self, dt: float, talking: bool = False, mouth: int = 0) -> Pose:
        self.t += dt
        t, rng, P = self.t, self.rng, self.P
        TG = {
            "ax": 0.35 * math.sin(t * 0.37) + 0.12 * math.sin(t * 0.91 + 1),
            "ay": 0.18 * math.sin(t * 0.29 + 2),
            "az": 4 * math.sin(t * 0.23),
            "bz": 0.3 * math.sin(t * 0.19 + 1),
        }
        TG["bx"] = TG["ax"] * 0.45
        if t > self.look["next"]:
            self.look = {"next": t + 1.2 + rng.random() * 2.2,
                         "x": (rng.random() * 2 - 1) * 0.7, "y": (rng.random() * 2 - 1) * 0.45}
        if talking:
            TG["ay"] += 0.07 * math.sin(t * 5.3)
        TG["ebx"] = self.look["x"] + TG["ax"] * 0.5
        TG["eby"] = self.look["y"] + TG["ay"] * 0.5
        for k, r in RATE.items():
            P[k] += (TG[k] - P[k]) * (1 - math.exp(-dt * r))

        # blink: 0.16 s, next in 2.2-5.4 s, 15% chance of a double blink
        b = self.blink
        if b["t"] < 0 and t > b["next"]:
            b["t"] = 0.0
        closed = False
        if b["t"] >= 0:
            b["t"] += dt
            closed = 0.03 < b["t"] < 0.13  # snapped: no half-mixed eyes
            if b["t"] >= 0.16:
                b["t"] = -1.0
                b["next"] = t + (0.25 if rng.random() < 0.15 else 2.2 + rng.random() * 3.2)

        breath = 0.5 + 0.5 * math.sin(t * 2 * math.pi / 3.6)

        # physics: springs driven by head/body velocity
        inv = 1 / max(dt, 1e-3)
        v = {k: (P[k] - self.prev[k]) * inv for k in self.prev}
        self.prev = {k: P[k] for k in self.prev}
        hairT = -(P["ax"] * 0.18 + P["bx"] * 0.15 + P["az"] / 30 + P["bz"] * 0.12)
        sub, h = 4, min(dt, 0.05) / 4
        ph = PHYSICS
        for _ in range(sub):
            self.hairS.step(hairT, h, (-v["ax"] * 2.2 - v["bx"] * 1.5) * ph)
            self.hairY.step(0, h, (-v["ay"] * 1.2) * ph)
            for sp in (self.back, self.front):
                sp.step(hairT, h, (-v["ax"] * 2.2 - v["bx"] * 1.5 - v["bz"] * 1.2) * ph)

        return Pose(t=t, breath=breath, blink=closed, mouth=mouth,
                    hair_back=self.back.x, hair_front=self.front.x, hair_y=self.hairY.x,
                    **{k: P[k] for k in RATE})


# ------------------------------------------------------------------ transforms


def neck_offset(p: Pose) -> tuple[float, float]:
    return (p.bx * W * 0.014 + p.bz * W * 0.01,
            -p.breath * H * 0.0045 * BREATH)


def body_xform(x, y, p: Pose):
    t = np.clip((H - y) / max(1.0, H - NECK_TOP), 0, 1)
    X = x + p.bx * W * 0.014 * t * t + p.bz * W * 0.01 * t
    Y = y - p.breath * H * 0.0045 * t * BREATH
    dx = X - W / 2
    # twist: one side of the torso widens while the other narrows
    X = W / 2 + dx * (1 + p.breath * 0.0035 * t * BREATH
                      + p.bz * 0.035 * t * np.sign(dx) * np.minimum(1, np.abs(dx) / (W * 0.12)))
    return X, Y


def head_xform(x, y, depth, p: Pose, hang: bool = False):
    u, v = (x - HC[0]) / RX, (y - HC[1]) / RY
    bulge = 1 / (1 + 0.45 * (u * u + v * v))
    X = x + p.ax * RX * (0.1 + 0.2 * depth) * bulge * TURN
    Y = y - p.ay * RY * (0.07 + 0.13 * depth) * bulge * TURN
    # hanging hair keeps pointing down: roll fades out below the head pivot
    g = 1 - 0.85 * np.clip((y - (PV[1] - RY * 0.6)) / (H * 0.22), 0, 1) if hang else 1.0
    a = np.radians(p.az) * g
    c, s = np.cos(a), np.sin(a)
    dx, dy = X - PV[0], Y - PV[1]
    ndx, ndy = neck_offset(p)
    return PV[0] + dx * c - dy * s + ndx, PV[1] + dx * s + dy * c + ndy


def hair_swing(x, y, root, length, gain, sx, sy, t):
    w = np.clip((y - root) / max(1.0, length), 0, 1) ** 1.4
    # a travelling wave down the strand: the idle shimmer
    wave = np.sin(t * 1.7 + y * 0.012) * 0.03 * w
    X = x + (sx + wave) * w * length * 0.2 * gain * HAIR_SWING
    Y = y - abs(sx) * w * length * 0.02 * HAIR_SWING + sy * w * length * 0.04
    return X, Y


def inverse_warp(img, fwd, box, iters: int = 4):
    """Render img deformed by the forward map fwd(x, y) -> (X, Y), inside box.
    The inverse is found by fixed-point iteration (displacements are small and smooth)."""
    x0, y0, x1, y1 = box
    gy, gx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    sx, sy = gx.copy(), gy.copy()
    for _ in range(iters):
        fx, fy = fwd(sx, sy)
        sx += gx - fx
        sy += gy - fy
    out = np.zeros_like(img)
    out[y0:y1, x0:x1] = sample(img, sx, sy)
    return out


# ------------------------------------------------------------------ rig


class Rig:
    def __init__(self, rig_dir: Path):
        d = Path(rig_dir)
        names = ["body", "forehead", "eye_white", "iris", "eyes_closed",
                 "mouth_half", "mouth_open", "bangs", "hair"]
        self.L = {n: load(d / f"{n}.png") for n in names}
        self.sclera = np.asarray(Image.open(d / "sclera.png"), dtype=np.float32)[..., None] / 255.0
        self.depth = self._depth_map()
        self.boxes = {n: self._bbox(self.L[n], 48) for n in ("bangs", "hair")}

    @staticmethod
    def _bbox(layer, margin):
        ys, xs = np.nonzero(layer[..., 3] > 0.01)
        return (max(0, xs.min() - margin), max(0, ys.min() - margin),
                min(int(W), xs.max() + margin), min(int(H), ys.max() + margin))

    @staticmethod
    def _depth_map() -> np.ndarray:
        """Per-pixel depth for the body layer and the face patches, standing in for
        the runtime's per-part DEPTH table; blurred so the face stretches smoothly."""
        img = Image.new("L", (int(W), int(H)), 0)
        d = ImageDraw.Draw(img)
        d.rectangle((330, 40, 615, 290), fill=int(0.25 * 255))  # wolf mask (accessory_head)
        d.ellipse((505 - 22, 385 - 26, 505 + 22, 385 + 26), fill=int(0.45 * 255))  # nose
        d.ellipse((512 - 42, 425 - 34, 512 + 42, 425 + 34), fill=int(0.5 * 255))  # mouth
        d.ellipse((512 - 114, 343 - 54, 512 + 114, 343 + 54), fill=int(0.55 * 255))  # eyes + glasses
        img = img.filter(ImageFilter.GaussianBlur(10))
        return np.asarray(img, dtype=np.float32) / 255.0

    def render(self, p: Pose) -> np.ndarray:
        L = self.L
        # Face states and gaze on the rest pose, then deform.
        f = L["body"].copy()
        over(f, L["forehead"])
        over(f, L["eye_white"])
        iris = np.zeros_like(L["iris"])
        for side, (cx, cy, ew, eh) in EYES.items():
            gx = int(round(p.ebx * ew * GAZE_KX))
            gy = int(round(-p.eby * eh * GAZE_KY))
            half = slice(0, int(W) // 2 + 4) if side == "L" else slice(int(W) // 2 - 4, int(W))
            part = np.zeros_like(L["iris"])
            part[:, half] = L["iris"][:, half]
            iris += np.roll(part, (gy, gx), axis=(0, 1))
        over(f, iris * self.sclera)
        if p.blink:
            over(f, L["eyes_closed"])
        if p.mouth == 1:
            over(f, L["mouth_half"])
        elif p.mouth == 2:
            over(f, L["mouth_open"])

        depth = self.depth

        def fwd_body(x, y):
            # x, y cover the whole canvas here, so the depth map lines up by index.
            xi = np.clip(x, 0, W - 1).astype(np.int32)
            yi = np.clip(y, 0, H - 1).astype(np.int32)
            hx, hy = head_xform(x, y, depth[yi, xi], p)
            bx, by = body_xform(x, y, p)
            wh = 1 - smoothstep(HEAD_W0, HEAD_W1, y)
            return bx + (hx - bx) * wh, by + (hy - by) * wh

        out = inverse_warp(f, fwd_body, (0, 0, int(W), int(H)))

        def fwd_front(x, y):
            x, y = hair_swing(x, y, *FRONT_HAIR, 1.0, p.hair_front, p.hair_y, p.t)
            return head_xform(x, y, 0.35, p, hang=True)

        def fwd_back(x, y):
            x, y = hair_swing(x, y, *BACK_HAIR, 0.8, p.hair_back, p.hair_y, p.t)
            return head_xform(x, y, -0.5, p, hang=True)

        over(out, inverse_warp(L["bangs"], fwd_front, self.boxes["bangs"]))
        over(out, inverse_warp(L["hair"], fwd_back, self.boxes["hair"]))
        return out


# ------------------------------------------------------------------ preview


class FakeTalk:
    """The runtime's talk mode: random syllables with short pauses."""

    def __init__(self, seed: int = 3):
        self.rng = random.Random(seed)
        self.next, self.target = 0.0, 0.0

    def __call__(self, t: float) -> int:
        # sentences of ~4 s with ~1.5 s of silence between them
        if (t % 5.5) > 4.0:
            return 0
        if t > self.next:
            pause = self.rng.random() < 0.12
            self.next = t + (0.28 + self.rng.random() * 0.3 if pause else 0.08 + self.rng.random() * 0.09)
            self.target = 0 if pause else 0.2 + self.rng.random() * 0.75
        return 2 if self.target > 0.6 else 1 if self.target > 0.25 else 0


def preview(rig_dir: Path, out: Path, seconds: float, size: int, fps: int = 30) -> None:
    rig, motion, talk = Rig(rig_dir), Motion(), FakeTalk()
    bg = np.zeros((int(H), int(W), 3), dtype=np.float32)
    bg[:] = (0.13, 0.13, 0.2)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{size}x{size}", "-r", str(fps), "-i", "-",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for i in range(int(seconds * fps)):
        t = i / fps
        mouth = talk(t)
        f = rig.render(motion.step(1 / fps, talking=(t % 5.5) <= 4.0, mouth=mouth))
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
    v.add_argument("--seconds", type=float, default=15)
    v.add_argument("--size", type=int, default=720)
    a = p.parse_args()
    preview(a.rig_dir, a.out, a.seconds, a.size)


if __name__ == "__main__":
    main()
