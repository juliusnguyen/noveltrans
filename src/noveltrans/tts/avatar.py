"""The VTuber avatar: a Live2D-style 2D rig, driven by the narration audio.

Three parts, used by the VTuber video layout (`tts/vtuber.py`):

* **Motion** (`Motion`, `Pose`, the `*_xform` maps): a port of the nano-banana-live2d
  skill's web runtime (EvoLinkAI/Awesome-Nano-Banana-3-usecases-library,
  skills/nano-banana-live2d/assets/viewer/runtime.js). Parameters — head turn `ax`, nod
  `ay`, tilt `az` (degrees), body sway `bx`, twist `bz`, gaze `ebx/eby`, mouth `mOpen` —
  ease towards targets: slow idle sines, random glances, a bob while talking, and the
  runtime's motions (nod, tilt, breeze). The body bends and breathes, the head turns in
  2.5D by a depth map, and the long hair and bangs hang on damped springs.
* **Rendering** (`AvatarRenderer`): the layers in `assets/avatar/` (edit-cuts of one
  master image, see `design/avatar/`) are deformed with Pillow's MESH transform — the
  inverse of the forward maps is solved only at the vertices of a coarse grid, and Pillow
  interpolates inside each cell, like the runtime's WebGL mesh. Eyes (gaze, blink) and
  mouth (8 opening levels) are small patches composited before the warp, and cached.
* **Performance** (`speech_envelope`, `AvatarPerformer`): the audio level per video frame
  opens the mouth and dips the head on stressed syllables; at each pause after speech
  (the end of a sentence) she nods or glances aside, the head following a little; the
  subtitles set her expression (`plan_expressions`: smile, surprised, sad, curious), shown
  with an emote bubble behind her head.

Needs numpy (present whenever TTS is installed); Pillow does the pixel work.
"""

from __future__ import annotations

import json
import math
import random
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from noveltrans.runtime_env import no_console_kwargs

W = H = 1024.0  # the rig's canvas
# Landmarks on the canvas (the runtime's rig.json `landmarks`).
HC = (512.0, 330.0)  # head centre
RX, RY = 130.0, 150.0  # face radii
PV = (512.0, 480.0)  # head pivot (neck)
NECK_Y = 470.0
NECK_TOP = NECK_Y - 450 * 0.06  # runtime: neckY - head.h * 0.06
HEAD_W0, HEAD_W1 = 462.0, 505.0  # body layer: head above, body below, blended between
BACK_HAIR = (300.0, 500.0)  # root y, length
FRONT_HAIR = (228.0, 100.0)
# Open mouth (the "ah" edit): the opening runs OPEN_TOP..OPEN_BOTTOM; the skin below it
# down to SQUASH_END stretches when the mouth is less open.
OPEN_TOP, OPEN_BOTTOM, SQUASH_END = 410, 437, 452
MOUTH_LEVELS = 8
# Tuning (runtime `tuning` and settings, 1 = default).
TURN, BREATH, HAIR_SWING, PHYSICS, WIND = 1.0, 1.0, 1.0, 1.0, 0.0
# The irises are large for the eye, so gaze travel is scaled down from the runtime's
# 0.2 / 0.22 of the eye box.
GAZE_KX, GAZE_KY = 0.12, 0.10

MOUTH_GATE_POSE = 0.08  # below this mouth target she is not talking (expression mouth shows)
RATE = {"ax": 7, "ay": 7, "az": 6, "bx": 4, "bz": 4, "ebx": 16, "eby": 16, "mOpen": 24}
# Every swinging part has its own spring: runtime SPRING_K, varied per part.
SPRINGS = {"hair_L": (30, 4.2, 0.91, 0.0), "hair_R": (30, 4.2, 1.07, 2.1),
           "bangs": (46, 5.5, 1.0, 4.3)}  # k, c, stiffness factor, phase

LAYERS = ["body", "forehead", "eye_white", "iris", "eyes_closed", "mouth_open", "bangs", "hair"]
# Expressions: edit-cuts of the same master (design/avatar/edit_cut.py expr), each in two
# parts so the mouth can give way to lip sync while the eyes and brows keep the mood.
EXPRESSIONS = ("smile", "surprised", "sad", "curious")
LAYERS += [f"expr_{e}_{part}" for e in EXPRESSIONS for part in ("upper", "mouth")]
EXPR_RATE = 8.0  # how fast an expression fades in/out (per second, like RATE)
# A little body language with each expression, added to the head targets.
EXPR_POSE = {
    "smile": {"az": -4.0, "ay": 0.05},
    "surprised": {"ay": 0.18, "ax": 0.0},
    "sad": {"ay": -0.2, "az": 3.0},
    "curious": {"az": 9.0, "ax": 0.1},
}


