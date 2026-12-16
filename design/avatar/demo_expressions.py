"""Expressions demo: a short narration with every mood, rendered in the VTuber layout.

    demo_expressions.py <out.mp4> <background image> [qr image]

Synthesizes two short chapters with VieNeu (voice "Ngọc Huyền"), one line per mood
(happy, neutral, surprised, sad, a question), writes the audio and its cues to a temp
folder, prints the planned expressions and renders with `render_video`.
"""
import sys
import tempfile
import time
from pathlib import Path
import numpy as np
from noveltrans.tts.vieneu import VieneuEngine
from noveltrans.tts.subtitles import Cue, write_cues
from noveltrans.tts.merge import MergeSegment
from noveltrans.tts.avatar import plan_expressions
from noveltrans.tts.video import render_video, font_dir_context, LAYOUT_VTUBER, load_qr_overlay, probe_duration

OUT = Path(sys.argv[1])
IMAGE = Path(sys.argv[2])
QR = sys.argv[3] if len(sys.argv) > 3 else ""
WORK = Path(tempfile.mkdtemp(prefix="avatar-expr-"))
CHAPTERS = [
    ("Chương 1: Lời chào", [
        "Xin chào mọi người, hôm nay mình rất vui được đọc truyện cùng các bạn!",
        "Đêm ấy, trăng treo lơ lửng trên đỉnh núi, gió thổi qua rừng trúc nghe xào xạc.",
        "Bỗng nhiên, từ phía xa vọng lại một tiếng sói tru dài.",
    ]),
    ("Chương 2: Tiếng sói tru giữa rừng trúc", [
        "Chàng thiếu niên thở dài, trong lòng dâng lên một nỗi cô đơn khó tả.",
        "Rốt cuộc, ai đang đứng sau tất cả những chuyện này?",
        "Muốn biết chuyện gì xảy ra tiếp theo, các bạn hãy cùng mình đọc tiếp nhé.",
    ]),
]
eng = VieneuEngine(voice="Ngọc Huyền"); eng.load()
sr = eng.sample_rate
gap = np.zeros(int(sr * eng.paragraph_gap_seconds), np.float32)
segs, all_cues, offset = [], [], 0.0
for ci, (title, lines) in enumerate(CHAPTERS):
    pieces, cues, pos = [np.zeros(int(sr * 0.6), np.float32)], [], int(sr * 0.6)
    for i, line in enumerate(lines):
        print(line, file=sys.stderr)
        a = np.asarray(eng.synthesize(line), np.float32).reshape(-1)
        if i:
            pieces.append(gap); pos += gap.size
        pieces.append(a); cues.append(Cue(pos / sr, (pos + a.size) / sr, line)); pos += a.size
    pieces.append(np.zeros(int(sr * 1.2), np.float32))
    wav = WORK / f"ch{ci + 1}.wav"
    audio = np.concatenate(pieces); eng.save_wav(audio, wav)
    secs = probe_duration(wav)
    write_cues(wav, cues, seconds=secs)
    segs.append(MergeSegment(wav, secs, title))
    all_cues += [Cue(c.start + offset, c.end + offset, c.text) for c in cues]
    offset += secs
for s, d, e in plan_expressions(all_cues):
    print(f"  {s:6.2f}s +{d:.1f}s {e}")
with font_dir_context() as fd:
    t0 = time.time()
    render_video(segs, IMAGE, OUT, fd, "Toàn Chức Pháp Sư: Thiên Hạ Đệ Nhất Kiếm Tiên Trở Về",
                 layout=LAYOUT_VTUBER,
                 qr_overlay=load_qr_overlay(QR, "VIETCOMBANK", "0123456789"))
    print(f"wrote {OUT} ({offset:.1f}s) in {time.time() - t0:.1f}s")
