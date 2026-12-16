"""Build the avatar cutout, lip-sync mouth frames and the blink overlay.

The face states come from edit-cut layers (see edit_cut.py, adapted from the
nano-banana-live2d skill): Gemini edits of the head crop, cut against the master
and pasted back at master size.

    make_frames.py <master.png> <layers_dir> <out_dir>

Writes to out_dir:
  avatar_mouth_closed.png / _half.png / _open.png  full keyed frames, eyes open
  avatar_eyes_closed.png                           overlay patch, composite it on
                                                   any mouth frame to blink
"""
import sys
from pathlib import Path

from PIL import Image


def chroma_key(img: Image.Image) -> Image.Image:
    rgb = img.convert("RGB")
    w, h = rgb.size
    src, out = rgb.load(), Image.new("RGBA", (w, h))
    dst = out.load()
    for y in range(h):
        for x in range(w):
            r, g, b = src[x, y]
            m = max(r, b)
            d = g - m
            a = 255 if d <= 40 else 0 if d >= 120 else int(255 * (120 - d) / 80)
            if a and g > m:
                g = m  # remove green spill on the edges
            dst[x, y] = (r, g, b, a)
    return out


def main() -> None:
    src, layers, out = (Path(a) for a in sys.argv[1:4])
    base = chroma_key(Image.open(src))

    def with_layer(name: str) -> Image.Image:
        # The patches sit inside the face, so they never touch the keyed edge.
        return Image.alpha_composite(base, Image.open(layers / f"layer_{name}.png").convert("RGBA"))

    outputs = {
        "avatar_mouth_closed.png": base,
        "avatar_mouth_half.png": with_layer("mouth_half"),
        "avatar_mouth_open.png": with_layer("mouth_open"),
        "avatar_eyes_closed.png": Image.open(layers / "layer_eyes_closed.png").convert("RGBA"),
    }
    for name, img in outputs.items():
        img.save(out / name)
        print("saved", out / name, img.size, img.mode)


if __name__ == "__main__":
    main()