def smoothstep(e0: float, e1: float, x):
    u = np.clip((x - e0) / (e1 - e0), 0, 1)
    return u * u * (3 - 2 * u)


# ------------------------------------------------------------------ motion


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
    expr: str = ""  # the expression showing ("" = neutral)
    expr_w: float = 0.0  # its weight 0..1 (eyes and brows)
    expr_mouth: float = 0.0  # its mouth's weight 0..1 (only while not talking)
    expr_age: float = 0.0  # seconds since it started (the emote bubble pops in)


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


# The runtime's MOTIONS (hop needs a body bounce and is left out): seconds, apply.
MOTIONS = {"nod": (1.5, _nod), "tilt": (2.4, _tilt), "breeze": (5.5, _breeze)}


class Motion:
    """The runtime's idle targets, motions, easing, blinking and springs."""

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
        # expressions: the one showing, the one asked for, and until when
        self.expr, self.expr_w, self.expr_mouth, self.expr_t0 = "", 0.0, 0.0, 0.0
        self.want, self.want_until = "", -1.0

    def express(self, name: str, seconds: float) -> None:
        """Show expression `name` (one of EXPRESSIONS) for `seconds`, fading in and out.
        A different one already showing fades out first."""
        self.want, self.want_until = name, self.t + seconds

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

        # expression: fade towards the one asked for (swap only once the old one is gone)
        want = self.want if t < self.want_until else ""
        if want and self.expr != want and self.expr_w < 0.05:
            self.expr, self.expr_t0 = want, t
        target = 1.0 if want and self.expr == want else 0.0
        self.expr_w += (target - self.expr_w) * (1 - math.exp(-dt * EXPR_RATE))
        closed = 1.0 if mouth < MOUTH_GATE_POSE else 0.0
        self.expr_mouth += (target * closed - self.expr_mouth) * (1 - math.exp(-dt * 20))
        if self.expr_w < 0.01 and target == 0.0:
            self.expr = ""
        for k, v in EXPR_POSE.get(self.expr, {}).items():
            TG[k] += v * self.expr_w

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
        if b["t"] < 0 and t > b["next"] and self.expr_w < 0.3:  # no blinking mid-expression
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
                    expr=self.expr, expr_w=self.expr_w, expr_mouth=self.expr_mouth,
                    expr_age=t - self.expr_t0 if self.expr else 0.0,
                    **{k: P[k] for k in RATE})


# ------------------------------------------------------------------ forward maps (canvas px)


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


def depth_map() -> np.ndarray:
    """Per-pixel depth for the body layer and the face patches, standing in for the
    runtime's per-part DEPTH table; blurred so the face stretches smoothly."""
    img = Image.new("L", (int(W), int(H)), 0)
    d = ImageDraw.Draw(img)
    d.rectangle((330, 40, 615, 290), fill=int(0.25 * 255))  # wolf mask (accessory_head)
    d.ellipse((505 - 22, 385 - 26, 505 + 22, 385 + 26), fill=int(0.45 * 255))  # nose
    d.ellipse((512 - 42, 425 - 34, 512 + 42, 425 + 34), fill=int(0.5 * 255))  # mouth
    d.ellipse((512 - 114, 343 - 54, 512 + 114, 343 + 54), fill=int(0.55 * 255))  # eyes + glasses
    img = img.filter(ImageFilter.GaussianBlur(10))
    return np.asarray(img, dtype=np.float32) / 255.0


def body_fwd(p: Pose, depth: np.ndarray):
    """The body layer's forward map: the head above the chin, the body below the neck."""
    def fwd(x, y):
        xi = np.clip(x, 0, W - 1).astype(np.int32)
        yi = np.clip(y, 0, H - 1).astype(np.int32)
        hx, hy = head_xform(x, y, depth[yi, xi], p)
        bx, by = body_xform(x, y, p)
        wh = 1 - smoothstep(HEAD_W0, HEAD_W1, y)
        return bx + (hx - bx) * wh, by + (hy - by) * wh
    return fwd


def hair_fwd(p: Pose, name: str, root: float, length: float, gain: float, depth: float):
    """A hanging hair part's forward map: spring swing, then the head's transform."""
    ph = SPRINGS[name][3]

    def fwd(x, y):
        x, y = hair_swing(x, y, root, length, gain, p.swing[name], p.hair_y, p.t, p.wind, ph)
        return head_xform(x, y, depth, p, hang=True)
    return fwd


