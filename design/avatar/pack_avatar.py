"""Pack the rig layers into the app's assets: each layer cropped to its content.

    pack_avatar.py <rig_dir> <out_dir>

The rig layers are full 1024x1024 canvases, mostly transparent but with noise left in
the colour of transparent pixels, so they are ~1.4 MB each. The app only needs the
content: every layer is cropped to its alpha bounding box (plus a 2 px margin), the
colour under alpha 0 is cleared, and `layers.json` records where each crop sits on the
1024 canvas. `noveltrans.tts.avatar` rebuilds the canvases from that.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

LAYERS = ["body", "forehead", "eye_white", "iris", "eyes_closed", "mouth_open", "bangs", "hair"]
EXPRESSIONS = ["smile", "surprised", "sad", "curious"]
LAYERS += [f"expr_{e}_{part}" for e in EXPRESSIONS for part in ("upper", "mouth")]


def main() -> None:
    rig_dir, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for name in LAYERS + ["sclera"]:
        img = Image.open(rig_dir / f"{name}.png")
        img = img.convert("L") if name == "sclera" else img.convert("RGBA")
        a = np.asarray(img).copy()
        alpha = a if name == "sclera" else a[..., 3]
        ys, xs = np.nonzero(alpha > 0)
        x0, y0 = max(0, xs.min() - 2), max(0, ys.min() - 2)
        x1, y1 = min(a.shape[1], xs.max() + 3), min(a.shape[0], ys.max() + 3)
        if name != "sclera":
            a[a[..., 3] == 0] = 0
        Image.fromarray(a[y0:y1, x0:x1]).save(out_dir / f"{name}.png", optimize=True)
        manifest[name] = [int(x0), int(y0)]
    (out_dir / "layers.json").write_text(
        json.dumps({"canvas": 1024, "layers": manifest}, indent=1), encoding="utf-8")
    print("packed", len(manifest), "layers into", out_dir)


if __name__ == "__main__":
    main()
