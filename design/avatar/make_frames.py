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
ERASE_BOX = (500, 414, 544, 438)  # lower-lip tint and the middle of the line
OPEN_LEFT, OPEN_RIGHT = 507, 537  # the opening, narrower than the smile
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
    """Open the mouth `depth` px below the smile line.

    The opening is narrower than the smile (anime talking mouths sit in the middle of the
    line, the corners stay closed), with a rounded lower edge, so it stays in proportion
    with the face. The smile line itself is redrawn thin across its full width.
    """
    img = base.copy()
    # Erase the lower-lip tint and the middle of the line; the corners stay as drawn.
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).ellipse(ERASE_BOX, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(1.5))
    img.paste(Image.new("RGB", img.size, SKIN), (0, 0), mask)

    x0, y0, x1, y1 = REGION
    layer = Image.new("RGBA", ((x1 - x0) * SS, (y1 - y0) * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    def pt(x: float, y: float) -> tuple[float, float]:
        return (x - x0) * SS, (y - y0) * SS

    # The open part: top follows the smile, bottom is a rounded arc.
    left, right = OPEN_LEFT, OPEN_RIGHT
    n = 40
    top, bottom = [], []
    for i in range(n + 1):
        x = left + (right - left) * i / n
        t = i / n
        top.append(pt(x, lip_y(x)))
        bottom.append(pt(x, lip_y(x) + depth * math.sin(math.pi * t) ** 0.65))
    poly = top + bottom[::-1]
    d.polygon(poly, fill=(120, 52, 56, 255))
    # Tongue, clipped to the opening, only when the mouth is open enough to show it.
    if depth >= 5:
        tongue = Image.new("L", layer.size, 0)
        cx = (left + right) / 2
        cy = lip_y(cx) + depth
        ImageDraw.Draw(tongue).ellipse(
            (*pt(cx - (right - left) * 0.32, cy - depth * 0.45),
             *pt(cx + (right - left) * 0.32, cy + depth * 0.4)), fill=255)
        clip = Image.new("L", layer.size, 0)
        ImageDraw.Draw(clip).polygon(poly, fill=255)
        from PIL import ImageChops
        layer.paste((206, 108, 110, 255), (0, 0), ImageChops.multiply(tongue, clip))
    # Smile line across its full width, as thin as the original stroke.
    line = [pt(x, lip_y(x)) for x in [LINE[0][0] + i * 0.5 for i in
                                      range(int((LINE[-1][0] - LINE[0][0]) * 2) + 1)]]
    d.line(line, fill=(58, 30, 26, 255), width=int(1.8 * SS), joint="curve")
    d.line(bottom, fill=(110, 56, 50, 230), width=int(1.0 * SS), joint="curve")
    # A short soft lower-lip shadow, like the one under the closed mouth.
    cx = (left + right) / 2
    sy = lip_y(cx) + depth + 4
    d.line([pt(cx - 7, sy), pt(cx + 7, sy - 0.3)], fill=(222, 170, 152, 170),
           width=int(1.6 * SS))
    small = layer.resize((x1 - x0, y1 - y0), Image.LANCZOS)
    out = img.convert("RGBA")
    out.alpha_composite(small, (x0, y0))
    return out.convert("RGB")


base = Image.open(SRC).convert("RGB")
frames = {
    "avatar_mouth_closed.png": base,
    "avatar_mouth_half.png": mouth_frame(base, 4),
    "avatar_mouth_open.png": mouth_frame(base, 8),
}
for name, frame in frames.items():
    cut = chroma_key(frame)
    cut.save(OUT / name)
    print("saved", OUT / name, cut.size, cut.mode)