# hair part -> (root y, length, gain, depth)
HAIR_PARTS = {"bangs": (*FRONT_HAIR, 1.0, 0.35),
              "hair_L": (*BACK_HAIR, 0.8, -0.5), "hair_R": (*BACK_HAIR, 0.8, -0.5)}


def invert(fwd, gx: np.ndarray, gy: np.ndarray, iters: int = 4):
    """Source points whose forward image is (gx, gy): fixed-point iteration, fine for
    the small, smooth displacements here."""
    sx, sy = gx.copy(), gy.copy()
    for _ in range(iters):
        fx, fy = fwd(sx, sy)
        sx += gx - fx
        sy += gy - fy
    return sx, sy


# ------------------------------------------------------------------ layers


def premul(a: np.ndarray) -> np.ndarray:
    a = a.astype(np.float32) / 255.0
    a[..., :3] *= a[..., 3:4]
    return a


def over(dst: np.ndarray, src: np.ndarray, k: float = 1.0) -> None:
    """In-place premultiplied src-over, with an extra opacity k."""
    if k <= 0:
        return
    s = src * k if k < 1 else src
    dst *= 1 - s[..., 3:4]
    dst += s


def sample(img: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinear sample of a premultiplied RGBA array; outside is transparent."""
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


def bbox(alpha: np.ndarray, margin: int) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(alpha > 0.01)
    return (max(0, int(xs.min()) - margin), max(0, int(ys.min()) - margin),
            min(int(W), int(xs.max()) + margin), min(int(H), int(ys.max()) + margin))


def asset_dir() -> Path:
    return Path(str(resources.files("noveltrans.tts") / "assets" / "avatar"))


def load_layers(directory: Path | None = None) -> dict[str, np.ndarray]:
    """The rig layers as full-canvas premultiplied float RGBA, plus `sclera` (0..1 mask).

    Reads the packed assets (crops + `layers.json`, see `design/avatar/pack_avatar.py`),
    or a directory of full-canvas PNGs (`design/avatar/rig/`) when it has no manifest.
    """
    d = Path(directory) if directory else asset_dir()
    manifest = d / "layers.json"
    offsets = (json.loads(manifest.read_text(encoding="utf-8"))["layers"]
               if manifest.is_file() else {})
    out = {}
    for name in LAYERS + ["sclera"]:
        img = Image.open(d / f"{name}.png")
        img = img.convert("L") if name == "sclera" else img.convert("RGBA")
        x, y = offsets.get(name, (0, 0))
        canvas = Image.new(img.mode, (int(W), int(H)), 0)
        canvas.paste(img, (x, y))
        a = np.asarray(canvas)
        out[name] = (a.astype(np.float32)[..., None] / 255.0 if name == "sclera" else premul(a))
    return out


def to_image(a: np.ndarray) -> Image.Image:
    """Premultiplied float RGBA -> straight-alpha PIL RGBA."""
    a = np.clip(a, 0, 1)
    rgb = np.where(a[..., 3:4] > 1e-4, a[..., :3] / np.maximum(a[..., 3:4], 1e-4), 0)
    return Image.fromarray((np.concatenate([rgb, a[..., 3:4]], -1) * 255 + 0.5).astype(np.uint8))


# ------------------------------------------------------------------ emote bubbles

BUBBLE_SIZE = 190  # canvas px
BUBBLE_AT = (840.0, 140.0)  # bubble centre on the canvas: above-right of the head
_BUBBLE_SYMBOL = {  # expression -> (symbol, colour)
    "smile": ("heart", (255, 92, 138)),
    "surprised": ("!", (255, 120, 40)),
    "sad": ("drop", (70, 150, 255)),
    "curious": ("?", (150, 100, 240)),
}


def _faded(img: Image.Image, k: float) -> Image.Image:
    """`img` with its alpha multiplied by k."""
    if k >= 0.999:
        return img
    out = img.copy()
    out.putalpha(img.getchannel("A").point(lambda v: int(v * k)))
    return out


def emote_bubble(expr: str, size: int) -> Image.Image:
    """A round speech bubble with a tail towards the head (down-left) and the
    expression's symbol: a heart, "!", a tear drop or "?". Drawn 4x and scaled down."""
    k = 4
    n = max(8, size) * k
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    r = n * 0.40
    cx, cy = n * 0.54, n * 0.44
    edge = (60, 50, 80, 255)
    ow = max(2, round(n * 0.025))
    tail = [(cx - r * 0.55, cy + r * 0.62), (n * 0.08, n * 0.95), (cx - r * 0.05, cy + r * 0.82)]
    # soft shadow
    sh = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse((cx - r, cy - r + n * 0.03, cx + r, cy + r + n * 0.03),
                               fill=(0, 0, 0, 70))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(n * 0.02)))
    d.polygon(tail, fill=edge)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=edge)
    inner = [(x + (cx - x) * 0.0, y) for x, y in tail]
    d.polygon([(inner[0][0] + ow, inner[0][1] - ow), (inner[1][0] + ow * 1.6, inner[1][1] - ow * 2.2),
               (inner[2][0] - ow * 0.3, inner[2][1] - ow)], fill=(255, 255, 255, 255))
    d.ellipse((cx - r + ow, cy - r + ow, cx + r - ow, cy + r - ow), fill=(255, 255, 255, 255))
    symbol, rgb = _BUBBLE_SYMBOL[expr]
    col = rgb + (255,)
    s = r * 0.55
    if symbol == "heart":
        # the classic heart curve, rounded lobes and a soft point, with a glossy highlight
        k = s / 16.5
        pts = []
        for i in range(240):
            a = 2 * math.pi * i / 240
            x = 16 * math.sin(a) ** 3
            y = 13 * math.cos(a) - 5 * math.cos(2 * a) - 2 * math.cos(3 * a) - math.cos(4 * a)
            pts.append((cx + x * k, cy + s * 0.12 - y * k))
        d.polygon(pts, fill=col)
        gloss = tuple(round(c + (255 - c) * 0.55) for c in rgb) + (255,)
        d.ellipse((cx - s * 0.62, cy - s * 0.40, cx - s * 0.34, cy - s * 0.17), fill=gloss)
    elif symbol == "drop":
        d.ellipse((cx - s * 0.62, cy - s * 0.05, cx + s * 0.62, cy + s * 1.0), fill=col)
        d.polygon([(cx - s * 0.58, cy + s * 0.3), (cx, cy - s * 0.95), (cx + s * 0.58, cy + s * 0.3)],
                  fill=col)
        d.ellipse((cx - s * 0.32, cy + s * 0.32, cx - s * 0.08, cy + s * 0.62),
                  fill=(255, 255, 255, 200))
    else:
        from PIL import ImageFont

        font_path = Path(str(resources.files("noveltrans.tts") / "assets" / "NotoSans-Regular.ttf"))
        font = ImageFont.truetype(str(font_path), round(s * 2.3))
        d.text((cx, cy + s * 0.05), symbol, font=font, fill=col, anchor="mm",
               stroke_width=round(s * 0.09), stroke_fill=col)
    return img.resize((size, size), Image.LANCZOS)


