"""Split the avatar into rig layers for hair sway and eye gaze.

Follows the layer plan of the nano-banana-live2d skill (back/long hair, body with
the hidden parts completed, forehead under the bangs, eye whites, irises) but every
layer is made with edit-cut instead of transparent extraction, since Gemini on the
web returns no alpha: an edit removes one part and paints what is underneath, and
the difference with the master gives the part itself.

    make_rig_layers.py <master.png> <edit_dir> <out_dir>

Inputs in edit_dir (Gemini edits, see PROMPTS.md):
  hair_removed_edit.png   full canvas, long hair below the chin removed
  bangs_removed_edit.png  head crop, bangs removed, forehead painted
  eyes_empty_edit.png     head crop, irises removed, empty white eyes
  layer_eyes_closed.png, layer_mouth_half.png, layer_mouth_open.png (edit_cut.py)

Writes to out_dir (RGBA, master size, pixel-registered):
  body.png      master, with the edit painted in wherever the long hair was
  hair.png      the long hair alone (sways)
  forehead.png  forehead skin under the bangs
  bangs.png     the bangs alone (sway a little)
  eye_white.png empty eyes, solid inside the eye ellipses
  iris.png      the irises alone (move for gaze)
  sclera.png    L mask the irises are clipped to
  eyes_closed.png, mouth_half.png, mouth_open.png  copied from the edit-cut layers
  expr_<name>_upper.png, expr_<name>_mouth.png    expressions, from `edit_cut.py expr`
"""

import shutil
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).parent))
from edit_cut import FACE_BOX, REGIONS, aligned_crop  # noqa: E402
from make_frames import chroma_key  # noqa: E402

THRESH_LO, THRESH_HI = 14, 40
# Where the long hair can be (master px); keeps the Gemini watermark and the mask out.
HAIR_BOX = (240, 250, 860, 820)
# Where the bangs can be.
BANGS_BOX = (380, 215, 650, 335)


def diff_alpha(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    d = np.abs(a.astype(np.float32) - b.astype(np.float32)).mean(axis=2)
    return np.clip((d - THRESH_LO) / (THRESH_HI - THRESH_LO), 0, 1)


def hairness(rgb: np.ndarray, max_lum: float) -> np.ndarray:
    """Soft weight for hair-coloured pixels: dark and unsaturated. Keeps the brown
    vest and the skin that show between the strands out of the hair layers (the
    edit repaints them a little differently, so they show up in the difference)."""
    mx, mn = rgb.max(axis=2), rgb.min(axis=2)
    lum = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    return np.clip((max_lum - lum) / 40, 0, 1) * np.clip((45 - (mx - mn)) / 15, 0, 1)
    # Callers grow this by a pixel so the anti-aliased strand edges stay in the layer.


def box_mask(size, box) -> np.ndarray:
    m = np.zeros(size[::-1], dtype=np.float32)
    x0, y0, x1, y1 = box
    m[y0:y1, x0:x1] = 1
    return m


def to_l(a: np.ndarray) -> Image.Image:
    return Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))


def from_l(img: Image.Image) -> np.ndarray:
    return np.asarray(img, dtype=np.float32) / 255.0


def grow(a: np.ndarray, px: int, blur: float) -> np.ndarray:
    img = to_l(a).filter(ImageFilter.MaxFilter(px * 2 + 1))
    return from_l(img.filter(ImageFilter.GaussianBlur(blur)) if blur else img)


def rgba(rgb: np.ndarray, alpha: np.ndarray) -> Image.Image:
    out = np.dstack([rgb.astype(np.uint8), (np.clip(alpha, 0, 1) * 255).astype(np.uint8)])
    return Image.fromarray(out, "RGBA")


