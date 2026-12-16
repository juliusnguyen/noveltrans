"""Intro and channel commentary for a video part (feature 140).

YouTube flags plain narrated novels as "reused content" (no original commentary). Each
part therefore opens with a short spoken overview of what it covers and closes with the
channel's own commentary on its plot and the work's strengths. Both are written by the
video tab's AI engine from per-chapter summaries, voiced in the part's own voice, and
rendered as one extra segment before the chapters and one after — so the chapter index,
the `.srt`, the VTuber chat and the avatar's expressions all pick them up unchanged.

Pure: prompts, output clean-up and validation, the per-part manifest. No Qt, no network,
no model. The orchestration is in `tts/commentary_pipeline.py`.

Sidecars beside the part's video (`<stem>` = the .mp4 without its extension):

    <stem>.intro.txt / <stem>.outro.txt          the scripts (the user may edit them)
    <stem>.intro.wav / <stem>.outro.wav          their audio, with `.cues.json` beside
    <stem>.commentary.json                       the manifest (hashes, durations, overview)
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

PROMPT_VERSION = 1
MANIFEST_VERSION = 1
INTRO_TITLE = "Giới thiệu"
OUTRO_TITLE = "Bình luận của kênh"
COMMENTARY_TITLES = (INTRO_TITLE, OUTRO_TITLE)
SCRIPT_KEYS = ("intro", "outro")
TITLES = {"intro": INTRO_TITLE, "outro": OUTRO_TITLE}
# Reading pace for the length estimate shown while editing (characters per second at 1x).
CHARS_PER_SECOND = 15.0

# What one chapter summary prompt may carry: longer chapters keep their head and tail.
SUMMARY_INPUT_CHARS = 8000
SUMMARY_HEAD_CHARS = 6000
# Above this, summaries are condensed in groups before the intro/outro prompts.
REDUCE_INPUT_CHARS = 12000
REDUCE_GROUP = 20

# Accepted script lengths, in characters (Vietnamese reads ~14-16 chars/s at speed 1.0):
# intro 30-60 s, outro 2-3 minutes.
INTRO_CHARS = (300, 1100)
OUTRO_CHARS = (1400, 3400)
OVERVIEW_MAX = 300

_ONLY = "CHỈ trả về đoạn văn, không tiêu đề, không giải thích thêm."
_SPOKEN = (
    "Viết bằng tiếng Việt, văn nói tự nhiên để đọc thành tiếng: câu liền mạch, không "
    "markdown, không gạch đầu dòng, không đánh số, không emoji, không đường link, "
    "không ghi chú trong ngoặc."
)


# ------------------------------------------------------------------ prompts


def clip_chapter_text(text: str) -> str:
    """A chapter's text, cut to `SUMMARY_INPUT_CHARS` (its head and tail kept)."""
    text = (text or "").strip()
    if len(text) <= SUMMARY_INPUT_CHARS:
        return text
    tail = SUMMARY_INPUT_CHARS - SUMMARY_HEAD_CHARS
    return f"{text[:SUMMARY_HEAD_CHARS].rstrip()}\n…\n{text[-tail:].lstrip()}"


def build_chapter_summary_prompt(novel_title: str, chapter_title: str, text: str,
                                 original_language: bool = False) -> str:
    extra = (
        " Văn bản có thể là tiếng Trung; vẫn tóm tắt bằng tiếng Việt, phiên âm tên riêng "
        "theo Hán Việt." if original_language else ""
    )
    return (
        f"Tóm tắt chương truyện dưới đây (truyện “{novel_title}”, {chapter_title}) trong "
        "3–5 câu, tối đa 80 từ, bằng tiếng Việt: các sự kiện chính, nhân vật xuất hiện "
        "(giữ nguyên tên như trong văn bản), bước ngoặt nếu có. Chỉ dựa vào văn bản, "
        f"không suy đoán, không bình luận.{extra}\n\n"
        f"--- VĂN BẢN CHƯƠNG ---\n{clip_chapter_text(text)}\n--- HẾT ---\n\n"
        "CHỈ trả về đoạn tóm tắt."
    )


def build_group_summary_prompt(novel_title: str, summaries: list[str]) -> str:
    joined = "\n".join(f"- {s}" for s in summaries)
    return (
        f"Dưới đây là tóm tắt từng chương liên tiếp của truyện “{novel_title}”, theo thứ "
        "tự. Gộp chúng thành MỘT đoạn 120–150 từ bằng tiếng Việt, giữ đúng thứ tự thời "
        "gian, giữ tên nhân vật, không thêm chi tiết không có trong tóm tắt.\n\n"
        f"{joined}\n\nCHỈ trả về đoạn tóm tắt."
    )