# ------------------------------------------------------------------ renderer


class AvatarRenderer:
    """Renders a `Pose` to a `size` x `size` straight-alpha RGBA image, fast.

    Everything is prepared once at the output size; per frame it pastes the cached eye
    and mouth patches onto the face, then deforms the body and the three hair parts with
    Pillow's MESH transform over a grid of `cell`-pixel cells. ~20-30 ms a frame at
    1000 px on Apple Silicon.
    """

    def __init__(self, size: int, layers_dir: Path | None = None, cell: int = 16):
        self.size, self.cell = int(size), int(cell)
        self.s = self.size / W
        L = load_layers(layers_dir)
        self.L = L
        self.depth = depth_map()
        mid = int(W) // 2
        # long hair split in left and right parts, each on its own spring
        for side, sl in (("L", np.s_[:, :mid]), ("R", np.s_[:, mid:])):
            part = np.zeros_like(L["hair"])
            part[sl] = L["hair"][sl]
            L["hair_" + side] = part
        # eye boxes from the sclera (x, y, w, h), for the gaze and the blink lid line
        self.eyes = {}
        for side, sl in (("L", slice(0, mid)), ("R", slice(mid, int(W)))):
            ys, xs = np.nonzero(L["sclera"][:, sl, 0] > 0.5)
            x0 = int(xs.min()) + sl.start
            self.eyes[side] = (x0, int(ys.min()), int(xs.max()) + sl.start - x0,
                               int(ys.max() - ys.min()))
        ex0, ey0, ex1, ey1 = bbox(L["eye_white"][..., 3], 4)
        cx0, cy0, cx1, cy1 = bbox(L["eyes_closed"][..., 3], 2)
        self.eye_box = (min(ex0, cx0), min(ey0, cy0), max(ex1, cx1), max(ey1, cy1))
        self._eye_cache: dict[tuple, tuple[Image.Image, tuple[int, int]]] = {}

        base = L["body"].copy()
        over(base, L["forehead"])
        self.base = self._scaled(base)
        mouth_box = bbox(L["mouth_open"][..., 3], 4)
        self.mouths = [
            self._patch(squash_rows(L["mouth_open"], OPEN_TOP, OPEN_BOTTOM, SQUASH_END, f),
                        mouth_box)
            for f in np.linspace(0.15, 1.0, MOUTH_LEVELS)
        ]
        # hair parts at the output size (premultiplied mode, so filtering never pulls in
        # the colour of transparent pixels) and the output boxes they may move within
        self.hair = {}
        for name in HAIR_PARTS:
            src = L["bangs"] if name == "bangs" else L[name]
            box = tuple(int(round(v * self.s)) for v in bbox(src[..., 3], 48))
            self.hair[name] = (self._scaled(src).convert("RGBa"), box)
        self.full_box = (0, 0, self.size, self.size)
        self._grids: dict[tuple, tuple] = {}
        # expressions: (upper patch, mouth patch) per name, at the output size
        self.expr = {}
        for e in EXPRESSIONS:
            parts = []
            for part in ("upper", "mouth"):
                a = L[f"expr_{e}_{part}"]
                parts.append(self._patch(a, bbox(a[..., 3], 2)))
            self.expr[e] = tuple(parts)
        self.bubbles = {e: emote_bubble(e, round(BUBBLE_SIZE * self.s)) for e in EXPRESSIONS}

    # -- preparation

    def _scaled(self, a: np.ndarray) -> Image.Image:
        return to_image(a).convert("RGBa").resize(
            (self.size, self.size), Image.LANCZOS).convert("RGBA")

    def _patch(self, a: np.ndarray, box) -> tuple[Image.Image, tuple[int, int]]:
        """The part of canvas array `a` inside `box`, at the output size, and where it goes."""
        s = self.s
        x0, y0 = int(math.floor(box[0] * s)), int(math.floor(box[1] * s))
        x1, y1 = int(math.ceil(box[2] * s)), int(math.ceil(box[3] * s))
        # canvas box matching the output pixels exactly, plus 2 px of context
        cx0, cy0 = max(0, int(x0 / s) - 2), max(0, int(y0 / s) - 2)
        cx1, cy1 = min(int(W), int(math.ceil(x1 / s)) + 2), min(int(H), int(math.ceil(y1 / s)) + 2)
        img = to_image(a[cy0:cy1, cx0:cx1]).convert("RGBa")
        img = img.resize((x1 - x0, y1 - y0), Image.LANCZOS,
                         box=(x0 / s - cx0, y0 / s - cy0, x1 / s - cx0, y1 / s - cy0))
        return img.convert("RGBA"), (x0, y0)

    # -- per frame

    def _eyes(self, p: Pose) -> tuple[Image.Image, tuple[int, int]]:
        """The eyes: closed eyes under the open ones during a blink; the open ones with
        the irises moved for the gaze and squashed towards the lid (cached)."""
        op = min(max(p.eye_open, 0.0), 1.0)
        opq = 1.0 if op >= 0.999 else round(op * 12) / 12
        gaze = {side: (int(round(p.ebx * w * GAZE_KX)), int(round(-p.eby * h * GAZE_KY)))
                for side, (_x, _y, w, h) in self.eyes.items()}
        key = (gaze["L"], gaze["R"], opq)
        hit = self._eye_cache.get(key)
        if hit is not None:
            return hit
        L, mid = self.L, int(W) // 2
        x0, y0, x1, y1 = self.eye_box
        e = L["eye_white"][y0:y1, x0:x1].copy()
        iris = np.zeros_like(e)
        for side, (gx, gy) in gaze.items():
            part = np.zeros_like(L["iris"])
            sl = np.s_[:, : mid + 4] if side == "L" else np.s_[:, mid - 4:]
            part[sl] = L["iris"][sl]
            iris += np.roll(part, (gy, gx), axis=(0, 1))[y0:y1, x0:x1]
        over(e, iris * L["sclera"][y0:y1, x0:x1])
        out = np.zeros_like(e)
        if opq < 1:
            # blinkXform: squash towards the lid line, 62% down each eye
            f = 0.06 + 0.94 * opq
            gy_, gx_ = np.mgrid[y0:y1, x0:x1].astype(np.float32)
            lid = np.where(gx_ < mid, self.eyes["L"][1] + self.eyes["L"][3] * 0.62,
                           self.eyes["R"][1] + self.eyes["R"][3] * 0.62)
            e = sample(e, gx_ - x0, lid + (gy_ - lid) / f - y0)
            over(out, L["eyes_closed"][y0:y1, x0:x1])
        over(out, e, float(smoothstep(0.06, 0.18, opq)))
        canvas = np.zeros((int(H), int(W), 4), np.float32)
        canvas[y0:y1, x0:x1] = out
        patch = self._patch(canvas, self.eye_box)
        if len(self._eye_cache) > 512:
            self._eye_cache.clear()
        self._eye_cache[key] = patch
        return patch

    def _grid(self, box) -> tuple:
        """Vertices (canvas px) of the cell grid over an output box, and its cell boxes."""
        hit = self._grids.get(box)
        if hit is None:
            x0, y0, x1, y1 = box
            xs = np.minimum(np.arange(x0, x1 + self.cell, self.cell), x1).astype(np.float32)
            ys = np.minimum(np.arange(y0, y1 + self.cell, self.cell), y1).astype(np.float32)
            xs, ys = np.unique(xs), np.unique(ys)
            gx, gy = np.meshgrid(xs / self.s, ys / self.s)
            ix, iy = (xs - x0).astype(int), (ys - y0).astype(int)
            boxes = [(int(ix[i]), int(iy[j]), int(ix[i + 1]), int(iy[j + 1]))
                     for j in range(len(iy) - 1) for i in range(len(ix) - 1)]
            hit = self._grids[box] = (gx, gy, boxes)
        return hit

    def _mesh(self, fwd, box) -> list:
        gx, gy, boxes = self._grid(box)
        sx, sy = invert(fwd, gx, gy)
        sx, sy = sx * self.s, sy * self.s
        quads = np.stack([sx[:-1, :-1], sy[:-1, :-1], sx[1:, :-1], sy[1:, :-1],
                          sx[1:, 1:], sy[1:, 1:], sx[:-1, 1:], sy[:-1, 1:]], -1)
        return list(zip(boxes, quads.reshape(-1, 8).tolist()))

    def render(self, p: Pose) -> Image.Image:
        face = self.base.copy()
        eyes, at = self._eyes(p)
        face.alpha_composite(eyes, at)
        if p.expr in self.expr:
            (upper, uat), (emouth, mat) = self.expr[p.expr]
            if p.expr_w > 0.01:
                face.alpha_composite(_faded(upper, p.expr_w), uat)
            if p.expr_mouth > 0.01:
                face.alpha_composite(_faded(emouth, p.expr_mouth), mat)
        mo = min(max(p.mOpen, 0.0), 1.0)
        # Mouth: the nearest opening level. A cross-fade from the closed mouth would show
        # the smile line through the opening, so it snaps to the thinnest level instead.
        if mo >= 0.08:
            i = int(round((mo - 0.15) / 0.85 * (MOUTH_LEVELS - 1)))
            mouth, at = self.mouths[min(max(i, 0), MOUTH_LEVELS - 1)]
            face.alpha_composite(mouth, at)
        out = face.convert("RGBa").transform(
            (self.size, self.size), Image.MESH, self._mesh(body_fwd(p, self.depth), self.full_box),
            Image.BILINEAR).convert("RGBA")
        for name, (src, box) in self.hair.items():
            mesh = self._mesh(hair_fwd(p, name, *HAIR_PARTS[name]), box)
            part = src.transform((box[2] - box[0], box[3] - box[1]), Image.MESH, mesh,
                                 Image.BILINEAR)
            out.alpha_composite(part.convert("RGBA"), (box[0], box[1]))
        if p.expr in self.bubbles and p.expr_w > 0.02:
            out = self._behind(out, p)
        return out

    def _behind(self, figure: Image.Image, p: Pose) -> Image.Image:
        """The expression's emote bubble beside the head, behind the avatar: it pops in
        (overshooting a little), bobs gently, and fades out with the expression."""
        u = min(p.expr_age / 0.3, 1.0)
        pop = 1 + 0.25 * math.sin(u * math.pi) if u < 1 else 1.0  # ease out with overshoot
        scale = (0.4 + 0.6 * u) * pop
        img = self.bubbles[p.expr]
        side = max(2, round(img.width * scale))
        b = img.resize((side, side), Image.BILINEAR) if side != img.width else img
        b = _faded(b, min(1.0, p.expr_w * 1.2))
        cx = BUBBLE_AT[0] * self.s + p.ax * 14 * self.s
        cy = (BUBBLE_AT[1] + 6 * math.sin(p.t * 2.6)) * self.s - p.ay * 10 * self.s
        canvas = Image.new("RGBA", figure.size, (0, 0, 0, 0))
        canvas.alpha_composite(b, (round(cx - side / 2), round(cy - side / 2)))
        canvas.alpha_composite(figure)
        return canvas


