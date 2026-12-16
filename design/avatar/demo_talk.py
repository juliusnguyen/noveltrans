"""Talking demo: the avatar rig driven by a VieNeu voice and its sentence cues.

    demo_talk.py <rig_dir> <out.mp4> [--voice "Ngọc Huyền"] [--size 720]

- Each sentence is synthesized on its own (VieneuEngine, as the app uses it), so the
  cue of every sentence is exact; sentences are joined with the engine's default gap.
- Audio drives the mouth: the RMS level per video frame becomes mOpen, with a noise
  gate, and its rise above the running level becomes `energy`, which dips the head a
  little on stressed syllables (on top of the runtime's talking bob).
- Cues drive the pauses: at the end of a sentence the avatar either nods (the
  runtime's `nod`) or glances aside with the head following a little.
- The sentences are burned in as subtitles so the sync can be checked by eye.
"""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from rig import Motion, Rig  # noqa: E402

from noveltrans.tts.subtitles import Cue, build_srt  # noqa: E402
from noveltrans.tts.vieneu import VieneuEngine  # noqa: E402

FPS = 30
TEXT = [
    "Xin chào mọi người, mình là người kể chuyện của kênh.",
    "Hôm nay mình sẽ đọc cho các bạn nghe một chương truyện mới.",
    "Đêm ấy, trăng treo lơ lửng trên đỉnh núi, gió thổi qua rừng trúc nghe xào xạc.",
    "Chàng thiếu niên ngồi bên đống lửa, lặng lẽ lật từng trang sách cũ.",
    "Bỗng nhiên, từ phía xa vọng lại một tiếng sói tru dài.",
    "Cậu ngẩng đầu lên, đôi mắt ánh lên vẻ tò mò xen lẫn chút lo âu.",
    "Muốn biết chuyện gì xảy ra tiếp theo, các bạn hãy cùng mình đọc tiếp nhé.",
]


def synthesize(voice: str, wav_path: Path) -> tuple[np.ndarray, int, list[Cue]]:
    engine = VieneuEngine(voice=voice)
    engine.load()
    if engine.voice_notice:
        print(engine.voice_notice, file=sys.stderr)
    sr = engine.sample_rate
    gap = np.zeros(int(sr * engine.paragraph_gap_seconds), dtype=np.float32)
    lead = np.zeros(int(sr * 0.6), dtype=np.float32)  # a moment of idle before speaking
    pieces, cues, offset = [lead], [], lead.size
    for i, sentence in enumerate(TEXT):
        print(f"[{i + 1}/{len(TEXT)}] {sentence}", file=sys.stderr)
        s = np.asarray(engine.synthesize(sentence), dtype=np.float32).reshape(-1)
        if i:
            pieces.append(gap)
            offset += gap.size
        pieces.append(s)
        cues.append(Cue(offset / sr, (offset + s.size) / sr, sentence))
        offset += s.size
    pieces.append(np.zeros(int(sr * 1.5), dtype=np.float32))  # tail
    audio = np.concatenate(pieces)
    engine.save_wav(audio, wav_path)
    return audio, sr, cues


def envelope(audio: np.ndarray, sr: int, n_frames: int) -> tuple[np.ndarray, np.ndarray]:
    """Per video frame: mouth target 0..1 and syllable energy 0..1."""
    hop = sr / FPS
    rms = np.zeros(n_frames, dtype=np.float32)
    for i in range(n_frames):
        a = int(i * hop)
        b = int(a + 2 * hop)  # a slightly longer window than one frame
        seg = audio[a:b]
        rms[i] = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
    ref = float(np.percentile(rms[rms > 0], 95)) if np.any(rms > 0) else 1.0
    level = rms / max(ref, 1e-6)
    gate = 0.08
    mouth = np.clip((level - gate) / (1 - gate), 0, 1) ** 0.7
    # energy: how far the level is above its recent average (syllable onsets)
    avg = np.convolve(level, np.ones(9) / 9, mode="same")
    energy = np.clip((level - avg) * 2.5, 0, 1)
    return mouth.astype(np.float32), energy.astype(np.float32)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("rig_dir", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--voice", default="Ngọc Huyền")
    ap.add_argument("--size", type=int, default=720)
    ap.add_argument("--seed", type=int, default=11)
    a = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="avatar-demo-"))
    wav = tmp / "voice.wav"
    audio, sr, cues = synthesize(a.voice, wav)
    srt = tmp / "voice.srt"
    srt.write_text(build_srt(cues), encoding="utf-8")
    n = int(len(audio) / sr * FPS)
    mouth, energy = envelope(audio, sr, n)

    # Sentence ends -> a nod or a glance aside, alternating at random.
    rng = random.Random(a.seed)
    breaks = {}
    for i, c in enumerate(cues):
        pause = (cues[i + 1].start if i + 1 < len(cues) else c.end + 1.2) - c.end
        if rng.random() < 0.55:
            breaks[int(c.end * FPS)] = ("nod", 0.0)
        else:
            breaks[int(c.end * FPS)] = ("glance", pause + 0.35)

    rig = Rig(a.rig_dir)
    motion = Motion(seed=a.seed, random_motions=False)
    bg = np.zeros((1024, 1024, 3), dtype=np.float32)
    bg[:] = (0.13, 0.13, 0.2)
    style = ("FontName=Arial,FontSize=13,PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,"
             "BorderStyle=3,Outline=1,Shadow=0,MarginV=18")
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{a.size}x{a.size}", "-r", str(FPS), "-i", "-",
           "-i", str(wav),
           "-vf", f"subtitles={srt}:force_style='{style}'",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
           "-c:a", "aac", "-b:a", "160k", "-shortest", str(a.out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for i in range(n):
        t = i / FPS
        talking = any(c.start <= t <= c.end for c in cues)
        if i in breaks:
            kind, secs = breaks[i]
            if kind == "nod":
                motion.play("nod")
            else:
                motion.glance(rng.choice([-1, 1]) * rng.uniform(0.5, 0.8), rng.uniform(-0.1, 0.35), secs)
        f = rig.render(motion.step(1 / FPS, talking=talking, mouth=float(mouth[i]),
                                   energy=float(energy[i])))
        rgb = bg * (1 - f[..., 3:4]) + f[..., :3]
        img = Image.fromarray((np.clip(rgb, 0, 1) * 255).astype(np.uint8))
        proc.stdin.write(img.resize((a.size, a.size), Image.LANCZOS).tobytes())
        if i % 150 == 0:
            print(f"frame {i}/{n}", file=sys.stderr)
    proc.stdin.close()
    proc.wait()
    print("wrote", a.out, f"({len(audio) / sr:.1f} s)")
    for kind_at, (kind, _) in sorted(breaks.items()):
        print(f"  {kind_at / FPS:6.2f}s {kind}")


if __name__ == "__main__":
    main()
