"""Live2D-style 2D rig for the avatar, rendered frame by frame.

The motion model is a port of the nano-banana-live2d skill's web runtime
(EvoLinkAI/Awesome-Nano-Banana-3-usecases-library,
skills/nano-banana-live2d/assets/viewer/runtime.js):

- Parameters (head turn ax, nod ay, tilt az in degrees, body sway bx, twist bz,
  gaze ebx/eby, mouth open mOpen) ease towards their targets every frame at the
  runtime's rates. Idle targets are the runtime's slow sines; glances jump to
  random targets; while talking the head bobs a little.
- bodyXform: the body bends rather than rotates (the shift grows with the square
  of the height above the bottom edge), breathes (chest rises and widens), and
  twists (one side widens while the other narrows).
- headXform: 2.5D turn by depth, strongest at the face centre (bulge); the head
  rides on the neck; hanging hair keeps pointing down when the head tilts.
- hairSwing: one damped spring per hair part (left and right long hair, bangs),
  each slightly different so strands never move in lockstep, driven by head and
  body velocity and by wind gusts, plus a travelling wave down the strand.
- Blink: the eyes squash towards the lid line (62% down the eye) and the closed
  eyes show under them, so a blink has in-between frames.
- Mouth: mOpen 0..1 opens the mouth progressively (the open mouth is squashed
  vertically, the upper lip fixed).
- Motions: nod, tilt and breeze (a wind gust), played at random while idle or on
  request (e.g. a nod at the end of a sentence).

Differences, because these layers come from edit-cuts rather than separate parts:
the head is not a layer of its own, so the body layer follows the head above the
chin and the body below the neck, and a smooth depth map stands in for per-part
depths (glasses and eyes 0.55, mouth 0.5, mask 0.25, face 0). Deformation is an
inverse warp of the raster (fixed-point inverse of the forward transforms)
instead of a WebGL mesh. There are no brow, mouth-corner or blush parameters yet.
A video has no pointer, so it always runs in idle mode.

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
BACK_HAIR = (300.0, 500.0)  # root y, length
FRONT_HAIR = (228.0, 100.0)
# Open mouth (the "ah" edit): the opening runs OPEN_TOP..OPEN_BOTTOM; skin below it
# down to SQUASH_END stretches when the mouth is less open (as edit_cut.squash).
OPEN_TOP, OPEN_BOTTOM, SQUASH_END = 410, 437, 452
MOUTH_LEVELS = 8
# Tuning (runtime `tuning` and settings, 1 = default).
TURN, BREATH, HAIR_SWING, PHYSICS, WIND = 1.0, 1.0, 1.0, 1.0, 0.0
# The irises here are large for the eye, so gaze travel is scaled down from the
# runtime's 0.2 / 0.22 of the eye box.
GAZE_KX, GAZE_KY = 0.12, 0.10

RATE = {"ax": 7, "ay": 7, "az": 6, "bx": 4, "bz": 4, "ebx": 16, "eby": 16, "mOpen": 24}
# Every swinging part has its own spring: runtime SPRING_K, varied per part.
SPRINGS = {"hair_L": (30, 4.2, 0.91, 0.0), "hair_R": (30, 4.2, 1.07, 2.1),
           "bangs": (46, 5.5, 1.0, 4.3)}  # k, c, stiffness factor, phase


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


def bbox(layer: np.ndarray, margin: int) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(layer[..., 3] > 0.01)
    return (max(0, xs.min() - margin), max(0, ys.min() - margin),
            min(int(W), xs.max() + margin), min(int(H), ys.max() + margin))


# ------------------------------------------------------------------ parameters


@dataclass
class Spring:
    k: float
    c: float
    phase: float = 0.0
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
    mOpen: float = 0.0  # 0 closed .. 1 open
    eye_open: float = 1.0  # 0 closed .. 1 open (blink)
    breath: float = 0.0  # 0..1
    wind: float = 0.0  # wind amount, 0..2
    swing: dict = field(default_factory=lambda: {k: 0.0 for k in SPRINGS})
    hair_y: float = 0.0


def _nod(u, TG, fx):
    e = max(0.0, math.sin(u * math.pi * 4)) * (1 - u * 0.45)
    TG["ay"] -= 0.6 * e
    TG["eby"] -= 0.25 * e


def _tilt(u, TG, fx):
    e = math.sin(math.pi * u) ** 0.7
    TG["az"] += 13 * e
    TG["ax"] += 0.12 * e
    TG["ebx"] += 0.3 * e


def _breeze(u, TG, fx):
    e = math.sin(math.pi * u) ** 0.8
    fx["gust"] = 1.25 * e
    TG["az"] += 2.5 * e
    fx["eye"] = 1 - 0.12 * e  # squint a little into the wind


# The runtime's MOTIONS (hop needs a body bounce and is left out).
MOTIONS = {"nod": (1.5, _nod), "tilt": (2.4, _tilt), "breeze": (5.5, _breeze)}


class Motion:
    """Idle controller: the runtime's idle targets, motions, easing, blinking and springs."""

    def __init__(self, seed: int = 7, random_motions: bool = True):
        self.rng = random.Random(seed)
        self.t = 0.0
        self.P = {k: 0.0 for k in RATE}
        self.look = {"next": 0.0, "x": 0.0, "y": 0.0}
        self.blink = {"next": 2.0, "t": -1.0}
        self.prev = {k: 0.0 for k in ("ax", "ay", "bx", "bz")}
        self.hairY = Spring(60, 7)
        self.springs = {n: Spring(k * f, c, ph) for n, (k, c, f, ph) in SPRINGS.items()}
        self.motion: tuple[str, float] | None = None
        self.random_motions = random_motions
        self.next_motion = self.rng.uniform(8, 16)
        self.glance_until = -1.0

    def glance(self, x: float, y: float, seconds: float) -> None:
        """Look away to (x, y) (-1..1) for a while, the head turning a little with it,
        e.g. during the pause between two sentences."""
        self.look = {"next": self.t + seconds, "x": x, "y": y}
        self.glance_until = self.t + seconds

    def play(self, name: str) -> None:
        """Start a motion now (ignored while another one is playing)."""
        if self.motion is None:
            self.motion = (name, self.t)

    def step(self, dt: float, talking: bool = False, mouth: float = 0.0,
             energy: float = 0.0) -> Pose:
        """Advance by dt. mouth is the mouth-open target 0..1 and energy the loudness
        of the current syllable 0..1 (both e.g. from the audio level)."""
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
        TG["ebx"] = self.look["x"] + TG["ax"] * 0.5
        TG["eby"] = self.look["y"] + TG["ay"] * 0.5
        TG["mOpen"] = mouth
        if talking:
            # the runtime's talking bob, plus a small dip on stressed syllables
            TG["ay"] += 0.07 * math.sin(t * 5.3) - 0.08 * energy
        if t < self.glance_until:
            # looking away: the head follows the eyes part of the way
            TG["ax"] += 0.3 * self.look["x"]
            TG["ay"] += 0.15 * self.look["y"]

        # motions
        if self.random_motions and self.motion is None and t > self.next_motion:
            self.play(rng.choices(["tilt", "breeze", "nod"], [0.45, 0.3, 0.25])[0])
            self.next_motion = t + rng.uniform(12, 25)
        fx = {"gust": 0.0, "eye": 1.0}
        if self.motion:
            name, t0 = self.motion
            dur, apply = MOTIONS[name]
            u = (t - t0) / dur
            if u >= 1:
                self.motion = None
            else:
                apply(u, TG, fx)

        for k, r in RATE.items():
            P[k] += (TG[k] - P[k]) * (1 - math.exp(-dt * r))

        # blink: open -> closed -> open over 0.16 s, next in 2.2-5.4 s, 15% double
        b = self.blink
        blinkF = 1.0
        if b["t"] < 0 and t > b["next"]:
            b["t"] = 0.0
        if b["t"] >= 0:
            b["t"] += dt
            d = 0.16
            blinkF = (1 - b["t"] / (d / 2) if b["t"] < d / 2
                      else (b["t"] - d / 2) / (d / 2) if b["t"] < d else 1.0)
            if b["t"] >= d:
                b["t"] = -1.0
                b["next"] = t + (0.25 if rng.random() < 0.15 else 2.2 + rng.random() * 3.2)

        breath = 0.5 + 0.5 * math.sin(t * 2 * math.pi / 3.6)
        wind = max(0.0, min(2.0, WIND + fx["gust"]))

        # physics: springs driven by head/body velocity and wind gusts
        inv = 1 / max(dt, 1e-3)
        v = {k: (P[k] - self.prev[k]) * inv for k in self.prev}
        self.prev = {k: P[k] for k in self.prev}
        hairT = -(P["ax"] * 0.18 + P["bx"] * 0.15 + P["az"] / 30 + P["bz"] * 0.12)
        sub, h = 4, min(dt, 0.05) / 4
        ph = PHYSICS
        for _ in range(sub):
            self.hairY.step(0, h, (-v["ay"] * 1.2) * ph)
            for sp in self.springs.values():
                gust = wind * sp.k * 0.22 * (0.65 + 0.35 * math.sin(t * 1.9 + sp.phase)
                                             + 0.2 * math.sin(t * 4.3 + sp.phase * 1.7))
                sp.step(hairT, h, (-v["ax"] * 2.2 - v["bx"] * 1.5 - v["bz"] * 1.2) * ph + gust)

        return Pose(t=t, breath=breath, eye_open=max(0.0, blinkF * fx["eye"]), wind=wind,
                    swing={n: sp.x for n, sp in self.springs.items()}, hair_y=self.hairY.x,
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


def hair_swing(x, y, root, length, gain, sx, sy, t, wind, phase):
    w = np.clip((y - root) / max(1.0, length), 0, 1) ** 1.4
    # a travelling wave down the strand: idle shimmer, stronger flutter in wind
    wave = (np.sin(t * (1.7 + wind * 3.2) + y * (0.012 + wind * 0.01) + phase)
            * (0.03 + wind * 0.07) * w)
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


def squash_rows(layer: np.ndarray, top: int, bot: int, end: int, factor: float) -> np.ndarray:
    """Shrink rows top..bot by factor (top edge fixed) and stretch bot..end to fill."""
    out = layer.copy()
    mid = top + (bot - top) * factor
    for y in range(top, end):
        src = top + (y - top) / factor if y < mid else bot + (y - mid) * (end - bot) / (end - mid)
        lo = int(math.floor(src))
        f = src - lo
        out[y] = layer[lo] * (1 - f) + layer[min(lo + 1, layer.shape[0] - 1)] * f
    return out


# ------------------------------------------------------------------ rig


class Rig:
    def __init__(self, rig_dir: Path):
        d = Path(rig_dir)
        names = ["body", "forehead", "eye_white", "iris", "eyes_closed", "mouth_open", "bangs", "hair"]
        L = {n: load(d / f"{n}.png") for n in names}
        self.sclera = np.asarray(Image.open(d / "sclera.png"), dtype=np.float32)[..., None] / 255.0
        # Long hair split into left and right parts, each on its own spring.
        mid = int(W) // 2
        for side, sl in (("L", np.s_[:, :mid]), ("R", np.s_[:, mid:])):
            part = np.zeros_like(L["hair"])
            part[sl] = L["hair"][sl]
            L["hair_" + side] = part
        # Mouth opening levels, from barely open to the full "ah".
        self.mouth_levels = [squash_rows(L["mouth_open"], OPEN_TOP, OPEN_BOTTOM, SQUASH_END, f)
                             for f in np.linspace(0.15, 1.0, MOUTH_LEVELS)]
        self.L = L
        self.depth = self._depth_map()
        self.boxes = {n: bbox(L[n], 48) for n in ("bangs", "hair_L", "hair_R")}
        # Eye boxes from the sclera mask (x, y, w, h), for gaze and the blink lid line.
        self.eyes = {}
        for side, sl in (("L", slice(0, mid)), ("R", slice(mid, int(W)))):
            ys, xs = np.nonzero(self.sclera[:, sl, 0] > 0.5)
            x0 = xs.min() + sl.start
            self.eyes[side] = (x0, ys.min(), xs.max() + sl.start - x0, ys.max() - ys.min())
        self.eye_box = bbox(L["eye_white"], 4)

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

    def _eyes(self, p: Pose) -> np.ndarray:
        """Eye whites plus the irises moved for the gaze, squashed for the blink."""
        L = self.L
        e = L["eye_white"].copy()
        iris = np.zeros_like(L["iris"])
        mid = int(W) // 2
        for side, (x, y, w, h) in self.eyes.items():
            gx = int(round(p.ebx * w * GAZE_KX))
            gy = int(round(-p.eby * h * GAZE_KY))
            sl = np.s_[:, : mid + 4] if side == "L" else np.s_[:, mid - 4:]
            part = np.zeros_like(L["iris"])
            part[sl] = L["iris"][sl]
            iris += np.roll(part, (gy, gx), axis=(0, 1))
        over(e, iris * self.sclera)
        op = p.eye_open
        if op >= 0.999:
            return e
        # blinkXform: squash towards the lid line, 62% down each eye
        f = 0.06 + 0.94 * min(max(op, 0.0), 1.0)
        bx0, by0, bx1, by1 = self.eye_box
        gy, gx = np.mgrid[by0:by1, bx0:bx1].astype(np.float32)
        lid = np.where(gx < mid, self.eyes["L"][1] + self.eyes["L"][3] * 0.62,
                       self.eyes["R"][1] + self.eyes["R"][3] * 0.62)
        out = np.zeros_like(e)
        out[by0:by1, bx0:bx1] = sample(e, gx, lid + (gy - lid) / f)
        return out

    def render(self, p: Pose) -> np.ndarray:
        L = self.L
        f = L["body"].copy()
        over(f, L["forehead"])
        # The closed eyes lie under the open ones during a blink: the open eyes squash
        # towards the lid and fade out near the bottom (runtime eyeAlpha 0.06..0.18).
        op = p.eye_open
        if op < 0.999:
            over(f, L["eyes_closed"])
        over(f, self._eyes(p), float(smoothstep(0.06, 0.18, op)))
        # Mouth: the nearest opening level. The runtime cross-fades in from the closed
        # mouth, but on these layers a half mix shows the smile line through the
        # opening, so it snaps to the thinnest level instead.
        mo = min(max(p.mOpen, 0.0), 1.0)
        if mo >= 0.08:
            i = int(round((mo - 0.15) / 0.85 * (MOUTH_LEVELS - 1)))
            over(f, self.mouth_levels[min(max(i, 0), MOUTH_LEVELS - 1)])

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

        def hair_fwd(name, root, length, gain, depth_):
            ph = SPRINGS[name][3]

            def fwd(x, y):
                x, y = hair_swing(x, y, root, length, gain, p.swing[name], p.hair_y, p.t, p.wind, ph)
                return head_xform(x, y, depth_, p, hang=True)
            return fwd

        over(out, inverse_warp(L["bangs"], hair_fwd("bangs", *FRONT_HAIR, 1.0, 0.35), self.boxes["bangs"]))
        for side in ("L", "R"):
            n = "hair_" + side
            over(out, inverse_warp(L[n], hair_fwd(n, *BACK_HAIR, 0.8, -0.5), self.boxes[n]))
        return out


# ------------------------------------------------------------------ preview


class FakeTalk:
    """The runtime's talk mode: random syllables with short pauses, in sentences
    of about 4 s with 1.5 s of silence between them."""

    SENTENCE, GAP = 4.0, 1.5

    def __init__(self, seed: int = 3):
        self.rng = random.Random(seed)
        self.next, self.target = 0.0, 0.0

    def talking(self, t: float) -> bool:
        return (t % (self.SENTENCE + self.GAP)) < self.SENTENCE

    def __call__(self, t: float) -> float:
        if not self.talking(t):
            return 0.0
        if t > self.next:
            pause = self.rng.random() < 0.12
            self.next = t + (0.28 + self.rng.random() * 0.3 if pause else 0.08 + self.rng.random() * 0.09)
            self.target = 0.0 if pause else 0.2 + self.rng.random() * 0.75
        return self.target


def preview(rig_dir: Path, out: Path, seconds: float, size: int, fps: int = 30) -> None:
    rig, motion, talk = Rig(rig_dir), Motion(), FakeTalk()
    bg = np.zeros((int(H), int(W), 3), dtype=np.float32)
    bg[:] = (0.13, 0.13, 0.2)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{size}x{size}", "-r", str(fps), "-i", "-",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    was_talking = False
    for i in range(int(seconds * fps)):
        t = i / fps
        talking = talk.talking(t)
        if was_talking and not talking and motion.rng.random() < 0.6:
            motion.play("nod")  # a nod at the end of most sentences
        was_talking = talking
        f = rig.render(motion.step(1 / fps, talking=talking, mouth=talk(t)))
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
