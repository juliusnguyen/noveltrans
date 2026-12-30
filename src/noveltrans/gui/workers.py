"""Background QThread workers.

Workers never touch Qt widgets and never share a NovelProject/sqlite
connection across threads: they receive a *path* and open their own
NovelProject inside run(). The GUI keeps its own read connection.
"""

from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from PySide6.QtCore import QThread, Signal

from noveltrans.epub_import import read_epub
from noveltrans.errors import (
    CoverError,
    DailyLimitError,
    NovelTransError,
    RateLimitedError,
    UnsupportedSiteError,
)
from noveltrans.gui.pause import PauseGate
from noveltrans.models import (
    AUDIO_SOURCE_DOWNLOADED,
    QC_STATUS_FAIL,
    QC_STATUS_OK,
    ChapterRef,
)
from noveltrans.scrapers import adapter_for_url
from noveltrans.scrapers.base import HttpClient
from noveltrans.storage import Library, NovelProject

# Some sites (e.g. medoctruyen.vn) throttle after a few chapters read quickly.
# On a rate-limit signal the download waits, then retries the same chapter.
_RATE_LIMIT_WAIT_SECONDS = 60
_RATE_LIMIT_MAX_RETRIES = 8


class PausableWorker(QThread):
    """A long batch worker that can be stopped, or held between items.

    Pause deliberately holds at the SAME points that already test `_cancelled` — the
    boundary between one chapter/part and the next. The item in flight always finishes,
    so nothing is ever half-written and resuming costs nothing. The price is that pause
    is not instant: a TTS chapter takes ~a minute, and a single ffmpeg merge or video
    encode can take far longer (see the `cancelled=` hand-offs, which must NOT gate).

    Translation QC (`translators/qc.py`) refines this ONE step further without breaking it:
    its retry loop also polls `should_stop` BETWEEN attempts, never mid-request. With QC on,
    "one item" can be eight engine calls and ten minutes, and a Dừng that takes that long
    reads as a hang — so the invariant is kept at the request level (nothing half-written)
    while cancel stays roughly as responsive as it has always felt. The chapter-boundary
    checkpoint below, which is also where pause holds, is unchanged.

    `cancel()` resumes the gate. That one line is why quitting with a paused job works:
    every tab's `shutdown()` calls `cancel()` and then `wait()` on the thread for up to
    two minutes, so a gate that stayed shut through a cancel would freeze the GUI thread
    and then abandon a running QThread. `PauseGate.wait` polls as well, so the two guards
    are independent (see `gui/pause.py`).
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancelled = False
        self._gate = PauseGate()

    def cancel(self) -> None:
        self._cancelled = True
        self._gate.resume()  # never let a paused worker outlive its cancel

    def pause(self) -> None:
        self._gate.pause()

    def resume(self) -> None:
        self._gate.resume()

    def is_paused(self) -> bool:
        # A cancelled worker is on its way out, not paused, however the gate looks.
        return self._gate.paused and not self._cancelled

    def _checkpoint(self) -> bool:
        """Hold here while paused. True means the run should stop (cancelled)."""
        if self._cancelled:
            return True
        self._gate.wait(lambda: self._cancelled)
        return self._cancelled


class ScanWorker(QThread):
    """Fetch metadata + TOC for a URL and create/refresh the project."""

    progress = Signal(str)  # human-readable status (e.g. "opening a browser…")
    scanned = Signal(str, object, int)  # project path, NovelMeta, chapter count
    failed = Signal(str)

    def __init__(
        self, url: str, library_dir: Path, delay: float, cookies: str = "", parent=None
    ):
        super().__init__(parent)
        self.url = url
        self.library_dir = library_dir
        self.delay = delay
        self.cookies = cookies

    def run(self) -> None:
        adapter = None
        try:
            client = HttpClient(delay_seconds=self.delay)
            adapter = adapter_for_url(self.url, client)
            if adapter is None:
                raise UnsupportedSiteError(
                    f"Chưa hỗ trợ trang web này: {self.url}"
                )
            # Unconditional: the caller resolved which site's cookie this is
            # (`AppConfig.cookies_for_url`), and `set_cookies` ignores a blank string.
            client.set_cookies(self.cookies)
            adapter.on_status = self.progress.emit
            meta = adapter.fetch_metadata(self.url)
            refs = adapter.fetch_chapter_list(self.url)

            library = Library(self.library_dir)
            # Look the project up by BOTH the pasted URL and the adapter's canonical one.
            # Adapters that canonicalise (bookqq folds /book-read/<id>/<n> to the detail
            # page; giatocvuongtai normalises its slug) store the canonical form in
            # meta.url, while find_by_url is exact string equality — so a re-scan pasted
            # from a chapter page would miss the existing project, fall through to
            # create_project, and NovelProject.create overwrites meta.json wholesale,
            # discarding translated_title, tags, thumbnail_prompt and video_settings.
            # Chapter content survives (replace_toc preserves it) but everything
            # refresh_meta exists to protect would be gone.
            existing = library.find_by_url(self.url) or library.find_by_url(meta.url)
            if existing is not None:
                project = NovelProject.open(existing)
                project.replace_toc(refs)  # pick up newly published chapters
                project.refresh_meta(meta)  # …and a corrected title/author/description
            else:
                project = library.create_project(meta, refs)
            path = str(project.path)
            project.close()
            self.scanned.emit(path, meta, len(refs))
        except NovelTransError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # unexpected — still must not crash the app
            self.failed.emit(f"Lỗi không mong đợi: {exc!r}")
        finally:
            if adapter is not None:
                adapter.close()  # 69shuba holds a browser; don't leak it


class EpubReadWorker(QThread):
    """Parse an EPUB file. Read-only: nothing reaches the library until the user confirms."""

    parsed = Signal(object)  # EpubBook
    failed = Signal(str)

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.path = path
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def run(self) -> None:
        try:
            book = read_epub(Path(self.path), lambda: self.cancelled)
        except NovelTransError as exc:
            message = str(exc)
        except Exception as exc:  # unexpected — still must not crash the app
            message = f"Lỗi không mong đợi: {exc!r}"
        else:
            if book is not None and not self.cancelled:
                self.parsed.emit(book)
            return
        if not self.cancelled:
            self.failed.emit(message)


def engine_label(engine_name: str, model: str = "", cli_command: str = "") -> str:
    """Human-readable record of what translated a chapter, e.g. 'CLI (agy)'.

    One definition, shared by `TranslateWorker` and every engine in a QC chain — the label
    is written into `chapters.translator`, so two spellings of the same engine would show up
    in the user's own table as two different engines.
    """
    if engine_name == "google":
        return "Google Translate"
    if engine_name == "claude":
        return f"Claude API ({model})" if model else "Claude API"
    if engine_name == "lmstudio":
        return f"LM Studio ({model})" if model else "LM Studio"
    parts = (cli_command or "").split()
    binary = parts[0] if parts else engine_name
    return f"CLI ({binary}, {model})" if model else f"CLI ({binary})"


@dataclass
class QcEngineSpec:
    """One engine a QC chain may use, with everything needed to build it.

    Carries its own credentials because a chain mixes engines: "agy twice, then Claude API"
    needs the CLI command for one and the API key for the other.
    """

    engine_name: str
    model: str = ""
    attempts: int = 2
    api_key: str = ""
    cli_command: str = ""
    base_url: str = ""

    @property
    def label(self) -> str:
        return engine_label(self.engine_name, self.model, self.cli_command)

    def build(self, request_delay: float = 1.0):
        """Construct the translator. Raises `NovelTransError` if it cannot be built."""
        from noveltrans.translators import get_translator

        return get_translator(
            self.engine_name,
            api_key=self.api_key,
            model=self.model,
            request_delay=request_delay,
            cli_command=self.cli_command,
            base_url=self.base_url,
        )


@dataclass
class QcSettings:
    """What a QC run should do: which engines retry, and who judges the prose.

    `judge` is None for the free, offline, heuristics-only mode.
    """

    chain: list[QcEngineSpec]
    judge: QcEngineSpec | None = None
    # Feature 113: who checks dialogue against the novel's address table during a SCAN.
    # None = not checked. Independent of `judge`: the style check can be off and this on.
    address_judge: QcEngineSpec | None = None


def qc_settings_from_config(config, fallback: QcEngineSpec) -> QcSettings:
    """Resolve the user's saved QC settings into buildable engine specs.

    `fallback` is the engine the Translate tab is currently set to; an empty chain means
    exactly that engine, which is the obvious reading of "QC on, chain not configured".
    """
    chain: list[QcEngineSpec] = []
    for engine_name, model, attempts in config.qc_engine_chain:
        chain.append(
            QcEngineSpec(
                engine_name=engine_name,
                model=model,
                attempts=attempts,
                api_key=config.claude_api_key,
                cli_command=config.cli_command_for(engine_name),
                base_url=config.lmstudio_url if engine_name == "lmstudio" else "",
            )
        )
    if not chain:
        chain = [fallback]
    judge_engine = config.qc_ai_engine
    judge_spec = QcEngineSpec(
        engine_name=judge_engine,
        model=config.qc_ai_model,
        api_key=config.claude_api_key,
        cli_command=config.cli_command_for(judge_engine),
        base_url=config.lmstudio_url if judge_engine == "lmstudio" else "",
    )
    return QcSettings(
        chain=chain,
        judge=judge_spec if config.qc_use_llm_judge else None,
        address_judge=judge_spec if config.qc_check_address else None,
    )


def build_qc_judge(spec: QcEngineSpec | None):
    """A `judge(body) -> QcVerdict` callable, or None when there is no usable judge.

    An engine that cannot be built or cannot run a free-form prompt yields None rather than
    an error: the deterministic layer still works, and a missing judge must never turn into
    a failed chapter.
    """
    if spec is None:
        return None
    from noveltrans.translators.qc import judge_translation

    try:
        translator = spec.build()
    except NovelTransError:
        return None
    if not translator.supports_completion:
        return None
    # `complete` is called with ONE positional argument and no system prompt — the only
    # signature all three LLM engines share.
    return lambda body: judge_translation(translator.complete, body)


def build_address_judge(spec: QcEngineSpec | None):
    """A `judge(body, block) -> QcVerdict` callable, or None — same rules as
    `build_qc_judge`: an engine that will not build means no check, never a failure."""
    if spec is None:
        return None
    from noveltrans.translators.qc import judge_address

    try:
        translator = spec.build()
    except NovelTransError:
        return None
    if not translator.supports_completion:
        return None
    return lambda body, block: judge_address(translator.complete, body, block)


@dataclass
class _TranslateCtx:
    """One thread's engine + QC chain — built once per thread, reused across chapters.

    With `translate_workers == 1` there is exactly one of these (the orchestrator's own),
    built the same way `run()` has always built it. With more workers, each pool thread
    gets its own (see `_ctx_for_thread`) so `GoogleFreeTranslator`'s unsynchronized
    request-delay throttle, and any per-engine state like it, is never shared.
    """

    translator: object
    qc_plans: list | None
    title_plans: list | None
    qc_judge: object | None


class _TranslateResult(NamedTuple):
    """One chapter's outcome, computed off the sqlite-owning thread when running in
    parallel (or in-line when sequential) and handed back for `_commit_result` to write.

    No `project.*` call and no signal emission happens while building one of these — see
    the discipline `AudioWorker._run_parallel` already follows for the same reason.
    """

    index: int
    status: str  # "ok" | "qc_fail" | "error" | "cancelled"
    title: str = ""  # chapter.title — for progress display
    kind: str = "translate"  # "translate" | "name_fix" | "title_only" — which commit to run
    translated_title: str = ""
    translated_body: str = ""
    engine_label: str = ""
    seconds: float = 0.0
    attempts_used: int = 0
    qc: bool = False  # "translate" kind only: went through the QC chain, not one plain call
    qc_code: str = ""
    qc_reason: str = ""
    changes: tuple[str, ...] = ()  # "name_fix" only: "old → new" pieces, for the progress line
    # "title_only" only: the ORIGINAL chapter's fingerprint, for the rare case nothing was
    # written at all (every engine in the chain failed) — there is no "fresh" text to hash.
    original_fingerprint: str = ""
    error: str = ""


class TranslateWorker(PausableWorker):
    """Translate pending chapters of a project (or specific ones), resumably."""

    progress = Signal(int, int, str)  # done, total, chapter title
    chapter_started = Signal(int)  # a chapter was just handed to a translate slot
    chapter_done = Signal(int)
    chapter_error = Signal(int, str)
    failed = Signal(str)  # engine could not even be constructed
    finished_ok = Signal(int, int)  # translated count, error count

    def __init__(
        self,
        project_path: Path,
        engine_name: str,
        target_lang: str,
        *,
        api_key: str = "",
        model: str = "",
        request_delay: float = 1.0,
        cli_command: str = "",
        base_url: str = "",
        indices: list[int] | None = None,
        qc: QcSettings | None = None,
        title_only: frozenset[int] | set[int] = frozenset(),
        name_fix: frozenset[int] | set[int] = frozenset(),
        approved_names: frozenset | set = frozenset(),
        name_profile=None,
        translate_workers: int = 1,  # >1 translates that many chapters concurrently
        auto_address: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.translate_workers = max(1, int(translate_workers))
        # Chapters among `indices` fixed without re-translating the body: the title alone
        # (feature 094), or names corrected in place (feature 095). A chapter with no
        # translated body falls back to a full translation. See `split_retranslation`.
        self.title_only = frozenset(title_only)
        self.name_fix = frozenset(name_fix)
        # The `NameFixProposal.key`s a person approved in `NameFixReviewDialog`. Only these
        # are ever written — see `qc.fix_name_variants`. `name_profile` is the one the
        # proposals were computed from, so what is applied is exactly what was reviewed;
        # None rebuilds it here.
        self.approved_names = frozenset(approved_names)
        self.name_profile = name_profile
        self.project_path = Path(project_path)
        self.engine_name = engine_name
        self.target_lang = target_lang
        self.api_key = api_key
        self.model = model
        self.request_delay = request_delay
        self.cli_command = cli_command
        self.base_url = base_url
        self.indices = indices  # None = all pending; else re-translate exactly these
        # None = the path this worker has always taken: one engine, one attempt per chunk,
        # no checking, no extra calls. Everything QC does is behind this being set.
        self.qc = qc
        # The novel's address table (feature 113), read once in `run()` and updated as new
        # character pairs are auto-detected from source chapters (when `auto_address` is on).
        self.auto_address = auto_address
        self._address = None
        self._address_lock = threading.Lock()
        self._known_names: list[str] = []
        self._latin_note = ""  # feature 120: western novels — see `_prepare_names`
        self._source_lang: str = "zh"

    def _prepare_names(self, project, translator, total: int) -> list:
        """The novel's name list, brought up to date before the run translates anything.

        * never scanned → build and save one (feature 072);
        * detected by an older detector (feature 118), or more chapters have text than at
          the last detection (feature 120: a character first seen in a new batch) → re-detect;
        * Latin mode (feature 120, on by default) → ask the engine, once per name, for the
          Latin spelling of any transliteration that has none (艾芙瑞 → Avery).

        Every step is non-fatal except reading the list: a failed AI call leaves the
        Hán-Việt reading in place and the chapter is still translated.
        """
        from noveltrans.name_glossary import (
            build_from_project,
            read_names,
            redetect_project,
            stored_content_chapters,
            stored_detector_version,
            stored_latin_mode,
            write_names,
        )
        from noveltrans.translators.names import DETECTOR_VERSION

        path = project.path
        latin = stored_latin_mode(path)
        downloaded = project.counts()["downloaded"]
        entries = read_names(path)
        detected = False
        if not entries:
            self.progress.emit(0, total, "Đang dò tên nhân vật…")
            entries = build_from_project(project, latin_mode=latin)
            detected = True
        else:
            seen = stored_content_chapters(path)
            if stored_detector_version(path) < DETECTOR_VERSION or (
                seen is not None and downloaded > seen
            ):
                # Feature 118: a list from an older detector can hold entries the current
                # one rejects (于一 from 集…于一身, substituted as "Vu Nhất"). The merge keeps
                # every edited and hand-added entry and switches withdrawn auto ones off.
                self.progress.emit(0, total, "Đang dò lại tên nhân vật…")
                entries = redetect_project(project, entries, latin_mode=latin)
                detected = True
        if detected and entries:
            write_names(
                path, entries, chapters_scanned=total, detector_version=DETECTOR_VERSION,
                content_chapters=downloaded,
            )

        self._latin_note = ""
        from noveltrans.name_glossary import person_entries
        from noveltrans.translators.foreign_names import SUGGEST_SHARE, foreign_share

        western = (
            foreign_share({e.source: e.count for e in person_entries(entries) if e.enabled})
            >= SUGGEST_SHARE
        )
        if entries:
            entries = self._propose_terms(project, translator, entries, total, western)
        if latin and entries:
            entries = self._propose_latin(project, translator, entries, total)
            if western:
                from noveltrans.translators.foreign_names import LATIN_PROMPT_NOTE

                self._latin_note = LATIN_PROMPT_NOTE
        return entries

    def _propose_terms(
        self, project, translator, entries: list, total: int, western: bool
    ) -> list:
        """Feature 121: one completion call for place/sect/item terms not rendered yet.

        Chinese-setting novels: the AI may only correct the Hán-Việt reading (two-reading
        characters, 無相 → Vô Tướng) or veto a non-name. Western ones: it gives the Vietnamese
        name, which switches on a term that arrived without a reading.
        """
        from noveltrans.name_glossary import (
            set_terms,
            stored_terms_asked,
            term_candidates,
            write_names,
        )
        from noveltrans.translators.foreign_names import context_snippet
        from noveltrans.translators.terms import build_terms_prompt, parse_terms_reply

        if not getattr(translator, "supports_completion", False):
            return entries
        asked = stored_terms_asked(project.path)
        todo = term_candidates(entries, skip=set(asked))
        if not todo:
            return entries
        self.progress.emit(0, total, f"Đang hỏi AI tên riêng cho {len(todo)} địa danh/vật phẩm…")
        corpus = "\n".join(c.content for c in project.chapters() if c.content)
        items = [(e.source, e.auto, context_snippet(corpus, e.source)) for e in todo]
        try:
            reply = translator.complete(build_terms_prompt(items, western=western))
        except Exception:  # noqa: BLE001 — a failed proposal must never stop the run
            return entries
        sources = [src for src, _hv, _snip in items]
        renderings, rejected = parse_terms_reply(
            reply or "", sources, {e.source: e.auto for e in todo}, western=western
        )
        entries = set_terms(entries, renderings, rejected)
        write_names(project.path, entries, terms_asked=asked + sources)
        return entries

    def _propose_latin(self, project, translator, entries: list, total: int) -> list:
        """One completion call for the transliterations still without a Latin spelling."""
        from noveltrans.name_glossary import (
            latin_candidates,
            set_latin,
            stored_latin_asked,
            write_names,
        )
        from noveltrans.translators.foreign_names import (
            build_latin_prompt,
            context_snippet,
            parse_latin_reply,
        )

        if not getattr(translator, "supports_completion", False):
            return entries  # Google: no prompt to ask, and no prompt to follow
        asked = stored_latin_asked(project.path)
        todo = latin_candidates(entries, skip=set(asked))
        if not todo:
            return entries
        self.progress.emit(0, total, f"Đang hỏi AI tên Latin cho {len(todo)} tên…")
        corpus = "\n".join(c.content for c in project.chapters() if c.content)
        items = [(e.source, context_snippet(corpus, e.source)) for e in todo]
        try:
            reply = translator.complete(build_latin_prompt(items))
        except Exception:  # noqa: BLE001 — a failed proposal must never stop the run
            return entries
        sources = [name for name, _snippet in items]
        proposals = parse_latin_reply(reply or "", sources)
        entries = set_latin(entries, proposals, True)
        # Names the AI declined are remembered too, so it is not asked about them every run;
        # "Đề xuất tên Latin" in the dialog still asks again on request.
        write_names(project.path, entries, latin_asked=asked + sources)
        return entries

    def _address_context(self, chapter, source_content: str) -> str:
        """The xưng hô rules for one chapter, "" when the novel has none that apply.

        Computed per chapter, not per engine: which rows apply depends on which characters
        are in this chapter and on its number (`from_chapter`), while engines are shared
        across chapters by a thread's `_TranslateCtx`.
        """
        with self._address_lock:
            address = self._address
        if address is None:
            return ""
        from noveltrans.address_table import prompt_for_chapter

        return prompt_for_chapter(address, chapter.index + 1, source_content)

    def _maybe_auto_detect_address(
        self, translator, chapter_number: int, source_content: str
    ) -> None:
        """Extract missing xưng hô pairs from `source_content` and merge into `address.json`.

        Non-fatal: extraction failures never abort chapter translation. Existing user-saved
        or previously detected pairs are never overwritten (`merge_extracted`).
        """
        if (
            not self.auto_address
            or self.target_lang != "vi"
            or not getattr(translator, "supports_completion", False)
            or not getattr(translator, "supports_context", False)
        ):
            return
        from noveltrans.address_table import AddressTable, merge_extracted, read_address, write_address
        from noveltrans.translators.address import extract_chapter_address

        with self._address_lock:
            existing = self._address.entries if self._address is not None else ()
        try:
            proposed = extract_chapter_address(
                translator.complete,
                source_content,
                self._known_names,
                from_source=True,
                source_lang=self._source_lang,
                chapter_number=chapter_number,
                existing=existing,
            )
        except Exception:  # noqa: BLE001 — never fail translation if auto-detect errors
            return
        if not proposed:
            return
        with self._address_lock:
            current = read_address(self.project_path)
            merged = merge_extracted(current.entries, proposed)
            if len(merged) > len(current.entries):
                updated = AddressTable(general_note=current.general_note, entries=tuple(merged))
                write_address(self.project_path, updated)
                self._address = None if updated.empty else updated

    def engine_label(self) -> str:
        """Human-readable record of what translated a chapter, e.g. 'CLI (agy)'."""
        return engine_label(self.engine_name, self.model, self.cli_command)

    def _build_qc_plans(self, source_lang: str) -> list:
        """One `QcAttemptPlan` per usable engine in the chain, in order.

        An engine that will not build is skipped rather than fatal — that is what makes a
        fallback chain safe to configure with an engine you have not set up yet.
        """
        from noveltrans.translators.qc import QcAttemptPlan

        plans = []
        for spec in self.qc.chain:
            try:
                translator = spec.build(self.request_delay)
            except NovelTransError:
                continue
            plans.append(
                QcAttemptPlan(
                    label=spec.label,
                    translate=lambda title, content, hint, context="", t=translator: (
                        t.translate_chapter(
                            title, content, source=source_lang, target=self.target_lang,
                            retry_hint=hint, context=context,
                        )
                    ),
                    attempts=spec.attempts,
                    translate_title=lambda title, t=translator: t.translate_title(
                        title, source=source_lang, target=self.target_lang,
                    ),
                )
            )
        return plans

    def _fallback_title_plans(self, translator, source_lang: str) -> list:
        """Title-only chain when QC is off: the tab's own engine, once.

        The same engine a full re-translation of the chapter would have used — `translate`
        is never called on this path, only `translate_title`.
        """
        from noveltrans.translators.qc import QcAttemptPlan

        return [
            QcAttemptPlan(
                label=self.engine_label(),
                translate=lambda *_args: ("", ""),  # never called on this path
                attempts=1,
                translate_title=lambda title: translator.translate_title(
                    title, source=source_lang, target=self.target_lang,
                ),
            )
        ]

    # ------------------------------------------------------- compute (pool-safe)
    #
    # Everything below `_compute_*` touches an engine or a pure QC helper, never
    # `project.*` and never a signal — safe to run on a pool thread. Everything in the
    # matching `_commit_*` is the opposite: DB writes and signal emission, always run on
    # the sqlite-owning orchestrator thread. `_run_sequential` calls compute-then-commit
    # in the same order `run()` always has; `_run_parallel` computes on a pool thread and
    # commits back here as each chapter finishes.

    def _compute_name_fix(self, chapter, ctx: _TranslateCtx, profile, qc_glossary) -> _TranslateResult:
        """Correct one chapter's APPROVED odd name spellings in place, then re-judge it.

        No engine translates anything here — the judge may still be asked, sample-sized,
        because the name check runs before it, so a chapter flagged for a name has never
        had its prose judged.
        """
        from noveltrans.translators.qc import check_translation, fix_name_variants

        try:
            title, title_changes = fix_name_variants(
                chapter.translated_title, profile, approved=self.approved_names
            )
            body, body_changes = fix_name_variants(
                chapter.translated, profile, approved=self.approved_names
            )
            changes = tuple(sorted(set(title_changes) | set(body_changes)))
            fresh = replace(chapter, translated_title=title, translated=body)
            verdict = check_translation(
                fresh.content, fresh.translated_title, fresh.translated,
                target=self.target_lang, glossary=qc_glossary, profile=profile,
            )
            if verdict.ok and ctx.qc_judge is not None:
                verdict = ctx.qc_judge(fresh.translated)
            return _TranslateResult(
                chapter.index, "ok" if verdict.ok else "qc_fail", chapter.title, "name_fix",
                translated_title=title, translated_body=body, changes=changes,
                qc_code=verdict.code, qc_reason=verdict.reason,
            )
        except NovelTransError as exc:
            return _TranslateResult(chapter.index, "error", chapter.title, "name_fix", error=str(exc))
        except Exception as exc:  # keep the batch going
            return _TranslateResult(chapter.index, "error", chapter.title, "name_fix", error=repr(exc))

    def _commit_name_fix(self, project: NovelProject, result: _TranslateResult, done: int, total: int) -> bool:
        """Write one `_compute_name_fix` result. Returns True if it counts as an error."""
        if result.status == "error":
            project.mark_error(result.index, result.error)
            self.chapter_error.emit(result.index, result.error)
            return True
        self.progress.emit(
            done, total,
            f"{result.title} — sửa tên: {'; '.join(result.changes)}" if result.changes
            else f"{result.title} — không còn tên nào cần sửa",
        )
        # Always written, even unchanged: it lifts the QC error mark, and the verdict
        # below is what decides whether the row goes red again.
        project.save_name_fix(result.index, result.translated_title, result.translated_body)
        fresh = project.chapter(result.index)
        text_hash = fresh.qc_fingerprint() if fresh else ""
        if result.status == "ok":
            project.save_qc_verdict(result.index, QC_STATUS_OK, "", "", text_hash, 0)
            self.chapter_done.emit(result.index)
            return False
        project.mark_qc_failed(result.index, result.qc_code, result.qc_reason, text_hash, 0)
        self.chapter_error.emit(result.index, result.qc_reason)
        return True

    def _compute_title_only(self, chapter, ctx: _TranslateCtx, glossary, qc_glossary) -> _TranslateResult:
        """Fix one chapter's title and re-judge the chapter.

        The body is never sent to an engine and never written. The re-judge matters: a
        title failure stopped the scan before the LLM judge ever read the body, so the body
        has only passed the cheap checks — this is where it gets its first full verdict.
        """
        from noveltrans.translators.names import apply_glossary
        from noveltrans.translators.qc import check_translation, retranslate_title_with_qc

        try:
            source_title = apply_glossary(chapter.title, glossary)
            outcome = retranslate_title_with_qc(
                ctx.title_plans, source_title, target=self.target_lang,
                should_stop=lambda: self._cancelled,
            )
            if not outcome.ok:
                if self._cancelled:
                    # stopped between attempts: nothing written, nothing failed
                    return _TranslateResult(chapter.index, "ok", chapter.title, "title_only")
                # The old title stays — see `retranslate_title_with_qc`. Re-marked so the
                # row is still red and still offered in the result view.
                return _TranslateResult(
                    chapter.index, "qc_fail", chapter.title, "title_only",
                    attempts_used=outcome.attempts_used,
                    qc_code=outcome.verdict.code, qc_reason=outcome.verdict.reason,
                    original_fingerprint=chapter.qc_fingerprint(),
                )
            fresh = replace(chapter, translated_title=outcome.title)
            verdict = check_translation(
                fresh.content, fresh.translated_title, fresh.translated,
                target=self.target_lang, glossary=qc_glossary,
            )
            if verdict.ok and ctx.qc_judge is not None:
                verdict = ctx.qc_judge(fresh.translated)
            return _TranslateResult(
                chapter.index, "ok" if verdict.ok else "qc_fail", chapter.title, "title_only",
                translated_title=outcome.title, attempts_used=outcome.attempts_used,
                qc_code=verdict.code, qc_reason=verdict.reason,
            )
        except NovelTransError as exc:
            return _TranslateResult(chapter.index, "error", chapter.title, "title_only", error=str(exc))
        except Exception as exc:  # keep the batch going
            return _TranslateResult(chapter.index, "error", chapter.title, "title_only", error=repr(exc))

    def _commit_title_only(self, project: NovelProject, result: _TranslateResult) -> bool:
        """Write one `_compute_title_only` result. Returns True if it counts as an error."""
        if result.status == "error":
            project.mark_error(result.index, result.error)
            self.chapter_error.emit(result.index, result.error)
            return True
        if result.status == "ok" and not result.translated_title:
            # cancelled between attempts (see `_compute_title_only`): nothing to write
            self.chapter_done.emit(result.index)
            return False
        if result.status == "qc_fail" and not result.translated_title:
            # every engine in the chain failed — nothing was ever saved
            project.mark_qc_failed(
                result.index, result.qc_code, result.qc_reason,
                result.original_fingerprint, result.attempts_used,
            )
            self.chapter_error.emit(result.index, result.qc_reason)
            return True
        project.save_title_translation(result.index, result.translated_title)
        fresh = project.chapter(result.index)
        text_hash = fresh.qc_fingerprint() if fresh else ""
        if result.status == "ok":
            project.save_qc_verdict(result.index, QC_STATUS_OK, "", "", text_hash, result.attempts_used)
            self.chapter_done.emit(result.index)
            return False
        project.mark_qc_failed(result.index, result.qc_code, result.qc_reason, text_hash, result.attempts_used)
        self.chapter_error.emit(result.index, result.qc_reason)
        return True

    def _compute_chapter(
        self, chapter, ctx: _TranslateCtx, glossary, qc_glossary, source_lang, on_attempt=None,
    ) -> _TranslateResult:
        """Translate one chapter: one engine call, or the whole QC chain."""
        from noveltrans.translators.names import apply_glossary
        from noveltrans.translators.qc import Policy, translate_with_qc

        try:
            source_title = apply_glossary(chapter.title, glossary)
            source_content = apply_glossary(chapter.content, glossary)
            self._maybe_auto_detect_address(ctx.translator, chapter.index + 1, source_content)
            if self._cancelled:
                return _TranslateResult(chapter.index, "cancelled", chapter.title)
            context = "\n\n".join(
                part
                for part in (self._latin_note, self._address_context(chapter, source_content))
                if part
            )
            # Only when non-empty, so a novel without an address table makes the same call
            # it always has.
            context_kwarg = {"context": context} if context else {}
            started = time.monotonic()
            if ctx.qc_plans is None:
                title, text = ctx.translator.translate_chapter(
                    source_title, source_content, source=source_lang, target=self.target_lang,
                    **context_kwarg,
                )
                return _TranslateResult(
                    chapter.index, "ok", chapter.title,
                    translated_title=title, translated_body=text,
                    engine_label=self.engine_label(), seconds=time.monotonic() - started,
                )
            plans = ctx.qc_plans
            if context:
                # Bind this chapter's rules into each plan's call; `translate_with_qc`
                # itself stays unaware of them and keeps its (title, content, hint) shape.
                plans = [
                    replace(
                        plan,
                        translate=lambda t, c, h, f=plan.translate: f(t, c, h, context=context),
                    )
                    for plan in plans
                ]
            outcome = translate_with_qc(
                plans, source_title, source_content,
                judge=ctx.qc_judge, policy=Policy.KEEP_BEST, target=self.target_lang,
                # Only reviewed names (see `confirmed_glossary`): the substitution above
                # may use every auto-detected entry, but a verdict that triggers a
                # re-translation needs better evidence.
                glossary=qc_glossary, on_attempt=on_attempt,
                should_stop=lambda: self._cancelled,
            )
            return _TranslateResult(
                chapter.index, "ok" if outcome.ok else "qc_fail", chapter.title,
                translated_title=outcome.title, translated_body=outcome.body,
                engine_label=outcome.engine_label, seconds=time.monotonic() - started,
                attempts_used=outcome.attempts_used, qc=True,
                qc_code=outcome.verdict.code, qc_reason=outcome.verdict.reason,
            )
        except NovelTransError as exc:
            return _TranslateResult(chapter.index, "error", chapter.title, error=str(exc))
        except Exception as exc:  # keep the batch going
            return _TranslateResult(chapter.index, "error", chapter.title, error=repr(exc))

    def _commit_chapter(self, project: NovelProject, result: _TranslateResult) -> bool:
        """Write one `_compute_chapter` result. Returns True if it counts as an error."""
        if result.status == "error":
            project.mark_error(result.index, result.error)
            self.chapter_error.emit(result.index, result.error)
            return True
        # `save_translation` first: it forces status=translated and clears `error`, so
        # marking a failure before it would wipe the mark.
        project.save_translation(
            result.index, result.translated_title, result.translated_body, self.target_lang,
            result.engine_label, seconds=result.seconds,
        )
        if not result.qc:
            self.chapter_done.emit(result.index)
            return False
        fresh = project.chapter(result.index)
        text_hash = fresh.qc_fingerprint() if fresh else ""
        if result.status == "ok":
            project.save_qc_verdict(result.index, QC_STATUS_OK, "", "", text_hash, result.attempts_used)
            self.chapter_done.emit(result.index)
            return False
        # Kept, not discarded — see `qc.Policy`. The row goes red so the user can find
        # it, and the text is there to salvage.
        project.mark_qc_failed(result.index, result.qc_code, result.qc_reason, text_hash, result.attempts_used)
        self.chapter_error.emit(result.index, result.qc_reason)
        return True

    def _compute_one(
        self, chapter, kind: str, ctx: _TranslateCtx, glossary, qc_glossary, name_profile,
        source_lang, on_attempt=None,
    ) -> _TranslateResult:
        if self._cancelled:
            return _TranslateResult(chapter.index, "cancelled", chapter.title, kind)
        if kind == "name_fix":
            return self._compute_name_fix(chapter, ctx, name_profile, qc_glossary)
        if kind == "title_only":
            return self._compute_title_only(chapter, ctx, glossary, qc_glossary)
        return self._compute_chapter(chapter, ctx, glossary, qc_glossary, source_lang, on_attempt)

    def _commit_result(self, project: NovelProject, result: _TranslateResult, done: int, total: int) -> bool:
        if result.kind == "name_fix":
            return self._commit_name_fix(project, result, done, total)
        if result.kind == "title_only":
            return self._commit_title_only(project, result)
        return self._commit_chapter(project, result)

    @staticmethod
    def _kind_for(chapter, title_only: frozenset, name_fix: frozenset) -> str:
        """Which fix a chapter needs — the cheapest one that still has a body to work
        from; without one there is nothing to fix and it falls back to a full translation."""
        if chapter.index in name_fix and chapter.translated:
            return "name_fix"
        if chapter.index in title_only and chapter.translated:
            return "title_only"
        return "translate"

    def _run_identity(self, project: NovelProject, pending: list) -> None:
        """Passthrough 'translation' when source_lang == target_lang: copy the
        original text into `translated` so downstream steps have data to work with.
        """
        total = len(pending)
        done = 0
        if project.meta.translated_lang != self.target_lang:
            project.save_meta_translation(
                project.meta.title, project.meta.description, self.target_lang,
                project.meta.author,  # identity: source already in the target language
            )
        for chapter in pending:
            if self._checkpoint():
                break
            self.progress.emit(done, total, chapter.title)
            self.chapter_started.emit(chapter.index)
            project.save_translation(
                chapter.index,
                chapter.title,
                chapter.content,
                self.target_lang,
                "(nguyên bản)",
                seconds=0.0,
            )
            self.chapter_done.emit(chapter.index)
            done += 1
        self.progress.emit(done, total, "")
        self.finished_ok.emit(done, 0)

    # ------------------------------------------------------------- sequential / parallel

    def _run_sequential(
        self, project: NovelProject, pending: list, ctx: _TranslateCtx, glossary, qc_glossary,
        name_profile, source_lang: str, total: int,
    ) -> None:
        """The original single-engine loop — used whenever translate_workers == 1.

        A literal compute-then-commit of what `run()` always did per chapter, in the
        same order, on this one thread — the backward-compatibility guarantee.
        """
        done = 0
        errors = 0
        for chapter in pending:
            if self._checkpoint():
                break
            self.progress.emit(done, total, chapter.title)
            self.chapter_started.emit(chapter.index)
            kind = self._kind_for(chapter, self.title_only, self.name_fix)
            on_attempt = None
            if kind == "title_only":
                self.progress.emit(done, total, f"{chapter.title} — dịch lại tiêu đề")
            elif kind == "translate":
                on_attempt = lambda n, label, verdict, ch=chapter, d=done: self.progress.emit(
                    d, total,
                    f"{ch.title} — thử lần {n} ({label})"
                    + (f": {verdict.reason}" if not verdict.ok else ""),
                )
            result = self._compute_one(
                chapter, kind, ctx, glossary, qc_glossary, name_profile, source_lang, on_attempt,
            )
            if result.status != "cancelled":
                errors += int(self._commit_result(project, result, done, total))
            done += 1
        self.progress.emit(done, total, "")
        self.finished_ok.emit(done - errors, errors)

    def _ctx_for_thread(self, tl: threading.local, seed: queue.Queue, source_lang: str) -> _TranslateCtx:
        """One engine + QC chain per pool thread, built once and reused across chapters.

        The first thread reuses the already-built translator from `seed`; later threads
        build their own — see `_TranslateCtx`.
        """
        ctx = getattr(tl, "ctx", None)
        if ctx is not None:
            return ctx
        from noveltrans.translators import get_translator

        try:
            translator = seed.get_nowait()  # reuse the already-built translator on thread #1
        except queue.Empty:
            translator = get_translator(
                self.engine_name, api_key=self.api_key, model=self.model,
                request_delay=self.request_delay, cli_command=self.cli_command,
                base_url=self.base_url,
            )
        qc_plans = self._build_qc_plans(source_lang) if self.qc is not None else None
        title_plans = qc_plans
        if title_plans is None and self.title_only:
            title_plans = self._fallback_title_plans(translator, source_lang)
        qc_judge = build_qc_judge(self.qc.judge) if self.qc is not None else None
        ctx = _TranslateCtx(translator, qc_plans, title_plans, qc_judge)
        tl.ctx = ctx
        return ctx

    def _compute_for_pool(
        self, chapter, kind: str, tl: threading.local, seed: queue.Queue, source_lang: str,
        glossary, qc_glossary, name_profile,
    ) -> _TranslateResult:
        """Pool-thread entry point: resolve this thread's engine, then compute as usual."""
        ctx = self._ctx_for_thread(tl, seed, source_lang)
        # No `on_attempt`: granular per-attempt progress text would come from whichever
        # of several chapters' threads happens to finish an attempt first, which reads as
        # noise once more than one chapter is in flight — the per-chapter progress emitted
        # on completion (in `_run_parallel`) is what stays meaningful under concurrency.
        return self._compute_one(chapter, kind, ctx, glossary, qc_glossary, name_profile, source_lang)

    def _run_parallel(
        self, project: NovelProject, pending: list, ctx: _TranslateCtx, glossary, qc_glossary,
        name_profile, source_lang: str, total: int,
    ) -> None:
        """Translate chapters across a thread pool; commit results here, in order of
        completion, on the sqlite-owning orchestrator thread. Mirrors
        `AudioWorker._run_parallel`."""
        done = 0
        errors = 0
        if total == 0:
            self.progress.emit(0, 0, "")
            self.finished_ok.emit(0, 0)
            return

        tl = threading.local()
        seed: queue.Queue = queue.Queue()
        seed.put(ctx.translator)  # first pool thread reuses the already-built translator
        pending_iter = iter(pending)
        inflight: dict = {}
        n_workers = min(self.translate_workers, total)
        pool = ThreadPoolExecutor(max_workers=n_workers)

        def submit_next() -> bool:
            # Paused means "start nothing new". Returning False here cannot end the run
            # early: the drain loop holds at its checkpoint while paused instead of
            # treating an empty pool as "finished".
            if self._cancelled or self.is_paused():
                return False
            try:
                chapter = next(pending_iter)
            except StopIteration:
                return False
            kind = self._kind_for(chapter, self.title_only, self.name_fix)
            self.chapter_started.emit(chapter.index)
            future = pool.submit(
                self._compute_for_pool, chapter, kind, tl, seed, source_lang,
                glossary, qc_glossary, name_profile,
            )
            inflight[future] = chapter
            return True

        try:
            for _ in range(n_workers):
                if not submit_next():
                    break
            while True:
                # Hold here while paused — never break out of the loop for a pause, or the
                # run would report itself finished. Nothing new is submitted while held
                # (submit_next gates on it too); chapters already on pool threads keep
                # going and are committed below once we resume.
                self._checkpoint()
                if not inflight:
                    # Pool is empty: either the batch is done, or a pause drained it and a
                    # resume should refill it. submit_next says which.
                    if not submit_next():
                        break
                    continue
                finished, still = wait(inflight, return_when=FIRST_COMPLETED)
                inflight = {f: inflight[f] for f in still}
                for future in finished:
                    result = future.result()  # never raises — every _compute_* catches its own
                    if result.status == "cancelled":
                        continue  # not counted, no write (matches sequential break)
                    errors += int(self._commit_result(project, result, done, total))
                    done += 1
                    self.progress.emit(done, total, result.title)
                    submit_next()  # backfill; a no-op once cancelled or exhausted
        finally:
            pool.shutdown(wait=True)  # let in-flight chapters finish/cancel cleanly
        self.progress.emit(done, total, "")
        self.finished_ok.emit(done - errors, errors)

    def run(self) -> None:
        from noveltrans.name_glossary import (
            applied_glossary,
            confirmed_glossary,
            read_names,
        )
        from noveltrans.translators.names import apply_glossary

        project = NovelProject.open(self.project_path)
        try:
            if self.indices is not None:
                chapters = (project.chapter(i) for i in self.indices)
                pending = [c for c in chapters if c is not None and c.content and c.enabled]
            else:
                pending = project.pending_translation(self.target_lang)

            # A source already in the target language (e.g. Vietnamese novels from
            # medoctruyen.vn with target "vi") needs no engine: copy the original
            # into `translated` so TTS/export work with the same DB shape.
            if project.meta.source_lang == self.target_lang:
                self._run_identity(project, pending)
                return

            from noveltrans.translators import get_translator

            try:
                translator = get_translator(
                    self.engine_name,
                    api_key=self.api_key,
                    model=self.model,
                    request_delay=self.request_delay,
                    cli_command=self.cli_command,
                    base_url=self.base_url,
                )
            except NovelTransError as exc:
                self.failed.emit(str(exc))
                return

            total = len(pending)

            # Pre-replace recurring character names with their Hán-Việt reading, so the
            # same person is spelled the same way in every chapter.
            #
            # This used to run for Google only, on the reasoning that Google romanises
            # names to pinyin while the LLM engines are told to use Hán-Việt in their
            # prompt. But a prompt instruction only has scope over ONE request, and a long
            # chapter is several requests — so the LLM engines had nothing enforcing
            # consistency at all and re-derived every name from scratch. That is feature
            # 072's bug report: one novel's character came back with two different
            # spellings in different chapters.
            #
            # The list is read from the novel's own `names.json` rather than rebuilt each
            # run, so the user's corrections stick and the run is deterministic. A novel
            # that has never been scanned gets one built and saved here — the review dialog
            # is the CORRECTION path, not the activation path, or every existing user would
            # silently lose the substitution they have today.
            glossary: dict[str, str] = {}
            if self.target_lang == "vi":
                entries = self._prepare_names(project, translator, total)
                glossary = applied_glossary(entries)
                from noveltrans.name_glossary import person_readings

                # People only (feature 121): the address table pairs characters, not sects.
                self._known_names = sorted(set(person_readings(entries).values()))
                # The address table (feature 113) is Vietnamese-only too: its terms are
                # Vietnamese pronouns. Engines without a prompt (Google) simply never
                # receive it — see `Translator.supports_context`.
                from noveltrans.address_table import read_address

                address = read_address(project.path)
                self._address = None if address.empty else address
            self._source_lang = project.meta.source_lang
            if self._cancelled:
                return

            # translate the novel title/description once, for export front matter
            if project.meta.translated_lang != self.target_lang and not self._cancelled:
                try:
                    self.progress.emit(0, total, project.meta.title)
                    meta_title, meta_desc = translator.translate_chapter(
                        apply_glossary(project.meta.title, glossary),
                        apply_glossary(project.meta.description, glossary),
                        source=project.meta.source_lang,
                        target=self.target_lang,
                    )
                    meta_author = ""
                    if project.meta.author:
                        meta_author, _ = translator.translate_chapter(
                            apply_glossary(project.meta.author, glossary), "",
                            source=project.meta.source_lang,
                            target=self.target_lang,
                        )
                    project.save_meta_translation(
                        meta_title, meta_desc, self.target_lang, meta_author
                    )
                except Exception:  # noqa: BLE001 — non-fatal, chapters still translate
                    pass

            # QC's engine chain is built ONCE, lazily and per engine: a chain entry that
            # cannot be constructed (no API key, unknown command) must not abort a batch
            # that may never reach it, so it is dropped with the rest of the chain intact.
            qc_plans = None
            qc_judge = None
            qc_glossary: dict[str, str] = {}
            if self.qc is not None:
                qc_glossary = confirmed_glossary(read_names(project.path))
                qc_plans = self._build_qc_plans(project.meta.source_lang)
                if not qc_plans:
                    self.failed.emit(
                        "Không dựng được engine nào để kiểm tra chất lượng — kiểm tra "
                        "lại cấu hình engine trong hộp thoại Kiểm tra chất lượng."
                    )
                    return
                qc_judge = build_qc_judge(self.qc.judge)
            # Title-only chapters use the QC chain when there is one, else the tab's engine
            # once — the same engines a full re-translation of them would have used.
            title_plans = qc_plans
            if title_plans is None and self.title_only:
                title_plans = self._fallback_title_plans(translator, project.meta.source_lang)

            # How this novel spells its names, learned once for the whole run and only when a
            # chapter needs it: it reads every translation in the novel.
            name_profile = self.name_profile
            if self.name_fix and name_profile is None:
                from noveltrans.translators.qc import build_name_profile

                self.progress.emit(0, total, "Đang học cách truyện viết tên nhân vật…")
                from noveltrans.name_glossary import person_readings

                name_profile = build_name_profile(
                    (c.translated for c in project.chapters() if c.translated),
                    person_readings(read_names(project.path)).values(),
                )

            ctx = _TranslateCtx(translator, qc_plans, title_plans, qc_judge)
            source_lang = project.meta.source_lang
            if self.translate_workers == 1:
                self._run_sequential(
                    project, pending, ctx, glossary, qc_glossary, name_profile, source_lang, total,
                )
            else:
                self._run_parallel(
                    project, pending, ctx, glossary, qc_glossary, name_profile, source_lang, total,
                )
        finally:
            project.close()


def chapters_to_rewrite(
    project: NovelProject,
    target_lang: str,
    *,
    indices: list[int] | None = None,
    start_idx: int = 0,
    end_idx: int | None = None,
    force: bool = False,
) -> list:
    """Chapters a rewrite run would touch, in reading order.

    Only ever chapters that HAVE a translation: the pass restyles `translated`, it cannot
    create one. `force` re-runs chapters already rewritten once; without it the resume
    query skips them.

    Shared with `RewriteDialog` on purpose — the count the dialog shows before the user
    commits to hours of work has to be the same set the worker then processes.
    """
    if indices is not None:
        chapters = (project.chapter(i) for i in indices)
        return [c for c in chapters if c is not None and c.translated and c.enabled]
    if force:
        return [
            c
            for c in project.chapters_in_range(start_idx, end_idx)
            if c.translated and c.target_lang in (target_lang, "")
        ]
    return project.pending_rewrite(target_lang, start_idx, end_idx)


class RewriteWorker(PausableWorker):
    """Rewrite the style of already-translated chapters, resumably.

    A separate, user-triggered pass — never folded into translation. Translating is free
    and instant for a Vietnamese-source novel (`TranslateWorker._run_identity` just
    copies the text), so bolting an hours-long LLM run onto the same button would be a
    surprise cost on the user's own quota or API key. It also has to reach novels that
    were merely translated badly, which the identity path never touches.

    Signals mirror `TranslateWorker`'s exactly so the tab can reuse its handlers.

    **A chapter that fails validation keeps its existing translation, byte for byte.**
    `save_rewrite` is simply not reached: the chapter is marked errored and the batch
    moves on. Unlike a failed translation, where the alternative is no text at all, the
    alternative here is the perfectly good translation already on screen.
    """

    progress = Signal(int, int, str)  # done, total, chapter title
    chapter_done = Signal(int)
    chapter_error = Signal(int, str)
    failed = Signal(str)  # engine could not even be constructed / cannot do this
    finished_ok = Signal(int, int)  # rewritten count, error count
    preview_ready = Signal(int, str, str)  # dry run only: index, title, body

    def __init__(
        self,
        project_path: Path,
        engine_name: str,
        target_lang: str = "vi",
        *,
        api_key: str = "",
        model: str = "",
        cli_command: str = "",
        base_url: str = "",
        indices: list[int] | None = None,
        start_idx: int = 0,
        end_idx: int | None = None,
        force: bool = False,
        dry_run: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.engine_name = engine_name
        self.target_lang = target_lang
        self.api_key = api_key
        self.model = model
        self.cli_command = cli_command
        self.base_url = base_url
        self.indices = indices  # None = every eligible chapter in range
        self.start_idx = start_idx
        self.end_idx = end_idx
        self.force = force  # re-rewrite chapters already rewritten once
        self.dry_run = dry_run  # preview: emit the result, write nothing

    def run(self) -> None:
        from noveltrans.address_table import prompt_for_chapter, read_address
        from noveltrans.translators import get_translator
        from noveltrans.translators.rewrite import rewrite_chapter

        project = NovelProject.open(self.project_path)
        # The address table (feature 113): with one, the rewrite follows it instead of
        # freezing whatever pronouns the translation happened to use.
        address = read_address(self.project_path)
        try:
            try:
                translator = get_translator(
                    self.engine_name,
                    api_key=self.api_key,
                    model=self.model,
                    cli_command=self.cli_command,
                    base_url=self.base_url,
                )
            except NovelTransError as exc:
                self.failed.emit(str(exc))
                return
            # Google can only translate. The dialog already hides it, but the choice is
            # persisted config and could be stale or hand-edited, so re-check here.
            if not translator.supports_completion:
                self.failed.emit(
                    "Engine này không viết lại được — hãy chọn CLI Agent, Claude "
                    "hoặc LM Studio."
                )
                return

            pending = chapters_to_rewrite(
                project,
                self.target_lang,
                indices=self.indices,
                start_idx=self.start_idx,
                end_idx=self.end_idx,
                force=self.force,
            )
            total = len(pending)
            done = 0
            errors = 0

            for chapter in pending:
                if self._checkpoint():
                    break
                self.progress.emit(done, total, chapter.translated_title or chapter.title)
                try:
                    # `complete` is called with ONE positional argument and no system
                    # prompt — the only signature all three LLM engines share (the CLI
                    # agent passes the prompt as an argv entry and has no second channel).
                    title, text = rewrite_chapter(
                        translator.complete,
                        chapter.translated_title,
                        chapter.translated,
                        max_chunk_chars=translator.max_chunk_chars,
                        address_block=prompt_for_chapter(
                            address, chapter.index + 1, chapter.translated,
                            for_translation=False,
                        ),
                    )
                    if self.dry_run:
                        self.preview_ready.emit(chapter.index, title, text)
                    else:
                        project.save_rewrite(chapter.index, title, text)
                        self.chapter_done.emit(chapter.index)
                except NovelTransError as exc:
                    errors += 1
                    self._record_error(project, chapter.index, str(exc))
                except Exception as exc:  # keep the batch going
                    errors += 1
                    self._record_error(project, chapter.index, repr(exc))
                done += 1
            self.progress.emit(done, total, "")
            self.finished_ok.emit(done - errors, errors)
        finally:
            project.close()

    def _record_error(self, project: NovelProject, idx: int, message: str) -> None:
        """Report a chapter that could not be rewritten, leaving its translation alone.

        A preview writes nothing at all — not even the error — because the user is only
        being shown what a rewrite would do.
        """
        if not self.dry_run:
            project.mark_error(idx, message)
        self.chapter_error.emit(idx, message)


def chapters_to_qc(
    project: NovelProject,
    target_lang: str,
    *,
    indices: list[int] | None = None,
    start_idx: int = 0,
    end_idx: int | None = None,
    force: bool = False,
    address=None,
) -> list:
    """Chapters a quality check would look at, in reading order.

    Only chapters that HAVE a translation — there is nothing to judge otherwise. Without
    `force`, chapters already judged as they currently stand are skipped, so an interrupted
    scan resumes for free and a second run costs nothing.

    Shared with `QcDialog` on purpose, exactly as `chapters_to_rewrite` is: the count the
    dialog shows before the user spends quota has to be the set the worker then processes.

    With `address` (the novel's table, when the AI pronoun check is on), chapters that
    already passed are added back when the pronoun check has not judged them against the
    rules that cover them now — a table written after the scan, or a row since changed.
    Only the pronoun check runs on those (`needs_address_check_only`).
    """
    if indices is not None:
        chapters = (project.chapter(i) for i in indices)
        return [c for c in chapters if c is not None and c.translated and c.enabled]
    pending = project.pending_qc(target_lang, start_idx, end_idx, force=force)
    if force or address is None or address.empty:
        return pending
    from noveltrans.address_table import chapter_check_block, check_stamp

    have = {c.index for c in pending}
    extra = []
    for chapter in project.pending_qc(target_lang, start_idx, end_idx, force=True):
        if chapter.index in have or not chapter.qc_ok or chapter.qc_is_stale:
            continue
        block = chapter_check_block(address, chapter)
        if block and chapter.qc_address_hash != check_stamp(block, chapter.qc_fingerprint()):
            extra.append(chapter)
    return sorted(pending + extra, key=lambda c: c.index)


def needs_address_check_only(chapter) -> bool:
    """A chapter `chapters_to_qc` added back only for the pronoun check: it passed every
    other check as it stands, so only that check is paid for again."""
    return chapter.qc_ok and not chapter.qc_is_stale


class RetranslationPlan(NamedTuple):
    """How each chosen QC failure gets fixed — chapter indices, in the order given."""

    title_only: list[int]  # title re-translated, body kept (feature 094)
    name_fix: list[int]  # names corrected in place, no engine call (feature 095)
    full: list[int]  # cleared and translated again
    address_fix: list[int]  # pronouns swapped in place by AI (feature 113)


def split_retranslation(chapters: list) -> RetranslationPlan:
    """Sort chosen QC failures by the cheapest fix that actually addresses each one.

    * `title_untranslated` → the title alone: the body passed, and sending it again costs
      thousands of tokens to fix a dozen characters.
    * `name_variant` → a string edit: the check already knows the wrong spelling and the
      novel's usual one. NOT `name_drift`: that check only knows a glossary name is
      MISSING, never what the engine wrote instead, so there is nothing to replace.
    * `address_drift` → the in-place pronoun fix (`AddressFixWorker`): the prose passed
      every other check, and a re-translation would throw away edits and rewrites.
    * everything else → a full re-translation, as before.

    Both cheap paths need a translated body to keep; without one there is nothing to
    protect and the chapter goes full. Shared by `QcResultDialog` and the tab for the same
    reason as `chapters_to_qc`: what the dialog says the click will do has to be what the
    worker then does.
    """
    from noveltrans.translators.qc import (
        QC_ADDRESS_DRIFT,
        QC_NAME_VARIANT,
        QC_TITLE_UNTRANSLATED,
    )

    plan = RetranslationPlan([], [], [], [])
    for chapter in chapters:
        if chapter.translated and chapter.qc_code == QC_TITLE_UNTRANSLATED:
            plan.title_only.append(chapter.index)
        elif chapter.translated and chapter.qc_code == QC_NAME_VARIANT:
            plan.name_fix.append(chapter.index)
        elif chapter.translated and chapter.qc_code == QC_ADDRESS_DRIFT:
            plan.address_fix.append(chapter.index)
        else:
            plan.full.append(chapter.index)
    return plan


class QcScanWorker(PausableWorker):
    """Judge the quality of already-translated chapters. Writes verdicts, never text.

    Deliberately separate from re-translating. The user asked to *review* the failures and
    choose which to redo, so this pass forms opinions and stops: the result view then hands
    the chosen chapters to a normal `TranslateWorker` run. That also makes the scan safe to
    run on a whole library — the worst it can do is be wrong in a column.

    Signals mirror `TranslateWorker`'s so the tab reuses its handlers, plus `verdict` for
    the result view.
    """

    progress = Signal(int, int, str)  # done, total, chapter title
    chapter_done = Signal(int)
    chapter_error = Signal(int, str)
    verdict = Signal(int, str, str)  # chapter index, QC code, Vietnamese reason
    failed = Signal(str)
    finished_ok = Signal(int, int)  # checked count, failed count

    def __init__(
        self,
        project_path: Path,
        settings: QcSettings,
        target_lang: str = "vi",
        *,
        indices: list[int] | None = None,
        start_idx: int = 0,
        end_idx: int | None = None,
        force: bool = False,
        limit: int = 0,
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.settings = settings
        self.target_lang = target_lang
        self.indices = indices
        self.start_idx = start_idx
        self.end_idx = end_idx
        self.force = force  # re-check chapters already judged
        self.limit = limit  # >0: the dialog's dry run — check this many and stop

    def run(self) -> None:
        from noveltrans.name_glossary import confirmed_glossary, read_names
        from noveltrans.translators.qc import build_name_profile, check_translation

        project = NovelProject.open(self.project_path)
        try:
            entries = read_names(project.path)
            # Only the names the user has reviewed — see `confirmed_glossary`. Failing a
            # chapter over an auto-detected "name" that was never a name would flag most of
            # a novel. Read once: it does not change mid-scan.
            glossary = confirmed_glossary(entries)
            # A scan, unlike a live translation, has the WHOLE novel in front of it — so it
            # can learn how this book actually spells each character and flag the chapter
            # that disagrees. That needs no review step and no trust in the glossary's own
            # spelling; see `build_name_profile`.
            from noveltrans.name_glossary import person_readings

            # People only (feature 121): sect names made 3x as many false variant flags.
            profile = build_name_profile(
                (c.translated for c in project.chapters() if c.translated),
                person_readings(entries).values(),
            )
            address = None
            if self.settings.address_judge is not None:
                from noveltrans.address_table import read_address

                address = read_address(project.path)
            pending = chapters_to_qc(
                project,
                self.target_lang,
                indices=self.indices,
                start_idx=self.start_idx,
                end_idx=self.end_idx,
                force=self.force,
                address=address,
            )
            if self.limit > 0:
                pending = pending[: self.limit]
            judge = build_qc_judge(self.settings.judge)
            # Feature 113. Only when switched on AND the novel has a table; a chapter with
            # none of the table's characters in it costs nothing (`prompt_for_chapter` is "").
            address_judge = None
            if address is not None and not address.empty:
                address_judge = build_address_judge(self.settings.address_judge)
            total = len(pending)
            done = 0
            failed = 0
            for chapter in pending:
                if self._checkpoint():
                    break
                title = chapter.translated_title or chapter.title
                self.progress.emit(done, total, title)
                fingerprint = chapter.qc_fingerprint()
                address_only = (
                    address_judge is not None and self.indices is None and not self.force
                    and needs_address_check_only(chapter)
                )
                if address_only:
                    from noveltrans.translators.qc import QcVerdict

                    # Passed everything else as it stands — only the pronoun check is new.
                    result = QcVerdict(chapter.qc_code, chapter.qc_reason)
                else:
                    result = check_translation(
                        chapter.content, chapter.translated_title, chapter.translated,
                        target=self.target_lang, glossary=glossary, profile=profile,
                    )
                    # The judge is asked only about a chapter the cheap checks cleared:
                    # nothing to ask about one they already failed, and the call costs quota.
                    if result.ok and judge is not None:
                        result = judge(chapter.translated)
                address_hash = None  # leave it: the pronoun check is off
                if address_judge is not None:
                    from noveltrans.address_table import chapter_check_block, check_stamp

                    # Only chapters a row actually covers: a general note alone gives the
                    # judge nothing to check, and the fixer could never act on its verdict.
                    block = chapter_check_block(address, chapter)
                    address_hash = ""  # not judged (an earlier check already failed it)
                    if result.ok and block:
                        result = address_judge(chapter.translated, block)
                        address_hash = check_stamp(block, fingerprint)
                status = QC_STATUS_OK if result.ok else QC_STATUS_FAIL
                project.save_qc_verdict(
                    chapter.index, status, result.code, result.reason, fingerprint,
                    chapter.qc_attempts if address_only else 0,
                    address_hash=address_hash,
                )
                self.verdict.emit(chapter.index, result.code, result.reason)
                self.chapter_done.emit(chapter.index)
                if not result.ok:
                    failed += 1
                done += 1
            self.progress.emit(done, total, "")
            self.finished_ok.emit(done, failed)
        finally:
            project.close()


def sample_chapters(chapters: list, size: int) -> list:
    """Up to `size` chapters: the first half of the budget in order, the rest spread evenly.

    The opening chapters are where the main cast first speak to each other; the spread
    catches relationships that change later. Reading order is kept.
    """
    if size <= 0 or len(chapters) <= size:
        return list(chapters)
    head = size // 2
    rest = chapters[head:]
    spread = size - head
    step = len(rest) / spread
    picked = [rest[int(i * step)] for i in range(spread)]
    return list(chapters[:head]) + picked


class AddressScanWorker(PausableWorker):
    """Draft an address table from a sample of chapters (feature 113), off the GUI thread.

    Reads only: the dialog merges the proposal and the user decides what to save. One LLM
    call per sampled chapter. Uses the Vietnamese translation when a chapter has one — it
    shows what the novel actually says — else the name-substituted Chinese source, asking
    the model to propose terms instead.
    """

    progress = Signal(int, int, str)  # done, total, chapter title
    scanned = Signal(list, list)  # list[AddressEntry] proposed, list[Conflict]
    # Dừng: what the chapters scanned so far found (already paid for), and how many
    # chapters that was out of the sample.
    stopped = Signal(list, list, int, int)
    failed = Signal(str)

    def __init__(
        self, project_path, engine_name: str, *, api_key: str = "", model: str = "",
        cli_command: str = "", base_url: str = "", sample_size: int = 20, parent=None,
        existing: list | tuple = (), prefer_source: bool = False,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.engine_name = engine_name
        self.api_key = api_key
        self.model = model
        self.cli_command = cli_command
        self.base_url = base_url
        self.sample_size = sample_size
        self.prefer_source = prefer_source
        # The rows the table has now (unsaved edits included): pairs it already covers are
        # measured against it, not against the scan's own majority — see `aggregate`.
        self.existing = tuple(existing)

    def run(self) -> None:
        from noveltrans.name_glossary import applied_glossary, read_names
        from noveltrans.translators import get_translator
        from noveltrans.translators.address import (
            aggregate,
            build_extract_prompt,
            dialogue_excerpt,
            parse_extract_reply,
        )
        from noveltrans.translators.names import apply_glossary

        try:
            translator = get_translator(
                self.engine_name, api_key=self.api_key, model=self.model,
                cli_command=self.cli_command, base_url=self.base_url,
            )
        except NovelTransError as exc:
            self.failed.emit(str(exc))
            return
        if not translator.supports_completion:
            self.failed.emit("Engine này không dò được — hãy chọn CLI Agent, Claude hoặc LM Studio.")
            return

        project = NovelProject.open(self.project_path)
        try:
            glossary = applied_glossary(read_names(project.path))
            names = sorted(set(glossary.values()))
            chapters = [c for c in project.chapters() if c.enabled and (c.translated or c.content)]
            source_lang = project.meta.source_lang
            translated = [c for c in chapters if c.translated]
            pool = [c for c in chapters if c.content] if self.prefer_source else (translated or chapters)
            sample = sample_chapters(pool, self.sample_size)
        finally:
            project.close()

        findings: dict[int, list] = {}
        errors: list[str] = []
        for done, chapter in enumerate(sample):
            if self._checkpoint():
                proposed, conflicts = aggregate(findings, self.existing)
                self.stopped.emit(proposed, conflicts, done, len(sample))
                return
            self.progress.emit(done, len(sample), chapter.translated_title or chapter.title)
            from_source = self.prefer_source or not chapter.translated
            text = (
                apply_glossary(chapter.content, glossary)
                if from_source
                else chapter.translated
            )
            try:
                reply = translator.complete(
                    build_extract_prompt(
                        dialogue_excerpt(text), names,
                        from_source=from_source, source_lang=source_lang,
                    )
                )
            except Exception as exc:  # noqa: BLE001 — one bad chapter must not end the scan
                errors.append(str(exc))
                continue
            findings[chapter.index + 1] = parse_extract_reply(reply)
        self.progress.emit(len(sample), len(sample), "")
        if not findings and errors:
            self.failed.emit(errors[0])
            return
        proposed, conflicts = aggregate(findings, self.existing)
        self.scanned.emit(proposed, conflicts)


class AddressFixWorker(PausableWorker):
    """Fix the xưng hô of already-translated chapters to match the table (feature 113).

    Signals mirror `RewriteWorker` so the tab can reuse its progress handling. Writes
    through `save_address_fix` — its own undo copy, so "↩︎ Hoàn tác sửa xưng hô" undoes it
    alone, and a fixed chapter is not mistaken for a style-rewritten one.

    **A chapter that fails keeps its text byte for byte** and is NOT marked as errored:
    `mark_error` sets the status to error, which would queue a perfectly good translation
    for re-translation on the next "Dịch tất cả". The failure is reported instead.
    A chapter that comes back unchanged is not written at all, so it does not get the ✍️
    marker for nothing.
    """

    progress = Signal(int, int, str)
    chapter_done = Signal(int)
    chapter_error = Signal(int, str)
    failed = Signal(str)
    finished_ok = Signal(int, int, int)  # changed, unchanged, failed

    def __init__(
        self, project_path, engine_name: str, indices: list[int], *, api_key: str = "",
        model: str = "", cli_command: str = "", base_url: str = "", parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.engine_name = engine_name
        self.indices = list(indices)
        self.api_key = api_key
        self.model = model
        self.cli_command = cli_command
        self.base_url = base_url

    def run(self) -> None:
        from noveltrans.address_table import read_address, rows_for_chapter
        from noveltrans.translators import get_translator
        from noveltrans.translators.address import fix_chapter
        from noveltrans.translators.qc import QC_ADDRESS_DRIFT
        from noveltrans.translators.rewrite import paragraphs

        try:
            translator = get_translator(
                self.engine_name, api_key=self.api_key, model=self.model,
                cli_command=self.cli_command, base_url=self.base_url,
            )
        except NovelTransError as exc:
            self.failed.emit(str(exc))
            return
        if not translator.supports_completion:
            self.failed.emit("Engine này không sửa được — hãy chọn CLI Agent, Claude hoặc LM Studio.")
            return

        project = NovelProject.open(self.project_path)
        try:
            table = read_address(project.path)
            chapters = [project.chapter(i) for i in self.indices]
            pending = [c for c in chapters if c is not None and c.translated and c.enabled]
            total = len(pending)
            changed = unchanged = errors = 0
            for done, chapter in enumerate(pending):
                if self._checkpoint():
                    break
                self.progress.emit(done, total, chapter.translated_title or chapter.title)
                rows = rows_for_chapter(table, chapter.index + 1, chapter.translated)
                try:
                    body = fix_chapter(
                        translator.complete, chapter.translated, rows, table.general_note,
                        max_chunk_chars=translator.max_chunk_chars,
                    ) if rows else chapter.translated
                except Exception as exc:  # noqa: BLE001 — keep the batch going
                    errors += 1
                    message = str(exc) if isinstance(exc, NovelTransError) else repr(exc)
                    self.chapter_error.emit(chapter.index, message)
                    continue
                # Stripped: a reply that only lost trailing spaces is not a fix, and saving
                # it would mark the chapter as fixed for nothing.
                if [q.strip() for q in paragraphs(body)] == [
                    q.strip() for q in paragraphs(chapter.translated)
                ]:
                    unchanged += 1
                    if chapter.qc_code == QC_ADDRESS_DRIFT:
                        # Nothing left to fix here (no row covers it any more, or the model
                        # found nothing): drop the verdict too, or the chapter would stay on
                        # the failure list and every click would repeat this no-op.
                        project.save_qc_verdict(chapter.index, "", "", "", "")
                        self.chapter_done.emit(chapter.index)
                    continue
                project.save_address_fix(chapter.index, body)
                if chapter.qc_code == QC_ADDRESS_DRIFT:
                    # The verdict was about the text just replaced. Back to "unchecked" —
                    # not "OK", since nothing re-judged it — so the next scan looks again
                    # and the result view stops listing a chapter that was dealt with.
                    project.save_qc_verdict(chapter.index, "", "", "", "")
                changed += 1
                self.chapter_done.emit(chapter.index)
            self.progress.emit(total, total, "")
            self.finished_ok.emit(changed, unchanged, errors)
        finally:
            project.close()


class NameScanWorker(QThread):
    """Detect character names across a whole novel, off the GUI thread.

    Reads only: the review dialog decides what to keep and writes the file itself. Joining
    a whole novel's text and initialising the segmenter takes seconds to minutes on a long
    novel, which is the only reason this is a thread at all.
    """

    scanned = Signal(list)  # list[NameEntry]

    def __init__(self, project_path, parent=None, *, latin_mode: bool = False):
        super().__init__(parent)
        self.project_path = project_path
        self.latin_mode = latin_mode  # feature 120: also find surname-less 梵拉-style names

    def run(self) -> None:
        from noveltrans.name_glossary import build_from_project
        from noveltrans.storage import NovelProject

        # Its own handle: this runs on a different thread from whoever opened the project.
        project = NovelProject.open(self.project_path)
        try:
            entries = build_from_project(project, latin_mode=self.latin_mode)
        except Exception:  # noqa: BLE001 — a failed scan must not take the window down
            entries = []
        finally:
            project.close()
        self.scanned.emit(entries)


class CliModelsWorker(QThread):
    """List the models an agent CLI offers (`<binary> models`), for the model box."""

    models_listed = Signal(str, list)  # binary, model labels

    def __init__(self, binary: str, parent=None):
        super().__init__(parent)
        self.binary = binary

    def run(self) -> None:
        import subprocess

        from noveltrans.runtime_env import no_console_kwargs

        try:
            result = subprocess.run(
                [self.binary, "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                **no_console_kwargs(),
            )
            models = (
                [line.strip() for line in result.stdout.splitlines() if line.strip()]
                if result.returncode == 0
                else []
            )
        except Exception:  # missing binary, no `models` subcommand, timeout…
            models = []
        self.models_listed.emit(self.binary, models)


class LmStudioModelsWorker(QThread):
    """List the models an LM Studio server offers, for the model box."""

    models_listed = Signal(str, list)  # base_url, model ids

    def __init__(self, base_url: str, parent=None):
        super().__init__(parent)
        self.base_url = base_url

    def run(self) -> None:
        from noveltrans.translators.lmstudio import list_models

        self.models_listed.emit(self.base_url, list_models(self.base_url))


class TagsWorker(QThread):
    """Generate the novel's YouTube tags via an LLM engine (like the '2. Dịch' engines).

    Takes the same engine params as TranslateWorker, prompts the chosen engine's
    `complete()`, parses/caps the reply to YouTube's 500-char budget, and persists the
    tags on the project's meta. Emits the comma-joined tag string on success.
    """

    finished_ok = Signal(str)  # comma-joined tags
    failed = Signal(str)

    def __init__(
        self,
        project_path: Path,
        engine_name: str,
        *,
        api_key: str = "",
        model: str = "",
        cli_command: str = "",
        base_url: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.engine_name = engine_name
        self.api_key = api_key
        self.model = model
        self.cli_command = cli_command
        self.base_url = base_url

    def run(self) -> None:
        from noveltrans.translators import get_translator
        from noveltrans.tts.tags import build_tags_prompt, format_tags, parse_tags

        project = NovelProject.open(self.project_path)
        try:
            try:
                translator = get_translator(
                    self.engine_name,
                    api_key=self.api_key,
                    model=self.model,
                    cli_command=self.cli_command,
                    base_url=self.base_url,
                )
            except NovelTransError as exc:
                self.failed.emit(str(exc))
                return
            if not translator.supports_completion:
                self.failed.emit(
                    "Engine này không tạo được tags — hãy chọn CLI Agent, Claude "
                    "hoặc LM Studio."
                )
                return
            meta = project.meta
            prompt = build_tags_prompt(
                vn_title=meta.display_name(),
                original_title=meta.title,
                author=meta.translated_author or meta.author,
                vn_description=meta.prompt_description(),
            )
            try:
                raw = translator.complete(prompt)
            except NovelTransError as exc:
                self.failed.emit(str(exc))
                return
            except Exception as exc:  # noqa: BLE001 — engine/library-specific errors
                self.failed.emit(f"Lỗi khi tạo tags: {exc!r}")
                return
            tags = format_tags(parse_tags(raw))
            if not tags:
                self.failed.emit("Không tạo được tags (phản hồi rỗng).")
                return
            project.save_tags(tags)
            self.finished_ok.emit(tags)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"Lỗi khi tạo tags: {exc!r}")
        finally:
            project.close()


class CompletionWorker(QThread):
    """Run one free-form LLM prompt on a chosen engine and return its text.

    A generic helper (used e.g. to generate an image-generation prompt for the thumbnail):
    it takes the same engine params as TranslateWorker plus a prompt string, calls the
    engine's `complete()`, and emits the raw reply. Persistence, parsing, etc. are left to
    the caller. Requires an LLM engine (`supports_completion`).
    """

    finished_ok = Signal(str)  # the model's text reply
    failed = Signal(str)

    def __init__(
        self,
        engine_name: str,
        prompt: str,
        *,
        api_key: str = "",
        model: str = "",
        cli_command: str = "",
        base_url: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.engine_name = engine_name
        self.prompt = prompt
        self.api_key = api_key
        self.model = model
        self.cli_command = cli_command
        self.base_url = base_url

    def run(self) -> None:
        from noveltrans.translators import get_translator

        try:
            translator = get_translator(
                self.engine_name,
                api_key=self.api_key,
                model=self.model,
                cli_command=self.cli_command,
                base_url=self.base_url,
            )
        except NovelTransError as exc:
            self.failed.emit(str(exc))
            return
        if not translator.supports_completion:
            self.failed.emit(
                "Engine này không tạo được nội dung — hãy chọn CLI Agent, Claude "
                "hoặc LM Studio."
            )
            return
        try:
            reply = translator.complete(self.prompt)
        except NovelTransError as exc:
            self.failed.emit(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 — engine/library-specific errors
            self.failed.emit(f"Lỗi: {exc!r}")
            return
        reply = (reply or "").strip()
        if not reply:
            self.failed.emit("Phản hồi rỗng.")
            return
        self.finished_ok.emit(reply)


class ShortenTitlesWorker(QThread):
    """Shorten a part's chapter titles via an LLM, in chunks, order preserved.

    Backs the video tab's "Shorten by AI" button. Takes the same engine params as
    `TagsWorker` but opens no project: it is handed plain strings and hands plain strings
    back, so the caller owns every read and write.

    Chunked because one part can hold hundreds of chapters, and a chunk whose reply doesn't
    parse falls back to that chunk's *original* titles instead of failing the whole run —
    losing 60 shortened titles because the model miscounted is worse than keeping them long,
    and returning fewer lines than chapters would silently misalign every timestamp after
    the gap. The returned list therefore always has exactly one entry per input title.

    Only a translator that can't be built, an engine without `complete()`, or *every* chunk
    falling back reaches `failed`.
    """

    CHUNK = 60

    progress = Signal(int, int)  # titles done, total
    finished_ok = Signal(list, int)  # shortened titles, chunks that fell back
    failed = Signal(str)

    def __init__(
        self,
        titles: list[str],
        engine_name: str,
        *,
        api_key: str = "",
        model: str = "",
        cli_command: str = "",
        base_url: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.titles = list(titles)
        self.engine_name = engine_name
        self.api_key = api_key
        self.model = model
        self.cli_command = cli_command
        self.base_url = base_url

    def run(self) -> None:
        from noveltrans.translators import get_translator
        from noveltrans.tts.description import build_shorten_prompt, parse_shortened_titles

        if not self.titles:
            self.finished_ok.emit([], 0)
            return
        try:
            translator = get_translator(
                self.engine_name,
                api_key=self.api_key,
                model=self.model,
                cli_command=self.cli_command,
                base_url=self.base_url,
            )
        except NovelTransError as exc:
            self.failed.emit(str(exc))
            return
        if not translator.supports_completion:
            self.failed.emit(
                "Engine này không rút gọn được tên chương — hãy chọn CLI Agent, Claude "
                "hoặc LM Studio."
            )
            return

        result: list[str] = []
        fell_back = 0
        chunks = 0
        for start in range(0, len(self.titles), self.CHUNK):
            chunk = self.titles[start:start + self.CHUNK]
            chunks += 1
            try:
                raw = translator.complete(build_shorten_prompt(chunk))
                shortened, ok = parse_shortened_titles(raw, chunk)
            except NovelTransError:
                shortened, ok = list(chunk), False
            except Exception:  # noqa: BLE001 — engine/library-specific errors
                shortened, ok = list(chunk), False
            if not ok:
                fell_back += 1
            result.extend(shortened)
            self.progress.emit(len(result), len(self.titles))

        if fell_back == chunks:
            self.failed.emit("Không rút gọn được tên chương (phản hồi không hợp lệ).")
            return
        self.finished_ok.emit(result, fell_back)


@dataclass
class _AudioResult:
    """One chapter's synthesis outcome, passed from a pool thread back to the
    orchestrator (which owns the sqlite connection and does all DB writes)."""

    index: int
    title: str
    status: str  # "ok" | "error" | "cancelled"
    rel_path: str = ""
    seconds: float = 0.0
    prev_audio_path: str = ""  # chapter.audio_path, for stale-file cleanup
    prev_audio_source: str = ""  # chapter.audio_source, so cleanup can spare downloads
    # Fingerprint of the text this thread actually voiced. Computed here rather than by the
    # orchestrator: by the time the result is committed the orchestrator only has a row id,
    # and re-reading the chapter to hash it could pick up an edit made mid-run — recording
    # a fingerprint for text that was never spoken.
    text_hash: str = ""
    error: str = ""


class AudioWorker(PausableWorker):
    """Generate audio for a project's translated (or original) chapters, resumably.

    A single orchestrator QThread: it loads one "probe" engine up front (fail-fast
    + voice resolution), owns the one NovelProject sqlite connection, and performs
    all DB writes. With workers == 1 it runs a plain sequential loop; with
    workers > 1 it drives a thread pool whose threads each reuse their own engine
    and only synthesize files, handing results back here to commit.
    """

    progress = Signal(int, int, str)  # done, total, chapter title / phase message
    chapter_done = Signal(int)
    chapter_error = Signal(int, str)
    failed = Signal(str)  # engine could not be constructed/loaded
    finished_ok = Signal(int, int)  # ok count, error count

    def __init__(
        self,
        project_path: Path,
        voice: str,
        out_format: str = "wav",  # "wav" or "mp3" (mp3 needs ffmpeg)
        indices: list[int] | None = None,
        use_translation: bool = True,  # False = voice the original `content`
        workers: int = 1,  # >1 synthesizes chapters in parallel (N engines in RAM)
        clean_text: bool = True,  # strip special chars before synthesis
        clean_extra_remove: str = "",  # extra chars to strip on top of the automatic clean
        gap_seconds: float | None = None,  # silence between chunks (None = engine default)
        speed: float = 1.0,  # playback tempo via ffmpeg atempo (1.0 = unchanged)
        volume: float = 1.0,  # linear gain (1.0 = unchanged)
        temperature: float = 0.0,  # VieNeu expressiveness (0.0 = model default)
        precision: str = "int8",  # VieNeu ONNX graph: "int8" (fast) or "fp32" (accurate)
        style: str = "",  # reading style ("" = model default), independent of voice
        device: str = "cpu",  # "cpu" (default) or "cuda" — see noveltrans.tts.gpu
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.voice = voice
        self.out_format = out_format
        self.indices = indices  # None = all pending; else re-generate exactly these
        self.use_translation = use_translation
        self.device = device
        # A consumer GPU cannot hold N independent model copies the way N CPU workers
        # can — clamp here, authoritatively, regardless of what the caller passes (the
        # Settings UI also clamps its spinner, but this is the guard that actually
        # matters if a stale tts_workers survives from a previous CPU session).
        self.workers = 1 if device == "cuda" else max(1, int(workers))
        self.clean_text = clean_text
        self.clean_extra_remove = clean_extra_remove
        self.gap_seconds = gap_seconds
        self.speed = speed
        self.volume = volume
        self.temperature = temperature
        self.precision = precision
        self.style = style


    def _effective_temperature(self) -> float | None:
        """0.0 (the config "unset" sentinel) → None, so the engine passes nothing."""
        return self.temperature if self.temperature and self.temperature > 0 else None

    def _apply_speed(self, out_path: Path, seconds: float) -> float:
        """Post-process the rendered WAV to `self.speed` and return the rescaled
        duration. No-op at 1.0. Needs ffmpeg — silently skipped if absent (the Settings
        control is gated on ffmpeg, so this only happens if ffmpeg was removed later)."""
        if self.speed == 1.0:
            return seconds
        from noveltrans.tts.convert import apply_tempo, ffmpeg_available

        if not ffmpeg_available():
            return seconds
        apply_tempo(out_path, self.speed)
        return seconds / self.speed

    def _write_cues(self, audio_path, cues, raw_seconds: float, seconds: float) -> None:
        """Persist this chapter's subtitle cues beside its final audio file.

        The rescale is the whole reason this lives in the worker: cues come out of the
        engine in PRE-speed time, and `_apply_speed` has just stretched the audio with
        `apply_tempo`. Deriving the factor from the two durations rather than from
        `self.speed` means it stays correct when `_apply_speed` silently no-ops (no
        ffmpeg), which is exactly when a hard-coded `1 / speed` would desync everything.

        Best-effort: a subtitle sidecar must never cost someone their rendered audio.
        """
        if not cues:
            return
        from noveltrans.tts.subtitles import scale_cues, write_cues

        try:
            factor = (seconds / raw_seconds) if raw_seconds > 0 else 1.0
            write_cues(audio_path, scale_cues(cues, factor), seconds=seconds)
        except Exception:  # noqa: BLE001 — never fail a good render over subtitles
            pass

    def run(self) -> None:
        from noveltrans.errors import TtsError
        from noveltrans.tts import get_tts_engine

        try:
            # The "probe" engine: fail fast on load errors and resolve the voice
            # once. With parallel workers it becomes the first pool thread's engine
            # (seeded below), so its ~334 MB load is never wasted.
            probe = get_tts_engine(
                "vieneu",
                voice=self.voice,
                temperature=self._effective_temperature(),
                precision=self.precision,
                style=self.style,
                device=self.device,
            )
            self.progress.emit(0, 0, "Đang tải model VieNeu (~330 MB lần đầu)…")
            probe.load()
        except TtsError as exc:
            self.failed.emit(str(exc))
            return
        except Exception as exc:
            self.failed.emit(f"Lỗi không mong đợi khi nạp TTS: {exc!r}")
            return

        # The engine may have substituted a stale/unknown voice for a real one at
        # load(); adopt the resolved voice so the filename, pending_audio dedup, and
        # stored audio_voice all reflect the voice actually spoken.
        self.voice = getattr(probe, "voice", self.voice)
        notice = getattr(probe, "voice_notice", "")
        if notice:
            self.progress.emit(0, 0, notice)

        project = NovelProject.open(self.project_path)
        try:
            source = "translated" if self.use_translation else "original"
            if self.indices is not None:
                chapters = (project.chapter(i) for i in self.indices)
                pending = [
                    c
                    for c in chapters
                    if c is not None
                    and (c.translated if self.use_translation else c.content)
                    and c.enabled
                ]
            else:
                pending = project.pending_audio(self.voice, self.use_translation)
            project.audio_dir.mkdir(parents=True, exist_ok=True)

            if self.workers == 1:
                self._run_sequential(project, probe, pending, source)
            else:
                self._run_parallel(project, probe, pending, source)
        finally:
            project.close()

    def _title_text_for(self, chapter) -> tuple[str, str]:
        """The (title, text) handed to the engine.

        Delegates to the model so that what gets VOICED and what gets FINGERPRINTED are
        by construction the same pair — a second copy of this rule here is exactly how
        staleness detection would quietly start comparing the wrong thing.
        """
        return chapter.audio_source_text(self.use_translation)

    def _run_sequential(self, project, engine, pending: list, source: str) -> None:
        """The original single-engine loop — used whenever workers == 1."""
        from noveltrans.errors import TtsError
        from noveltrans.storage.project import slugify

        total = len(pending)
        done = 0
        errors = 0
        for chapter in pending:
            if self._checkpoint():
                break
            title, text = self._title_text_for(chapter)
            self.progress.emit(done, total, title)
            # voice in the filename: re-voicing creates a NEW file, so audio
            # players that cached/imported the old one can't play stale audio
            name = f"{chapter.index + 1:04d}-{slugify(title)}-{slugify(self.voice)}.wav"
            out_path = project.audio_dir / name
            try:
                cues: list = []
                raw_seconds = engine.synthesize_chapter(
                    title,
                    text,
                    out_path,
                    # Cancel only — do NOT gate pause here. This callback is polled inside a
                    # deadline-bounded ffmpeg/TTS wait; holding it would trip the timeout, and
                    # synthesize_chapter buffers the whole chapter in RAM until it writes.
                    cancelled=lambda: self._cancelled,
                    clean=self.clean_text,
                    clean_extra_remove=self.clean_extra_remove,
                    gap_seconds=self.gap_seconds,
                    volume=self.volume,
                    cues_out=cues,
                )
                seconds = self._apply_speed(out_path, raw_seconds)
                if self.out_format == "mp3":
                    from noveltrans.tts.convert import convert_to_mp3

                    out_path = convert_to_mp3(out_path)
                rel_path = out_path.relative_to(project.path).as_posix()
                # Never unlink narration fetched from the source site: the TTS filename
                # always differs from the download's, so this would delete a file nothing
                # here can recreate and the user may no longer be entitled to re-fetch.
                # An orphan on disk is the cheap failure; losing the audio is not.
                stale = chapter.audio_path and chapter.audio_path != rel_path
                if stale and chapter.audio_source != AUDIO_SOURCE_DOWNLOADED:
                    # re-voiced with another format — drop the stale old file
                    (project.path / chapter.audio_path).unlink(missing_ok=True)
                    _drop_cues(project.path / chapter.audio_path)
                self._write_cues(out_path, cues, raw_seconds, seconds)
                project.save_audio(
                    chapter.index,
                    rel_path,
                    self.voice,
                    seconds,
                    source,
                    text_hash=chapter.audio_fingerprint(self.use_translation),
                )
                self.chapter_done.emit(chapter.index)
            except TtsError as exc:
                if self._cancelled:
                    break  # mid-chapter cancel, not a real error
                errors += 1
                project.mark_audio_error(chapter.index, str(exc))
                self.chapter_error.emit(chapter.index, str(exc))
            except Exception as exc:  # keep the batch going
                errors += 1
                project.mark_audio_error(chapter.index, repr(exc))
                self.chapter_error.emit(chapter.index, repr(exc))
            done += 1
        self.progress.emit(done, total, "")
        self.finished_ok.emit(done - errors, errors)

    def _engine_for_thread(self, tl: threading.local, seed: queue.Queue):
        """One TTS engine per pool thread, loaded once and reused across chapters.

        The first thread reuses the already-loaded probe from `seed`; later threads
        build+load their own. Only min(workers, #chapters) engines ever load, since
        this runs lazily as pool threads actually start pulling work.
        """
        engine = getattr(tl, "engine", None)
        if engine is None:
            try:
                engine = seed.get_nowait()  # reuse the loaded probe on the first thread
            except queue.Empty:
                from noveltrans.tts import get_tts_engine

                engine = get_tts_engine(  # voice already resolved
                    "vieneu",
                    voice=self.voice,
                    temperature=self._effective_temperature(),
                    precision=self.precision,
                    style=self.style,
                    device=self.device,
                )
                engine.load()  # lazy: only when a new thread actually starts
            tl.engine = engine
        return engine

    def _synth_one(self, chapter, source: str, project_path, audio_dir, tl, seed) -> _AudioResult:
        """Synthesize one chapter to disk on a pool thread. No sqlite access — the
        orchestrator commits the returned result on the connection-owning thread."""
        from noveltrans.errors import TtsError
        from noveltrans.storage.project import slugify

        if self._cancelled:
            return _AudioResult(chapter.index, "", "cancelled")
        engine = self._engine_for_thread(tl, seed)
        title, text = self._title_text_for(chapter)
        name = f"{chapter.index + 1:04d}-{slugify(title)}-{slugify(self.voice)}.wav"
        out_path = audio_dir / name
        try:
            cues: list = []
            raw_seconds = engine.synthesize_chapter(
                title,
                text,
                out_path,
                # Cancel only — do NOT gate pause here. This callback is polled inside a
                # deadline-bounded ffmpeg/TTS wait; holding it would trip the timeout, and
                # synthesize_chapter buffers the whole chapter in RAM until it writes.
                cancelled=lambda: self._cancelled,
                clean=self.clean_text,
                clean_extra_remove=self.clean_extra_remove,
                gap_seconds=self.gap_seconds,
                volume=self.volume,
                cues_out=cues,
            )
            seconds = self._apply_speed(out_path, raw_seconds)
            if self.out_format == "mp3":
                from noveltrans.tts.convert import convert_to_mp3

                out_path = convert_to_mp3(out_path)
            # Written here on the pool thread, not handed back through _AudioResult: each
            # chapter owns a distinct path, so there is nothing to serialise, and the
            # orchestrator has no business carrying subtitle data it never reads.
            self._write_cues(out_path, cues, raw_seconds, seconds)
            rel_path = out_path.relative_to(project_path).as_posix()
            return _AudioResult(
                chapter.index,
                title,
                "ok",
                rel_path,
                seconds,
                chapter.audio_path or "",
                chapter.audio_source or "",
                chapter.audio_fingerprint(self.use_translation),
            )
        except TtsError as exc:
            if self._cancelled:
                return _AudioResult(chapter.index, title, "cancelled")  # mid-chapter cancel
            return _AudioResult(chapter.index, title, "error", error=str(exc))
        except Exception as exc:  # keep the batch going
            return _AudioResult(chapter.index, title, "error", error=repr(exc))

    def _run_parallel(self, project, probe, pending: list, source: str) -> None:
        """Synthesize chapters across a thread pool; commit results here, in order
        of completion, on the sqlite-owning orchestrator thread."""
        total = len(pending)
        done = 0
        errors = 0
        if total == 0:
            self.progress.emit(0, 0, "")
            self.finished_ok.emit(0, 0)
            return

        tl = threading.local()
        seed: queue.Queue = queue.Queue()
        seed.put(probe)  # first pool thread reuses the already-loaded probe
        pending_iter = iter(pending)
        inflight: set = set()
        n_workers = min(self.workers, total)
        pool = ThreadPoolExecutor(max_workers=n_workers)

        def submit_next() -> bool:
            # Paused means "start nothing new". Returning False here cannot end the run
            # early: the drain loop holds at its checkpoint while paused instead of
            # treating an empty pool as "finished".
            if self._cancelled or self.is_paused():
                return False
            try:
                chapter = next(pending_iter)
            except StopIteration:
                return False
            inflight.add(
                pool.submit(
                    self._synth_one, chapter, source, project.path, project.audio_dir, tl, seed
                )
            )
            return True

        try:
            for _ in range(n_workers):
                if not submit_next():
                    break
            while True:
                # Hold here while paused — never break out of the loop for a pause, or
                # the run would report itself finished. Nothing new is submitted while
                # held (submit_next gates on it too); chapters already on pool threads
                # keep going and are committed below once we resume.
                self._checkpoint()
                if not inflight:
                    # Pool is empty: either the batch is done, or a pause drained it and
                    # a resume should refill it. submit_next says which.
                    if not submit_next():
                        break
                    continue
                finished, still = wait(inflight, return_when=FIRST_COMPLETED)
                inflight = set(still)
                for fut in finished:
                    result = fut.result()
                    if result.status == "cancelled":
                        continue  # not counted, no write (matches sequential break)
                    if result.status == "ok":
                        stale = (
                            result.prev_audio_path
                            and result.prev_audio_path != result.rel_path
                            # spare downloaded narration — see _run_sequential
                            and result.prev_audio_source != AUDIO_SOURCE_DOWNLOADED
                        )
                        if stale:
                            # re-voiced with another format — drop the stale old file
                            (project.path / result.prev_audio_path).unlink(missing_ok=True)
                            _drop_cues(project.path / result.prev_audio_path)
                        project.save_audio(
                            result.index,
                            result.rel_path,
                            self.voice,
                            result.seconds,
                            source,
                            text_hash=result.text_hash,
                        )
                        self.chapter_done.emit(result.index)
                    else:  # "error"
                        errors += 1
                        project.mark_audio_error(result.index, result.error)
                        self.chapter_error.emit(result.index, result.error)
                    done += 1
                    self.progress.emit(done, total, result.title)
                    submit_next()  # backfill; a no-op once cancelled or exhausted
        finally:
            pool.shutdown(wait=True)  # let in-flight chapters finish/cancel cleanly
        self.progress.emit(done, total, "")
        self.finished_ok.emit(done - errors, errors)


class AudioManifestWorker(QThread):
    """List what audio a source site publishes for one novel, off-thread.

    One request (the landing page carries the whole TOC), so this is a plain QThread with
    no pause gate — there is nothing to pause between.
    """

    listed = Signal(list)  # manifest entries, as the adapter returns them
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, url: str, delay: float = 2.0, cookies: str = "", parent=None):
        super().__init__(parent)
        self.url = url
        self.delay = max(float(delay), 2.0)  # the adapter's politeness floor
        self.cookies = cookies

    def run(self) -> None:
        try:
            client = HttpClient(delay_seconds=self.delay)
            adapter = adapter_for_url(self.url, client)
            if adapter is None or not hasattr(adapter, "fetch_audio_manifest"):
                self.failed.emit("Nguồn của truyện này không hỗ trợ tải audio.")
                return
            client.set_cookies(self.cookies)
            adapter.on_status = self.progress.emit
            self.listed.emit(list(adapter.fetch_audio_manifest(self.url)))
        except NovelTransError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 — a background list must never crash the GUI
            self.failed.emit(f"Lỗi không mong đợi khi đọc danh sách audio: {exc!r}")


class AudioDownloadWorker(PausableWorker):
    """Fetch narration published by the source site, instead of synthesizing it.

    Writes to `source_audio`, NOT to chapter rows. Releases are a separate edition of the
    work — the reference novel ships 21 of them against 122 chapters, each covering a
    five-chapter range — so landing one on a chapter row made a whole volume look like
    that chapter's narration, and put site audio in the chapter list where it does not
    belong.

    Single-site (tieuthuyetmang) by design: the adapter must expose `fetch_audio_manifest`
    and `fetch_audio_url`, and the worker refuses politely when it does not. `SiteAdapter`
    is deliberately NOT widened for two methods only one site can answer.

    Sequential only. The adapter's docstring forbids parallel requests, and the files are
    large enough (up to 203 MB; 1.7 GB for a whole novel) that concurrency would buy
    little but a rate-limit.
    """

    progress = Signal(int, int, str)  # done, total, release title / phase message
    item_done = Signal(int)  # release number
    item_error = Signal(int, str)
    failed = Signal(str)  # nothing could be attempted at all
    finished_ok = Signal(int, int)  # ok count, error count

    def __init__(
        self,
        project_path: Path,
        delay: float = 2.0,
        cookies: str = "",
        numbers: list[int] | None = None,
        skip_downloaded: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        # The adapter asks for >=2s and says why; a lower setting elsewhere in the app
        # must not quietly override a politeness rule for a small paid site.
        self.delay = max(float(delay), 2.0)
        self.cookies = cookies
        self.numbers = numbers  # None = every release the manifest offers
        # Audio already fetched is not re-fetched: the files are 50-200 MB each and the
        # bytes cannot change. Only the explicit "Tải lại" affordances turn this off.
        self.skip_downloaded = skip_downloaded
        self.skipped = 0  # set by _resolve; read by the tab for its summary line

    def run(self) -> None:
        from noveltrans.errors import AudioUnavailableError, AuthRequiredError, ScrapeError
        from noveltrans.errors import TtsError
        from noveltrans.scrapers.tieuthuyetmang import chapter_url, slug
        from noveltrans.storage.project import slugify
        from noveltrans.tts.convert import DownloadCancelled, download_media, probe_duration

        project = NovelProject.open(self.project_path)
        try:
            client = HttpClient(delay_seconds=self.delay)
            adapter = adapter_for_url(project.meta.url, client)
            if adapter is None or not hasattr(adapter, "fetch_audio_url"):
                self.failed.emit("Nguồn của truyện này không hỗ trợ tải audio.")
                return
            client.set_cookies(self.cookies)

            done = 0
            total = 0
            adapter.on_status = lambda msg: self.progress.emit(done, total, msg)
            try:
                manifest = adapter.fetch_audio_manifest(project.meta.url)
            except (ScrapeError, NovelTransError) as exc:
                self.failed.emit(str(exc))
                return

            novel_slug = slug(project.meta.url)
            releases = project.sync_source_audio(manifest)
            targets = self._resolve(releases)
            total = len(targets)
            if self.skipped:
                self.progress.emit(0, total, f"Bỏ qua {self.skipped} mục đã tải.")
            if not total:
                message = (
                    f"Đã tải đủ {self.skipped} mục audio."
                    if self.skipped
                    else "Không tìm thấy mục nào có audio."
                )
                self.progress.emit(0, 0, message)
                self.finished_ok.emit(0, 0)
                return

            project.audio_dir.mkdir(parents=True, exist_ok=True)
            errors = 0
            for release in targets:
                if self._checkpoint():
                    break
                self.progress.emit(done, total, release.title)
                try:
                    url = adapter.fetch_audio_url(
                        ChapterRef(
                            index=release.index,
                            title=release.title,
                            # `fetch_audio_url` only reads the URL, to recover the slug
                            # and the number it turns into /nghe/<n>.
                            url=chapter_url(novel_slug, release.number),
                        )
                    )
                    # The extension comes from the URL: this site publishes some volumes
                    # as .mp3 and others as .aac, and a hardcoded suffix would leave AAC
                    # bytes in a file called .mp3 for every player downstream to mishandle.
                    suffix = Path(url.split("?")[0]).suffix.lower() or ".mp3"
                    name = f"nguon-{release.ord:04d}-{slugify(release.title)}{suffix}"
                    out_path = project.audio_dir / name
                    self._download(release, url, out_path, done, total, download_media)
                    seconds = probe_duration(out_path)
                    rel_path = out_path.relative_to(project.path).as_posix()
                    # The only file this may unlink is our OWN earlier download of the
                    # same release, and only when the extension changed.
                    if release.path and release.path != rel_path:
                        (project.path / release.path).unlink(missing_ok=True)
                    project.save_source_audio(release.number, rel_path, seconds)
                    self.item_done.emit(release.number)
                except DownloadCancelled:
                    break  # .part kept on disk; the next run resumes it
                except (AudioUnavailableError, AuthRequiredError, ScrapeError, TtsError) as exc:
                    # Report and carry on: one volume the account cannot reach must not
                    # abandon the twenty it can.
                    errors += 1
                    project.mark_source_audio_error(release.number, str(exc))
                    self.item_error.emit(release.number, str(exc))
                done += 1

            self.progress.emit(done, total, "")
            self.finished_ok.emit(done - errors, errors)
        finally:
            project.close()

    def _download(self, release, url, out_path, done, total, download_media) -> None:
        """One file, with byte progress folded into the existing (done, total) signal."""
        label = release.title

        def on_progress(got: int, size: int) -> None:
            if size:
                self.progress.emit(done, total, f"{label} — {got / 1e6:.0f}/{size / 1e6:.0f} MB")

        download_media(
            url,
            out_path,
            cookies=self.cookies,
            cancelled=lambda: self._cancelled,
            on_progress=on_progress,
        )

    def _resolve(self, releases: list) -> list:
        """Which releases this run should fetch, in reading order."""
        wanted = set(self.numbers) if self.numbers is not None else None
        targets = []
        self.skipped = 0
        for release in releases:
            if wanted is not None and release.number not in wanted:
                continue
            already = release.has_audio and (self.project_path / release.path).exists()
            if self.skip_downloaded and already:
                # The file is on disk and byte-identical to what the site would send
                # again. Counted, not silently dropped, so the summary can say so.
                self.skipped += 1
                continue
            targets.append(release)
        return targets



class MergeWorker(PausableWorker):
    """Merge per-chapter audio into one or more files (all / range / batch), off-thread."""

    progress = Signal(int, int, str)  # windows done, total windows, label
    file_done = Signal(str)  # each output file path as it finishes
    finished_ok = Signal(int)  # number of files written
    failed = Signal(str)

    def __init__(
        self,
        project_path: Path,
        voice: str,
        fmt: str,  # "m4b" | "mp3"
        mode: str,  # "all" | "range" | "batch"
        start: int | None = None,
        end: int | None = None,
        batch: int | None = None,
        source_audio: bool = False,  # merge the site's audio edition (059.07)
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.voice = voice
        # Render the SITE's audio edition instead of chapter audio (059.07).
        self.source_audio = source_audio
        self.fmt = fmt
        self.mode = mode
        # NOTE: not `self.start` — that would shadow QThread.start() and the thread
        # would never launch. Same care for end/batch for symmetry.
        self.start_num = start
        self.end_num = end
        self.batch_size = batch


    def _nothing_message(self) -> str:
        """Why the plan came out empty — the two cases need different advice."""
        if self.source_audio:
            return "Chưa tải mục audio nào từ trang nguồn trong phạm vi đã chọn."
        return "Không có chương nào có audio giọng này trong phạm vi đã chọn."

    def run(self) -> None:
        from noveltrans.errors import TtsError
        from noveltrans.tts.merge import (
            MergeCancelled,
            MergeSegment,
            chapter_marker_title,
            merge_chapters,
            plan_merge_windows,
            plan_source_windows,
        )

        project = NovelProject.open(self.project_path)
        try:
            if self.source_audio:
                windows = plan_source_windows(
                    project.source_audio(),
                    self.mode,
                    start=self.start_num,
                    end=self.end_num,
                    batch=self.batch_size,
                )
            else:
                windows = plan_merge_windows(
                    project.chapters(),
                    self.voice,
                    self.mode,
                    start=self.start_num,
                    end=self.end_num,
                    batch=self.batch_size,
                )
            if not windows:
                self.failed.emit(self._nothing_message())
                return
            project.audio_dir.mkdir(parents=True, exist_ok=True)
            # slug_name(), not display_name(): the stem keys the merged file, so
            # renaming the novel must not move it. Pinned before the first write, so a
            # later re-translation cannot move it either. See NovelMeta.slug_name().
            slug = project.meta.slug_name()
            project.pin_slug(slug)
            ext = "m4b" if self.fmt == "m4b" else "mp3"
            total = len(windows)
            written = 0
            for i, window in enumerate(windows):
                if self._checkpoint():
                    break
                # resolve to on-disk segments, skipping any file that went missing
                segments = [
                    MergeSegment(
                        path=self.project_path / c.audio_path,
                        seconds=c.audio_seconds,
                        title=chapter_marker_title(c),
                    )
                    for c in window.chapters
                    if (self.project_path / c.audio_path).is_file()
                ]
                if not segments:
                    continue
                if total == 1 and self.mode == "all":
                    name = f"{slug}.{ext}"
                else:
                    name = f"{slug}-{window.first_num:04d}-{window.last_num:04d}.{ext}"
                out_path = project.audio_dir / name  # alongside the per-chapter files
                self.progress.emit(i, total, name)
                try:
                    # Cancel only — do NOT gate pause here. This callback is polled inside a
                    # deadline-bounded ffmpeg/TTS wait; holding it would trip the timeout, and
                    # synthesize_chapter buffers the whole chapter in RAM until it writes.
                    merge_chapters(segments, out_path, self.fmt, cancelled=lambda: self._cancelled)
                    written += 1
                    self.file_done.emit(str(out_path))
                except MergeCancelled:
                    break  # user stopped — partial files kept, not an error
                except TtsError as exc:
                    self.failed.emit(str(exc))
                    return
            self.progress.emit(total, total, "")
            self.finished_ok.emit(written)
        except Exception as exc:  # keep unexpected errors on-screen
            self.failed.emit(f"Lỗi khi ghép audio: {exc!r}")
        finally:
            project.close()


def commentary_translator(ai_params: dict):
    """(translator, engine name, model) for writing the intro and commentary (feature
    140), or a CommentaryError saying what to pick."""
    from noveltrans.translators import get_translator
    from noveltrans.tts.commentary_pipeline import CommentaryError

    params = dict(ai_params or {})
    engine_name = params.pop("engine_name", "")
    hint = ("— chọn engine AI (CLI Agent, Claude hoặc LM Studio) ở đầu tab Video, "
            "hoặc bỏ chọn “Giới thiệu & bình luận” và “Bình luận chương”.")
    if not engine_name:
        raise CommentaryError(f"Chưa chọn engine AI để viết lời giới thiệu và bình luận {hint}")
    translator = get_translator(engine_name, **params)
    if not translator.supports_completion:
        raise CommentaryError(f"Engine AI này không viết được lời bình {hint}")
    return translator, engine_name, params.get("model", "")


class LazyNarrator:
    """Reads the intro and commentary aloud, loading the voice model only when some
    audio actually has to be made (a re-render that reuses everything never loads it)."""

    _KEYS = ("temperature", "precision", "style", "clean", "clean_extra_remove",
             "gap_seconds", "volume", "speed")

    def __init__(self, voice: str, settings: dict, cancelled, notify):
        self.voice = voice
        self.settings = dict(settings or {})
        self.cancelled = cancelled
        self.notify = notify
        self._engine = None
        self._narrate = None

    @property
    def audio_settings(self) -> dict:
        """What the audio depends on — a change re-voices the scripts."""
        return {k: self.settings.get(k) for k in self._KEYS}

    def narrate(self, script: str, wav: Path) -> float:
        if self._narrate is None:
            from noveltrans.tts import get_tts_engine
            from noveltrans.tts.commentary_pipeline import make_narrator

            s = self.settings
            self.notify("🎙️ Đang tải giọng đọc…")
            engine = get_tts_engine(
                "vieneu", voice=self.voice,
                temperature=(s.get("temperature") or None),  # 0.0 = the model default
                precision=s.get("precision", "int8"), style=s.get("style", ""),
                device=s.get("device", "cpu"),
            )
            engine.load()
            notice = getattr(engine, "voice_notice", "")
            if notice:
                self.notify(notice)
            self._engine = engine
            self._narrate = make_narrator(engine, s, self.cancelled)
        return self._narrate(script, wav)

    def release(self) -> None:
        self._engine = self._narrate = None


class CommentaryPreviewWorker(QThread):
    """The "Lời giới thiệu & bình luận" window's background job (feature 140): write the
    scripts (`job="scripts"`) or read one aloud (`job="narrate"`), without rendering."""

    progress = Signal(str)
    scripts_ready = Signal(dict)  # {"intro": …, "outro": …}
    audio_ready = Signal(str, str)  # key, wav path
    failed = Signal(str)

    def __init__(self, project_path: Path, chapter_indices: list[int], out_path: Path, *,
                 job: str, novel_title: str, channel: str, part_num: int | None,
                 ai_params: dict | None = None, voice: str = "",
                 tts_settings: dict | None = None, rewrite: tuple[str, ...] = (),
                 refresh_chapters: tuple[int, ...] = (), key: str = "",
                 with_commentary: bool = True, notes_every: int = 0,
                 notes_skip_last: bool = False, notes_target=None, parent=None):
        super().__init__(parent)
        # what "scripts" writes: the intro/outro (unless off — a rewrite of one still
        # does), and the notes between chapters when `notes_every` > 0
        self.with_commentary = with_commentary
        self.notes_every = int(notes_every or 0)
        self.notes_skip_last = notes_skip_last
        self.notes_target = notes_target
        self.project_path = Path(project_path)
        self.chapter_indices = list(chapter_indices)
        self.out_path = Path(out_path)
        self.job = job
        self.novel_title = novel_title
        self.channel = channel
        self.part_num = part_num
        self.ai_params = dict(ai_params or {})
        self.voice = voice
        self.tts_settings = dict(tts_settings or {})
        self.rewrite = tuple(rewrite)
        self.refresh_chapters = tuple(refresh_chapters)
        self.key = key
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _chapters(self, project) -> list:
        return [c for c in (project.chapter(i) for i in self.chapter_indices) if c]

    def _narrate(self) -> None:
        from noveltrans.tts import chapter_notes as N
        from noveltrans.tts.commentary_pipeline import (
            narrate_notes,
            narrate_piece,
            plan_part_notes,
        )

        narrator = LazyNarrator(self.voice, self.tts_settings,
                                lambda: self._cancelled, self.progress.emit)
        try:
            if self.key.startswith("note-"):
                project = NovelProject.open(self.project_path)
                try:
                    manifest, _pending = plan_part_notes(
                        self._chapters(project), self.out_path,
                        every=self.notes_every or 1, skip_last=self.notes_skip_last)
                finally:
                    project.close()
                N.write_notes_manifest(self.out_path, manifest)
                narrate_notes(self.out_path, voice=self.voice,
                              audio_settings=narrator.audio_settings,
                              narrate=narrator.narrate, progress=self.progress.emit,
                              cancelled=lambda: self._cancelled, only=(self.key,))
                wav = N.sidecar_wav(self.out_path, self.key)
            else:
                wav = narrate_piece(
                    self.out_path, self.key, voice=self.voice,
                    audio_settings=narrator.audio_settings,
                    narrate=narrator.narrate, progress=self.progress.emit)
        finally:
            narrator.release()
        self.audio_ready.emit(self.key, str(wav))

    def run(self) -> None:
        from noveltrans.tts import chapter_notes as N
        from noveltrans.tts.commentary_pipeline import (
            read_scripts,
            summarise_chapters,
            write_part_notes,
            write_part_scripts,
        )

        try:
            if self.job == "narrate":
                self._narrate()
                return
            translator, engine_name, model = commentary_translator(self.ai_params)
            project = NovelProject.open(self.project_path)
            try:
                chapters = self._chapters(project)
                if not chapters:
                    self.failed.emit("Phần này không còn chương nào.")
                    return
                common = dict(novel_title=self.novel_title, complete=translator.complete,
                              progress=self.progress.emit,
                              cancelled=lambda: self._cancelled, engine_label=engine_name)
                pieces = tuple(k for k in self.rewrite if k in ("intro", "outro"))
                if self.with_commentary or pieces:
                    scripts = write_part_scripts(
                        project, chapters, self.out_path, channel=self.channel,
                        part_num=self.part_num, model_label=model, rewrite=pieces,
                        refresh_chapters=self.refresh_chapters, **common)
                else:
                    if self.refresh_chapters:
                        summarise_chapters(project, chapters,
                                           refresh=set(self.refresh_chapters), **common)
                    scripts = read_scripts(self.out_path)
                if self.notes_every > 0:
                    for note in write_part_notes(
                            project, chapters, self.out_path, every=self.notes_every,
                            skip_last=self.notes_skip_last, channel=self.channel,
                            rewrite=tuple(k for k in self.rewrite if k.startswith("note-")),
                            target=self.notes_target, **common):
                        scripts[note.key] = N.read_note_text(self.out_path, note)
            finally:
                project.close()
            self.scripts_ready.emit(scripts)
        except NovelTransError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 — keep unexpected errors on-screen
            self.failed.emit(f"Lỗi không mong đợi: {exc!r}")


class VideoWorker(PausableWorker):
    """Render per-chapter audio into MP4 video(s) (all / range / batch), off-thread.

    A structural clone of MergeWorker: same window selection, same one-file-per-window
    loop, same cancel handling. Each window becomes a video (background image + audio +
    burned-in chapter titles) plus a companion YouTube-description .txt.
    """

    progress = Signal(int, int, str)  # windows done, total windows, label
    file_done = Signal(str)  # each output .mp4 path as it finishes
    finished_ok = Signal(int)  # number of videos written
    failed = Signal(str)

    def __init__(
        self,
        project_path: Path,
        voice: str,
        mode: str,  # "all" | "range" | "batch"
        image_path: Path,
        start: int | None = None,
        end: int | None = None,
        batch: int | None = None,
        width: int = 1920,
        height: int = 1080,
        fps: int = 25,  # motion video (waveform) — smoother than 019's static 12
        spin_vinyl: bool = True,  # False → static disc (skips the costly per-frame rotate)
        font: str = "",  # title font family; "" → the bundled default (FONT_NAME)
        font_key: str = "",  # font registry key for the in-video title font
        thumb_font_key: str = "",  # font registry key for the thumbnail text; "" → font_key
        thumb_title_pos: tuple[float, float] | None = None,  # cover title (x, y) fractions
        thumb_part_pos: tuple[float, float] | None = None,  # cover "PHẦN N" (x, y) fractions
        # cover text-size multipliers; None → the renderer's 1.0 (the original layout)
        thumb_title_scale: float | None = None,
        thumb_part_scale: float | None = None,
        thumb_tagline_scale: float | None = None,
        thumb_title_align: str = "",  # cover title flush edge; "" → the renderer's "left"
        thumb_title_text: str = "",  # cover title with the user's line breaks; "" → auto-wrap
        title_order: str = "name_first",  # "{tên} - Phần N" | "part_first": "Phần N - {tên}"
        burn_subtitles: bool = False,  # also burn the narration into the video
        show_bars: bool = True,  # False → no audio visualiser (faster, smaller, roomier titles)
        layout: str = "player",  # "player" (music player) | "vtuber" (avatar + chat)
        title_scale: float | None = None,  # in-video novel-title size multiplier; None → 1.0
        encoder: str = "libx264",  # video codec: "libx264" (CPU) | "h264_nvenc" (NVIDIA GPU)
        bg_color: str = "",  # background hex "#rrggbb"; "" → the default pastel gradient
        photo_focus: tuple[float, float] | None = None,  # small-photo framing; None → centre
        photo_zoom: float | None = None,  # small-photo zoom; None → 1.0 (just covers the box)
        skip_existing: bool = False,  # skip parts whose .mp4 already exists (batch "continue")
        part_num: int | None = None,  # explicit part # for a single range-mode re-render;
                                       # None → computed per-window (batch/whole-novel runs)
        explicit_windows: list | None = None,  # render exactly these MergeWindows (a
                                                # multi-select "Tạo video"), bypassing
                                                # `mode`-based planning entirely
        explicit_part_numbers: dict | None = None,  # {first_num: part_num} for
                                                      # `explicit_windows` — see `_part_number`
        credit: str = "",  # "Tạo bởi: …" line; "" → the default (Fox Novel)
        tagline: str = "",  # thumbnail subtitle under "PHẦN N"
        thumb_image_path: Path | str = "",  # thumbnail base image; "" → reuse image_path
        tags: str = "",  # novel-level YouTube tags (comma-joined) written per part
        source_audio: bool = False,  # render the site's audio edition (059.07)
        qr_overlay=None,  # QrOverlay | None — donation QR card beside the logo
        # feature 140: open each part with an AI-written intro and close it with the
        # channel's commentary, voiced in the part's voice. Off by default here (the tab
        # turns it on); `ai_params` are `_ai_engine_params()`, `tts_settings` the voice
        # settings (precision, device, temperature, style, clean, gap, volume, speed).
        commentary: bool = False,
        ai_params: dict | None = None,
        tts_settings: dict | None = None,
        # the channel's short note after every `notes_every` chapters (same AI engine and
        # voice as the commentary; off by default)
        chapter_notes: bool = False,
        notes_every: int = 1,
        notes_in_index: bool = False,  # each note its own line in the description index
        notes_target: tuple[int, int] | None = None,  # (min, max) s; None → 30–45
        chapter_prefix: str = "",  # text before each chapter line of the index (feature 141)
        title_tag: str | None = None,  # VTuber stream tag; None → 【READING】, "" → none
        parent=None,
    ):
        super().__init__(parent)
        self.title_tag = title_tag
        self.chapter_prefix = chapter_prefix
        self.notes_target = notes_target
        self.qr_overlay = qr_overlay
        self.commentary = commentary
        self.chapter_notes = chapter_notes
        self.notes_every = max(1, int(notes_every or 1))
        self.notes_in_index = notes_in_index
        self.ai_params = dict(ai_params or {})
        self.tts_settings = dict(tts_settings or {})
        self.project_path = Path(project_path)
        self.voice = voice
        self.source_audio = source_audio
        self.mode = mode
        self.image_path = Path(image_path)
        # NOTE: not `self.start` — that shadows QThread.start() (same trap as MergeWorker).
        self.start_num = start
        self.end_num = end
        self.batch_size = batch
        self.width = width
        self.height = height
        self.fps = fps
        self.spin_vinyl = spin_vinyl
        self.font = font
        self.font_key = font_key
        self.thumb_font_key = thumb_font_key
        self.thumb_title_pos = thumb_title_pos
        self.thumb_part_pos = thumb_part_pos
        self.thumb_title_scale = thumb_title_scale
        self.thumb_part_scale = thumb_part_scale
        self.thumb_tagline_scale = thumb_tagline_scale
        self.thumb_title_align = thumb_title_align
        self.thumb_title_text = thumb_title_text
        self.title_order = title_order
        self.burn_subtitles = burn_subtitles
        self.show_bars = show_bars
        self.layout = layout
        self.title_scale = title_scale
        self.encoder = encoder
        self.bg_color = bg_color
        self.photo_focus = photo_focus
        self.photo_zoom = photo_zoom
        self.skip_existing = skip_existing
        self.part_num = part_num
        self.explicit_windows = explicit_windows
        self.explicit_part_numbers = explicit_part_numbers or {}
        self.credit = credit
        self.tagline = tagline
        self.thumb_image_path = str(thumb_image_path or "")
        self.tags = tags


    def _nothing_message(self) -> str:
        """Why the plan came out empty — the two cases need different advice."""
        if self.source_audio:
            return "Chưa tải mục audio nào từ trang nguồn trong phạm vi đã chọn."
        return "Không có chương nào có audio giọng này trong phạm vi đã chọn."

    def run(self) -> None:
        from noveltrans.errors import TtsError
        from noveltrans.tts.merge import (
            MergeCancelled,
            MergeSegment,
            chapter_marker_title,
            part_number,
            plan_merge_windows,
            plan_source_windows,
        )
        from noveltrans.tts.player_skin import clamp_photo_focus, clamp_photo_zoom, hex_to_rgb
        from noveltrans.tts.thumbnail import render_thumbnail
        from noveltrans.tts.video import (
            DEFAULT_TITLE_SCALE,
            FONT_NAME,
            _with_real_durations,
            build_upload_title,
            discover_committed_video_windows,
            fit_video_description,
            font_dir_context,
            plan_locked_video_windows,
            render_video,
            resolve_part_video,
            video_font,
            video_part_name,
        )
        from noveltrans.video_inserts import clear_rendered
        from noveltrans.video_part_numbers import (
            apply_part_offsets,
            effective_part_number,
            read_part_offsets,
        )
        from noveltrans.video_state import effective_created
        from noveltrans.video_windows import read_manual_windows

        bg_rgb = hex_to_rgb(self.bg_color)

        project = NovelProject.open(self.project_path)
        try:
            project.video_dir.mkdir(parents=True, exist_ok=True)
            # slug_name(), not display_name(): the stem keys <stem>.mp4 and every
            # sidecar beside it, so renaming the novel must not move them. Pinned before
            # the first write, so a later re-translation cannot move them either.
            slug = project.meta.slug_name()
            project.pin_slug(slug)
            novel_title = project.meta.display_name()

            # Batch mode always honors manual split/merge boundaries (see
            # `noveltrans.video_windows`) — even "Tạo lại tất cả video". A manual split
            # exists to solve a real constraint (a part over YouTube's 12h cap) that
            # doesn't go away just because the background image or quality changed; silently
            # re-merging it back together on redo-all would reintroduce the exact policy
            # violation the split was for. Auto-discovered "đã tạo" commits are different —
            # those are just a timing artifact and redo-all is free to blow past them.
            #
            # `skip_existing` batch runs ("Tạo video", never "Tạo lại tất cả") additionally
            # honor those commits: a part already committed with fewer than a full batch of
            # chapters stays that size; new chapters start the next part instead of
            # retroactively growing it. Range/whole-novel mode has no batch grid at all, so
            # neither kind of lock applies — see `plan_locked_video_windows`.
            # `explicit_windows` (a multi-select "Tạo video" from the context menu) skips
            # all of this planning — the caller already knows exactly which windows and
            # part numbers it wants, computed from the same locked/manual-aware plan the
            # table shows.
            #
            # A `source_audio` run skips it too, in EVERY mode — see its branch below.
            #
            # Manual "Phần N" corrections (`noveltrans.video_part_numbers`) are applied on
            # top of whichever of those branches runs, never inside the planning — they
            # move numbers only, never chapter spans. `explicit_part_numbers` is the one
            # exception: the table computed those from its own already-corrected numbers,
            # so applying the offset again here would double-shift them.
            part_offsets = read_part_offsets(
                project.path, source_audio=self.source_audio
            )
            locked_part_numbers: dict[int, int] = {}
            if self.explicit_windows is not None:
                windows = self.explicit_windows
                locked_part_numbers = dict(self.explicit_part_numbers)
            elif self.source_audio:
                # BEFORE the batch branch: the site's audio edition has no chapter grid to
                # lock. Batch mode here is a plain fixed grid over releases, exactly what
                # the parts table previews (`_windows_for_current_selection`).
                # `MergeWorker.run()` orders its branches the same way for the same reason.
                #
                # Manual split/merge boundaries stay out because `video_manual_windows.json`
                # is a single per-novel map keyed by CHAPTER number, with no room for a
                # second number space — a manual split of "chương 1-10" would otherwise
                # reshape "phần 1-10" of the releases.
                #
                # Commit discovery stays out for a narrower reason than feature 066 gave.
                # 066 argued the semantics don't exist for releases; that was wrong — a
                # source window DOES grow retroactively when later releases are downloaded
                # after an earlier part was rendered, which is exactly what commit-locking
                # is for. Since 067 the two editions no longer share a filename namespace,
                # so `discover_committed_video_windows(..., source_audio=True)` would now
                # be well defined. What still blocks it is `plan_locked_video_windows`:
                # it filters on `c.audio_voice`, which `SourceAudio` does not have.
                windows = plan_source_windows(
                    project.source_audio(),
                    self.mode,
                    start=self.start_num,
                    end=self.end_num,
                    batch=self.batch_size,
                )
            elif self.mode == "batch":
                manual = read_manual_windows(project.path)
                committed = (
                    discover_committed_video_windows(project.video_dir, slug)
                    if self.skip_existing else {}
                )
                locked = plan_locked_video_windows(
                    project.chapters(), self.voice, self.batch_size,
                    {**committed, **manual},
                )
                windows = [w for _, w in locked]
                locked_part_numbers = apply_part_offsets(
                    {w.first_num: pn for pn, w in locked}, part_offsets
                )
            else:
                windows = plan_merge_windows(
                    project.chapters(),
                    self.voice,
                    self.mode,
                    start=self.start_num,
                    end=self.end_num,
                    batch=self.batch_size,
                )
            if not windows:
                self.failed.emit(self._nothing_message())
                return
            total = len(windows)
            written = 0
            # Plan every part first (paths, numbers, what to skip), so the intro and
            # commentary of all of them can be prepared before the first long encode:
            # an AI or TTS failure then shows within minutes, not hours into the run.
            jobs = []
            for i, window in enumerate(windows):
                segments = [
                    MergeSegment(
                        path=self.project_path / c.audio_path,
                        seconds=c.audio_seconds,
                        title=chapter_marker_title(c),
                    )
                    for c in window.chapters
                    if (self.project_path / c.audio_path).is_file()
                ]
                if not segments:
                    continue
                whole_novel = total == 1 and self.mode == "all"
                name = video_part_name(
                    slug, window.first_num, window.last_num,
                    whole_novel=whole_novel, source_audio=self.source_audio,
                )
                # Each part goes in its own folder (video + sidecars) so it can be
                # uploaded on its own; legacy flat renders still count for skip_existing.
                out_path = project.video_dir / Path(name).stem / name
                legacy_path = project.video_dir / name
                # Same resolution `_part_output_path` uses in the tab — the EDITION as
                # well as the layout: prefer the per-folder path, fall back to a
                # pre-existing legacy flat file, or a part folder marked as having a
                # chapter inserted (feature 104) that covers this window. If the two
                # ever disagree, the tab shows one file and the worker writes another.
                # This is the exact path the "Trạng thái" tick's sidecar sits beside, so
                # a part manually marked "đã tạo" is skipped here too — not just file
                # existence — even though no .mp4 has actually been rendered for it.
                resolved = resolve_part_video(
                    project.video_dir, slug, window.first_num, window.last_num,
                    whole_novel=whole_novel, source_audio=self.source_audio,
                )
                if resolved != legacy_path:
                    out_path = resolved  # a legacy flat part re-renders into a folder
                if self.skip_existing and effective_created(resolved):
                    self.progress.emit(i + 1, total, "")  # already made (or marked) — skip
                    continue
                # From the chapter range, not `i`: rendering one part on its own used
                # to title it "Phần 1" while its file kept the real range. Precedence:
                # an explicit `self.part_num` (a single range-mode re-render, whose
                # caller already knows the true number — grid arithmetic can't derive
                # it once a batch window is locked), then the locked-plan's own number
                # (batch + skip_existing), then plain grid arithmetic for everything
                # else (redo-all, or a genuinely custom range with no batch grid).
                if whole_novel:
                    part_num = None
                elif self.part_num is not None:
                    part_num = self.part_num
                elif window.first_num in locked_part_numbers:
                    part_num = locked_part_numbers[window.first_num]
                else:
                    part_num = effective_part_number(
                        window.first_num,
                        part_number(window.first_num, self.batch_size),
                        part_offsets,
                    )
                jobs.append((i, window, segments, name, out_path, part_num))

            commentary: dict = {}
            notes: dict = {}
            if (self.commentary or self.chapter_notes) and not self.source_audio and jobs:
                try:
                    commentary, notes = self._prepare_commentary(
                        project, jobs, novel_title, total)
                except NovelTransError as exc:
                    self.failed.emit(str(exc))
                    return
                if self._cancelled:
                    jobs = []

            with font_dir_context() as font_dir:
                for i, window, segments, name, out_path, part_num in jobs:
                    if self._checkpoint():
                        break
                    self.progress.emit(i, total, name)
                    part_notes = notes.get(out_path) or {}
                    if part_notes:
                        from noveltrans.tts.chapter_notes import interleave

                        numbers = [c.index + 1 for c in window.chapters
                                   if (self.project_path / c.audio_path).is_file()]
                        segments = interleave(segments, part_notes, numbers)
                    intro, outro = commentary.get(out_path, (None, None))
                    if intro is not None and outro is not None:
                        segments = [intro, *segments, outro]
                    try:
                        render_video(
                            segments, self.image_path, out_path, font_dir, novel_title,
                            width=self.width, height=self.height, fps=self.fps,
                            spin_vinyl=self.spin_vinyl, font_name=self.font or FONT_NAME,
                            bg_color=bg_rgb, burn_subtitles=self.burn_subtitles,
                            show_bars=self.show_bars,
                            title_scale=self.title_scale or DEFAULT_TITLE_SCALE,
                            encoder=self.encoder,
                            photo_focus=clamp_photo_focus(self.photo_focus),
                            photo_zoom=clamp_photo_zoom(self.photo_zoom),
                            qr_overlay=self.qr_overlay,
                            layout=self.layout,
                            title_tag=self.title_tag,
                            # Cancel only — do NOT gate pause here. This callback is polled inside a
                            # deadline-bounded ffmpeg/TTS wait; holding it would trip the timeout, and
                            # synthesize_chapter buffers the whole chapter in RAM until it writes.
                            cancelled=lambda: self._cancelled,
                        )
                        self._write_metadata(
                            project, out_path, novel_title, segments, part_num, font_dir,
                            _with_real_durations, build_upload_title,
                            fit_video_description, video_font, render_thumbnail,
                            with_commentary=intro is not None,
                            notes_every=self.notes_every if part_notes else 0,
                            chapter_prefix=self.chapter_prefix,
                        )
                        from noveltrans.tts.chapter_notes import set_notes_in_video
                        from noveltrans.tts.commentary import set_in_video

                        set_in_video(out_path, intro is not None)
                        set_notes_in_video(out_path, bool(part_notes))
                        # The inserted chapters this render actually included are no
                        # longer missing from the video.
                        clear_rendered(out_path, {
                            c.index + 1 for c in window.chapters
                            if (self.project_path / c.audio_path).is_file()
                        })
                        written += 1
                        self.file_done.emit(str(out_path))
                    except MergeCancelled:
                        break  # user stopped — finished parts kept, not an error
                    except TtsError as exc:
                        self.failed.emit(str(exc))
                        return
            self.progress.emit(total, total, "")
            self.finished_ok.emit(written)
        except Exception as exc:  # keep unexpected errors on-screen
            self.failed.emit(f"Lỗi khi tạo video: {exc!r}")
        finally:
            project.close()

    def _prepare_commentary(self, project, jobs, novel_title: str, total: int
                            ) -> tuple[dict, dict]:
        """({out_path: (intro, outro)}, {out_path: {chapter number: note segment}}) for
        every planned part (feature 140): AI-written scripts, voiced in the part's voice
        — each only when its option is on. Raises NovelTransError (a clear message) when
        the AI engine or the voice cannot do it — a part without commentary is exactly
        what YouTube flags, so it is not silently rendered without."""
        from noveltrans.tts.commentary_pipeline import (
            CommentaryError,
            prepare_part_commentary,
            prepare_part_notes,
        )

        translator, engine_name, model = commentary_translator(self.ai_params)
        narrator = LazyNarrator(
            self.voice, self.tts_settings, lambda: self._cancelled,
            lambda m: self.progress.emit(0, total, m),
        )
        audio_settings = narrator.audio_settings
        narrate = narrator.narrate
        channel = self.credit or "Fox Novel"
        out: dict = {}
        notes: dict = {}
        try:
            for i, window, _segments, name, out_path, part_num in jobs:
                if self._checkpoint():
                    break
                label = f"Phần {part_num}" if part_num else "Toàn bộ"
                chapters = [c for c in window.chapters
                            if (self.project_path / c.audio_path).is_file()]
                def progress(m: str, i=i, label=label) -> None:
                    self.progress.emit(i, total, f"{label} — {m}")
                try:
                    if self.commentary:
                        out[out_path] = prepare_part_commentary(
                            project, chapters, out_path,
                            novel_title=novel_title, channel=channel, part_num=part_num,
                            voice=self.voice, audio_settings=audio_settings,
                            complete=translator.complete, narrate=narrate,
                            progress=progress, cancelled=lambda: self._cancelled,
                            engine_label=engine_name, model_label=model,
                        )
                except CommentaryError as exc:
                    if self._cancelled:
                        break
                    raise CommentaryError(
                        f"Không tạo được phần giới thiệu/bình luận cho {label}: {exc} "
                        "— kiểm tra engine AI, hoặc bỏ chọn “Giới thiệu & bình luận” "
                        "để render không có."
                    ) from exc
                try:
                    if self.chapter_notes:
                        notes[out_path] = prepare_part_notes(
                            project, chapters, out_path, every=self.notes_every,
                            skip_last=self.commentary, novel_title=novel_title,
                            channel=channel, voice=self.voice,
                            audio_settings=audio_settings, complete=translator.complete,
                            narrate=narrate, progress=progress,
                            cancelled=lambda: self._cancelled, engine_label=engine_name,
                            target=self.notes_target,
                        )
                except CommentaryError as exc:
                    if self._cancelled:
                        break
                    raise CommentaryError(
                        f"Không tạo được bình luận chương cho {label}: {exc} — kiểm tra "
                        "engine AI, hoặc bỏ chọn “Bình luận chương” để render không có."
                    ) from exc
        finally:
            narrator.release()  # free the voice model (~330 MB) before the encodes
        return out, notes

    def _write_metadata(
        self, project, out_path, novel_title, segments, part_num, font_dir,
        with_real_durations, build_upload_title, fit_video_description,
        video_font, render_thumbnail, with_commentary: bool = False,
        notes_every: int = 0, chapter_prefix: str = "",
    ) -> None:
        """Write the title / description / tags / thumbnail sidecars next to `out_path`.

        A thumbnail failure is swallowed (a bad base image must not discard an otherwise
        good video); the text sidecars are cheap and always written.
        """
        from noveltrans.tts.thumbnail import (
            DEFAULT_PART_POS,
            DEFAULT_TEXT_SCALE,
            DEFAULT_TITLE_ALIGN,
            DEFAULT_TITLE_POS,
            cover_title,
        )

        def sidecar(ext: str) -> Path:
            return out_path.parent / (out_path.stem + ext)

        from noveltrans.tts.chapter_notes import fold_notes

        # the notes between chapters: their own "Bình luận về: …" index lines when asked
        # for, otherwise their time joins the chapter before each
        timed = with_real_durations(segments)
        if not self.notes_in_index:
            timed = fold_notes(timed)
        overview = ""
        if with_commentary:
            from noveltrans.tts.commentary import read_manifest

            manifest = read_manifest(out_path)
            overview = manifest.overview if manifest else ""
        title = build_upload_title(novel_title, part_num, self.title_order, self.layout,
                                   self.title_tag)
        sidecar(".title.txt").write_text(title + "\n", encoding="utf-8")

        desc, _dropped = fit_video_description(
            timed,
            original_title=project.meta.title,
            vn_title=novel_title,
            original_author=project.meta.author,
            vn_author=project.meta.translated_author,
            total_chapters=project.counts()["total"],
            credit=self.credit or "Fox Novel",
            overview=overview,
            has_commentary=with_commentary,
            notes_every=notes_every,
            chapter_prefix=chapter_prefix,
        )
        # Richer than render_video's, and already capped to YouTube's 5000 characters —
        # `_dropped` (chapters lopped off the index to fit) is discarded here on purpose:
        # the parts table flags an over-long part *before* the render, which is when the
        # user can still do something about it.
        sidecar(".txt").write_text(desc, encoding="utf-8")

        if self.tags.strip():
            from noveltrans.tts.tags import format_tags, parse_tags

            capped = format_tags(parse_tags(self.tags))
            if capped:
                sidecar(".tags.txt").write_text(capped + "\n", encoding="utf-8")

        try:
            font_file = video_font(self.thumb_font_key or self.font_key)["file"]
            render_thumbnail(
                self.thumb_image_path or str(self.image_path),
                sidecar(".jpg"),
                # Only the cover takes the user's line breaks; the upload title and the
                # description above keep the plain display name.
                vn_title=cover_title(novel_title, self.thumb_title_text),
                part_num=part_num or 1,
                tagline=self.tagline,
                font_path=font_dir / font_file,
                width=1280, height=720,
                title_pos=self.thumb_title_pos or DEFAULT_TITLE_POS,
                part_pos=self.thumb_part_pos or DEFAULT_PART_POS,
                title_scale=self.thumb_title_scale or DEFAULT_TEXT_SCALE,
                part_scale=self.thumb_part_scale or DEFAULT_TEXT_SCALE,
                tagline_scale=self.thumb_tagline_scale or DEFAULT_TEXT_SCALE,
                title_align=self.thumb_title_align or DEFAULT_TITLE_ALIGN,
            )
        except Exception:  # noqa: BLE001 — never fail a good render over a thumbnail
            pass


class SubtitleUploadWorker(PausableWorker):
    """Upload each part's `.srt` to its YouTube video, in one browser session.

    Signal-for-signal a sibling of YouTubeThumbnailWorker, so the Video tab drives all four
    browser runs with one set of handlers and one cancel button.
    """

    progress = Signal(int, int, str)
    part_done = Signal(int, str, str)  # index, label ("" on failure), error
    finished_ok = Signal(int, int)  # uploaded, failed
    failed = Signal(str)
    needs_login = Signal(str)

    def __init__(self, requests: list, parent=None):
        super().__init__(parent)
        self.requests = list(requests)


    def run(self) -> None:
        from noveltrans.youtube_upload import (
            UploadCancelled,
            YouTubeUploadError,
            upload_subtitle_batch,
        )

        total = len(self.requests)
        done = 0
        errors = 0

        def on_part_done(index: int, label: str, error: str) -> None:
            nonlocal done, errors
            done += 1
            if error:
                errors += 1
            self.part_done.emit(index, label or "", error)
            name = self.requests[index].label or f"phần {index + 1}"
            self.progress.emit(done, total, f"{name}: {'lỗi' if error else 'xong'}")

        try:
            upload_subtitle_batch(
                self.requests,
                on_progress=lambda msg: self.progress.emit(done, total, msg),
                on_part_done=on_part_done,
                should_cancel=lambda: self._cancelled,
                on_checkpoint=self._checkpoint,
            )
        except UploadCancelled:
            # Nothing half-done survives: a track is published or it isn't, and an
            # unfinished one leaves the video exactly as it was.
            self.failed.emit(f"Đã dừng tải phụ đề. {done} phần đã xong vẫn giữ phụ đề.")
        except YouTubeUploadError as exc:
            (self.needs_login if exc.needs_login else self.failed).emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.finished_ok.emit(done - errors, errors)


class SubtitleWorker(PausableWorker):
    """Write each part's `.srt`, backfilling missing cues from the audio first.

    Two jobs, one button, because on their own neither is what the user wants: writing
    sidecars is instant but produces nothing for audio voiced before feature 040, and
    backfilling produces cues nobody has asked to be turned into a file.

    Deliberately does NOT re-render video. The `.srt` needs only the segment list and the
    cues; going through `render_video` to get one would cost ~26 minutes and ~250 MB per
    part to produce a 40 KB text file.
    """

    progress = Signal(int, int, str)  # parts done, total parts, status line
    finished_ok = Signal(int, int, int)  # srt files written, chapters backfilled, skipped
    failed = Signal(str)

    def __init__(
        self,
        project_path: Path,
        voice: str,
        mode: str,
        *,
        start=None,
        end=None,
        batch=None,
        use_translation: bool = True,
        clean_text: bool = True,
        clean_extra_remove: str = "",
        gap_seconds: float = 0.4,
        speed: float = 1.0,
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.voice = voice
        self.mode = mode
        self.start_num = start
        self.end_num = end
        self.batch_size = batch
        self.use_translation = use_translation
        self.clean_text = clean_text
        self.clean_extra_remove = clean_extra_remove
        self.gap_seconds = gap_seconds
        self.speed = speed


    def _backfill(self, project, chapter) -> bool:
        """Recover one chapter's cues from its audio. False if it couldn't be trusted."""
        from noveltrans.tts.subtitles import backfill_cues, read_cues, write_cues
        from noveltrans.tts.vieneu import VieneuEngine

        audio = self.project_path / chapter.audio_path
        if not audio.is_file() or read_cues(audio)[0]:
            return False  # nothing to do, or already has real cues from synthesis
        title, text = (
            (chapter.translated_title or chapter.title, chapter.translated)
            if self.use_translation
            else (chapter.title, chapter.content)
        )
        cues = backfill_cues(
            audio, title, text,
            duration=chapter.audio_seconds,
            gap_seconds=self.gap_seconds,
            speed=self.speed,
            clean=self.clean_text,
            extra_remove=self.clean_extra_remove,
            max_chars=VieneuEngine.max_chunk_chars,
            min_chars=VieneuEngine.min_chunk_chars,
        )
        if cues is None:
            return False
        write_cues(audio, cues, seconds=chapter.audio_seconds)
        return True

    def run(self) -> None:
        from noveltrans.tts.merge import (
            MergeSegment,
            chapter_marker_title,
            part_number,
            plan_merge_windows,
        )
        from noveltrans.tts.subtitles import part_srt
        from noveltrans.tts.video import (
            _with_real_durations,
            resolve_part_video,
            video_part_name,
        )
        from noveltrans.video_part_numbers import (
            effective_part_number,
            read_part_offsets,
        )

        project = NovelProject.open(self.project_path)
        try:
            chapters = project.chapters()
            windows = plan_merge_windows(
                chapters, self.voice, self.mode,
                start=self.start_num, end=self.end_num, batch=self.batch_size,
            )
            if not windows:
                self.failed.emit("Không có chương nào có audio giọng này trong phạm vi đã chọn.")
                return
            # Same stem as the render that produced these files. No pin_slug here: this
            # worker only ever writes beside parts that already exist.
            slug = project.meta.slug_name()
            total = len(windows)
            written = backfilled = skipped = 0
            # This worker only backfills sidecars for parts that already exist, so its
            # label can never renumber anything on disk — it just needs to agree with
            # whatever the render itself called that part (see `plan_merge_windows`),
            # manual "Phần N" corrections included. Chapter edition only: this worker has
            # no source-audio branch.
            disabled_numbers = {c.index + 1 for c in chapters if not c.enabled}
            part_offsets = read_part_offsets(project.path)

            for i, window in enumerate(windows):
                if self._checkpoint():
                    break
                label = (
                    "Toàn bộ"
                    if (total == 1 and self.mode == "all")
                    else "Phần {}".format(
                        effective_part_number(
                            window.first_num,
                            part_number(
                                window.first_num, self.batch_size, disabled_numbers
                            ),
                            part_offsets,
                        )
                    )
                )
                self.progress.emit(i, total, f"{label}: dò mốc thời gian…")
                for chapter in window.chapters:
                    if self._checkpoint():
                        break
                    if self._backfill(project, chapter):
                        backfilled += 1

                segments = [
                    MergeSegment(
                        path=self.project_path / c.audio_path,
                        seconds=c.audio_seconds,
                        title=chapter_marker_title(c),
                    )
                    for c in window.chapters
                    if (self.project_path / c.audio_path).is_file()
                ]
                if not segments:
                    continue
                # Real durations, exactly as render_video does — so a sidecar written here
                # and one written by a render are the same file.
                segments = _with_real_durations(segments)
                srt, covered, _n = part_srt(segments)
                whole_novel = total == 1 and self.mode == "all"
                # No `source_audio` here, and none needed: this worker plans only with
                # `plan_merge_windows` filtered by `audio_voice`, so every window it can
                # produce is a CHAPTER window and its `.srt` belongs in the chapter
                # namespace. The source edition has no subtitle path at all — releases
                # carry no cues and no per-chapter text for `_backfill` to work from.
                name = video_part_name(
                    slug, window.first_num, window.last_num, whole_novel=whole_novel
                )
                out = project.video_dir / Path(name).stem / Path(name).with_suffix(".srt").name
                # Beside the video it belongs to — which, for a part with a chapter inserted
                # at its edge, is a folder one chapter wider than this window (feature 104).
                video = resolve_part_video(
                    project.video_dir, slug, window.first_num, window.last_num,
                    whole_novel=whole_novel,
                )
                if video.parent != project.video_dir:  # not the legacy flat layout
                    out = video.with_suffix(".srt")
                if not srt.strip():
                    skipped += 1
                    continue
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(srt, encoding="utf-8")
                written += 1
                self.progress.emit(i + 1, total, f"{label}: {covered} chương có phụ đề")
        except Exception as exc:  # noqa: BLE001 — keep automation errors on-screen
            self.failed.emit(repr(exc))
            return
        finally:
            project.close()
        self.finished_ok.emit(written, backfilled, skipped)


class VideoPreviewWorker(QThread):
    """Render a single preview frame off-thread (a bake + one ffmpeg call — a couple secs)."""

    done = Signal(str)  # path to the rendered preview PNG
    failed = Signal(str)

    def __init__(
        self,
        image_path: Path,
        novel_title: str,
        sample_title: str,
        *,
        width: int = 1920,
        height: int = 1080,
        spin_vinyl: bool = True,
        show_bars: bool = True,
        title_scale: float | None = None,  # in-video novel-title size multiplier; None → 1.0
        font: str = "",
        bg_color: str = "",  # background hex "#rrggbb"; "" → the default pastel gradient
        photo_focus: tuple[float, float] | None = None,  # small-photo framing; None → centre
        photo_zoom: float | None = None,  # small-photo zoom; None → 1.0
        qr_overlay=None,  # QrOverlay | None — donation QR card beside the logo
        layout: str = "player",  # "player" (music player) | "vtuber" (avatar + chat)
        title_tag: str | None = None,  # VTuber stream tag; None → 【READING】
        parent=None,
    ):
        super().__init__(parent)
        self.qr_overlay = qr_overlay
        self.layout = layout
        self.title_tag = title_tag
        self.image_path = Path(image_path)
        self.novel_title = novel_title
        self.sample_title = sample_title
        self.width = width
        self.height = height
        self.spin_vinyl = spin_vinyl
        self.show_bars = show_bars
        self.title_scale = title_scale
        self.font = font
        self.bg_color = bg_color
        self.photo_focus = photo_focus
        self.photo_zoom = photo_zoom

    def run(self) -> None:
        import tempfile

        from noveltrans.errors import TtsError
        from noveltrans.tts.player_skin import clamp_photo_focus, clamp_photo_zoom, hex_to_rgb
        from noveltrans.tts.video import (
            DEFAULT_TITLE_SCALE,
            FONT_NAME,
            font_dir_context,
            render_preview_frame,
        )

        try:
            out = Path(tempfile.gettempdir()) / "noveltrans-preview.png"
            with font_dir_context() as font_dir:
                render_preview_frame(
                    self.image_path, out, font_dir, self.novel_title, self.sample_title,
                    width=self.width, height=self.height,
                    spin_vinyl=self.spin_vinyl, show_bars=self.show_bars,
                    title_scale=self.title_scale or DEFAULT_TITLE_SCALE,
                    font_name=self.font or FONT_NAME,
                    bg_color=hex_to_rgb(self.bg_color),
                    photo_focus=clamp_photo_focus(self.photo_focus),
                    photo_zoom=clamp_photo_zoom(self.photo_zoom),
                    qr_overlay=self.qr_overlay,
                    layout=self.layout,
                    title_tag=self.title_tag,
                )
            self.done.emit(str(out))
        except TtsError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # keep unexpected errors on-screen
            self.failed.emit(f"Lỗi khi tạo ảnh xem trước: {exc!r}")


class TtsVoicesWorker(QThread):
    """List a TTS engine's voices without blocking the GUI."""

    voices_listed = Signal(list)  # (label, voice_id) pairs

    def run(self) -> None:
        from noveltrans.tts import get_tts_engine

        try:
            voices = get_tts_engine("vieneu").list_voices()  # presets, no model load
        except Exception:
            voices = []
        self.voices_listed.emit(list(voices))


CLONE_CANCELLED = "Đã huỷ nhân bản giọng."


class CloneVoiceWorker(QThread):
    """Clone a VieNeu voice from an audio sample (feature 139) without blocking the GUI.

    Normalise the sample (ffmpeg), load the model, enroll the voice, read the demo
    sentence with it, and save it under `~/.noveltrans/voices/`. A failed demo still
    keeps the voice (it only has no ▶); any other failure leaves nothing behind."""

    progress = Signal(str)
    done = Signal(str)  # the new voice id
    failed = Signal(str)

    def __init__(self, src_path: Path, name: str, start: float = 0.0, denoise: bool = True,
                 precision: str = "int8", device: str = "cpu", parent=None):
        super().__init__(parent)
        self.src_path = Path(src_path)
        self.name = name
        self.start_at = start  # not `self.start`: that would hide QThread.start()
        self.denoise = denoise
        self.precision = precision
        self.device = device
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        import shutil
        import tempfile

        from noveltrans.tts import custom_voices, get_tts_engine
        from noveltrans.tts.convert import (
            convert_to_mp3, ffmpeg_available, prepare_reference_audio,
        )
        from noveltrans.tts.voice_demos import PREVIEW_TEXT

        tmp = Path(tempfile.mkdtemp(prefix="noveltrans-clone-"))
        try:
            self.progress.emit("Đang chuẩn hoá file mẫu…")
            ref = tmp / "reference.wav"
            seconds = prepare_reference_audio(
                self.src_path, ref, self.start_at, custom_voices.REF_KEEP_SECONDS)
            if seconds < custom_voices.REF_MIN_SECONDS:
                self.failed.emit(
                    f"Mẫu quá ngắn ({seconds:.1f} giây) — cần ít nhất "
                    f"{custom_voices.REF_MIN_SECONDS:.0f} giây giọng nói rõ.")
                return
            if self._cancelled:
                self.failed.emit(CLONE_CANCELLED)
                return
            self.progress.emit("Đang tải model VieNeu (lần đầu có thể tải ~330 MB)…")
            engine = get_tts_engine("vieneu", precision=self.precision, device=self.device)
            engine.load()
            if self._cancelled:
                self.failed.emit(CLONE_CANCELLED)
                return
            self.progress.emit("Đang trích đặc trưng giọng (lần đầu tải thêm bộ mã hoá giọng)…")
            emb, codes = engine.enroll(ref, denoise=self.denoise)
            if self._cancelled:
                self.failed.emit(CLONE_CANCELLED)
                return
            demo = None
            self.progress.emit("Đang đọc câu mẫu bằng giọng mới…")
            try:
                engine.use_voice_ref({"speaker_emb": emb, "codes": codes})
                demo = tmp / "demo.wav"
                engine.save_wav(engine.synthesize(PREVIEW_TEXT), demo)
                if ffmpeg_available():
                    demo = convert_to_mp3(demo)
            except Exception as exc:  # noqa: BLE001 — the voice is fine without a demo
                import logging

                logging.getLogger(__name__).warning(
                    "Không tạo được câu mẫu cho giọng nhân bản: %s", exc)
                demo = None
            if self._cancelled:
                self.failed.emit(CLONE_CANCELLED)
                return
            voice = custom_voices.save_custom_voice(
                custom_voices.new_voice_id(), self.name, emb, codes, ref, demo,
                denoise=self.denoise, source_name=self.src_path.name,
                ref_seconds=round(seconds, 2), vieneu_version=_vieneu_version(), consent=True,
            )
            self.done.emit(voice.id)
        except NovelTransError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"Lỗi không mong đợi khi nhân bản giọng: {exc!r}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _vieneu_version() -> str:
    try:
        from importlib.metadata import version

        return version("vieneu")
    except Exception:  # noqa: BLE001
        return ""


class ExportWorker(QThread):
    """Export a project to one output format."""

    finished_ok = Signal(str)  # written file path
    failed = Signal(str)
    warned = Signal(str)  # the book is still written, but something was left out

    def __init__(
        self,
        project_path: Path,
        exporter_name: str,
        out_path: Path,
        use_translation: bool,
        number_chapters: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.exporter_name = exporter_name
        self.out_path = Path(out_path)
        self.use_translation = use_translation
        self.number_chapters = number_chapters

    def run(self) -> None:
        from noveltrans.exporters import get_exporter

        project = NovelProject.open(self.project_path)
        try:
            exporter = get_exporter(self.exporter_name)
            cover = None
            if self.exporter_name == "epub":
                try:
                    cover = project.epub_cover_jpeg()
                except CoverError as exc:
                    self.warned.emit(f"File được xuất không có bìa. {exc}")
            written = exporter.export(
                project.meta,
                project.chapters(),
                self.out_path,
                use_translation=self.use_translation,
                number_chapters=self.number_chapters,
                cover=cover,
            )
            self.finished_ok.emit(str(written))
        except NovelTransError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(f"Lỗi không mong đợi: {exc!r}")
        finally:
            project.close()


class DownloadWorker(PausableWorker):
    """Download all pending chapters of a project, resumably."""

    progress = Signal(int, int, str)  # done, total, chapter title
    chapter_done = Signal(int)  # chapter index (GUI refreshes that row)
    chapter_error = Signal(int, str)
    daily_limit_hit = Signal(str, str)  # per-day cap stopped the batch: (message, unlock code)
    finished_ok = Signal(int, int)  # downloaded count, error count

    def __init__(
        self,
        project_path: Path,
        delay: float,
        cookies: str = "",
        parent=None,
        *,
        start_index: int = 0,
        end_index: int | None = None,
        force: bool = False,
        indices: list[int] | None = None,
    ):
        super().__init__(parent)
        self.project_path = Path(project_path)
        self.delay = delay
        self.cookies = cookies
        # 0-based, inclusive chapter-index bounds for a partial download. Defaults
        # cover the whole novel, so the plain "download all" caller is unchanged.
        # `force` re-fetches chapters in range even if they already have content
        # (a single-chapter refresh); otherwise only missing chapters are fetched.
        self.start_index = start_index
        self.end_index = end_index
        self.force = force
        # An explicit, possibly scattered set of chapters — the residue repair (feature
        # 071) picks out damaged chapters from all over the novel, which no start/end
        # range can express. Implies force: every one of them already has content.
        # Same shape as TranslateWorker's `indices`.
        self.indices = indices

    def _select_chapters(self, project) -> list:
        """The chapters this run will fetch, honouring `indices`, the range and `force`."""
        if self.indices is not None:
            wanted = set(self.indices)
            chapters = [c for c in project.chapters() if c.index in wanted and c.enabled]
        elif self.force:
            chapters = project.chapters_in_range(self.start_index, self.end_index)
        else:
            return project.pending_download(self.start_index, self.end_index)
        # A chapter made by hand (feature 104) has no URL — nothing to fetch, and trying
        # would only record an error on a chapter the user is filling in themselves.
        return [c for c in chapters if c.url]


    def _fetch_with_backoff(self, adapter, chapter, done: int, total: int) -> str:
        """Fetch a chapter, waiting and retrying when the site throttles reads."""
        ref = ChapterRef(index=chapter.index, title=chapter.title, url=chapter.url)
        for attempt in range(_RATE_LIMIT_MAX_RETRIES + 1):
            try:
                return adapter.fetch_chapter(ref)
            except RateLimitedError:
                if attempt >= _RATE_LIMIT_MAX_RETRIES or self._cancelled:
                    raise
                for remaining in range(_RATE_LIMIT_WAIT_SECONDS, 0, -1):
                    if self._cancelled:
                        raise
                    self.progress.emit(
                        done,
                        total,
                        f"⏳ Site giới hạn tốc độ đọc — chờ {remaining}s rồi thử lại: "
                        f"{chapter.title}",
                    )
                    time.sleep(1)
        raise RateLimitedError("Vẫn bị giới hạn sau nhiều lần thử", chapter.url)

    def run(self) -> None:
        project = NovelProject.open(self.project_path)
        adapter = None
        try:
            client = HttpClient(delay_seconds=self.delay)
            adapter = adapter_for_url(project.meta.url, client)
            if adapter is None:
                self.finished_ok.emit(0, 0)
                return
            # Unconditional: the caller resolved which site's cookie this is
            # (`AppConfig.cookies_for_url`), and `set_cookies` ignores a blank string.
            client.set_cookies(self.cookies)

            pending = self._select_chapters(project)
            total = len(pending)
            done = 0
            errors = 0
            # Reads `done`/`total` at call time (closure over run()'s locals), so a
            # mid-batch browser relaunch reports the real position, not 0.
            adapter.on_status = lambda msg: self.progress.emit(done, total, msg)
            for chapter in pending:
                if self._checkpoint():
                    break
                ref_title = chapter.title
                self.progress.emit(done, total, ref_title)
                try:
                    text = self._fetch_with_backoff(adapter, chapter, done, total)
                    if adapter.content_is_translated:
                        # This source (e.g. webtruyendich) serves a finished
                        # translation, not source text. Land it as `translated`
                        # directly and skip our own translators. `content` is also
                        # written: it *is* the text we fetched, and leaving it empty
                        # would make pending_download re-queue this chapter forever
                        # (and it keeps original-text TTS/export working).
                        project.save_content(chapter.index, text)
                        project.save_translation(
                            chapter.index,
                            chapter.title,
                            text,
                            adapter.translated_lang,
                            adapter.translator_label,
                        )
                    else:
                        project.save_content(chapter.index, text)
                    self.chapter_done.emit(chapter.index)
                except DailyLimitError as exc:
                    # A per-day cap blocks every remaining chapter — stop the batch
                    # and surface the unlock instructions instead of failing each row.
                    errors += 1
                    project.mark_error(chapter.index, str(exc))
                    self.chapter_error.emit(chapter.index, str(exc))
                    self.progress.emit(done, total, f"🔒 {exc}")
                    self.daily_limit_hit.emit(str(exc), exc.code)
                    break
                except NovelTransError as exc:
                    errors += 1
                    project.mark_error(chapter.index, str(exc))
                    self.chapter_error.emit(chapter.index, str(exc))
                except Exception as exc:  # keep the batch going
                    errors += 1
                    project.mark_error(chapter.index, repr(exc))
                    self.chapter_error.emit(chapter.index, repr(exc))
                done += 1
            self.progress.emit(done, total, "")
            self.finished_ok.emit(done - errors, errors)
        finally:
            if adapter is not None:
                adapter.close()  # 69shuba holds a browser for the whole batch
            project.close()


class UnlockWorker(QThread):
    """Run medoctruyen's Discord `/mochuong <code>` unlock off the GUI thread.

    Playwright's sync API blocks, so it can't run on the Qt event-loop thread. On
    success the scrape tab auto-resumes the download; `needs_login` tells it to
    prompt the one-time throwaway-account login instead of just failing.
    """

    unlocked = Signal()
    needs_login = Signal(str)  # message: profile has no valid Discord session yet
    failed = Signal(str)

    def __init__(self, channel_url: str, code: str, parent=None):
        super().__init__(parent)
        self.channel_url = channel_url
        self.code = code

    def run(self) -> None:
        # Imported here so a missing Playwright (optional dep) only bites when the
        # user actually turns auto-unlock on, not at app import time.
        from noveltrans.discord_unlock import DiscordUnlockError, run_unlock

        try:
            run_unlock(self.channel_url, self.code)
        except DiscordUnlockError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:  # keep unexpected automation errors on-screen
            self.failed.emit(repr(exc))
        else:
            self.unlocked.emit()


class DiscordLoginWorker(QThread):
    """Open the one-time Discord login window for the throwaway account off-thread."""

    done = Signal()
    failed = Signal(str)

    def run(self) -> None:
        from noveltrans.discord_unlock import DiscordUnlockError, open_login

        try:
            open_login()
        except DiscordUnlockError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.done.emit()


class YouTubeLoginWorker(QThread):
    """Open the one-time YouTube/Google login window for the channel, off-thread.

    `switch=True` drops the saved profile first so Google shows its account chooser —
    the way to move to a different channel once one is already connected.
    """

    done = Signal(str, str)  # channel id, channel name (either may be "")
    failed = Signal(str)

    def __init__(self, parent=None, *, switch: bool = False):
        super().__init__(parent)
        self.switch = switch

    def run(self) -> None:
        from noveltrans.youtube_upload import YouTubeUploadError, open_login

        try:
            channel_id, name = open_login(switch=self.switch)
        except YouTubeUploadError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.done.emit(channel_id, name)


def _drop_cues(audio_path) -> None:
    """Delete a chapter's cue sidecar. Used when its audio file is replaced.

    Stale cues are worse than none: they describe a take that no longer exists, and the
    subtitles would confidently be wrong rather than absent.
    """
    from noveltrans.tts.subtitles import cues_path

    try:
        cues_path(audio_path).unlink(missing_ok=True)
    except OSError:
        pass


class YouTubeUploadWorker(PausableWorker):
    """Upload a list of rendered parts to YouTube through one browser session.

    Structurally a sibling of VideoWorker — same progress/finished/failed signal shape,
    same cooperative `cancel()` — so the Video tab can drive it with the wiring it
    already has. The requests are built on the GUI thread (they only read sidecar files)
    and handed over whole; this worker never touches a NovelProject.
    """

    progress = Signal(int, int, str)  # parts done, total parts, status line
    part_done = Signal(int, str, str)  # index, video url ("" if skipped/failed), error
    finished_ok = Signal(int, int)  # uploaded count, failed count
    failed = Signal(str)  # the whole run could not start
    needs_login = Signal(str)  # profile has no valid Google session

    def __init__(self, requests: list, parent=None):
        super().__init__(parent)
        self.requests = list(requests)


    def run(self) -> None:
        # Imported here so a missing Playwright (optional dep) only bites when the user
        # actually uploads, not at app import time.
        from noveltrans.youtube_upload import (
            UploadCancelled,
            YouTubeUploadError,
            upload_batch,
        )

        total = len(self.requests)
        done = 0
        errors = 0

        def on_part_done(index: int, result, error: str) -> None:
            nonlocal done, errors
            done += 1
            if error:
                errors += 1
            self.part_done.emit(index, getattr(result, "url", "") or "", error)
            label = self.requests[index].label or f"phần {index + 1}"
            self.progress.emit(done, total, f"{label}: {'lỗi' if error else 'xong'}")

        try:
            upload_batch(
                self.requests,
                on_progress=lambda msg: self.progress.emit(done, total, msg),
                on_part_done=on_part_done,
                should_cancel=lambda: self._cancelled,
                on_checkpoint=self._checkpoint,
            )
        except UploadCancelled as exc:
            # Cancelling mid-part can leave a draft on the channel; say so rather than
            # letting the user assume nothing happened.
            if exc.video_id:
                self.failed.emit(
                    f"Đã huỷ. Một video đang dở nằm trên kênh dưới dạng bản nháp "
                    f"(https://youtu.be/{exc.video_id}) — kiểm tra và xoá nếu không cần."
                )
            else:
                self.failed.emit("Đã huỷ tải lên.")
        except YouTubeUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:  # keep unexpected automation errors on-screen
            self.failed.emit(repr(exc))
        else:
            self.finished_ok.emit(done - errors, errors)


class PlaylistFetchWorker(QThread):
    """Read the logged-in channel's playlist titles, off the GUI thread.

    Its own worker rather than a blocking call because it opens a real browser on the
    shared profile — seconds at best, and a login prompt at worst.
    """

    fetched = Signal(list)  # playlist titles, in Studio's own order
    failed = Signal(str)
    needs_login = Signal(str)

    def run(self) -> None:
        from noveltrans.youtube_upload import YouTubeUploadError, fetch_playlists

        try:
            self.fetched.emit(fetch_playlists())
        except YouTubeUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:  # keep unexpected automation errors on-screen
            self.failed.emit(repr(exc))


class PlaylistSyncWorker(PausableWorker):
    """Empty a playlist, then add every part's video to it in order.

    Signal shape copied from YouTubeThumbnailWorker so the Video tab drives all three
    browser runs with one set of handlers and one cancel button.
    """

    progress = Signal(int, int, str)  # parts done, total parts, status line
    part_done = Signal(int, str, str)  # index, label ("" on failure), error
    finished_ok = Signal(int, int, int)  # removed, added, failed
    failed = Signal(str)
    needs_login = Signal(str)

    def __init__(self, playlist: str, requests: list, parent=None):
        super().__init__(parent)
        self.playlist = playlist
        self.requests = list(requests)


    def run(self) -> None:
        from noveltrans.youtube_upload import (
            UploadCancelled,
            YouTubeUploadError,
            sync_playlist_batch,
        )

        total = len(self.requests)
        done = 0
        errors = 0

        def on_part_done(index: int, label, error: str) -> None:
            nonlocal done, errors
            done += 1
            if error:
                errors += 1
            self.part_done.emit(index, label or "", error)
            name = self.requests[index].label or f"phần {index + 1}"
            self.progress.emit(done, total, f"{name}: {'lỗi' if error else 'xong'}")

        try:
            result = sync_playlist_batch(
                self.playlist,
                self.requests,
                on_progress=lambda msg: self.progress.emit(done, total, msg),
                on_part_done=on_part_done,
                should_cancel=lambda: self._cancelled,
                on_checkpoint=self._checkpoint,
            )
        except UploadCancelled:
            # Cancelling here CAN leave a half-filled playlist — the clear already ran.
            # Say so plainly rather than letting the user assume nothing happened.
            self.failed.emit(
                f"Đã dừng. Danh sách phát “{self.playlist}” đã bị xoá trước đó và mới "
                f"thêm lại {done} phần — kiểm tra trên YouTube."
            )
        except YouTubeUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.finished_ok.emit(result["removed"], len(result["added"]), errors)


class YouTubeThumbnailWorker(PausableWorker):
    """Replace the thumbnails of already-uploaded parts, in one browser session.

    A sibling of YouTubeUploadWorker down to the signal shapes, so the Video tab drives
    it with the wiring it already has. The requests are built on the GUI thread (they
    only read sidecar files) and handed over whole; this worker never touches a
    NovelProject.
    """

    progress = Signal(int, int, str)  # parts done, total parts, status line
    part_done = Signal(int, str, str)  # index, video url ("" on failure), error
    finished_ok = Signal(int, int)  # updated count, failed count
    failed = Signal(str)  # the whole run could not start
    needs_login = Signal(str)  # profile has no valid Google session

    def __init__(self, requests: list, parent=None):
        super().__init__(parent)
        self.requests = list(requests)


    def run(self) -> None:
        from noveltrans.youtube_upload import (
            UploadCancelled,
            YouTubeUploadError,
            update_thumbnail_batch,
        )

        total = len(self.requests)
        done = 0
        errors = 0

        def on_part_done(index: int, result, error: str) -> None:
            nonlocal done, errors
            done += 1
            if error:
                errors += 1
            self.part_done.emit(index, getattr(result, "url", "") or "", error)
            label = self.requests[index].label or f"phần {index + 1}"
            self.progress.emit(done, total, f"{label}: {'lỗi' if error else 'xong'}")

        try:
            update_thumbnail_batch(
                self.requests,
                on_progress=lambda msg: self.progress.emit(done, total, msg),
                on_part_done=on_part_done,
                should_cancel=lambda: self._cancelled,
                on_checkpoint=self._checkpoint,
            )
        except UploadCancelled:
            # Nothing half-done can be left behind here: a part is either saved or
            # untouched. So this is NOT the upload worker's "a stray draft is on your
            # channel" — say plainly that the parts already done keep their new cover.
            self.failed.emit(
                f"Đã dừng cập nhật ảnh bìa. {done} phần đã đổi vẫn giữ ảnh bìa mới."
            )
        except YouTubeUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:  # keep unexpected automation errors on-screen
            self.failed.emit(repr(exc))
        else:
            self.finished_ok.emit(done - errors, errors)


class YouTubeTitleWorker(YouTubeThumbnailWorker):
    """Rename already-uploaded parts on YouTube, in one browser session.

    Everything but the batch call and the wording is the thumbnail worker's, because the
    two runs are the same shape: one edit page per part, a save Studio has to confirm,
    and nothing half-done to unwind when a part fails.
    """

    def run(self) -> None:
        from noveltrans.youtube_upload import (
            UploadCancelled,
            YouTubeUploadError,
            update_title_batch,
        )

        total = len(self.requests)
        done = 0
        errors = 0

        def on_part_done(index: int, result, error: str) -> None:
            nonlocal done, errors
            done += 1
            if error:
                errors += 1
            self.part_done.emit(index, getattr(result, "url", "") or "", error)
            label = self.requests[index].label or f"phần {index + 1}"
            self.progress.emit(done, total, f"{label}: {'lỗi' if error else 'xong'}")

        try:
            update_title_batch(
                self.requests,
                on_progress=lambda msg: self.progress.emit(done, total, msg),
                on_part_done=on_part_done,
                should_cancel=lambda: self._cancelled,
                on_checkpoint=self._checkpoint,
            )
        except UploadCancelled:
            self.failed.emit(
                f"Đã dừng cập nhật tiêu đề. {done} phần đã đổi vẫn giữ tiêu đề mới."
            )
        except YouTubeUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.finished_ok.emit(done - errors, errors)


class OneDriveLoginWorker(QThread):
    """Open the one-time OneDrive/Microsoft login window off-thread.

    `switch=True` drops the saved profile first so Microsoft shows its account chooser —
    the way to move to a different account once one is already connected. Without it a
    valid session loads straight through and the window closes before the user can change
    anything.
    """

    done = Signal(str)  # account name or email ("" if it could not be read)
    failed = Signal(str)

    def __init__(self, parent=None, *, switch: bool = False):
        super().__init__(parent)
        self.switch = switch

    def run(self) -> None:
        from noveltrans.onedrive_upload import OneDriveUploadError, open_login

        try:
            account = open_login(switch=self.switch)
        except OneDriveUploadError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.done.emit(account)


class OneDrivePushWorker(PausableWorker):
    """Mirror one novel's project folder to OneDrive, in a single browser session.

    Pausable because a sixty-gigabyte push is exactly the job someone wants to hold while
    they need the bandwidth back. **The gate holds between batches, never mid-transfer** —
    the same contract as every other pausable worker here, and stated because it is the
    question people ask: pausing mid-transfer would mean sitting on a half-sent batch with
    a browser holding it open.

    The request is built on the GUI thread (it only names a folder and a title); this
    worker never touches a NovelProject.
    """

    progress = Signal(int, int, str)  # files done, files planned, status line
    file_done = Signal(str, str)  # relpath, error ("" on success)
    finished_ok = Signal(int, int, int)  # uploaded, skipped, failed
    failed = Signal(str)  # the run could not start, or was cancelled
    needs_login = Signal(str)  # profile has no valid Microsoft session

    def __init__(self, request, parent=None):
        super().__init__(parent)
        self.request = request

    def run(self) -> None:
        # Imported here so a missing Playwright (optional dep) only bites when the user
        # actually pushes, not at app import time.
        from noveltrans.onedrive_upload import (
            OneDriveCancelled,
            OneDriveUploadError,
            format_size,
            push_project,
        )

        try:
            result = push_project(
                self.request,
                on_progress=lambda done, total, msg: self.progress.emit(done, total, msg),
                on_file_done=lambda relpath, error: self.file_done.emit(relpath, error),
                should_cancel=lambda: self._cancelled,
                on_checkpoint=self._checkpoint,
            )
        except OneDriveCancelled as exc:
            # Nothing is left half-written on OneDrive: a file is either fully there or
            # not, and the manifest was flushed on the way out. So this is not the YouTube
            # worker's "a stray draft is on your channel" — the honest message is that the
            # files already up will simply be skipped next time.
            self.failed.emit(
                f"Đã dừng tải lên OneDrive. {exc.uploaded} file đã lên vẫn còn — "
                "chạy lại sẽ bỏ qua chúng."
            )
        except OneDriveUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:  # keep unexpected automation errors on-screen
            self.failed.emit(repr(exc))
        else:
            if result.bytes_sent:
                self.progress.emit(
                    result.uploaded,
                    result.uploaded,
                    f"Đã tải lên {format_size(result.bytes_sent)} vào {result.remote_root}",
                )
            self.finished_ok.emit(result.uploaded, result.skipped, result.failed)


class OneDriveFoldersWorker(QThread):
    """List the subfolders of one OneDrive path, off the GUI thread.

    Its own worker rather than a blocking call because it opens a real browser — seconds
    at best, and a sign-in prompt at worst. Same shape as `PlaylistFetchWorker`.
    """

    fetched = Signal(str, list)  # the path listed, its subfolder names
    failed = Signal(str)
    needs_login = Signal(str)

    def __init__(self, path: str = "", parent=None):
        super().__init__(parent)
        self.path = path

    def run(self) -> None:
        from noveltrans.onedrive_upload import (
            OneDriveUploadError,
            list_destination_folders,
        )

        try:
            folders = list_destination_folders(self.path)
        except OneDriveUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.fetched.emit(self.path, folders)


class OneDriveSyncScanWorker(QThread):
    """Work out what each novel in the library would send, without opening a browser.

    Its own thread because it snapshots every project's database to size it honestly —
    cheap per novel, but a library of thirty is long enough to freeze the GUI.

    Results are emitted per novel rather than as one list at the end, so a large library
    fills the table as it goes instead of showing nothing for half a minute.
    """

    # `qlonglong`, not `int`, for the byte count. Qt's `int` is 32-bit, so a novel with
    # more than ~2 GB to send overflows it and the emit raises OverflowError — measured
    # on a real library at 154 GB. The file count stays `int`; nobody has two billion
    # files, and if they did the scan would be the least of it.
    scanned = Signal(str, str, int, "qlonglong", str)  # path, title, files, bytes, error
    progress = Signal(int, int, str)  # novels scanned, total, current title
    finished_ok = Signal()

    def __init__(self, library_dir, root_folder: str, parent=None):
        super().__init__(parent)
        self.library_dir = library_dir
        self.root_folder = root_folder
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        from noveltrans.onedrive_upload import PushRequest, preview_push
        from noveltrans.storage.library import Library

        try:
            library = Library(self.library_dir)
            paths = library.list_projects()
        except Exception as exc:
            self.progress.emit(0, 0, f"Không đọc được thư viện: {exc}")
            self.finished_ok.emit()
            return

        total = len(paths)
        for index, path in enumerate(paths):
            if self._cancelled:
                break
            title = ""
            try:
                meta = library.project_meta(path)
                title = meta.translated_title or meta.title or path.name
                self.progress.emit(index, total, title)
                preview = preview_push(
                    PushRequest(
                        project_path=path,
                        novel_title=title,
                        root_folder=self.root_folder,
                    )
                )
            except Exception as exc:
                # One unreadable novel must not stop the scan — the others are still
                # worth offering, and the row says why this one cannot be ticked.
                self.scanned.emit(str(path), title or path.name, 0, 0, str(exc))
                continue
            self.scanned.emit(
                str(path),
                title,
                len(preview.to_upload),
                sum(item.size for item in preview.to_upload),
                "",
            )
        self.progress.emit(total, total, "")
        self.finished_ok.emit()


class OneDriveSyncWorker(PausableWorker):
    """Back up several novels in one run, one after another.

    One browser per novel rather than one for the whole run: `push_project` owns its
    browser, and reusing it across novels would mean holding Chrome open through every
    gap. The launch costs seconds against a per-novel transfer measured in minutes.

    A novel that fails does not stop the run — the same rule `push_project` applies to a
    batch, one level up. `needs_login` is the exception: every remaining novel would fail
    the same way.
    """

    progress = Signal(int, int, str)  # novels done, total, status line
    novel_done = Signal(str, int, int, int, str)  # title, uploaded, skipped, failed, error
    finished_ok = Signal(int, int)  # novels backed up, novels with errors
    failed = Signal(str)
    needs_login = Signal(str)

    def __init__(self, requests: list, parent=None):
        super().__init__(parent)
        self.requests = list(requests)

    def run(self) -> None:
        from noveltrans.onedrive_upload import (
            OneDriveCancelled,
            OneDriveUploadError,
            push_project,
        )

        total = len(self.requests)
        done = 0
        errors = 0
        try:
            for request in self.requests:
                if self._checkpoint():
                    raise OneDriveCancelled(uploaded=done)
                title = request.novel_title
                self.progress.emit(done, total, f"⬆️ {title}")
                try:
                    result = push_project(
                        request,
                        on_progress=lambda _d, _t, msg, _n=title: self.progress.emit(
                            done, total, f"{_n}: {msg}"
                        ),
                        should_cancel=lambda: self._cancelled,
                        on_checkpoint=self._checkpoint,
                    )
                except OneDriveUploadError as exc:
                    if exc.needs_login:
                        raise
                    errors += 1
                    self.novel_done.emit(title, 0, 0, 0, str(exc))
                else:
                    self.novel_done.emit(
                        title, result.uploaded, result.skipped, result.failed, ""
                    )
                done += 1
                self.progress.emit(done, total, f"✅ {title}")
        except OneDriveCancelled:
            self.failed.emit(
                f"Đã dừng đồng bộ. {done}/{total} truyện đã xong — chạy lại sẽ bỏ qua "
                "những file đã lên."
            )
        except OneDriveUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.finished_ok.emit(done - errors, errors)


class OneDriveVerifyWorker(QThread):
    """Check which part-videos really are on OneDrive, before anything is deleted.

    Its own thread because it opens a browser and walks one folder per part. The answer
    it produces is the *only* thing that authorises deleting a video — the local manifest
    is not accepted as proof, having been measured wrong on a real library.
    """

    progress = Signal(int, int, str)  # folders checked, total, current folder
    done = Signal(list, list)  # confirmed, unconfirmed (lists of Removable)
    failed = Signal(str)
    needs_login = Signal(str)

    def __init__(self, project_path, candidates: list, parent=None):
        super().__init__(parent)
        self.project_path = project_path
        self.candidates = list(candidates)

    def run(self) -> None:
        from noveltrans.cleanup import verify_on_onedrive
        from noveltrans.onedrive_upload import OneDriveUploadError

        try:
            confirmed, unconfirmed = verify_on_onedrive(
                self.project_path,
                self.candidates,
                on_progress=lambda i, n, folder: self.progress.emit(i, n, folder),
            )
        except OneDriveUploadError as exc:
            if exc.needs_login:
                self.needs_login.emit(str(exc))
            else:
                self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(repr(exc))
        else:
            self.done.emit(confirmed, unconfirmed)
