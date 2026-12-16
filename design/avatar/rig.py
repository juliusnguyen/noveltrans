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
import random
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
# The motion model and the forward maps live in the app (the VTuber video layout uses
# them); this module keeps the exact per-pixel renderer for previews and checks.
from noveltrans.tts.avatar import (  # noqa: E402,F401
    GAZE_KX, GAZE_KY, H, HAIR_PARTS, MOUTH_LEVELS, OPEN_BOTTOM, OPEN_TOP, SQUASH_END, W,
    Motion, Pose, bbox, body_fwd, depth_map, hair_fwd, invert, over, sample, smoothstep,
    squash_rows,
)


def load(path: Path) -> np.ndarray:
    """Premultiplied float RGBA, so warping never pulls in the keyed-out colour."""
    a = np.asarray(Image.open(path).convert("RGBA"), dtype=np.float32) / 255.0
    a[..., :3] *= a[..., 3:4]
    return a


def inverse_warp(img, fwd, box, iters: int = 4):
    """Render img deformed by the forward map fwd(x, y) -> (X, Y), inside box: the
    inverse at every pixel (the app solves it only on a coarse mesh)."""
    x0, y0, x1, y1 = box
    gy, gx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    sx, sy = invert(fwd, gx, gy, iters)
    out = np.zeros_like(img)
    out[y0:y1, x0:x1] = sample(img, sx, sy)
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
        self.depth = depth_map()
        self.boxes = {n: bbox(L[n][..., 3], 48) for n in ("bangs", "hair_L", "hair_R")}
        # Eye boxes from the sclera mask (x, y, w, h), for gaze and the blink lid line.
        self.eyes = {}
        for side, sl in (("L", slice(0, mid)), ("R", slice(mid, int(W)))):
            ys, xs = np.nonzero(self.sclera[:, sl, 0] > 0.5)
            x0 = xs.min() + sl.start
            self.eyes[side] = (x0, ys.min(), xs.max() + sl.start - x0, ys.max() - ys.min())
        self.eye_box = bbox(L["eye_white"][..., 3], 4)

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

        out = inverse_warp(f, body_fwd(p, self.depth), (0, 0, int(W), int(H)))
        for name, (root, length, gain, depth) in HAIR_PARTS.items():
            out_part = inverse_warp(L[name], hair_fwd(p, name, root, length, gain, depth),
                                    self.boxes[name])
            over(out, out_part)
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
