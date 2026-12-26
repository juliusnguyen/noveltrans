"""The EPUB cover image: reading what the user picked, and cutting it to a book cover.

No Qt. The project folder keeps the whole picture, cleaned up once by `normalise_cover`,
plus the framing (focus and zoom); `render_cover` cuts the cover at export time, so there
is never a stale cropped copy and the framing can be changed at any time.
"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageOps

from noveltrans.errors import CoverError
from noveltrans.tts.player_skin import _cover_fit, clamp_photo_zoom

COVER_RATIO = (2, 3)  # width : height
MAX_SOURCE_SIDE = 4000  # px kept of the picked image
MAX_COVER_WIDTH = 1600  # px written into the book
MIN_SHARP_WIDTH = 600  # narrower crops look soft on a tablet


def normalise_cover(path: Path, draft: tuple[int, int] | None = None) -> Image.Image:
    """Open an image as upright RGB, transparency on white, at most MAX_SOURCE_SIDE px.

    `draft` lets a JPEG decode at a reduced size (still at least this big) for a thumbnail.
    Raises CoverError when the file is missing or is not a readable image.
    """
    try:
        with Image.open(path) as opened:
            if draft is not None:
                opened.draft("RGB", draft)
            image = ImageOps.exif_transpose(opened)
            if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
                image = image.convert("RGBA")
                flat = Image.new("RGB", image.size, "white")
                flat.paste(image, mask=image.getchannel("A"))
                image = flat
            else:
                image = image.convert("RGB")
    except FileNotFoundError as exc:
        raise CoverError("Không tìm thấy file ảnh bìa.") from exc
    # DecompressionBombError is not an OSError, and a damaged PNG raises SyntaxError.
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise CoverError(f"Không đọc được ảnh bìa: {exc}") from exc
    image.thumbnail((MAX_SOURCE_SIDE, MAX_SOURCE_SIDE), Image.Resampling.LANCZOS)
    return image


def crop_width(size: tuple[int, int], zoom) -> int:
    """How many source pixels wide the framed area is."""
    ratio_w, ratio_h = COVER_RATIO
    width, height = size
    return max(1, int(min(width, height * ratio_w / ratio_h) / clamp_photo_zoom(zoom)))


def render_cover(source: Image.Image, focus, zoom) -> bytes:
    """The framed area as a 2:3 JPEG. Never enlarged beyond the source's own pixels."""
    ratio_w, ratio_h = COVER_RATIO
    width = min(MAX_COVER_WIDTH, crop_width(source.size, zoom))
    height = max(1, round(width * ratio_h / ratio_w))
    out = io.BytesIO()
    _cover_fit(source, width, height, focus=focus, zoom=zoom).save(out, "JPEG", quality=90)
    return out.getvalue()
