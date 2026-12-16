"""Build the avatar cutout and lip-sync mouth frames from the green-screen render."""
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

SRC = Path(sys.argv[1])
OUT = Path(sys.argv[2])
SKIN = (249, 220, 190)
# Upper-lip line traced from the render (x, y); the smile rises to the right.
LINE = [(496, 419), (504, 421.5), (512, 421), (520, 420), (528, 419),
        (534, 418), (540, 416), (546, 413), (548, 412)]
ERASE_BOX = (490, 408, 554, 437)
SS = 4  # supersampling factor
REGION = (470, 395, 575, 460)  # area redrawn for each mouth frame


def lip_y(x: float) -> float:
    for (x0, y0), (x1, y1) in zip(LINE, LINE[1:]):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return LINE[0][1] if x < LINE[0][0] else LINE[-1][1]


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


def mouth_frame(base: Image.Image, depth: float) -> Image.Image:
    """Paint an open mouth `depth` px deep over the closed smile."""
    img = base.copy()
    # Erase the closed lip line and lower-lip tint with flat skin, feathered at the edge.
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).ellipse(ERASE_BOX, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(2))
    img.paste(Image.new("RGB", img.size, SKIN), (0, 0), mask)

    x0, y0, x1, y1 = REGION
    layer = Image.new("RGBA", ((x1 - x0) * SS, (y1 - y0) * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    left, right = 498, 546
    n = 40
    top, bottom = [], []
    for i in range(n + 1):
        x = left + (right - left) * i / n
        t = (x - left) / (right - left)
        y = lip_y(x)
        top.append(((x - x0) * SS, (y - y0) * SS))
        # Deeper on the left/centre, following the smile's tilt.
        drop = depth * math.sin(math.pi * t) ** 0.8
        bottom.append(((x - x0) * SS, (y + drop - y0) * SS))
    poly = top + bottom[::-1]
    d.polygon(poly, fill=(118, 46, 52, 255))
    # Tongue: a soft pink ellipse at the bottom, clipped to the mouth shape.
    tongue = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    cx = (521 - x0) * SS
    cy = (lip_y(521) + depth * 0.95 - y0) * SS
    ImageDraw.Draw(tongue).ellipse(
        (cx - 13 * SS, cy - depth * 0.55 * SS, cx + 13 * SS, cy + depth * 0.5 * SS),
        fill=(214, 112, 112, 255))
    clip = Image.new("L", layer.size, 0)
    ImageDraw.Draw(clip).polygon(poly, fill=255)
    layer.paste(tongue, (0, 0), Image.composite(tongue.getchannel("A"), clip, clip).point(lambda v: v))
    # Outline: dark upper lip line, thinner lower edge.
    d.line(top, fill=(62, 34, 30, 255), width=int(2.2 * SS), joint="curve")
    d.line(bottom, fill=(92, 48, 44, 255), width=int(1.2 * SS), joint="curve")
    # Small lower-lip shadow below the mouth.
    sy = lip_y(521) + depth + 5
    d.line([((512 - x0) * SS, (sy - y0) * SS), ((530 - x0) * SS, (sy - 0.5 - y0) * SS)],
           fill=(226, 176, 160, 200), width=int(2 * SS))
    small = layer.resize((x1 - x0, y1 - y0), Image.LANCZOS)
    out = img.convert("RGBA")
    out.alpha_composite(small, (x0, y0))
    return out.convert("RGB")


base = Image.open(SRC).convert("RGB")
frames = {
    "avatar_mouth_closed.png": base,
    "avatar_mouth_half.png": mouth_frame(base, 6),
    "avatar_mouth_open.png": mouth_frame(base, 12),
}
for name, frame in frames.items():
    cut = chroma_key(frame)
    cut.save(OUT / name)
    print("saved", OUT / name, cut.size, cut.mode)