def build_intro_prompt(*, novel_title: str, channel: str, digest: str) -> str:
    return (
        f"Bạn là người dẫn của kênh đọc truyện “{channel}”. Dựa trên tóm tắt các chương "
        f"của phần video này (truyện “{novel_title}”), viết lời giới thiệu ngắn 90–160 từ "
        "đọc ở đầu video: nêu bối cảnh và những gì người nghe sắp theo dõi trong phần "
        "này, gợi sự tò mò. KHÔNG tiết lộ kết quả của bước ngoặt lớn nhất hay cái kết "
        "của phần. Không chào hỏi, không giới thiệu tên kênh, không nhắc số phần hay số "
        "chương (phần đó đã có câu mở đầu riêng). Không bịa chi tiết ngoài tóm tắt. "
        f"{_SPOKEN}\n\n--- TÓM TẮT ---\n{digest}\n--- HẾT ---\n\n{_ONLY}"
    )


def build_outro_prompt(*, novel_title: str, channel: str, digest: str) -> str:
    return (
        f"Bạn là người dẫn của kênh đọc truyện “{channel}”, đang nói lời bình luận riêng "
        f"của kênh ở cuối một phần video của truyện “{novel_title}”. Xưng “mình”, gọi "
        "người nghe là “các bạn”. Viết 330–500 từ (khoảng 2–3 phút đọc), gồm theo thứ "
        "tự: (1) điểm lại các diễn biến chính của phần này; (2) nhận xét 3–4 điểm hay "
        "của tác phẩm thể hiện trong phần (xây dựng nhân vật, tình tiết, thế giới, cách "
        "kể…), mỗi điểm có dẫn chứng cụ thể từ tóm tắt và cảm nhận riêng của kênh; "
        "(3) một câu hỏi gợi mở mời người nghe để lại bình luận; (4) một câu cảm ơn "
        "ngắn. Không bịa sự kiện ngoài tóm tắt, không chấm điểm, không nói về tác giả "
        f"hay thông tin ngoài truyện, không đoán diễn biến phần sau. {_SPOKEN}\n\n"
        f"--- TÓM TẮT ---\n{digest}\n--- HẾT ---\n\n{_ONLY}"
    )


def fixed_intro_opening(channel: str, novel_title: str, part_num: int | None,
                        first: int, last: int) -> str:
    """The opening line the app writes itself, so the part and chapter numbers are never
    the model's guess."""
    what = f"phần {part_num} của truyện {novel_title}" if part_num else f"truyện {novel_title}"
    span = f"chương {first}" if first == last else f"chương {first} đến chương {last}"
    return f"Chào mừng các bạn đến với kênh {channel}. Đây là {what}, gồm {span}."


def retry_hint(reason: str) -> str:
    return f"\n\nLƯU Ý: lần trước câu trả lời không dùng được ({reason}). Hãy sửa lại."


# ------------------------------------------------------------------ output checks

_MD_PREFIX = re.compile(r"^\s*(?:#{1,6}\s+|[-*•+]\s+|\d+[.)]\s+|>\s*)")
_LABEL = re.compile(
    r"^\s*(?:lời\s+(?:giới\s+thiệu|bình(?:\s+luận)?|dẫn)|giới\s+thiệu|bình\s+luận|"
    r"tóm\s+tắt|kịch\s+bản|đoạn\s+văn)[^:\n]{0,30}:\s*",
    re.IGNORECASE,
)
_APOLOGY = re.compile(
    r"^\s*(?:xin lỗi|rất tiếc|tôi không thể|mình không thể|tôi xin phép không|"
    r"i'?m sorry|sorry|i cannot|i can'?t|as an ai)",
    re.IGNORECASE,
)
_HEADING = re.compile(r"^\s*#{1,6}\s")
_URL = re.compile(r"https?://\S+|www\.\S+")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF️]")


def clean_script(raw: str) -> str:
    """The model's reply as plain spoken text: markdown, labels, quotes, links and
    emoji removed; paragraphs kept, lines inside a paragraph joined."""
    text = (raw or "").replace("\r\n", "\n").strip()
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = _LABEL.sub("", text, count=1)
    text = _URL.sub("", text)
    text = _EMOJI.sub("", text)
    paragraphs = []
    for block in re.split(r"\n\s*\n", text):
        lines = [_MD_PREFIX.sub("", line).strip() for line in block.splitlines()
                 if not _HEADING.match(line)]
        para = re.sub(r"\s+", " ", " ".join(x for x in lines if x)).strip()
        if para:
            paragraphs.append(para)
    out = "\n\n".join(paragraphs).strip()
    for left, right in (('"', '"'), ("“", "”"), ("'", "'")):
        if len(out) > 2 and out.startswith(left) and out.endswith(right) and out.count(left) == 1:
            out = out[1:-1].strip()
    return out


def validate_script(text: str, bounds: tuple[int, int]) -> tuple[bool, str]:
    """(ok, why not): a usable script is within `bounds` characters, Vietnamese (no CJK
    left), not a refusal and without template placeholders."""
    from noveltrans.chapter_titles import looks_like_refusal
    from noveltrans.translators.base import cjk_count

    lo, hi = bounds
    if not text:
        return False, "trả lời rỗng"
    if len(text) < lo:
        return False, f"quá ngắn ({len(text)} ký tự, cần ít nhất {lo})"
    if len(text) > hi:
        return False, f"quá dài ({len(text)} ký tự, tối đa {hi})"
    if cjk_count(text):
        return False, "còn chữ Hán"
    if looks_like_refusal(text) or _APOLOGY.match(text):
        return False, "là lời từ chối thay vì nội dung"
    if re.search(r"[\[\]{}<>]", text):
        return False, "còn ký hiệu mẫu như [ ] hoặc { }"
    return True, ""