# ------------------------------------------------------------------ audio-driven performance

ENVELOPE_HOP = 400  # audio samples per video frame when decoding for the envelope
MOUTH_GATE = 0.08  # level (of the loud speech level) below which the mouth stays closed


def speech_envelope(audio: Path, fps: float, cancelled: Callable[[], bool] | None = None,
                    ) -> np.ndarray:
    """Loudness per video frame, ~0..1 (1 = loud speech), of an audio file.

    ffmpeg decodes it to mono PCM at `fps * ENVELOPE_HOP` Hz, streamed in chunks so a
    12-hour track never sits in memory; each frame's level is the RMS over two frames
    of audio, divided by the 95th percentile of the speech level.
    """
    rate = int(round(fps * ENVELOPE_HOP))
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-ac", "1", "-ar", str(rate),
         "-f", "s16le", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **no_console_kwargs())
    hop_bytes = ENVELOPE_HOP * 2
    chunk = hop_bytes * 2048
    power: list[np.ndarray] = []
    rest = b""
    try:
        while True:
            if cancelled is not None and cancelled():
                proc.kill()
                break
            data = proc.stdout.read(chunk)
            if not data:
                break
            data = rest + data
            n = len(data) // hop_bytes
            rest = data[n * hop_bytes:]
            a = np.frombuffer(data[: n * hop_bytes], dtype="<i2").astype(np.float32) / 32768
            power.append((a.reshape(n, ENVELOPE_HOP) ** 2).mean(1))
    finally:
        proc.stdout.close()
        proc.wait()
    p = np.concatenate(power) if power else np.zeros(0, np.float32)
    if p.size == 0:
        return p
    nxt = np.append(p[1:], p[-1])
    rms = np.sqrt((p + nxt) / 2)
    voiced = rms[rms > 1e-4]
    ref = float(np.percentile(voiced, 95)) if voiced.size else 1.0
    return (rms / max(ref, 1e-6)).astype(np.float32)


