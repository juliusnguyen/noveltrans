"""AppConfig — typed wrapper around QSettings.

Note: the Claude API key and the per-site session cookies (see `SITE_COOKIES`) are
stored unencrypted in the native QSettings location (plist on macOS, registry on
Windows, ini on Linux).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings

from noveltrans.storage.library import DEFAULT_LIBRARY_DIR
from noveltrans.translators import CLI_ENGINES  # used by model_for_engine; re-exported for the GUI

# How many previously-used library folders to keep. Enough for a few real libraries,
# short enough that the dropdown stays scannable.
MAX_LIBRARY_HISTORY = 8
# Sites whose full chapter text needs the user's own logged-in session, mapped from a
# substring of the novel URL to the QSettings key holding that site's cookie. Adding a
# cookie-gated site means adding a line here and a field in the settings dialog — the
# workers stay unconditional.
SITE_COOKIES = {
    "medoctruyen.vn": "medoctruyen_cookies",
    "tieuthuyetmang.com": "tieuthuyetmang_cookies",
}
DEFAULT_REQUEST_DELAY = 1.5
DEFAULT_TRANSLATE_WORKERS = 1  # sequential; >1 translates that many chapters at once
DEFAULT_TARGET_LANG = "vi"
DEFAULT_TRANSLATOR = "google"
DEFAULT_CLAUDE_MODEL = "claude-haiku-4-5-20251001"

DEFAULT_CLI_COMMAND = "agy -p"
DEFAULT_CLAUDE_CLI_COMMAND = "claude -p"
# `--ephemeral` keeps a novel's worth of chapters from piling up as saved sessions under
# ~/.codex/sessions. `CliAgentTranslator` adds the other two flags itself if they are
# removed; they are spelled out here so the Settings field shows what actually runs.
DEFAULT_CODEX_CLI_COMMAND = "codex exec --skip-git-repo-check --sandbox read-only --ephemeral"
# Model-box suggestions for CLIs with no `<binary> models` subcommand to list them — for
# these the tab must not run one: `codex models` would start an agent session with
# "models" as the prompt. Keyed by binary, so a `cli` engine running codex gets them too.
# Codex IDs as offered by codex-cli 0.154.0; the box stays editable for newer ones.
CLI_MODEL_SUGGESTIONS = {
    "claude": ["haiku", "sonnet", "opus"],
    "codex": ["gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol", "gpt-6-astra", "gpt-5.5"],
}
DEFAULT_LMSTUDIO_URL = "http://127.0.0.1:1234"
# Where OneDrive backups go. One folder for the whole library; each novel is a subfolder
# of it. Kept here rather than in `onedrive_upload` so that module stays free of AppConfig
# — the GUI reads this and hands it over in the PushRequest.
DEFAULT_ONEDRIVE_ROOT = "/NovelTrans"
DEFAULT_TTS_VOICE = "Ngọc Linh"
DEFAULT_TTS_FORMAT = "mp3"  # falls back to wav when ffmpeg is missing
DEFAULT_TTS_WORKERS = 1  # sequential; >1 loads one ~334MB engine per worker
DEFAULT_TTS_CLEAN_TEXT = True  # strip special chars before TTS for smoother audio
# Adjustable TTS output. Defaults reproduce the pre-018 behaviour exactly:
DEFAULT_TTS_GAP = 0.4  # seconds of silence between chunks
DEFAULT_TTS_SPEED = 1.0  # playback tempo (ffmpeg atempo); 1.0 = unchanged
DEFAULT_TTS_VOLUME = 1.0  # linear gain; 1.0 = unchanged
DEFAULT_TTS_TEMPERATURE = 0.0  # 0.0 = unset (pass nothing → the model's own default)
DEFAULT_TTS_PRECISION = "int8"  # VieNeu ONNX/CPU graph: "int8" (fast) or "fp32" (accurate)
TTS_PRECISIONS = ("int8", "fp32")
DEFAULT_TTS_DEVICE = "cpu"  # VieNeu inference backend: "cpu" (ONNX) or "cuda" (needs tts-gpu)
TTS_DEVICES = ("cpu", "cuda")
# Reading style, independent of voice. Default "tu_nhien" reproduces today's output
# (the engine's own default). Ordered (id, label) for the audio-tab dropdown.
DEFAULT_TTS_STYLE = "tu_nhien"
DEFAULT_VIDEO_QUALITY = "high"  # video export preset: high (1080p) | fast (720p) | fastest
DEFAULT_VIDEO_ENCODER = "libx264"  # video export codec: libx264 (CPU) | h264_nvenc (NVIDIA GPU)
VIDEO_ENCODERS = ("libx264", "h264_nvenc")
TTS_STYLES = (
    ("tu_nhien", "Tự nhiên"),
    ("doc_truyen", "Kể chuyện"),
    ("tin_tuc", "Tin tức"),
)

TARGET_LANGS = {"vi": "Tiếng Việt", "en": "English"}


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


TRANSLATORS = {
    "google": "Google Translate (miễn phí)",
    "claude": "Claude API",
    "cli": "CLI Agent",
    "claude_cli": "Claude CLI",
    "codex_cli": "Codex CLI",
    "lmstudio": "LM Studio (local)",
}


# Engines that can run a free-form prompt (`Translator.supports_completion`), for the
# features that need more than translation: YouTube tags, the thumbnail image prompt, and
# the style rewrite. Google is translate-only and is deliberately absent.
LLM_ENGINES = ("cli", "claude_cli", "codex_cli", "claude", "lmstudio")

# Translation QC (feature 084): how many times ONE engine in the chain may retry a chapter
# before the next engine takes over. The default is deliberately small — a retry costs a
# whole chapter's translation, and an engine that failed twice with the reason spelled out
# is unlikely to be talked round on a third go.
DEFAULT_QC_ATTEMPTS = 2
MAX_QC_ATTEMPTS = 5


def translator_labels(config: "AppConfig | None" = None) -> dict[str, str]:
    """Engine labels for combo boxes; CLI entries show their actual command."""
    labels = dict(TRANSLATORS)
    if config is not None:
        for key, command in (
            ("cli", config.cli_command),
            ("claude_cli", config.claude_cli_command),
            ("codex_cli", config.codex_cli_command),
        ):
            parts = (command or "").strip().split()
            if parts:
                labels[key] = f"CLI Agent ({parts[0]})"
    return labels


class AppConfig:
    def __init__(self) -> None:
        self._s = QSettings("noveltrans", "noveltrans")

    # ------------------------------------------------------------ properties

    @property
    def library_dir(self) -> Path:
        return Path(self._s.value("library_dir", str(DEFAULT_LIBRARY_DIR)))

    @library_dir.setter
    def library_dir(self, value: Path) -> None:
        """Set the active library, recording it in the history.

        Recording happens HERE rather than in the settings dialog so the history cannot
        drift from what was actually used: every path that becomes the library is in the
        list, whatever set it.
        """
        value = str(value).strip()
        if not value:
            return  # an empty box must not blank the library or poison the history
        self._s.setValue("library_dir", value)
        self._remember_library_dir(value)

    @property
    def library_dir_history(self) -> list[str]:
        """Previously-used library folders, most recent first, current one included.

        Lets someone with several libraries switch between them without browsing each
        time. Stored as a plain list so a hand-edited settings file degrades to "fewer
        entries", never to a broken dialog.
        """
        raw = self._s.value("library_dir_history", [])
        if isinstance(raw, str):  # QSettings collapses a one-item list to a bare string
            raw = [raw]
        seen: list[str] = []
        for item in list(raw or []):
            text = str(item).strip()
            if text and text not in seen:
                seen.append(text)
        current = str(self.library_dir)
        if current and current not in seen:
            seen.insert(0, current)
        return seen[:MAX_LIBRARY_HISTORY]

    def _remember_library_dir(self, value: str) -> None:
        """Move `value` to the front of the history, capped and deduped."""
        history = [h for h in self.library_dir_history if h != value]
        self._s.setValue(
            "library_dir_history", [value, *history][:MAX_LIBRARY_HISTORY]
        )

    def forget_library_dir(self, value: str) -> None:
        """Drop one entry from the history. The active library is never removed."""
        value = str(value).strip()
        if value == str(self.library_dir):
            return
        self._s.setValue(
            "library_dir_history",
            [h for h in self.library_dir_history if h != value],
        )

    @property
    def request_delay(self) -> float:
        return float(self._s.value("request_delay", DEFAULT_REQUEST_DELAY))

    @request_delay.setter
    def request_delay(self, value: float) -> None:
        self._s.setValue("request_delay", float(value))

    @property
    def translate_workers(self) -> int:
        """Chapters translated concurrently. 1 = sequential (default, original behavior)."""
        return max(1, self._s.value("translate_workers", DEFAULT_TRANSLATE_WORKERS, type=int))

    @translate_workers.setter
    def translate_workers(self, value: int) -> None:
        self._s.setValue("translate_workers", max(1, int(value)))

    @property
    def target_lang(self) -> str:
        return str(self._s.value("target_lang", DEFAULT_TARGET_LANG))

    @target_lang.setter
    def target_lang(self, value: str) -> None:
        self._s.setValue("target_lang", value)

    @property
    def translator(self) -> str:
        return str(self._s.value("translator", DEFAULT_TRANSLATOR))

    @translator.setter
    def translator(self, value: str) -> None:
        self._s.setValue("translator", value)

    @property
    def claude_api_key(self) -> str:
        return str(self._s.value("claude_api_key", ""))

    @claude_api_key.setter
    def claude_api_key(self, value: str) -> None:
        self._s.setValue("claude_api_key", value)

    @property
    def medoctruyen_cookies(self) -> str:
        return str(self._s.value("medoctruyen_cookies", ""))

    @medoctruyen_cookies.setter
    def medoctruyen_cookies(self, value: str) -> None:
        self._s.setValue("medoctruyen_cookies", value)

    @property
    def tieuthuyetmang_cookies(self) -> str:
        return str(self._s.value("tieuthuyetmang_cookies", ""))

    @tieuthuyetmang_cookies.setter
    def tieuthuyetmang_cookies(self, value: str) -> None:
        self._s.setValue("tieuthuyetmang_cookies", value)

    @property
    def onedrive_root(self) -> str:
        """The OneDrive folder every novel's backup goes under, e.g. `/Fox Novel`.

        Each novel becomes a subfolder of it named after the novel, so one choice covers
        the whole library. Nested paths are allowed (`/Backup/Truyện`); each segment is
        sanitised before use.
        """
        return str(self._s.value("onedrive_root", DEFAULT_ONEDRIVE_ROOT)).strip() or (
            DEFAULT_ONEDRIVE_ROOT
        )

    @onedrive_root.setter
    def onedrive_root(self, value: str) -> None:
        self._s.setValue("onedrive_root", (value or "").strip() or DEFAULT_ONEDRIVE_ROOT)

    @property
    def onedrive_account(self) -> str:
        """The OneDrive account the last successful sign-in reached, or "".

        Written only after `open_login` has actually opened a file list, so this is
        evidence of a working session rather than of a folder existing.

        The folder is NOT evidence: `launch_persistent_context` creates the profile
        directory before anything is typed, so an abandoned or failed sign-in leaves one
        behind that looks identical to a good one. Settings used to read the directory
        and told the user "✅ đã kết nối" over a profile that had never been logged into
        — measured, not hypothetical.

        A blank name is stored as "?" rather than "": some pages do not expose the
        account name, and the difference between "signed in, name unknown" and "not
        signed in" is the whole point of this setting.
        """
        return str(self._s.value("onedrive_account", ""))

    @onedrive_account.setter
    def onedrive_account(self, value: str) -> None:
        self._s.setValue("onedrive_account", value)

    def cookies_for_url(self, url: str) -> str:
        """The stored session cookie for whichever site this novel is on, or "".

        The workers used to carry the mapping themselves as
        `if adapter.name == "medoctruyen": client.set_cookies(...)`, which meant every
        new cookie-gated site added a second branch in two places. Deciding here — where
        the cookies already live — makes the workers unconditional: `set_cookies` ignores
        a blank string, so a site with no cookie is simply a site with no cookie.
        """
        for host, key in SITE_COOKIES.items():
            if host in url:
                return str(self._s.value(key, ""))
        return ""

    @property
    def discord_autounlock_enabled(self) -> bool:
        return self._s.value("discord_autounlock_enabled", False, type=bool)

    @discord_autounlock_enabled.setter
    def discord_autounlock_enabled(self, value: bool) -> None:
        self._s.setValue("discord_autounlock_enabled", bool(value))

    @property
    def discord_channel_url(self) -> str:
        """The #mở-khoá channel link (https://discord.com/channels/<guild>/<chan>)
        the throwaway account uses to run /mochuong. Empty until the user sets it."""
        return str(self._s.value("discord_channel_url", ""))

    @discord_channel_url.setter
    def discord_channel_url(self, value: str) -> None:
        self._s.setValue("discord_channel_url", value.strip())

    @property
    def claude_model(self) -> str:
        return str(self._s.value("claude_model", DEFAULT_CLAUDE_MODEL))

    @claude_model.setter
    def claude_model(self, value: str) -> None:
        self._s.setValue("claude_model", value)

    @property
    def cli_command(self) -> str:
        return str(self._s.value("cli_command", DEFAULT_CLI_COMMAND))

    @cli_command.setter
    def cli_command(self, value: str) -> None:
        self._s.setValue("cli_command", value)

    @property
    def claude_cli_command(self) -> str:
        return str(self._s.value("claude_cli_command", DEFAULT_CLAUDE_CLI_COMMAND))

    @claude_cli_command.setter
    def claude_cli_command(self, value: str) -> None:
        self._s.setValue("claude_cli_command", value)

    @property
    def codex_cli_command(self) -> str:
        return str(self._s.value("codex_cli_command", DEFAULT_CODEX_CLI_COMMAND))

    @codex_cli_command.setter
    def codex_cli_command(self, value: str) -> None:
        self._s.setValue("codex_cli_command", value)

    def cli_command_for(self, engine: str) -> str:
        """The shell command backing a CLI-based engine."""
        if engine == "claude_cli":
            return self.claude_cli_command
        if engine == "codex_cli":
            return self.codex_cli_command
        return self.cli_command

    def model_for_engine(self, engine: str) -> str:
        """The model this engine was last used with — "" when it has none.

        A model belongs to exactly ONE engine. Handing Codex a `sonnet` left behind by
        Claude CLI is not a graceful fallback, it is a hard 400 from the backend
        ("The 'sonnet' model is not supported when using Codex with a ChatGPT account")
        that fails every chapter. So every engine+model picker in the app resolves the
        model through here rather than keeping whatever string was in the box, and "" —
        the engine's own default — is always a safe answer.

        Lives on the config rather than in one dialog because four pickers need it (the QC
        judge and chain, Rewrite, and the Video tab's shared AI row) and they must agree.
        """
        if engine in CLI_ENGINES or engine == "lmstudio":
            return self.cli_model_for(engine)
        if engine == "claude":
            return self.claude_model
        return ""

    @property
    def lmstudio_url(self) -> str:
        return str(self._s.value("lmstudio_url", DEFAULT_LMSTUDIO_URL))

    @lmstudio_url.setter
    def lmstudio_url(self, value: str) -> None:
        self._s.setValue("lmstudio_url", value.strip() or DEFAULT_LMSTUDIO_URL)

    @property
    def tts_voice(self) -> str:
        return str(self._s.value("tts_voice", DEFAULT_TTS_VOICE))

    @tts_voice.setter
    def tts_voice(self, value: str) -> None:
        self._s.setValue("tts_voice", value.strip() or DEFAULT_TTS_VOICE)

    @property
    def tts_format(self) -> str:
        return str(self._s.value("tts_format", DEFAULT_TTS_FORMAT))

    @tts_format.setter
    def tts_format(self, value: str) -> None:
        self._s.setValue("tts_format", value)

    @property
    def workspace_tabs_vertical(self) -> bool:
        """Stack the novel tabs down the side (True) instead of across the top (False).

        Defaults to True: the label is a novel title, which is far longer than the "1. Tải
        truyện" style labels a horizontal strip is sized for, and a side column gives each
        one a usable width instead of squeezing every open novel into one row.
        """
        return self._s.value("workspace_tabs_vertical", True, type=bool)

    @workspace_tabs_vertical.setter
    def workspace_tabs_vertical(self, value: bool) -> None:
        self._s.setValue("workspace_tabs_vertical", bool(value))

    @property
    def tts_use_translation(self) -> bool:
        """Voice the translation (True) or the original text (False)."""
        return self._s.value("tts_use_translation", True, type=bool)

    @tts_use_translation.setter
    def tts_use_translation(self, value: bool) -> None:
        self._s.setValue("tts_use_translation", bool(value))

    @property
    def tts_clean_text(self) -> bool:
        """Strip special characters (emoji, decorative symbols, stray CJK, markdown)
        from chapter text before TTS so the audio reads smoothly. Vietnamese is kept.
        Only the copy fed to the engine is cleaned — stored text is untouched."""
        return self._s.value("tts_clean_text", DEFAULT_TTS_CLEAN_TEXT, type=bool)

    @tts_clean_text.setter
    def tts_clean_text(self, value: bool) -> None:
        self._s.setValue("tts_clean_text", bool(value))

    @property
    def video_qr_image(self) -> str:
        """Path to the donation QR image drawn beside the logo on every video. "" = off."""
        return str(self._s.value("video_qr_image", ""))

    @video_qr_image.setter
    def video_qr_image(self, value: str) -> None:
        self._s.setValue("video_qr_image", value)

    @property
    def video_chapter_prefix(self) -> str:
        """Text before each chapter line of the description's index ("Tóm tắt: " by
        default; "" = none). Per novel in the video tab, seeded from this."""
        from noveltrans.video_settings import DEFAULT_CHAPTER_PREFIX, clean_chapter_prefix

        return clean_chapter_prefix(
            self._s.value("video_chapter_prefix", DEFAULT_CHAPTER_PREFIX, type=str))

    @video_chapter_prefix.setter
    def video_chapter_prefix(self, value: str) -> None:
        from noveltrans.video_settings import clean_chapter_prefix

        self._s.setValue("video_chapter_prefix", clean_chapter_prefix(value))

    @property
    def video_title_tag(self) -> str:
        """The stream tag before a VTuber video's title, on the video and on YouTube
        ("【READING】" by default; "" = none)."""
        return str(self._s.value("video_title_tag", "【READING】"))

    @video_title_tag.setter
    def video_title_tag(self, value: str) -> None:
        value = (value or "").strip()
        old = self.video_title_tag
        if old and old != value and old not in self.video_title_tags_used:
            self._s.setValue("video_title_tags_used", [*self.video_title_tags_used, old])
        self._s.setValue("video_title_tag", value)

    @property
    def video_title_tags_used(self) -> list[str]:
        """Earlier tags, so titles made with them are still recognised on a rename."""
        value = self._s.value("video_title_tags_used", [])
        if isinstance(value, str):
            value = [value]
        return [str(v) for v in (value or []) if str(v).strip()]

    def register_title_tags(self) -> None:
        from noveltrans.rename import register_title_tag

        for tag in (self.video_title_tag, *self.video_title_tags_used):
            register_title_tag(tag)

    @property
    def video_qr_bank(self) -> str:
        """Bank name printed under the QR card (e.g. "TECHCOMBANK")."""
        return str(self._s.value("video_qr_bank", ""))

    @video_qr_bank.setter
    def video_qr_bank(self, value: str) -> None:
        self._s.setValue("video_qr_bank", value)

    @property
    def video_qr_account(self) -> str:
        """Account number printed under the QR card."""
        return str(self._s.value("video_qr_account", ""))

    @video_qr_account.setter
    def video_qr_account(self, value: str) -> None:
        self._s.setValue("video_qr_account", value)

    @property
    def tts_clean_extra_remove(self) -> str:
        """Extra characters to strip before TTS, on top of the automatic cleaning.
        Only affects characters that would otherwise be kept (e.g. "()" so parentheses
        aren't voiced) — anything already stripped is unaffected."""
        return str(self._s.value("tts_clean_extra_remove", ""))

    @tts_clean_extra_remove.setter
    def tts_clean_extra_remove(self, value: str) -> None:
        self._s.setValue("tts_clean_extra_remove", value)

    @property
    def tts_workers(self) -> int:
        """Parallel TTS synthesis workers. Each worker loads its own ~334MB
        VieNeu engine, so N workers ≈ N×334MB RAM. 1 = sequential (default)."""
        return max(1, self._s.value("tts_workers", DEFAULT_TTS_WORKERS, type=int))

    @tts_workers.setter
    def tts_workers(self, value: int) -> None:
        self._s.setValue("tts_workers", max(1, int(value)))

    @property
    def tts_gap_seconds(self) -> float:
        """Silence between chunks/paragraphs in the audio (seconds). Default 0.4."""
        return _clamp(self._s.value("tts_gap_seconds", DEFAULT_TTS_GAP, type=float), 0.0, 2.0)

    @tts_gap_seconds.setter
    def tts_gap_seconds(self, value: float) -> None:
        self._s.setValue("tts_gap_seconds", _clamp(float(value), 0.0, 2.0))

    @property
    def tts_speed(self) -> float:
        """Playback tempo, applied via ffmpeg atempo (pitch-preserving). 1.0 = normal."""
        return _clamp(self._s.value("tts_speed", DEFAULT_TTS_SPEED, type=float), 0.5, 2.0)

    @tts_speed.setter
    def tts_speed(self, value: float) -> None:
        self._s.setValue("tts_speed", _clamp(float(value), 0.5, 2.0))

    @property
    def tts_volume(self) -> float:
        """Linear gain on the rendered audio. 1.0 = unchanged; >1.0 may clip."""
        return _clamp(self._s.value("tts_volume", DEFAULT_TTS_VOLUME, type=float), 0.1, 3.0)

    @tts_volume.setter
    def tts_volume(self, value: float) -> None:
        self._s.setValue("tts_volume", _clamp(float(value), 0.1, 3.0))

    @property
    def tts_temperature(self) -> float:
        """VieNeu expressiveness. 0.0 = unset (pass nothing → the model's own default);
        higher = more varied delivery, lower = steadier."""
        return _clamp(self._s.value("tts_temperature", DEFAULT_TTS_TEMPERATURE, type=float), 0.0, 1.5)

    @tts_temperature.setter
    def tts_temperature(self, value: float) -> None:
        self._s.setValue("tts_temperature", _clamp(float(value), 0.0, 1.5))

    @property
    def tts_precision(self) -> str:
        """VieNeu model precision on the CPU/ONNX path. "int8" = fast default,
        "fp32" = higher quality (slower, larger download). Unknown values → int8."""
        value = str(self._s.value("tts_precision", DEFAULT_TTS_PRECISION))
        return value if value in TTS_PRECISIONS else DEFAULT_TTS_PRECISION

    @tts_precision.setter
    def tts_precision(self, value: str) -> None:
        self._s.setValue(
            "tts_precision", value if value in TTS_PRECISIONS else DEFAULT_TTS_PRECISION
        )

    @property
    def tts_device(self) -> str:
        """VieNeu inference backend: "cpu" (ONNX, works everywhere) or "cuda" (needs
        an NVIDIA GPU + the optional `tts-gpu` extra). Unknown values → cpu -- callers
        must not assume a stored "cuda" is still usable on this machine (see
        `noveltrans.tts.gpu.cuda_available`)."""
        value = str(self._s.value("tts_device", DEFAULT_TTS_DEVICE))
        return value if value in TTS_DEVICES else DEFAULT_TTS_DEVICE

    @tts_device.setter
    def tts_device(self, value: str) -> None:
        self._s.setValue(
            "tts_device", value if value in TTS_DEVICES else DEFAULT_TTS_DEVICE
        )

    @property
    def tts_style(self) -> str:
        """Reading style, independent of voice: tu_nhien / doc_truyen / tin_tuc.
        Unknown values fall back to the default (tu_nhien)."""
        value = str(self._s.value("tts_style", DEFAULT_TTS_STYLE))
        valid = {sid for sid, _ in TTS_STYLES}
        return value if value in valid else DEFAULT_TTS_STYLE

    @tts_style.setter
    def tts_style(self, value: str) -> None:
        valid = {sid for sid, _ in TTS_STYLES}
        self._s.setValue("tts_style", value if value in valid else DEFAULT_TTS_STYLE)

    @property
    def video_image_path(self) -> str:
        """Last-used background image for the 'Xuất video' export ("" = none yet)."""
        return str(self._s.value("video_image_path", ""))

    @video_image_path.setter
    def video_image_path(self, value: str) -> None:
        self._s.setValue("video_image_path", value)

    @property
    def video_quality(self) -> str:
        """Video export quality/speed preset key ("high" | "fast" | "fastest")."""
        return str(self._s.value("video_quality", DEFAULT_VIDEO_QUALITY))

    @video_quality.setter
    def video_quality(self, value: str) -> None:
        self._s.setValue("video_quality", value)

    @property
    def video_encoder(self) -> str:
        """Video export codec: "libx264" (CPU, default) or "h264_nvenc" (NVIDIA GPU).
        Unknown values fall back to libx264 -- callers must not assume the stored value
        is still usable on this machine (see `noveltrans.tts.video.nvenc_available`)."""
        value = str(self._s.value("video_encoder", DEFAULT_VIDEO_ENCODER))
        return value if value in VIDEO_ENCODERS else DEFAULT_VIDEO_ENCODER

    @video_encoder.setter
    def video_encoder(self, value: str) -> None:
        self._s.setValue(
            "video_encoder", value if value in VIDEO_ENCODERS else DEFAULT_VIDEO_ENCODER
        )

    @property
    def video_mode(self) -> str:
        """Video export mode remembered between sessions: "all" | "range" | "batch".
        Unknown/stale values fall back to the default ("batch")."""
        value = str(self._s.value("video_mode", "batch"))
        return value if value in ("all", "range", "batch") else "batch"

    @video_mode.setter
    def video_mode(self, value: str) -> None:
        self._s.setValue("video_mode", value if value in ("all", "range", "batch") else "batch")

    @property
    def video_batch_size(self) -> int:
        """Chapters per video in "Theo lô" mode, remembered between sessions (default 10)."""
        return max(1, self._s.value("video_batch_size", 10, type=int))

    @video_batch_size.setter
    def video_batch_size(self, value: int) -> None:
        self._s.setValue("video_batch_size", max(1, int(value)))

    @property
    def video_thumbnail_image(self) -> str:
        """Base image for the auto-generated thumbnail ("" = reuse the video background)."""
        return str(self._s.value("video_thumbnail_image", ""))

    @video_thumbnail_image.setter
    def video_thumbnail_image(self, value: str) -> None:
        self._s.setValue("video_thumbnail_image", value)

    @property
    def video_bg_color(self) -> str:
        """Background color for the video player skin, as "#rrggbb" ("" = default gradient)."""
        return str(self._s.value("video_bg_color", ""))

    @video_bg_color.setter
    def video_bg_color(self, value: str) -> None:
        self._s.setValue("video_bg_color", value)

    @property
    def video_credit(self) -> str:
        """The "Tạo bởi: …" credit line in the auto-generated description."""
        return str(self._s.value("video_credit", "Fox Novel"))

    @video_credit.setter
    def video_credit(self, value: str) -> None:
        self._s.setValue("video_credit", value)

    @property
    def video_tagline(self) -> str:
        """The thumbnail subtitle line shown under "PHẦN N" ("" = none)."""
        return str(self._s.value("video_tagline", ""))

    @video_tagline.setter
    def video_tagline(self, value: str) -> None:
        self._s.setValue("video_tagline", value)

    @property
    def _llm_engine_default(self) -> str:
        """What an LLM-only feature should preselect: the user's own translator when that
        can run a free-form prompt, else CLI Agent (quota-backed, needs no API key)."""
        return self.translator if self.translator in LLM_ENGINES else "cli"

    @property
    def video_ai_engine(self) -> str:
        """LLM engine used for the video tab's AI helpers (tags, thumbnail image prompt).
        Defaults to the translator engine when that is an LLM, else CLI Agent. Google
        (translate-only) can't be used here."""
        return str(self._s.value("video_ai_engine", self._llm_engine_default))

    @video_ai_engine.setter
    def video_ai_engine(self, value: str) -> None:
        self._s.setValue("video_ai_engine", value)

    @property
    def video_ai_model(self) -> str:
        """Optional model override for the video tab's AI helpers ("" = engine default)."""
        return str(self._s.value("video_ai_model", ""))

    @video_ai_model.setter
    def video_ai_model(self, value: str) -> None:
        self._s.setValue("video_ai_model", value.strip())

    @property
    def rewrite_ai_engine(self) -> str:
        """LLM engine used to rewrite translated prose into natural Vietnamese.

        Chosen separately from the translator on purpose. The translate combo may hold
        Google, which cannot rewrite at all, and the two jobs have different cost
        profiles — translating a whole novel on the free engine and rewriting it on a
        metered one is a reasonable thing to want.
        """
        return str(self._s.value("rewrite_ai_engine", self._llm_engine_default))

    @rewrite_ai_engine.setter
    def rewrite_ai_engine(self, value: str) -> None:
        self._s.setValue("rewrite_ai_engine", value)

    @property
    def rewrite_ai_model(self) -> str:
        """Optional model override for the style rewrite ("" = engine default)."""
        return str(self._s.value("rewrite_ai_model", ""))

    @rewrite_ai_model.setter
    def rewrite_ai_model(self, value: str) -> None:
        self._s.setValue("rewrite_ai_model", value.strip())

    @property
    def address_ai_engine(self) -> str:
        """LLM engine the Xưng hô dialog uses to draft a table and fix chapters (113).

        Separate from the translator for the same reason as `rewrite_ai_engine`: the
        translate combo may hold Google, which can do neither.
        """
        return str(self._s.value("address_ai_engine", self._llm_engine_default))

    @address_ai_engine.setter
    def address_ai_engine(self, value: str) -> None:
        self._s.setValue("address_ai_engine", value)

    @property
    def address_ai_model(self) -> str:
        """Optional model override for the Xưng hô passes ("" = engine default)."""
        return str(self._s.value("address_ai_model", ""))

    @address_ai_model.setter
    def address_ai_model(self, value: str) -> None:
        self._s.setValue("address_ai_model", value.strip())

    @property
    def auto_detect_address(self) -> bool:
        """Auto-detect missing xưng hô pairs from the source text per chapter during
        translation and merge them into `address.json` (feature 113)."""
        return self._s.value("auto_detect_address", True, type=bool)

    @auto_detect_address.setter
    def auto_detect_address(self, value: bool) -> None:
        self._s.setValue("auto_detect_address", bool(value))

    # ---- translation quality control (feature 084) ------------------------

    @property
    def qc_enabled(self) -> bool:
        """Check every fresh translation and re-translate the failures automatically.

        **Off by default, and that matters.** With it off, `TranslateWorker` takes exactly
        the path it always did — no detector runs, no verdict is written, and a chapter that
        translates acceptably today cannot start failing. Turning it on also turns on a cost:
        see `qc_use_llm_judge`.
        """
        return self._s.value("qc_enabled", False, type=bool)

    @qc_enabled.setter
    def qc_enabled(self, value: bool) -> None:
        self._s.setValue("qc_enabled", bool(value))

    @property
    def qc_use_llm_judge(self) -> bool:
        """Ask an LLM whether the prose reads as everyday Vietnamese, not "convert".

        On by default because dense Hán-Việt is the failure that prompted the feature, and
        no cheap signal can catch it (`translators/qc.py` explains why). The price is one
        extra engine call per chapter — turn it off for a free, offline check that still
        catches English, leftover Chinese, empty, truncated and refused translations.
        """
        return self._s.value("qc_use_llm_judge", True, type=bool)

    @qc_use_llm_judge.setter
    def qc_use_llm_judge(self, value: bool) -> None:
        self._s.setValue("qc_use_llm_judge", bool(value))

    @property
    def qc_check_address(self) -> bool:
        """Also ask the QC judge engine whether dialogue follows the novel's address table
        (feature 113). Off by default: one extra engine call per chapter that has table
        characters in it, and only meaningful once the user has written a table."""
        return self._s.value("qc_check_address", False, type=bool)

    @qc_check_address.setter
    def qc_check_address(self, value: bool) -> None:
        self._s.setValue("qc_check_address", bool(value))

    @property
    def qc_ai_engine(self) -> str:
        """LLM engine that judges the prose. Separate from the translator, like
        `rewrite_ai_engine`: judging with a second opinion is the point of the feature."""
        return str(self._s.value("qc_ai_engine", self._llm_engine_default))

    @qc_ai_engine.setter
    def qc_ai_engine(self, value: str) -> None:
        self._s.setValue("qc_ai_engine", value)

    @property
    def qc_ai_model(self) -> str:
        """Optional model override for the QC judge ("" = engine default)."""
        return str(self._s.value("qc_ai_model", ""))

    @qc_ai_model.setter
    def qc_ai_model(self, value: str) -> None:
        self._s.setValue("qc_ai_model", value.strip())

    @property
    def qc_engine_chain(self) -> list[tuple[str, str, int]]:
        """Which engines re-translate a failed chapter, in order, and how many tries each.

        `[("cli", "", 2), ("claude_cli", "sonnet", 2)]` means "agy twice, then Claude CLI on
        sonnet twice". An empty list means "just the engine the Translate tab is set to",
        which is the obvious behaviour for someone who switched QC on without configuring
        anything.

        Entries carry a MODEL as well as an engine key because `cli`, `claude_cli` and
        `codex_cli` are the same class over different commands and each has its own model
        box — without it,
        "sonnet then haiku" would be inexpressible.

        Validated on read, like every other list here: a stale or hand-edited entry degrades
        to a shorter chain, never to a crash.
        """
        raw = self._s.value("qc_engine_chain", [])
        if isinstance(raw, str):  # QSettings collapses a one-item list to a bare string
            raw = [raw]
        chain: list[tuple[str, str, int]] = []
        for item in list(raw or []):
            parts = str(item).split("|")
            engine = parts[0].strip() if parts else ""
            if engine not in TRANSLATORS:
                continue  # an engine this build does not have is dropped, not fatal
            model = parts[1].strip() if len(parts) > 1 else ""
            try:
                attempts = int(parts[2]) if len(parts) > 2 and parts[2].strip() else DEFAULT_QC_ATTEMPTS
            except ValueError:
                attempts = DEFAULT_QC_ATTEMPTS
            chain.append((engine, model, int(_clamp(attempts, 1, MAX_QC_ATTEMPTS))))
        return chain

    @qc_engine_chain.setter
    def qc_engine_chain(self, value) -> None:
        self._s.setValue(
            "qc_engine_chain",
            [f"{engine}|{model}|{int(attempts)}" for engine, model, attempts in (value or [])],
        )

    # ---- Telegram progress reporting (feature 085) ------------------------

    @property
    def telegram_enabled(self) -> bool:
        """Report long jobs to a Telegram bot, and answer commands sent back to it."""
        return self._s.value("telegram_enabled", False, type=bool)

    @telegram_enabled.setter
    def telegram_enabled(self, value: bool) -> None:
        self._s.setValue("telegram_enabled", bool(value))

    @property
    def telegram_token(self) -> str:
        """The bot token from @BotFather. Empty = the feature cannot run."""
        return str(self._s.value("telegram_token", "")).strip()

    @telegram_token.setter
    def telegram_token(self, value: str) -> None:
        self._s.setValue("telegram_token", str(value or "").strip())

    @property
    def telegram_chat_id(self) -> str:
        """The ONE chat that may command this app.

        Not merely where messages go: `notify.Update.authorised` refuses every command from
        any other chat. A bot is reachable by anyone who finds it, so this is the security
        boundary, and an empty value disables commands entirely rather than allowing all.
        """
        return str(self._s.value("telegram_chat_id", "")).strip()

    @telegram_chat_id.setter
    def telegram_chat_id(self, value: str) -> None:
        self._s.setValue("telegram_chat_id", str(value or "").strip())

    @property
    def telegram_machine_name(self) -> str:
        """Which machine a message came from — defaults to this computer's own name.

        Sending is NOT exclusive on the Bot API, so two machines can report into one chat
        with one token. Without a label those two streams are unreadable.
        """
        from noveltrans.notify import default_machine_name

        stored = str(self._s.value("telegram_machine_name", "")).strip()
        return stored or default_machine_name()

    @telegram_machine_name.setter
    def telegram_machine_name(self, value: str) -> None:
        self._s.setValue("telegram_machine_name", str(value or "").strip())

    @property
    def telegram_accept_commands(self) -> bool:
        """Whether THIS machine listens for /status, /pause and /resume.

        `getUpdates` allows exactly one consumer per bot, so two machines sharing a token
        would knock each other off (HTTP 409) and neither would answer reliably. Turn this
        off on the second machine: it still reports progress — sending has no such limit —
        and the first machine keeps answering commands.
        """
        return self._s.value("telegram_accept_commands", True, type=bool)

    @telegram_accept_commands.setter
    def telegram_accept_commands(self, value: bool) -> None:
        self._s.setValue("telegram_accept_commands", bool(value))

    @property
    def telegram_update_seconds(self) -> int:
        """How often a running job's message is refreshed. Clamped: an edit per second
        would hit Telegram's rate limit and tell the user nothing new."""
        return int(_clamp(int(self._s.value("telegram_update_seconds", 120)), 30, 3600))

    @telegram_update_seconds.setter
    def telegram_update_seconds(self, value: int) -> None:
        self._s.setValue("telegram_update_seconds", int(_clamp(int(value), 30, 3600)))

    @property
    def telegram_announce_after(self) -> int:
        """A job must run this long before it is announced at all.

        This is what keeps a twenty-second export from buzzing a phone, without a per-job
        allow-list that every new worker would have to be added to.
        """
        return int(_clamp(int(self._s.value("telegram_announce_after", 60)), 0, 3600))

    @telegram_announce_after.setter
    def telegram_announce_after(self, value: int) -> None:
        self._s.setValue("telegram_announce_after", int(_clamp(int(value), 0, 3600)))

    @property
    def video_font(self) -> str:
        """Video title font key (see VIDEO_FONTS). Unknown/stale values → default."""
        from noveltrans.tts.video import DEFAULT_VIDEO_FONT, VIDEO_FONTS

        value = str(self._s.value("video_font", DEFAULT_VIDEO_FONT))
        return value if value in VIDEO_FONTS else DEFAULT_VIDEO_FONT

    @video_font.setter
    def video_font(self, value: str) -> None:
        self._s.setValue("video_font", value)

    @property
    def video_thumbnail_font(self) -> str:
        """Font key for the thumbnail (Ảnh bìa) text, chosen independently of the video font.
        Defaults to Nunito — a soft, rounded face with full Vietnamese coverage. Unknown/stale
        values fall back to that default."""
        from noveltrans.tts.video import VIDEO_FONTS

        value = str(self._s.value("video_thumbnail_font", "nunito"))
        return value if value in VIDEO_FONTS else "nunito"

    @video_thumbnail_font.setter
    def video_thumbnail_font(self, value: str) -> None:
        self._s.setValue("video_thumbnail_font", value)

    @property
    def video_thumbnail_title_pos(self) -> tuple[float, float]:
        """Where the novel title sits on the cover — (x, y) fractions of the frame, the
        title block's top-left anchor. Adjusted in the thumbnail editor, applied to every
        rendered cover. Defaults reproduce the original fixed layout."""
        from noveltrans.tts.thumbnail import DEFAULT_TITLE_POS

        x = _clamp(self._s.value("video_thumbnail_title_x", DEFAULT_TITLE_POS[0], type=float), 0.0, 1.0)
        y = _clamp(self._s.value("video_thumbnail_title_y", DEFAULT_TITLE_POS[1], type=float), 0.0, 1.0)
        return (x, y)

    @video_thumbnail_title_pos.setter
    def video_thumbnail_title_pos(self, value: tuple[float, float]) -> None:
        self._s.setValue("video_thumbnail_title_x", _clamp(float(value[0]), 0.0, 1.0))
        self._s.setValue("video_thumbnail_title_y", _clamp(float(value[1]), 0.0, 1.0))

    @property
    def video_thumbnail_part_pos(self) -> tuple[float, float]:
        """Where the "PHẦN N" block sits — (x, y) fractions of the frame, its top-centre
        anchor (x is the centre). Adjusted in the thumbnail editor, applied to every cover."""
        from noveltrans.tts.thumbnail import DEFAULT_PART_POS

        x = _clamp(self._s.value("video_thumbnail_part_x", DEFAULT_PART_POS[0], type=float), 0.0, 1.0)
        y = _clamp(self._s.value("video_thumbnail_part_y", DEFAULT_PART_POS[1], type=float), 0.0, 1.0)
        return (x, y)

    @video_thumbnail_part_pos.setter
    def video_thumbnail_part_pos(self, value: tuple[float, float]) -> None:
        self._s.setValue("video_thumbnail_part_x", _clamp(float(value[0]), 0.0, 1.0))
        self._s.setValue("video_thumbnail_part_y", _clamp(float(value[1]), 0.0, 1.0))

    def _text_scale(self, key: str) -> float:
        """One thumbnail text-size multiplier, clamped to the renderer's own bounds.

        Clamped on read as well as write so a hand-edited settings file — or one written
        by a future build with wider bounds — can't produce an unreadable cover.
        """
        from noveltrans.tts.thumbnail import (
            DEFAULT_TEXT_SCALE,
            MAX_TEXT_SCALE,
            MIN_TEXT_SCALE,
        )

        raw = self._s.value(key, DEFAULT_TEXT_SCALE, type=float)
        return _clamp(raw, MIN_TEXT_SCALE, MAX_TEXT_SCALE)

    def _set_text_scale(self, key: str, value: float) -> None:
        from noveltrans.tts.thumbnail import MAX_TEXT_SCALE, MIN_TEXT_SCALE

        self._s.setValue(key, _clamp(float(value), MIN_TEXT_SCALE, MAX_TEXT_SCALE))

    @property
    def video_thumbnail_title_text(self) -> str:
        """The novel title as laid out for the cover, with the user's line breaks.

        "" = auto-wrap the display name. Per novel in practice (an identity key — see
        `noveltrans.video_settings`); this global value exists only so `snapshot` can
        read every key, and nothing writes it.
        """
        return str(self._s.value("video_thumbnail_title_text", ""))

    @video_thumbnail_title_text.setter
    def video_thumbnail_title_text(self, value: str) -> None:
        self._s.setValue("video_thumbnail_title_text", str(value or ""))

    @property
    def video_title_order(self) -> str:
        """Video title order: "name_first" ("{tên} - Phần N") or "part_first".

        Per novel in practice (an identity key); this global value exists only so
        `video_settings.snapshot` can read every key. Validated on read.
        """
        from noveltrans.tts.video import DEFAULT_TITLE_ORDER, TITLE_ORDERS

        value = str(self._s.value("video_title_order", DEFAULT_TITLE_ORDER))
        return value if value in TITLE_ORDERS else DEFAULT_TITLE_ORDER

    @video_title_order.setter
    def video_title_order(self, value: str) -> None:
        self._s.setValue("video_title_order", str(value or ""))

    @property
    def video_thumbnail_title_scale(self) -> float:
        """Size multiplier for the novel title on the cover. 1.0 = the original layout."""
        return self._text_scale("video_thumbnail_title_scale")

    @video_thumbnail_title_scale.setter
    def video_thumbnail_title_scale(self, value: float) -> None:
        self._set_text_scale("video_thumbnail_title_scale", value)

    @property
    def video_thumbnail_part_scale(self) -> float:
        """Size multiplier for the "PHẦN N" text on the cover. 1.0 = the original layout."""
        return self._text_scale("video_thumbnail_part_scale")

    @video_thumbnail_part_scale.setter
    def video_thumbnail_part_scale(self, value: float) -> None:
        self._set_text_scale("video_thumbnail_part_scale", value)

    @property
    def video_thumbnail_tagline_scale(self) -> float:
        """Size multiplier for the tagline on the cover. 1.0 = the original layout.

        The renderer still shrinks the tagline further if it would overflow one line."""
        return self._text_scale("video_thumbnail_tagline_scale")

    @video_thumbnail_tagline_scale.setter
    def video_thumbnail_tagline_scale(self, value: float) -> None:
        self._set_text_scale("video_thumbnail_tagline_scale", value)

    @property
    def video_title_scale(self) -> float:
        """Size multiplier for the novel title burned into the video itself (the "now
        playing" album line) — distinct from `video_thumbnail_title_scale`, which only
        affects the cover image. 1.0 = the original layout."""
        from noveltrans.tts.video import DEFAULT_TITLE_SCALE, MAX_TITLE_SCALE, MIN_TITLE_SCALE

        raw = self._s.value("video_title_scale", DEFAULT_TITLE_SCALE, type=float)
        return _clamp(raw, MIN_TITLE_SCALE, MAX_TITLE_SCALE)

    @video_title_scale.setter
    def video_title_scale(self, value: float) -> None:
        from noveltrans.tts.video import MAX_TITLE_SCALE, MIN_TITLE_SCALE

        self._s.setValue("video_title_scale", _clamp(float(value), MIN_TITLE_SCALE, MAX_TITLE_SCALE))

    @property
    def video_photo_focus(self) -> tuple[float, float]:
        """Which part of the background image the small photo frame shows — (fx, fy) in
        [0, 1], where the crop sits within the spare image (0.5, 0.5 = centred). Set by
        dragging on the photo in the preview window. A per-novel identity setting (see
        `video_settings`); this global value only seeds `snapshot()`."""
        from noveltrans.tts.player_skin import DEFAULT_PHOTO_FOCUS, clamp_photo_focus

        return clamp_photo_focus((
            self._s.value("video_photo_focus_x", DEFAULT_PHOTO_FOCUS[0]),
            self._s.value("video_photo_focus_y", DEFAULT_PHOTO_FOCUS[1]),
        ))

    @video_photo_focus.setter
    def video_photo_focus(self, value: tuple[float, float]) -> None:
        from noveltrans.tts.player_skin import clamp_photo_focus

        fx, fy = clamp_photo_focus(value)
        self._s.setValue("video_photo_focus_x", fx)
        self._s.setValue("video_photo_focus_y", fy)

    @property
    def video_photo_zoom(self) -> float:
        """Zoom of the background image inside the small photo frame — 1.0 just covers the
        frame, up to 3.0. Per-novel identity setting, like `video_photo_focus`."""
        from noveltrans.tts.player_skin import DEFAULT_PHOTO_ZOOM, clamp_photo_zoom

        return clamp_photo_zoom(self._s.value("video_photo_zoom", DEFAULT_PHOTO_ZOOM))

    @video_photo_zoom.setter
    def video_photo_zoom(self, value: float) -> None:
        from noveltrans.tts.player_skin import clamp_photo_zoom

        self._s.setValue("video_photo_zoom", clamp_photo_zoom(value))

    @property
    def video_burn_subtitles(self) -> bool:
        """Burn the narration subtitles into the video as well as writing the .srt.

        Off by default: it changes what every future render looks like, and the existing
        look is what users have already published.
        """
        return self._s.value("video_burn_subtitles", False, type=bool)

    @video_burn_subtitles.setter
    def video_burn_subtitles(self, value: bool) -> None:
        self._s.setValue("video_burn_subtitles", bool(value))

    @property
    def video_commentary(self) -> bool:
        """Open each part with an AI-written intro and close it with the channel's
        commentary (feature 140). On by default: without original commentary YouTube
        flags narrated novels as reused content."""
        return self._s.value("video_commentary", True, type=bool)

    @video_commentary.setter
    def video_commentary(self, value: bool) -> None:
        self._s.setValue("video_commentary", bool(value))

    @property
    def video_chapter_notes(self) -> bool:
        """Add the channel's short note (`video_note_seconds`) after every few chapters. Off by
        default."""
        return self._s.value("video_chapter_notes", False, type=bool)

    @video_chapter_notes.setter
    def video_chapter_notes(self, value: bool) -> None:
        self._s.setValue("video_chapter_notes", bool(value))

    @property
    def video_notes_in_index(self) -> bool:
        """List each note between chapters as its own line in the description index
        ("Bình luận về: …"). Off by default: the index stays one line per chapter."""
        return self._s.value("video_notes_in_index", False, type=bool)

    @video_notes_in_index.setter
    def video_notes_in_index(self, value: bool) -> None:
        self._s.setValue("video_notes_in_index", bool(value))

    @property
    def video_note_seconds(self) -> tuple[int, int]:
        """(min, max) seconds the AI aims each note between chapters at (Settings).
        Default 30–45 s; equal values ask for one length."""
        from noveltrans.tts.chapter_notes import NOTE_TARGET_SECONDS, clamp_target

        lo = self._s.value("video_note_seconds_min", NOTE_TARGET_SECONDS[0], type=int)
        hi = self._s.value("video_note_seconds_max", NOTE_TARGET_SECONDS[1], type=int)
        return clamp_target((lo, hi))

    @video_note_seconds.setter
    def video_note_seconds(self, value) -> None:
        from noveltrans.tts.chapter_notes import clamp_target

        lo, hi = clamp_target(value)
        self._s.setValue("video_note_seconds_min", lo)
        self._s.setValue("video_note_seconds_max", hi)

    @property
    def video_chapter_notes_every(self) -> int:
        """How many chapters each note between chapters follows (1–50)."""
        return max(1, min(50, self._s.value("video_chapter_notes_every", 1, type=int)))

    @video_chapter_notes_every.setter
    def video_chapter_notes_every(self, value: int) -> None:
        self._s.setValue("video_chapter_notes_every", max(1, min(50, int(value))))

    @property
    def video_show_bars(self) -> bool:
        """Draw the audio-driven "sound bars" in the player.

        On by default — it is the look every video so far has had. Turning it off makes
        the render ~10% faster and the file ~25% smaller, and hands the strip the bars
        occupied to the chapter title, which can then wrap wider before it has to shrink.
        """
        return self._s.value("video_show_bars", True, type=bool)

    @video_show_bars.setter
    def video_show_bars(self, value: bool) -> None:
        self._s.setValue("video_show_bars", bool(value))

    @property
    def video_layout(self) -> str:
        """The video layout: "player" (the music player) or "vtuber" (avatar + chat).

        An unknown stored value reads as the default, so a value from a newer build can
        never reach the renderer.
        """
        from noveltrans.tts.video import DEFAULT_VIDEO_LAYOUT, VIDEO_LAYOUTS

        value = str(self._s.value("video_layout", DEFAULT_VIDEO_LAYOUT))
        return value if value in VIDEO_LAYOUTS else DEFAULT_VIDEO_LAYOUT

    @video_layout.setter
    def video_layout(self, value: str) -> None:
        self._s.setValue("video_layout", str(value))

    @property
    def video_thumbnail_title_align(self) -> str:
        """Which edge the cover title's lines are flush against: "left" or "right".

        Validated on read as well as write — an unrecognised stored value reads as the
        default rather than reaching the renderer, so a hand-edited settings file can't
        produce a cover nobody asked for.
        """
        from noveltrans.tts.thumbnail import DEFAULT_TITLE_ALIGN, TITLE_ALIGNS

        value = str(self._s.value("video_thumbnail_title_align", DEFAULT_TITLE_ALIGN))
        return value if value in TITLE_ALIGNS else DEFAULT_TITLE_ALIGN

    @video_thumbnail_title_align.setter
    def video_thumbnail_title_align(self, value: str) -> None:
        from noveltrans.tts.thumbnail import DEFAULT_TITLE_ALIGN, TITLE_ALIGNS

        value = str(value or "").strip().lower()
        self._s.setValue(
            "video_thumbnail_title_align",
            value if value in TITLE_ALIGNS else DEFAULT_TITLE_ALIGN,
        )

    @property
    def keep_awake_enabled(self) -> bool:
        """Keep the Mac awake while a download/translate/TTS/merge/video job is running."""
        return self._s.value("keep_awake_enabled", True, type=bool)

    @keep_awake_enabled.setter
    def keep_awake_enabled(self, value: bool) -> None:
        self._s.setValue("keep_awake_enabled", bool(value))

    def cli_model_for(self, engine: str) -> str:
        """Model override for a CLI-based engine ("" = the CLI's own default)."""
        return str(self._s.value(f"{engine}_model", ""))

    def set_cli_model_for(self, engine: str, value: str) -> None:
        self._s.setValue(f"{engine}_model", value.strip())

    @property
    def window_geometry(self):
        return self._s.value("window_geometry")

    @window_geometry.setter
    def window_geometry(self, value) -> None:
        self._s.setValue("window_geometry", value)

    def sort_state(self, list_id: str, column_count: int):
        """The remembered `(column, ascending)` for one list, or None.

        A **pair** of settings per list rather than a property per list: there are eight
        sortable lists and `config.py` is long enough.

        Per user, not per novel. A sort preference is about how someone reads a table, not
        about the novel — storing it in `meta.json` would make the video tab re-sort itself
        every time you switched novels. (Contrast `video_settings`, which is per-novel for
        exactly the opposite reason.)

        `column_count` is a shape check, not decoration: the stored value is a column
        *index*, so inserting a column in a future release would silently re-point every
        saved sort at a different meaning. A changed count drops the saved state and falls
        back to the list's default — cheap insurance against a bug nobody could see.
        """
        raw = self._s.value(f"sort/{list_id}", "")
        parts = str(raw).split(",")
        if len(parts) != 3:
            return None
        try:
            column, ascending, saved_count = int(parts[0]), parts[1] == "1", int(parts[2])
        except ValueError:
            return None
        if saved_count != column_count or not 0 <= column < column_count:
            return None
        return column, ascending

    def set_sort_state(self, list_id: str, column: int, ascending: bool, column_count: int) -> None:
        self._s.setValue(
            f"sort/{list_id}", f"{int(column)},{1 if ascending else 0},{int(column_count)}"
        )

    def sync(self) -> None:
        self._s.sync()