def clean_summary(raw: str) -> str:
    return re.sub(r"\s+", " ", clean_script(raw)).strip()


def description_overview(body: str) -> str:
    """One or two sentences from the intro's own text, for the YouTube description."""
    sentences = re.split(r"(?<=[.!?…])\s+", (body or "").strip())
    out = ""
    for sentence in sentences:
        if not sentence:
            continue
        candidate = f"{out} {sentence}".strip()
        if out and len(candidate) > OVERVIEW_MAX:
            break
        out = candidate
        if len(out) >= OVERVIEW_MAX * 0.6:
            break
    return out[:OVERVIEW_MAX].rstrip()


# ------------------------------------------------------------------ manifest / sidecars


def sha1(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()  # noqa: S324 — change detection


def source_hash(fingerprints: list[str]) -> str:
    return sha1("\n".join(fingerprints))


def audio_key(script: str, voice: str, settings: dict) -> str:
    return sha1(json.dumps([script, voice, settings], sort_keys=True, ensure_ascii=False))


def sidecar(out_path: Path, ext: str) -> Path:
    out_path = Path(out_path)
    return out_path.parent / (out_path.stem + ext)


@dataclass
class Piece:
    """One of the two commentary segments in the manifest."""

    title: str = ""
    generated_hash: str = ""  # sha1 of the script as the AI wrote it (edits differ)
    audio: str = ""  # file name beside the video
    audio_key: str = ""
    seconds: float = 0.0
    # Its length inside the rendered .mp4, fixed at render time: a later re-voice (the
    # preview's "Nghe thử") changes `seconds` but not the video already made, and the
    # description's timestamps must describe the video.
    video_seconds: float = 0.0


@dataclass
class CommentaryManifest:
    version: int = MANIFEST_VERSION
    prompt_version: int = PROMPT_VERSION
    source_hash: str = ""
    engine: str = ""
    model: str = ""
    intro: Piece = field(default_factory=Piece)
    outro: Piece = field(default_factory=Piece)
    overview: str = ""
    # Whether the part's current .mp4 contains them (set after each render): a part
    # re-rendered with the option off keeps its manifest but not the segments.
    in_video: bool = False


def read_manifest(out_path: Path) -> CommentaryManifest | None:
    """The part's manifest, or None. Never raises (a broken file reads as absent)."""
    try:
        data = json.loads(sidecar(out_path, ".commentary.json").read_text(encoding="utf-8"))
        return CommentaryManifest(
            version=int(data.get("version", 0)),
            prompt_version=int(data.get("prompt_version", 0)),
            source_hash=str(data.get("source_hash", "")),
            engine=str(data.get("engine", "")),
            model=str(data.get("model", "")),
            intro=Piece(**{k: v for k, v in (data.get("intro") or {}).items()
                           if k in Piece.__dataclass_fields__}),
            outro=Piece(**{k: v for k, v in (data.get("outro") or {}).items()
                           if k in Piece.__dataclass_fields__}),
            overview=str(data.get("overview", "")),
            in_video=bool(data.get("in_video", False)),
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def write_manifest(out_path: Path, manifest: CommentaryManifest) -> None:
    path = sidecar(out_path, ".commentary.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(manifest), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def set_in_video(out_path: Path, value: bool) -> None:
    """Record whether the part's freshly rendered video has the commentary in it."""
    manifest = read_manifest(out_path)
    if manifest is None:
        return
    manifest.in_video = value
    for piece in (manifest.intro, manifest.outro):
        piece.video_seconds = piece.seconds if value else 0.0
    write_manifest(out_path, manifest)


def commentary_segments(out_path: Path, speaker: str = "", *, rendered_only: bool = False):
    """(intro, outro) MergeSegments of a part, or (None, None) when it has no commentary
    (no manifest, its audio is gone, or — `rendered_only` — its video was made without)."""
    from noveltrans.tts.merge import MergeSegment

    manifest = read_manifest(out_path)
    if manifest is None or (rendered_only and not manifest.in_video):
        return None, None
    out = []
    for piece in (manifest.intro, manifest.outro):
        if rendered_only:  # what the video holds — the audio file may have moved on
            if piece.video_seconds <= 0:
                return None, None
            out.append(MergeSegment(path=Path(out_path).parent / piece.audio,
                                    seconds=piece.video_seconds, title=piece.title,
                                    speaker=speaker))
            continue
        path = Path(out_path).parent / piece.audio if piece.audio else None
        if path is None or not path.is_file() or piece.seconds <= 0:
            return None, None
        out.append(MergeSegment(path=path, seconds=piece.seconds, title=piece.title,
                                speaker=speaker))
    return out[0], out[1]