# Words that set the mood of a line (lower case; matched as whole words). Checked in this
# order — surprise words, sad words, "?", happy words, then a bare "!" — so a line that is
# both sad and surprised reads as surprised, and "vui quá!" smiles.
EXPRESSION_WORDS = {
    "surprised": ("bỗng nhiên", "đột nhiên", "bất ngờ", "trời ơi", "trời đất", "chẳng lẽ",
                  "kinh ngạc", "sững sờ", "giật mình", "không thể nào", "thì ra", "hóa ra",
                  "ngạc nhiên", "choáng"),
    "sad": ("buồn", "khóc", "nước mắt", "đau lòng", "đau đớn", "thở dài", "tuyệt vọng",
            "cô đơn", "tiếc nuối", "lo lắng", "lo âu", "sợ hãi", "chết", "thương tâm", "xót xa"),
    "smile": ("haha", "hihi", "hehe", "cười", "vui", "hạnh phúc", "vui vẻ", "mừng rỡ",
              "tuyệt vời", "xin chào", "cảm ơn", "đáng yêu", "hân hoan", "thích thú"),
}
_EXPR_RE = {e: re.compile(r"(?<!\w)(" + "|".join(map(re.escape, words)) + r")(?!\w)")
            for e, words in EXPRESSION_WORDS.items()}


