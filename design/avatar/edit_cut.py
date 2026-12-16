"""Edit-cut face states, adapted from the nano-banana-live2d skill.

The skill (EvoLinkAI/Awesome-Nano-Banana-3-usecases-library, skills/nano-banana-live2d)
does not ask the model to draw a closed eye or an open mouth on its own: it asks
for an edit of the *whole* image that changes only the eyes or the mouth, then
cuts the patch out by comparing with the master. Face edits run on a zoomed head
crop (`faceBox`) and are scaled back to known coordinates.

Here the edits are made by hand in Gemini (no EvoLink API):

  crop  master.png out_dir         -> out_dir/head_crop.png (upload this to Gemini)
  expr  master.png edited.png out_dir name
        -> out_dir/layer_expr_<name>_upper.png (eyes + brows) and
           out_dir/layer_expr_<name>_mouth.png: an expression edit split in two, so
           the mouth can give way to lip sync while the eyes keep the expression.
  cut   master.png edited.png out.png --region eyes|mouth
        -> RGBA patch at master size, transparent everywhere but the changed
           pixels inside the region ellipse; composite it over the master.
        --squash 0.5 (mouth) derives a half-open mouth from the open edit.
"""

from __future__ import annotations

import argparse
import sys

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

# Head crop in master (1024x1024) pixels, 3:4, framing glasses-to-chin with margin.
FACE_BOX = (362, 200, 662, 600)
CROP_SCALE = 5  # 300x400 -> 1500x2000, close to the skill's 2K crop

# Ellipses (master pixels) around each feature; the patch is limited to these.
REGIONS = {
    # One per eye, kept inside the lenses so the glasses frame (which the edit
    # redraws slightly off) is never part of the patch.
    "eyes": [(424, 315, 486, 366), (535, 307, 601, 356)],
    "mouth": [(476, 396, 558, 456)],
    # Eyebrows, between the bangs and the top of the glasses (measured from the four
    # expression edits). Cut by change, not solid, so the glasses frame stays the master's.
    "brows": [(420, 282, 490, 316), (512, 272, 604, 314)],
}
# Solid regions copy the edit whole inside the ellipse instead of only the
# changed pixels: a thresholded cut left bits of the open eye's upper lash
# and the tip of the old smile next to the narrower open mouth.
SOLID = {"eyes", "mouth"}
# Mean RGB change (0-255) below this is treated as noise / re-encoding drift.
THRESH_LO, THRESH_HI = 14, 40


def crop(master: Image.Image) -> Image.Image:
    x0, y0, x1, y1 = FACE_BOX
    head = master.convert("RGB").crop(FACE_BOX)
    return head.resize(((x1 - x0) * CROP_SCALE, (y1 - y0) * CROP_SCALE), Image.LANCZOS)


def register(edited: Image.Image, ref: Image.Image, search: int = 6) -> Image.Image:
    """Resize the edited crop to the reference crop, then find the small shift
    that best lines it up (the model may nudge the framing by a few pixels)."""
    edited = edited.convert("RGB").resize(ref.size, Image.LANCZOS)
    a = np.asarray(ref, dtype=np.float32)
    b = np.asarray(edited, dtype=np.float32)
    best, best_d = (0, 0), None
    m = search
    core = a[m:-m, m:-m]
    for dy in range(-search, search + 1):
        for dx in range(-search, search + 1):
            win = b[m + dy:b.shape[0] - m + dy, m + dx:b.shape[1] - m + dx]
            d = float(np.mean(np.abs(core - win)))
            if best_d is None or d < best_d:
                best, best_d = (dx, dy), d
    dx, dy = best
    shifted = ImageChops.offset(edited, -dx, -dy)
    print(f"registration shift dx={dx} dy={dy} mean diff={best_d:.2f}", file=sys.stderr)
    return shifted


# Rows (master pixels) of the open mouth in the "ah" edit: the opening runs from
# OPEN_TOP to OPEN_BOTTOM, and the skin below it down to SQUASH_END is stretched
# to fill in, so the chin and jaw stay where they are.
OPEN_TOP, OPEN_BOTTOM, SQUASH_END = 410, 437, 452