def main() -> None:
    master_img = Image.open(sys.argv[1])
    edits, out = Path(sys.argv[2]), Path(sys.argv[3])
    out.mkdir(parents=True, exist_ok=True)

    keyed = np.asarray(chroma_key(master_img), dtype=np.float32)
    m_rgb, m_a = keyed[..., :3], keyed[..., 3] / 255.0
    master = np.asarray(master_img.convert("RGB"), dtype=np.float32)
    size = master_img.size

    # --- Long hair / body -------------------------------------------------------
    hair_edit_img = Image.open(edits / "hair_removed_edit.png")
    hair_edit = np.asarray(hair_edit_img.convert("RGB"), dtype=np.float32)
    hair = diff_alpha(master, hair_edit) * box_mask(size, HAIR_BOX)
    hair = from_l(to_l(hair).filter(ImageFilter.MedianFilter(3)))  # drop speckles
    hair = grow(hair, 1, 0.8) * grow(hairness(m_rgb, 150), 1, 0.6)
    # Body: the edit (keyed) wherever the hair may uncover something, master elsewhere.
    reveal = grow(hair, 6, 2.0)
    e_keyed = np.asarray(chroma_key(hair_edit_img), dtype=np.float32)
    # Mix premultiplied: keyed-out pixels keep their green RGB, which would
    # otherwise leak into the half-transparent edge.
    e_a = e_keyed[..., 3] / 255.0
    r = reveal[..., None]
    body_p = m_rgb * m_a[..., None] * (1 - r) + e_keyed[..., :3] * e_a[..., None] * r
    body_a = m_a * (1 - reveal) + e_a * reveal
    body_rgb = body_p / np.maximum(body_a, 1e-6)[..., None]
    rgba(body_rgb, body_a).save(out / "body.png")
    rgba(m_rgb, m_a * hair).save(out / "hair.png")

    # --- Bangs / forehead (head crop) --------------------------------------------
    x0, y0, x1, y1 = FACE_BOX

    def paste_crop(crop: np.ndarray) -> np.ndarray:
        full = master.copy()
        full[y0:y1, x0:x1] = crop
        return full

    bangs_edit = paste_crop(np.asarray(
        aligned_crop(master_img, Image.open(edits / "bangs_removed_edit.png")), dtype=np.float32))
    bangs = diff_alpha(master, bangs_edit) * box_mask(size, BANGS_BOX)
    bangs = grow(from_l(to_l(bangs).filter(ImageFilter.MedianFilter(3))), 1, 0.8)
    forehead = grow(bangs, 5, 1.5) * box_mask(size, BANGS_BOX)
    bangs = bangs * grow(hairness(master, 130), 1, 0.6)
    rgba(bangs_edit, forehead).save(out / "forehead.png")
    rgba(m_rgb, bangs).save(out / "bangs.png")

    # --- Eyes (head crop) ------------------------------------------------------
    empty = paste_crop(np.asarray(
        aligned_crop(master_img, Image.open(edits / "eyes_empty_edit.png")), dtype=np.float32))
    ell = Image.new("L", size, 0)
    d = ImageDraw.Draw(ell)
    for box in REGIONS["eyes"]:
        d.ellipse(box, fill=255)
    ell_soft = from_l(ell.filter(ImageFilter.GaussianBlur(2)))
    ell_hard = from_l(ell)
    rgba(empty, ell_soft).save(out / "eye_white.png")

    iris = diff_alpha(master, empty) * ell_hard
    iris = grow(from_l(to_l(iris).filter(ImageFilter.MedianFilter(3))), 1, 0.6)
    rgba(master, iris).save(out / "iris.png")

    # Sclera: the bright, unsaturated eye interior in the empty edit, plus where the
    # iris was; shrunk a little so a moved iris never covers the lid line.
    mx, mn = empty.max(axis=2), empty.min(axis=2)
    white = ((mx > 175) & (mx - mn < 45)).astype(np.float32)
    sclera = np.maximum(white, iris) * ell_hard
    sclera_img = to_l(sclera).filter(ImageFilter.MedianFilter(3)).filter(ImageFilter.MinFilter(3))
    sclera_img.filter(ImageFilter.GaussianBlur(0.7)).save(out / "sclera.png")

    for name in ("eyes_closed", "mouth_half", "mouth_open"):
        shutil.copy(edits / f"layer_{name}.png", out / f"{name}.png")
    # expressions (edit_cut.py expr): eyes + brows, and the mouth
    for layer in sorted(edits.glob("layer_expr_*.png")):
        shutil.copy(layer, out / layer.name.removeprefix("layer_"))
    print("rig layers written to", out)


if __name__ == "__main__":
    main()