def expression_for(text: str) -> str:
    """The mood of one subtitle line: "surprised", "sad", "smile", "curious" or ""."""
    t = (text or "").lower().replace("buồn ngủ", "")  # sleepy, not sad
    if _EXPR_RE["surprised"].search(t):
        return "surprised"
    if _EXPR_RE["sad"].search(t):
        return "sad"
    if "?" in t:
        return "curious"
    if _EXPR_RE["smile"].search(t):
        return "smile"
    if "!" in t:  # an exclamation with no other mood
        return "surprised"
    return ""


def plan_expressions(cues, seed: int = 11, idle_smile: float = 0.06,
                     repeat_skip: float = 0.5) -> list[tuple[float, float, str]]:
    """(start, seconds, expression) for a part's cues.

    A line with a mood (`expression_for`) shows it from just after it starts until a
    little after it ends, at most 5 s; a question shows curiosity near its end, where the
    "?" is heard. The same mood twice in a row within 10 s is skipped `repeat_skip` of the
    time, so a string of questions does not look mechanical; a line with no mood smiles
    `idle_smile` of the time. When the next line has its own mood, the previous one is
    cut short for it (Motion fades one out before the next fades in)."""
    rng = random.Random(seed)
    out: list[tuple[float, float, str]] = []
    last_end, last_mood = -1e9, ""
    for cue in cues:
        mood = expression_for(cue.text)
        if not mood:
            if rng.random() >= idle_smile:
                continue
            mood = "smile"
        start = max(cue.start, cue.end - 1.4) if mood == "curious" else cue.start + 0.3
        if mood == last_mood and start - last_end < 10 and rng.random() < repeat_skip:
            continue
        if out and start < last_end:  # the previous one overlaps: cut it short
            s0, _d, e0 = out[-1]
            if start - s0 < 1.0:
                continue  # too short to read: keep the previous one instead
            out[-1] = (s0, start - s0, e0)
        seconds = min(5.0, max(1.5, cue.end + 0.7 - start))
        out.append((start, seconds, mood))
        last_end, last_mood = start + seconds, mood
    return out