def squash(crop_img: Image.Image, factor: float) -> Image.Image:
    """Derive a less-open mouth from the open one: shrink the opening vertically
    by `factor`, keeping the upper lip fixed and stretching the skin below."""
    _, y0, _, _ = FACE_BOX
    top, bot, end = OPEN_TOP - y0, OPEN_BOTTOM - y0, SQUASH_END - y0
    a = np.asarray(crop_img, dtype=np.float32)
    out = a.copy()
    mid = top + (bot - top) * factor
    for y in range(top, end):
        if y < mid:
            src = top + (y - top) / factor
        else:
            src = bot + (y - mid) * (end - bot) / (end - mid)
        lo = int(np.floor(src)); t = src - lo
        out[y] = a[lo] * (1 - t) + a[min(lo + 1, a.shape[0] - 1)] * t
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


def aligned_crop(master: Image.Image, edited: Image.Image) -> Image.Image:
    """Bring a head-crop edit back to master scale, registered to the master's
    FACE_BOX (the skill pastes face layers back the same way)."""
    ref_crop = master.convert("RGB").crop(FACE_BOX)
    if edited.size == ref_crop.size:
        return edited.convert("RGB")
    big_ref = ref_crop.resize(edited.size, Image.LANCZOS)
    return register(edited, big_ref).resize(ref_crop.size, Image.LANCZOS)


def cut(master: Image.Image, edited: Image.Image, region: str,
        squash_factor: float | None = None) -> Image.Image:
    x0, y0, x1, y1 = FACE_BOX
    ref_crop = master.convert("RGB").crop(FACE_BOX)
    w, h = ref_crop.size
    edited = aligned_crop(master, edited)
    if squash_factor is not None:
        edited = squash(edited, squash_factor)

    a = np.asarray(ref_crop, dtype=np.float32)
    b = np.asarray(edited, dtype=np.float32)
    diff = np.abs(a - b).mean(axis=2)
    alpha = np.clip((diff - THRESH_LO) / (THRESH_HI - THRESH_LO), 0, 1)

    # Limit to the feature ellipses, with a soft edge.
    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    for ex0, ey0, ex1, ey1 in REGIONS[region]:
        draw.ellipse((ex0 - x0, ey0 - y0, ex1 - x0, ey1 - y0), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(3 if region not in SOLID else 2))
    if region in SOLID:
        alpha = np.ones_like(alpha)
    alpha *= np.asarray(mask, dtype=np.float32) / 255.0

    # Close small holes and feather: dilate then blur the matte.
    am = Image.fromarray((alpha * 255).astype(np.uint8))
    am = am.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(1.5))
    am = ImageChops.multiply(am, mask)

    patch = edited.convert("RGBA")
    patch.putalpha(am)
    out = Image.new("RGBA", master.size, (0, 0, 0, 0))
    out.paste(patch, (x0, y0))
    return out


def cut_expression(master: Image.Image, edited: Image.Image) -> tuple[Image.Image, Image.Image]:
    """(upper, mouth) layers of an expression edit: eyes + brows, and the mouth."""
    upper = cut(master, edited, "eyes")
    brows = cut(master, edited, "brows")
    a = np.asarray(upper, dtype=np.float32)
    b = np.asarray(brows, dtype=np.float32)
    # union: brows over eyes (they do not overlap much); keep the larger alpha
    out = np.where(b[..., 3:4] > a[..., 3:4], b, a)
    return Image.fromarray(out.astype(np.uint8)), cut(master, edited, "mouth")


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crop")
    c.add_argument("master")
    c.add_argument("out")
    k = sub.add_parser("cut")
    k.add_argument("master")
    k.add_argument("edited")
    k.add_argument("out")
    k.add_argument("--region", choices=sorted(REGIONS), required=True)
    k.add_argument("--squash", type=float, help="mouth only: shrink the opening by this factor")
    x = sub.add_parser("expr")
    x.add_argument("master")
    x.add_argument("edited")
    x.add_argument("out_dir")
    x.add_argument("name")
    args = p.parse_args()

    master = Image.open(args.master)
    if args.cmd == "crop":
        crop(master).save(args.out)
    elif args.cmd == "expr":
        upper, mouth = cut_expression(master, Image.open(args.edited))
        upper.save(f"{args.out_dir}/layer_expr_{args.name}_upper.png")
        mouth.save(f"{args.out_dir}/layer_expr_{args.name}_mouth.png")
    else:
        cut(master, Image.open(args.edited), args.region, args.squash).save(args.out)


if __name__ == "__main__":
    main()