class AvatarPerformer:
    """Turns a loudness envelope into poses, one per video frame.

    * mouth: the level above `MOUTH_GATE`, eased by `Motion`; `energy` (the level above
      its running average, i.e. a stressed syllable) dips the head a little;
    * talking: speech within the last ~0.2 s — the head bobs while talking;
    * at each pause of at least `MIN_PAUSE` after `MIN_SPEECH` of speech (a sentence
      end), she nods or glances aside for the pause (the head turning with the eyes);
      a long silence (a chapter gap) is always a glance. Events are at least
      `COOLDOWN` apart so a run of short sentences does not turn into constant nodding.
    """

    MIN_PAUSE, MIN_SPEECH, COOLDOWN = 0.28, 0.8, 2.5
    NOD_SHARE, QUIET_SHARE = 0.5, 0.15  # of the sentence ends: nods; ones left alone

    def __init__(self, level: np.ndarray, fps: float, seed: int = 11,
                 expressions: list[tuple[float, float, str]] | None = None):
        self.fps = float(fps)
        # (start, seconds, name) -> frame -> (name, seconds), see `plan_expressions`
        self.expressions = {int(round(s * self.fps)): (e, d) for s, d, e in (expressions or [])}
        self.n = int(level.size)
        self.mouth = (np.clip((level - MOUTH_GATE) / (1 - MOUTH_GATE), 0, 1) ** 0.7
                      ).astype(np.float32)
        avg = np.convolve(level, np.ones(9) / 9, mode="same")
        self.energy = np.clip((level - avg) * 2.5, 0, 1).astype(np.float32)
        voiced = level > MOUTH_GATE
        k = max(1, int(round(0.2 * self.fps)))
        # talking: voiced now or within the last k frames
        csum = np.concatenate([[0], np.cumsum(voiced)])
        idx = np.arange(self.n)
        self.talking = (csum[idx + 1] - csum[np.maximum(0, idx + 1 - k)]) > 0
        self.rng = random.Random(seed)
        self.events = self._events(voiced)
        self.motion = Motion(seed=seed, random_motions=True)

    def _events(self, voiced: np.ndarray) -> dict[int, tuple[str, float]]:
        fps, events, last = self.fps, {}, -1e9
        # runs of equal values: starts, lengths
        edges = np.flatnonzero(np.diff(voiced.astype(np.int8))) + 1
        starts = np.concatenate([[0], edges])
        lengths = np.diff(np.concatenate([starts, [voiced.size]]))
        for j in range(1, len(starts)):
            i, n = int(starts[j]), int(lengths[j])
            if voiced[i] or lengths[j - 1] < self.MIN_SPEECH * fps or n < self.MIN_PAUSE * fps:
                continue
            if (i - last) < self.COOLDOWN * fps:
                continue
            pause = n / fps
            r = self.rng.random()
            if pause < 3 and r < self.QUIET_SHARE:
                continue
            if pause < 3 and r < self.QUIET_SHARE + self.NOD_SHARE:
                events[i] = ("nod", 0.0)
            else:
                events[i] = ("glance", min(pause, 2.5) + 0.35)
            last = i
        return events

    def poses(self) -> Iterator[Pose]:
        m, rng, dt = self.motion, self.rng, 1 / self.fps
        for i in range(self.n):
            ev = self.events.get(i)
            if ev:
                if ev[0] == "nod":
                    m.motion = None  # a sentence-end nod wins over an idle motion
                    m.play("nod")
                else:
                    m.glance(rng.choice([-1, 1]) * rng.uniform(0.5, 0.8),
                             rng.uniform(-0.1, 0.35), ev[1])
            mood = self.expressions.get(i)
            if mood:
                m.express(*mood)
            yield m.step(dt, talking=bool(self.talking[i]), mouth=float(self.mouth[i]),
                         energy=float(self.energy[i]))
