"""NovelProject — one novel's on-disk project folder.

Layout:
    <library_dir>/<slug>-<hash8>/
        meta.json      # NovelMeta + created_at
        chapters.db    # SQLite, one row per chapter
        epub_cover.jpg # the EPUB cover's uncropped picture, once one is chosen
        exports/       # default output dir for exporters
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from noveltrans.chapter_titles import is_implausible_title, repaired_title
from noveltrans.epub_update import EpubEntry, EpubRecord, text_hash, title_key
from noveltrans.errors import StaleEpubUpdateError
from noveltrans.slug import slugify  # re-exported: many modules import it from here
from noveltrans.models import (
    AUDIO_SOURCE_DOWNLOADED,
    AUDIO_SOURCE_ORIGINAL,
    AUDIO_SOURCE_TRANSLATED,
    EPUB_URL_PREFIX,
    QC_STATUS_FAIL,
    QC_STATUS_OK,
    STATUS_DOWNLOADED,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_TRANSLATED,
    Chapter,
    ChapterRef,
    NovelMeta,
    SourceAudio,
)

META_FILE = "meta.json"
DB_FILE = "chapters.db"
EXPORTS_DIR = "exports"
EPUB_COVER_FILE = "epub_cover.jpg"

# `PRAGMA user_version`, previously unused (0 in every project in the library) and claimed
# here as a one-shot repair marker. Bump it only to make an EXISTING repair run again;
# a new repair should get its own constant and its own guard, so one being re-run cannot
# silently drag the others along with it.
_TITLE_REPAIR_VERSION = 1
AUDIO_DIR = "audio"  # inside exports/
VIDEO_DIR = "video"  # inside exports/

# Columns a find-and-replace may write. Whitelisted because apply_replacements
# interpolates column names into SQL; `title` is included (the user opted in) even
# though replace_toc reverts it on a TOC re-scan — the GUI warns about that.
EDITABLE_COLUMNS = frozenset({"title", "content", "translated", "translated_title"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chapters (
  idx              INTEGER PRIMARY KEY,
  title            TEXT NOT NULL,
  url              TEXT NOT NULL,
  content          TEXT NOT NULL DEFAULT '',
  translated       TEXT NOT NULL DEFAULT '',
  translated_title TEXT NOT NULL DEFAULT '',
  target_lang      TEXT NOT NULL DEFAULT '',
  translator       TEXT NOT NULL DEFAULT '',
  translate_seconds REAL NOT NULL DEFAULT 0,
  -- the translation as it stood before a style rewrite; non-empty == already rewritten
  translated_raw       TEXT NOT NULL DEFAULT '',
  translated_title_raw TEXT NOT NULL DEFAULT '',
  -- the body as it stood before a pronoun fix (feature 113); '' = never fixed. Separate
  -- from translated_raw so a fix is not mistaken for a style rewrite, and undoes alone.
  translated_fix_raw   TEXT NOT NULL DEFAULT '',
  status           TEXT NOT NULL DEFAULT 'pending',
  error            TEXT NOT NULL DEFAULT '',
  updated_at       TEXT NOT NULL DEFAULT '',
  audio_path       TEXT NOT NULL DEFAULT '',
  audio_voice      TEXT NOT NULL DEFAULT '',
  audio_source     TEXT NOT NULL DEFAULT 'translated',
  audio_seconds    REAL NOT NULL DEFAULT 0,
  audio_error      TEXT NOT NULL DEFAULT '',
  -- fingerprint of the (title, text) the audio was voiced from; '' = made before
  -- fingerprints existed, which counts as fresh, never as stale
  audio_text_hash  TEXT NOT NULL DEFAULT '',
  -- 1 once the user has renamed this chapter by hand, so a re-scan leaves it alone
  title_custom     INTEGER NOT NULL DEFAULT 0,
  -- the site's own title, kept so a rename can be undone; refreshed by every scan
  title_source     TEXT NOT NULL DEFAULT '',
  -- translation quality control (translators/qc.py). '' = never checked, NOT "failed"
  qc_status        TEXT NOT NULL DEFAULT '',
  qc_code          TEXT NOT NULL DEFAULT '',
  qc_reason        TEXT NOT NULL DEFAULT '',
  -- fingerprint of the (title, text) that was judged; a later edit makes the verdict stale
  qc_text_hash     TEXT NOT NULL DEFAULT '',
  qc_attempts      INTEGER NOT NULL DEFAULT 0,
  -- which address table (and text) the AI pronoun check last judged; '' = never
  qc_address_hash  TEXT NOT NULL DEFAULT '',
  -- 0 once the user disables this chapter; a disabled chapter is skipped everywhere
  -- (download/translate/audio/video) until re-enabled. Default 1 so every row already
  -- in the table, and every row inserted before this existed, reads as enabled.
  enabled          INTEGER NOT NULL DEFAULT 1,
  -- the site's TOC position a re-scan matches on; -1 = a chapter made by hand. Separate
  -- from idx because inserting a chapter shifts idx but not the site's numbering.
  toc_index        INTEGER NOT NULL DEFAULT -1
);

-- Audio published by the source site. A SEPARATE edition of the work, not a property of
-- a chapter: releases cover chapter ranges and do not line up with rows one-for-one, so
-- keying them off `chapters` made a five-chapter volume look like one chapter's audio.
CREATE TABLE IF NOT EXISTS source_audio (
  number     INTEGER PRIMARY KEY,   -- the site's chapterNumber; what /nghe/<n> keys off
  title      TEXT NOT NULL DEFAULT '',
  ord        INTEGER NOT NULL DEFAULT 0,  -- 1-based position in the manifest's order
  path       TEXT NOT NULL DEFAULT '',    -- project-relative; '' until downloaded
  seconds    REAL NOT NULL DEFAULT 0,
  error      TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT ''
);

-- Short AI summaries of chapters, for a video part's intro and channel commentary
-- (feature 140). Keyed by the hash of the text that was summarised
-- (`Chapter.audio_fingerprint()`), not by idx: inserting a chapter shifts idx, while an
-- edited translation must not reuse the old summary.
CREATE TABLE IF NOT EXISTS chapter_summaries (
  text_hash      TEXT NOT NULL,
  prompt_version INTEGER NOT NULL,
  summary        TEXT NOT NULL,
  engine         TEXT NOT NULL DEFAULT '',
  updated_at     TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (text_hash, prompt_version)
);

-- What an imported EPUB held (feature 146), so a newer version of the file can be told
-- apart from chapters the user renamed, edited, deleted or never wanted. Empty for every
-- other novel, and for one imported before this existed.
CREATE TABLE IF NOT EXISTS epub_entries (
  ord        INTEGER PRIMARY KEY,
  title_key  TEXT NOT NULL,
  text_hash  TEXT NOT NULL,
  state      TEXT NOT NULL              -- imported | skipped | gone (epub_update.STATE_*)
);
-- Every version of the file read so far; the highest rowid is the latest.
CREATE TABLE IF NOT EXISTS epub_files (
  file_hash  TEXT PRIMARY KEY,
  path       TEXT NOT NULL DEFAULT '',
  book_title TEXT NOT NULL DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_chapter(row: sqlite3.Row) -> Chapter:
    return Chapter(
        index=row["idx"],
        title=row["title"],
        url=row["url"],
        content=row["content"],
        translated=row["translated"],
        translated_title=row["translated_title"],
        target_lang=row["target_lang"],
        translator=row["translator"],
        translate_seconds=row["translate_seconds"],
        translated_raw=row["translated_raw"],
        translated_title_raw=row["translated_title_raw"],
        translated_fix_raw=row["translated_fix_raw"],
        status=row["status"],
        error=row["error"],
        updated_at=row["updated_at"],
        audio_path=row["audio_path"],
        audio_voice=row["audio_voice"],
        audio_source=row["audio_source"],
        audio_seconds=row["audio_seconds"],
        audio_error=row["audio_error"],
        audio_text_hash=row["audio_text_hash"],
        title_custom=bool(row["title_custom"]),
        title_source=row["title_source"],
        qc_status=row["qc_status"],
        qc_code=row["qc_code"],
        qc_reason=row["qc_reason"],
        qc_text_hash=row["qc_text_hash"],
        qc_attempts=row["qc_attempts"],
        qc_address_hash=row["qc_address_hash"],
        enabled=bool(row["enabled"]),
        toc_index=row["toc_index"],
    )


def _row_to_source_audio(row: sqlite3.Row) -> SourceAudio:
    return SourceAudio(
        number=row["number"],
        title=row["title"],
        ord=row["ord"],
        path=row["path"],
        seconds=row["seconds"],
        error=row["error"],
        updated_at=row["updated_at"],
    )


class NovelProject:
    """One novel's folder: meta.json + chapters.db. Single writer at a time."""

    def __init__(self, path: Path, meta: NovelMeta):
        self.path = Path(path)
        self.meta = meta
        self._db = sqlite3.connect(self.path / DB_FILE)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring a chapters.db created by an older version up to _SCHEMA."""
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(chapters)")}
        added = {
            "translator": "TEXT NOT NULL DEFAULT ''",
            "translate_seconds": "REAL NOT NULL DEFAULT 0",
            # existing translations predate the rewrite pass, so none of them has a
            # pre-rewrite copy — empty is exactly right
            "translated_raw": "TEXT NOT NULL DEFAULT ''",
            "translated_title_raw": "TEXT NOT NULL DEFAULT ''",
            # no pronoun fix predates feature 113
            "translated_fix_raw": "TEXT NOT NULL DEFAULT ''",
            "audio_path": "TEXT NOT NULL DEFAULT ''",
            "audio_voice": "TEXT NOT NULL DEFAULT ''",
            # existing audio predates the original/translation choice → it's translated
            "audio_source": "TEXT NOT NULL DEFAULT 'translated'",
            "audio_seconds": "REAL NOT NULL DEFAULT 0",
            "audio_error": "TEXT NOT NULL DEFAULT ''",
            # existing audio predates fingerprinting; empty reads as "unknown, assume
            # fresh", so upgrading never re-queues a novel that is already voiced
            "audio_text_hash": "TEXT NOT NULL DEFAULT ''",
            # existing titles all came from a scan, so none of them is a manual rename
            "title_custom": "INTEGER NOT NULL DEFAULT 0",
            "title_source": "TEXT NOT NULL DEFAULT ''",
            # every existing translation predates QC, so none has a verdict; empty reads as
            # "chưa kiểm tra", which is what keeps an upgrade silent instead of marking a
            # whole finished library as broken
            "qc_status": "TEXT NOT NULL DEFAULT ''",
            "qc_code": "TEXT NOT NULL DEFAULT ''",
            "qc_reason": "TEXT NOT NULL DEFAULT ''",
            "qc_text_hash": "TEXT NOT NULL DEFAULT ''",
            "qc_attempts": "INTEGER NOT NULL DEFAULT 0",
            # no verdict predates the AI pronoun check, so none was checked against a table
            "qc_address_hash": "TEXT NOT NULL DEFAULT ''",
            # every existing chapter predates this feature, so none of them was ever
            # deliberately disabled — default 1 (enabled) keeps an upgrade silent
            "enabled": "INTEGER NOT NULL DEFAULT 1",
            "toc_index": "INTEGER NOT NULL DEFAULT -1",
        }
        with self._db:
            for name, ddl in added.items():
                if name not in columns:
                    self._db.execute(f"ALTER TABLE chapters ADD COLUMN {name} {ddl}")
            if "toc_index" not in columns and not self.meta.is_local:
                # Until chapters could be inserted, every row of a scraped novel came from
                # a scan with idx == the site's position. A local novel's rows keep -1.
                self._db.execute("UPDATE chapters SET toc_index = idx")
        self._migrate_downloaded_audio()
        self._repair_translated_titles()

    def _repair_translated_titles(self) -> None:
        """Undo feature 076: a model's refusal saved as `translated_title`.

        `translate_chapter` used to send the chapter title through the prompt written for a
        chapter body. Given a bare `第127章` the model replied asking for the content, and
        that reply was stored as the title and rendered above a perfectly good translation.
        Measured across the reporting library: 14 damaged titles, 0 damaged bodies.

        One-time, gated on `user_version`, because the alternative is re-reading every
        title on every project open for a defect that no longer happens — this runs once
        per novel and then costs a single PRAGMA read forever after.

        `translated` is never touched. No re-translation either, so the repair needs no
        engine, no API key and no network: `repaired_title` rebuilds a numeric title
        locally and, for the "title + newline + body prose" variant, keeps the first line,
        which is the correct title. A row it cannot repair confidently is left exactly as
        it is rather than guessed at — the user can still see and fix it.
        """
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= _TITLE_REPAIR_VERSION:
            return
        rows = list(
            self._db.execute(
                "SELECT idx, title, translated_title, target_lang FROM chapters"
                " WHERE translated_title != '' AND title != ''"
            )
        )
        with self._db:
            for row in rows:
                if not is_implausible_title(row["title"], row["translated_title"]):
                    continue
                fixed = repaired_title(
                    row["title"], row["translated_title"], row["target_lang"] or "vi"
                )
                if not fixed or fixed == row["translated_title"]:
                    continue
                self._db.execute(
                    "UPDATE chapters SET translated_title = ? WHERE idx = ?",
                    (fixed, row["idx"]),
                )
            self._db.execute(f"PRAGMA user_version = {_TITLE_REPAIR_VERSION}")

    def _migrate_downloaded_audio(self) -> None:
        """Move site-downloaded audio off the chapter rows and into `source_audio`.

        Feature 059 first stored it on `chapters`, which is what made a five-chapter
        volume show up as chapter N's narration. The files themselves are 50-200 MB and
        may no longer be re-fetchable, so this MOVES the rows rather than dropping them —
        the chapter's audio fields are cleared only once the release row exists.

        The release number is read back out of the chapter URL (`/doc/<n>` or `/nghe/<n>`),
        which is exactly what wrote it. A row whose URL carries no number is left alone
        rather than guessed at.
        """
        rows = list(
            self._db.execute(
                "SELECT idx, url, title, audio_path, audio_seconds FROM chapters"
                " WHERE audio_source = 'downloaded' AND audio_path != ''"
            )
        )
        if not rows:
            return
        with self._db:
            for order, row in enumerate(rows, start=1):
                match = re.search(r"/(?:doc|nghe)/(\d+)", row["url"] or "")
                if not match:
                    continue
                self._db.execute(
                    "INSERT OR IGNORE INTO source_audio"
                    " (number, title, ord, path, seconds, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        int(match.group(1)), row["title"], order,
                        row["audio_path"], row["audio_seconds"], _now(),
                    ),
                )
                self._db.execute(
                    "UPDATE chapters SET audio_path = '', audio_voice = '',"
                    " audio_source = 'translated', audio_seconds = 0, audio_error = ''"
                    " WHERE idx = ?",
                    (row["idx"],),
                )

    # ---------------------------------------------------------------- lifecycle

    @staticmethod
    def folder_for(library_dir: Path, meta: NovelMeta) -> Path:
        """Where `create` puts this novel."""
        digest = hashlib.sha1(meta.url.encode("utf-8")).hexdigest()[:8]
        return Path(library_dir) / f"{slugify(meta.title)}-{digest}"

    @classmethod
    def create(cls, library_dir: Path, meta: NovelMeta, refs: list[ChapterRef]) -> "NovelProject":
        """Create the project folder and seed chapter rows from a TOC scan."""
        folder = cls.folder_for(library_dir, meta)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / EXPORTS_DIR).mkdir(exist_ok=True)

        (folder / META_FILE).write_text(
            json.dumps(
                {**meta.to_dict(), "created_at": _now()},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        project = cls(folder, meta)
        project.replace_toc(refs)
        return project

    @classmethod
    def open(cls, path: Path) -> "NovelProject":
        path = Path(path)
        data = json.loads((path / META_FILE).read_text(encoding="utf-8"))
        return cls(path, NovelMeta.from_dict(data))

    def reload_meta(self) -> NovelMeta:
        """Re-read meta.json — picks up translations written by another instance."""
        data = json.loads((self.path / META_FILE).read_text(encoding="utf-8"))
        self.meta = NovelMeta.from_dict(data)
        return self.meta

    @staticmethod
    def is_project_dir(path: Path) -> bool:
        return (Path(path) / META_FILE).is_file() and (Path(path) / DB_FILE).is_file()

    def close(self) -> None:
        self._db.close()

    @property
    def exports_dir(self) -> Path:
        return self.path / EXPORTS_DIR

    @property
    def audio_dir(self) -> Path:
        return self.exports_dir / AUDIO_DIR

    @property
    def video_dir(self) -> Path:
        return self.exports_dir / VIDEO_DIR

    # ---------------------------------------------------------------- TOC

    def replace_toc(self, refs: list[ChapterRef]) -> None:
        """Insert/refresh chapter rows from a TOC scan.

        Existing rows keep their content/translation; only titles/urls are
        updated, so re-scanning a novel to pick up new chapters is safe.

        A title the user renamed by hand (`title_custom`) is left alone. Without that
        exception every re-scan would silently undo the renaming — and a re-scan is the
        normal way to pick up new chapters, so the work would rarely survive a day.

        Rows are matched on `toc_index` (the site's position), not on `idx`: a chapter
        inserted by hand (`insert_chapter`) shifts the idx of the rows after it, and a
        positional match would then write every one of them over its neighbour. Manual
        rows (`toc_index` -1) are never touched. A ref the novel hasn't seen goes right
        after its predecessor's row — with no manual rows that is exactly `ref.index`,
        the numbering this has always produced.
        """
        known = dict(
            self._db.execute("SELECT toc_index, idx FROM chapters WHERE toc_index >= 0")
        )
        used = {row[0] for row in self._db.execute("SELECT idx FROM chapters")}
        last_toc = last_idx = None
        now = _now()
        with self._db:
            for ref in sorted(refs, key=lambda r: r.index):
                idx = known.get(ref.index)
                if idx is not None:
                    self._db.execute(
                        """
                        UPDATE chapters SET
                            title = CASE WHEN title_custom = 1 THEN title ELSE ? END,
                            -- kept current even under a rename, so "undo" restores the
                            -- site's LATEST title rather than one from months ago
                            title_source = ?,
                            url = ?
                        WHERE idx = ?
                        """,
                        (ref.title, ref.title, ref.url, idx),
                    )
                else:
                    idx = ref.index if last_toc is None else last_idx + (ref.index - last_toc)
                    if idx in used:  # a hand-made chapter holds that slot
                        idx = max(used) + 1
                    self._db.execute(
                        "INSERT INTO chapters (idx, title, url, toc_index, updated_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (idx, ref.title, ref.url, ref.index, now),
                    )
                    used.add(idx)
                last_toc, last_idx = ref.index, idx

    def add_chapters(self, titles: list[str]) -> list[int]:
        """Append hand-written chapters by name; returns the new 0-based indices.

        For novels the user writes themselves — there is no TOC to scan, so this is the
        only way rows get created. Blank names are dropped and the rest are stripped.

        **Appends at `max(idx) + 1`, so a gap left by a delete is never filled.** An idx
        is not just a row key: it is baked into the audio filename (`{index+1:04d}-…`),
        the merged part names and the YouTube upload records beside them, so dropping a
        new chapter into a hole would silently adopt the deleted one's audio file.

        The one number that *does* come back is the tail: delete the last chapter and
        `MAX(idx)` shrinks, so the next chapter takes its number again. Nothing here
        remembers a trimmed tail, and giving it that memory would mean persisting a
        high-water mark. It stays safe because `ScrapeTab._delete_chapter` unlinks the
        deleted chapter's audio and cue sidecar, leaving no stale take to inherit.
        """
        titles = [t.strip() for t in titles]
        titles = [t for t in titles if t]
        if not titles:
            return []
        # MAX() over an empty table is NULL, not 0 — a fresh local novel has no rows yet.
        highest = self._db.execute("SELECT MAX(idx) FROM chapters").fetchone()[0]
        next_idx = 0 if highest is None else highest + 1
        indices = list(range(next_idx, next_idx + len(titles)))
        with self._db:
            for idx, title in zip(indices, titles):
                self._db.execute(
                    "INSERT INTO chapters (idx, title, url, updated_at) VALUES (?, ?, '', ?)",
                    (idx, title, _now()),
                )
        return indices

    def add_chapters_with_content(self, chapters: list[tuple[str, str]]) -> list[int]:
        """Append `(title, text)` chapters in one transaction; returns their indices.

        For an import, where names and text arrive together: looping `save_content` would
        commit once per chapter. A blank title becomes "Chương N" rather than being
        dropped as `add_chapters` does, because here it would take its text with it.
        """
        with self._db:
            return self._append_chapters(chapters)

    def _append_chapters(self, chapters: list[tuple[str, str]]) -> list[int]:
        """The rows of `add_chapters_with_content`, inside the caller's transaction."""
        highest = self._db.execute("SELECT MAX(idx) FROM chapters").fetchone()[0]
        next_idx = 0 if highest is None else highest + 1
        now = _now()
        rows = [
            (
                idx, title.strip() or f"Chương {idx + 1}", text,
                STATUS_DOWNLOADED if text.strip() else STATUS_PENDING, now,
            )
            for idx, (title, text) in enumerate(chapters, start=next_idx)
        ]
        self._db.executemany(
            "INSERT INTO chapters (idx, title, url, content, status, updated_at)"
            " VALUES (?, ?, '', ?, ?, ?)",
            rows,
        )
        return [row[0] for row in rows]

    # ------------------------------------------------------- EPUB updates

    def epub_record(self) -> EpubRecord:
        """What this novel knows about the EPUB it came from; see `epub_update`."""
        rows = []
        rebuilt = []
        for idx, title, source, content in self._db.execute(
            "SELECT idx, title, title_source, content FROM chapters ORDER BY idx"
        ):
            key, digest = title_key(title), text_hash(content)
            rows.append((idx, key, digest))
            rebuilt.append(EpubEntry(key, digest, alt_title_key=title_key(source)))
        entries = self._epub_entries()
        files = self._db.execute(
            "SELECT file_hash, path, book_title FROM epub_files ORDER BY rowid DESC"
        ).fetchall()
        hashes = {row["file_hash"][:32] for row in files}
        if self.meta.is_epub_import:
            hashes.add(self.meta.url.removeprefix(EPUB_URL_PREFIX)[:32])
        titles = {title_key(row["book_title"]) for row in files} | {title_key(self.meta.title)}
        return EpubRecord(
            entries=tuple(entries or rebuilt),
            legacy=not entries,
            file_hashes=frozenset(hashes),
            path=files[0]["path"] if files else "",
            book_titles=frozenset(titles - {""}),
            rows=tuple(rows),
        )

    def _epub_entries(self) -> list[EpubEntry]:
        return [
            EpubEntry(*row)
            for row in self._db.execute(
                "SELECT title_key, text_hash, state FROM epub_entries ORDER BY ord"
            )
        ]

    def save_epub_record(
        self, file_hash: str, path: str, book_title: str, entries: list[EpubEntry]
    ) -> None:
        """Record a first import."""
        with self._db:
            self._write_epub_record(file_hash, path, book_title, entries)

    def remember_epub_file(self, file_hash: str, path: str, book_title: str) -> None:
        """Note where the latest version of the EPUB is, when it held nothing to add."""
        with self._db:
            self._write_epub_record(file_hash, path, book_title, None)

    def _write_epub_record(
        self, file_hash: str, path: str, book_title: str, entries: list[EpubEntry] | None
    ) -> None:
        # REPLACE gives the row a fresh rowid, which is what makes it the latest.
        self._db.execute(
            "INSERT OR REPLACE INTO epub_files (file_hash, path, book_title) VALUES (?, ?, ?)",
            (file_hash, path, book_title),
        )
        if entries is None:
            return
        self._db.execute("DELETE FROM epub_entries")
        self._db.executemany(
            "INSERT INTO epub_entries (ord, title_key, text_hash, state) VALUES (?, ?, ?, ?)",
            [(i, e.title_key, e.text_hash, e.state) for i, e in enumerate(entries)],
        )

    def apply_epub_update(
        self,
        record: EpubRecord,
        chapters: list[tuple[str, str]],
        entries: list[EpubEntry],
        *,
        file_hash: str,
        path: str,
        book_title: str,
    ) -> list[int]:
        """Append the new chapters and store the new record, or change nothing at all.

        `record` is what the choice was based on. The confirm dialog can stay open while
        another tab changes the novel, so a mismatch raises rather than adding twice.
        """
        self._db.execute("BEGIN IMMEDIATE")
        with self._db:
            rows = [row[0] for row in self._db.execute("SELECT idx FROM chapters ORDER BY idx")]
            known = [] if record.legacy else list(record.entries)
            if rows != [row[0] for row in record.rows] or self._epub_entries() != known:
                raise StaleEpubUpdateError(
                    "Truyện vừa được thay đổi ở nơi khác. Hãy bấm cập nhật lại."
                )
            indices = self._append_chapters(chapters)
            self._write_epub_record(file_hash, path, book_title, entries)
        return indices

    def insertion_span(self, at: int) -> tuple[int, int]:
        """`(at, q)`: `insert_chapter(at)` shifts idx `[at, q)` up by one.

        `q` is the first free idx at or after `at`, so a hole left by a delete absorbs the
        insert and every chapter past it keeps its number. `q == at` means nothing moves.
        """
        q = at
        for (idx,) in self._db.execute(
            "SELECT idx FROM chapters WHERE idx >= ? ORDER BY idx", (at,)
        ):
            if idx != q:
                break
            q += 1
        return at, q

    def insert_chapter(
        self, at: int, title: str, *, audio_relinks: dict[int, str] | None = None
    ) -> int:
        """Insert a hand-made chapter at 0-based idx `at`; returns `at`.

        Shifts only `insertion_span(at)` up by one, and every column moves with its row.
        What does NOT move is anything on disk named by chapter number — audio files,
        video part folders and their upload records, manual windows, part offsets. Go
        through `chapter_insert.plan_insert` / `apply_insert`, which renames those and
        passes `audio_relinks` (NEW idx -> new project-relative audio path) so the rows
        point at the renamed files in this same transaction.

        The new row has no URL and `toc_index` -1: never downloaded, and invisible to a
        re-scan, which leaves it where it is (see `replace_toc`).
        """
        title = title.strip()
        if not title:
            raise ValueError("Tên chương trống")
        if at < 0:
            raise ValueError(f"Vị trí không hợp lệ: {at}")
        _, q = self.insertion_span(at)
        with self._db:
            # Two passes through negative numbers: a single `idx = idx + 1` collides with
            # the next row's primary key mid-statement.
            self._db.execute(
                "UPDATE chapters SET idx = -idx - 2 WHERE idx >= ? AND idx < ?", (at, q)
            )
            self._db.execute("UPDATE chapters SET idx = -idx - 1 WHERE idx < 0")
            self._db.execute(
                "INSERT INTO chapters (idx, title, url, toc_index, updated_at)"
                " VALUES (?, ?, '', -1, ?)",
                (at, title, _now()),
            )
            for idx, path in (audio_relinks or {}).items():
                self._db.execute(
                    "UPDATE chapters SET audio_path = ? WHERE idx = ?", (path, idx)
                )
        return at

    def delete_chapter(self, idx: int) -> Chapter | None:
        """Remove one chapter; returns the deleted row, or None if it wasn't there.

        The row is read before the DELETE so the caller can clean up what the database
        no longer points at — chiefly `audio_path`, which is otherwise an unreachable
        file in `exports/audio/`.

        The freed index stays a **gap**; nothing renumbers. `plan_merge_windows` already
        ranges and batches by 1-based chapter number precisely so a missing chapter can't
        shift later boundaries, and renumbering would instead invalidate every existing
        audio filename, rendered video part and upload record in one go.
        """
        chapter = self.chapter(idx)
        if chapter is None:
            return None
        with self._db:
            self._db.execute("DELETE FROM chapters WHERE idx = ?", (idx,))
        return chapter

    def set_enabled(self, idx: int, enabled: bool) -> None:
        """Enable or disable one chapter. Touches ONLY `enabled` + `updated_at`.

        A disabled chapter is skipped by every pipeline (download/translate/audio/video) —
        see `pending_download`, `pending_translation`, `pending_rewrite`, `pending_qc`,
        `pending_audio`, `chapters_in_range`, and the merge/video batch planners.
        Re-enabling makes it eligible again, subject to the normal resume rules (an
        already-translated chapter isn't re-translated unless forced, etc).
        """
        with self._db:
            self._db.execute(
                "UPDATE chapters SET enabled = ?, updated_at = ? WHERE idx = ?",
                (1 if enabled else 0, _now(), idx),
            )

    def set_enabled_many(self, indices: Iterable[int], enabled: bool) -> int:
        """`set_enabled` for many chapters in one transaction. Returns rows affected.

        The right-click "Bỏ qua N chương" can cover thousands of chapters; one commit per
        chapter would stall the GUI thread that calls it.
        """
        now = _now()
        rows = [(1 if enabled else 0, now, idx) for idx in sorted(set(indices))]
        if not rows:
            return 0
        with self._db:
            return self._db.executemany(
                "UPDATE chapters SET enabled = ?, updated_at = ? WHERE idx = ?", rows
            ).rowcount

    # ---------------------------------------------------------------- queries

    def chapters(self) -> list[Chapter]:
        rows = self._db.execute("SELECT * FROM chapters ORDER BY idx").fetchall()
        return [_row_to_chapter(r) for r in rows]

    def chapter(self, idx: int) -> Chapter | None:
        row = self._db.execute("SELECT * FROM chapters WHERE idx = ?", (idx,)).fetchone()
        return _row_to_chapter(row) if row else None

    def pending_download(
        self, start_idx: int = 0, end_idx: int | None = None
    ) -> list[Chapter]:
        """Chapters that still need their original content fetched.

        `start_idx`/`end_idx` bound the search to a 0-based, inclusive chapter-index
        range (default = the whole novel), so the caller can download from a chosen
        chapter or a range without re-fetching the ones before it.
        """
        # `url != ''`: a chapter made by hand has nowhere to be fetched from.
        sql = (
            "SELECT * FROM chapters WHERE content = '' AND enabled = 1 AND url != ''"
            " AND idx >= ?"
        )
        params: list[object] = [start_idx]
        if end_idx is not None:
            sql += " AND idx <= ?"
            params.append(end_idx)
        sql += " ORDER BY idx"
        rows = self._db.execute(sql, params).fetchall()
        return [_row_to_chapter(r) for r in rows]

    def chapters_in_range(self, start_idx: int, end_idx: int | None = None) -> list[Chapter]:
        """All ENABLED chapters in a 0-based inclusive index range, regardless of status.

        Used for a forced re-download/re-translate/re-QC, which re-runs even chapters
        that already have content — but a disabled chapter is skipped unconditionally,
        the same as every other pipeline, even under `force`.
        """
        sql = "SELECT * FROM chapters WHERE enabled = 1 AND idx >= ?"
        params: list[object] = [start_idx]
        if end_idx is not None:
            sql += " AND idx <= ?"
            params.append(end_idx)
        sql += " ORDER BY idx"
        rows = self._db.execute(sql, params).fetchall()
        return [_row_to_chapter(r) for r in rows]

    def pending_translation(self, target_lang: str) -> list[Chapter]:
        """Downloaded chapters not yet translated into `target_lang`.

        A chapter translated into a *different* language counts as pending
        again (the old translation gets overwritten).
        """
        rows = self._db.execute(
            """
            SELECT * FROM chapters
            WHERE content != '' AND (translated = '' OR target_lang != ?) AND enabled = 1
            ORDER BY idx
            """,
            (target_lang,),
        ).fetchall()
        return [_row_to_chapter(r) for r in rows]

    def pending_rewrite(
        self, target_lang: str, start_idx: int = 0, end_idx: int | None = None
    ) -> list[Chapter]:
        """Translated chapters in `target_lang` whose style has not been rewritten yet.

        `translated_raw = ''` is the "not yet rewritten" flag, so an interrupted run
        resumes exactly where it stopped instead of paying for the same chapters twice.

        A legacy row with an empty `target_lang` — translated before the column was
        recorded — counts as a match. Skipping it would leave those chapters permanently
        ineligible with no way for the user to tell why.
        """
        sql = (
            "SELECT * FROM chapters"
            " WHERE translated != '' AND translated_raw = ''"
            "   AND (target_lang = ? OR target_lang = '')"
            "   AND enabled = 1"
            "   AND idx >= ?"
        )
        params: list = [target_lang, start_idx]
        if end_idx is not None:
            sql += " AND idx <= ?"
            params.append(end_idx)
        sql += " ORDER BY idx"
        rows = self._db.execute(sql, params).fetchall()
        return [_row_to_chapter(r) for r in rows]

    def pending_qc(
        self,
        target_lang: str,
        start_idx: int = 0,
        end_idx: int | None = None,
        force: bool = False,
    ) -> list[Chapter]:
        """Translated chapters whose quality has not been judged as they stand now.

        "Not judged as they stand now" is a fingerprint comparison, not a flag: a chapter
        checked and then hand-edited needs checking again, and one checked twice does not.
        An interrupted scan therefore resumes for free. `force=True` re-checks everything in
        range, which is the "kiểm tra lại toàn bộ" button.

        The legacy empty-`target_lang` clause is `pending_rewrite`'s, for the same reason:
        rows translated before that column existed must not become permanently ineligible.
        """
        sql = (
            "SELECT * FROM chapters"
            " WHERE translated != ''"
            "   AND (target_lang = ? OR target_lang = '')"
            "   AND enabled = 1"
            "   AND idx >= ?"
        )
        params: list = [target_lang, start_idx]
        if end_idx is not None:
            sql += " AND idx <= ?"
            params.append(end_idx)
        sql += " ORDER BY idx"
        rows = [_row_to_chapter(r) for r in self._db.execute(sql, params).fetchall()]
        if force:
            return rows
        # The staleness test lives on `Chapter` (it hashes the text), so it is applied here
        # rather than in SQL — one definition of "already judged", shared with the table.
        return [c for c in rows if not c.qc_checked or c.qc_is_stale]

    def qc_failures(self) -> list[Chapter]:
        """Chapters whose last quality check failed — what the result view reopens to."""
        rows = self._db.execute(
            "SELECT * FROM chapters WHERE qc_status = ? ORDER BY idx", (QC_STATUS_FAIL,)
        ).fetchall()
        return [_row_to_chapter(r) for r in rows]

    def pending_audio(
        self,
        voice: str = "",
        use_translation: bool = True,
        include_downloaded: bool = False,
    ) -> list[Chapter]:
        """Chapters that need audio in `voice` from the requested source.

        `use_translation` chooses which text gates availability — the translation
        (default) or the original `content`. A chapter is pending if it has that source
        text AND (has no audio yet, OR its audio used a *different* voice, OR its audio
        was made from the *other* source). Empty `voice` skips the voice-mismatch check.

        `include_downloaded` guards audio fetched from the source site. Such a row has
        audio_source = AUDIO_SOURCE_DOWNLOADED, which never equals the "translated" /
        "original" the voice-mismatch clause tests, so it would otherwise be pending on
        *every* pass — a bulk "tạo audio" run would re-voice it with TTS and the
        stale-file unlink in AudioWorker would delete the downloaded file. Excluded by
        default; pass True only when the caller genuinely means to overwrite narration.
        """
        src_col = "translated" if use_translation else "content"
        source = "translated" if use_translation else "original"
        keep_downloaded = "" if include_downloaded else " AND audio_source != ?"
        params: tuple = (voice, voice, source)
        if not include_downloaded:
            params += (AUDIO_SOURCE_DOWNLOADED,)
        rows = self._db.execute(
            f"""
            SELECT * FROM chapters
            WHERE {src_col} != '' AND enabled = 1
              AND (audio_path = '' OR (? != '' AND audio_voice != ?) OR audio_source != ?)
              {keep_downloaded}
            ORDER BY idx
            """,
            params,
        ).fetchall()
        pending = [_row_to_chapter(r) for r in rows]
        return sorted(
            {c.index: c for c in pending + self._stale_audio(use_translation)}.values(),
            key=lambda c: c.index,
        )

    def _stale_audio(self, use_translation: bool) -> list[Chapter]:
        """Chapters whose audio no longer matches the text it was voiced from.

        A separate pass because the check is a hash comparison and SQL cannot do it. The
        query is narrowed to rows that HAVE audio and a recorded fingerprint, so a row with
        no audio (already pending by the clause above) and a legacy row made before
        fingerprints existed are both skipped without loading their text.

        `audio_source` is what decides which text each row is compared against — a chapter
        voiced from the original must not be called stale because its *translation*
        changed. `use_translation` only gates whether the row is a candidate at all, so
        the caller looking at "Bản dịch" is not handed original-voiced rows.
        """
        wanted = AUDIO_SOURCE_TRANSLATED if use_translation else AUDIO_SOURCE_ORIGINAL
        rows = self._db.execute(
            "SELECT * FROM chapters"
            " WHERE audio_path != '' AND audio_text_hash != '' AND audio_source = ?"
            "   AND enabled = 1"
            " ORDER BY idx",
            (wanted,),
        ).fetchall()
        return [c for c in (_row_to_chapter(r) for r in rows) if c.audio_is_stale]

    def errored(self) -> list[Chapter]:
        rows = self._db.execute(
            "SELECT * FROM chapters WHERE status = ? ORDER BY idx", (STATUS_ERROR,)
        ).fetchall()
        return [_row_to_chapter(r) for r in rows]

    def counts(self) -> dict:
        total = self._db.execute("SELECT COUNT(*) FROM chapters").fetchone()[0]
        downloaded = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE content != ''"
        ).fetchone()[0]
        translated = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE translated != ''"
        ).fetchone()[0]
        # Subset of `translated`: chapters whose translation has been style-rewritten,
        # so the rewrite dialog can say how much of the novel is left to do.
        rewritten = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE translated_raw != ''"
        ).fetchone()[0]
        errors = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE status = ?", (STATUS_ERROR,)
        ).fetchone()[0]
        audio = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE audio_path != ''"
        ).fetchone()[0]
        # Subset of `audio`, not a sibling of it: narration fetched from the source site
        # rather than synthesised, so the tab can report the two kinds apart.
        downloaded_audio = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE audio_path != '' AND audio_source = ?",
            (AUDIO_SOURCE_DOWNLOADED,),
        ).fetchone()[0]
        # Subsets of `translated`, for the QC dialog's estimate line.
        qc_failed = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE qc_status = ?", (QC_STATUS_FAIL,)
        ).fetchone()[0]
        qc_ok = self._db.execute(
            "SELECT COUNT(*) FROM chapters WHERE qc_status = ?", (QC_STATUS_OK,)
        ).fetchone()[0]
        return {
            "total": total,
            "downloaded": downloaded,
            "translated": translated,
            "rewritten": rewritten,
            "errors": errors,
            "audio": audio,
            "downloaded_audio": downloaded_audio,
            "qc_ok": qc_ok,
            "qc_failed": qc_failed,
            "qc_unchecked": translated - qc_ok - qc_failed,
        }

    # ---------------------------------------------------------------- writes

    def save_content(self, idx: int, text: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE chapters SET content = ?, status = ?, error = '', updated_at = ?"
                " WHERE idx = ?",
                (text, STATUS_DOWNLOADED, _now(), idx),
            )

    def save_translation(
        self,
        idx: int,
        title: str,
        text: str,
        lang: str,
        translator: str = "",
        seconds: float = 0.0,
    ) -> None:
        with self._db:
            self._db.execute(
                "UPDATE chapters SET translated = ?, translated_title = ?, target_lang = ?,"
                " translator = ?, translate_seconds = ?, status = ?, error = '', updated_at = ?,"
                # the pronoun-fix backup belongs to the translation being replaced
                " translated_fix_raw = ''"
                " WHERE idx = ?",
                (text, title, lang, translator, seconds, STATUS_TRANSLATED, _now(), idx),
            )

    def save_title_translation(self, idx: int, title: str) -> None:
        """Replace ONLY a chapter's translated title — the body stays byte for byte.

        Feature 094: a chapter that failed QC on its heading alone gets a new title without
        its body being cleared and paid for again. `translator` is untouched on purpose: it
        records who translated the chapter, and the body is still that engine's work.

        `error` is cleared and a chapter with a body goes back to `translated`, because the
        mark being lifted is the QC mark `mark_qc_failed` put there. Call `save_qc_verdict`
        or `mark_qc_failed` AFTER this, exactly as after `save_translation`.
        """
        with self._db:
            self._db.execute(
                "UPDATE chapters SET translated_title = ?,"
                " status = CASE WHEN translated != '' THEN ? ELSE status END,"
                " error = '', updated_at = ? WHERE idx = ?",
                (title, STATUS_TRANSLATED, _now(), idx),
            )

    def save_name_fix(self, idx: int, title: str, text: str) -> None:
        """Write a chapter corrected by `qc.fix_name_variants` — a string edit, not a run.

        Feature 095. Like `save_title_translation`: `translator` and `target_lang` are
        untouched because no engine produced this text, and the QC mark is lifted so the
        verdict written after it (`save_qc_verdict` / `mark_qc_failed`) is the one that
        stands. No rewrite backup is taken: the edit swaps a handful of name syllables the
        check itself identified, nothing a user would need to roll back to.
        """
        with self._db:
            self._db.execute(
                "UPDATE chapters SET translated = ?, translated_title = ?,"
                " status = CASE WHEN ? != '' THEN ? ELSE status END,"
                " error = '', updated_at = ? WHERE idx = ?",
                (text, title, text, STATUS_TRANSLATED, _now(), idx),
            )

    def save_qc_verdict(
        self, idx: int, status: str, code: str, reason: str, text_hash: str,
        attempts: int = 0, *, address_hash: str | None = None,
    ) -> None:
        """Record a quality verdict. Touches ONLY the four `qc_*` columns.

        Never `translated`, never `status`, never `error`: a quality SCAN reads a chapter
        and forms an opinion about it, and an opinion must not be able to damage the text it
        is about. `mark_qc_failed` is the separate, deliberate call for the one path that
        does want a failure to reach the chapter's error column.

        `address_hash` records what the AI pronoun check judged against (feature 113):
        None leaves it, "" clears it.
        """
        sql = (
            "UPDATE chapters SET qc_status = ?, qc_code = ?, qc_reason = ?,"
            " qc_text_hash = ?, qc_attempts = ?"
        )
        params: list = [status, code, reason, text_hash, int(attempts)]
        if address_hash is not None:
            sql += ", qc_address_hash = ?"
            params.append(address_hash)
        with self._db:
            self._db.execute(sql + " WHERE idx = ?", (*params, idx))

    def mark_qc_failed(
        self, idx: int, code: str, reason: str, text_hash: str, attempts: int = 0
    ) -> None:
        """A freshly translated chapter that QC could not get right, marked visibly.

        MUST be called after `save_translation`, which forces `status = translated` and
        clears `error` — running it first would have the save wipe the mark. The verdict
        goes into `error` as well as `qc_reason` so the row is red in the table without the
        model needing to know QC exists.
        """
        with self._db:
            self._db.execute(
                "UPDATE chapters SET qc_status = ?, qc_code = ?, qc_reason = ?,"
                " qc_text_hash = ?, qc_attempts = ?, status = ?, error = ?, updated_at = ?"
                " WHERE idx = ?",
                (QC_STATUS_FAIL, code, reason, text_hash, int(attempts), STATUS_ERROR,
                 reason, _now(), idx),
            )

    def edit_translation(
        self, idx: int, title: str | None = None, text: str | None = None
    ) -> None:
        """Manual edit of a chapter's translated title/text.

        Only the given fields change — engine, language, timing and status
        stay as the original translation run left them.
        """
        sets, params = [], []
        if title is not None:
            sets.append("translated_title = ?")
            params.append(title)
        if text is not None:
            sets.append("translated = ?")
            params.append(text)
        if not sets:
            return
        with self._db:
            self._db.execute(
                f"UPDATE chapters SET {', '.join(sets)}, updated_at = ? WHERE idx = ?",
                (*params, _now(), idx),
            )

    def save_rewrite(self, idx: int, title: str, text: str) -> None:
        """Replace a chapter's translation with its style-rewritten version.

        The first rewrite captures the pre-rewrite text; later ones must not, or a second
        pass would record the first pass's output as "the original" and the way back would
        be gone. That is the same trap `edit_title` documents for `title_source`, so it
        uses the same capture-once shape. Both CASE arms key off `translated_raw`: an
        empty title backup is a legal state (a title that rewrote to itself), so it cannot
        be the sentinel for itself.

        `target_lang` and `translator` are deliberately untouched. The chapter is still
        the same translation into the same language by the same engine — it has only been
        restyled — and writing `target_lang` here would risk re-flagging the chapter in
        `pending_translation` and queueing the whole novel for re-translation.

        `error` is cleared so a chapter that failed an earlier rewrite attempt comes back
        clean on success.
        """
        with self._db:
            self._db.execute(
                """
                UPDATE chapters SET
                    translated_raw = CASE WHEN translated_raw = '' THEN translated
                                          ELSE translated_raw END,
                    translated_title_raw = CASE WHEN translated_raw = ''
                                                THEN translated_title
                                                ELSE translated_title_raw END,
                    translated = ?, translated_title = ?,
                    status = ?, error = '', updated_at = ?
                WHERE idx = ?
                """,
                (text, title, STATUS_TRANSLATED, _now(), idx),
            )

    def restore_translation(self, idx: int | None = None) -> int:
        """Undo a style rewrite, putting the pre-rewrite translation back.

        `idx=None` restores the whole novel. Returns how many chapters were restored.
        Blanking the backup is what makes a chapter eligible for a fresh rewrite, so
        "already rewritten" and "can be rewritten" stay one flag read two ways.

        This restores the text as it stood **at the moment of the rewrite**: manual edits
        and find-and-replace runs made afterwards write `translated` without touching the
        backup, so they are lost. The GUI must say so before calling this.
        """
        sql = (
            "UPDATE chapters SET"
            "  translated = translated_raw,"
            "  translated_title = CASE WHEN translated_title_raw != ''"
            "                          THEN translated_title_raw"
            "                          ELSE translated_title END,"
            "  translated_raw = '', translated_title_raw = '',"
            # a pronoun-fix backup taken after the rewrite would bring the rewrite back
            "  translated_fix_raw = '', updated_at = ?"
            " WHERE translated_raw != ''"
        )
        params: list = [_now()]
        if idx is not None:
            sql += " AND idx = ?"
            params.append(idx)
        with self._db:
            cursor = self._db.execute(sql, params)
        return cursor.rowcount

    def save_address_fix(self, idx: int, text: str) -> None:
        """Replace a chapter's body with its pronoun-fixed version (feature 113).

        Its own backup, captured once like `save_rewrite`'s, and NOT `translated_raw`: that
        column is the "style-rewritten" flag, so reusing it made a fixed chapter look
        restyled — skipped by every later rewrite run, and undone together with an
        earlier rewrite. The title is never touched: a fix only changes the body.
        """
        with self._db:
            self._db.execute(
                """
                UPDATE chapters SET
                    translated_fix_raw = CASE WHEN translated_fix_raw = '' THEN translated
                                              ELSE translated_fix_raw END,
                    translated = ?, status = ?, error = '', updated_at = ?
                WHERE idx = ?
                """,
                (text, STATUS_TRANSLATED, _now(), idx),
            )

    def restore_address_fix(self, idx: int | None = None) -> int:
        """Undo pronoun fixes, putting the body from before the first fix back.

        `idx=None` restores the whole novel. Returns how many chapters were restored. Like
        `restore_translation`, edits made after the fix are lost; a style rewrite made
        before it is kept.
        """
        sql = (
            "UPDATE chapters SET translated = translated_fix_raw,"
            "  translated_fix_raw = '', updated_at = ?"
            " WHERE translated_fix_raw != ''"
        )
        params: list = [_now()]
        if idx is not None:
            sql += " AND idx = ?"
            params.append(idx)
        with self._db:
            cursor = self._db.execute(sql, params)
        return cursor.rowcount

    def edit_title(self, idx: int, title: str) -> None:
        """Rename one chapter by hand, and remember both that it was renamed and what it
        was called before.

        The `title_custom` flag is the whole point: the chapter title is what the export,
        the video and the TTS narration all use, and `replace_toc` would otherwise put the
        site's version back the next time the novel is scanned for new chapters.

        `title_source` keeps the site's own title so the rename can be undone. The first
        rename captures it; later ones must not, or the second edit would record the first
        edit as "the original" and the way back would be gone.

        Status, content and translation are untouched — renaming is not a re-download.
        """
        with self._db:
            self._db.execute(
                """
                UPDATE chapters SET
                    title_source = CASE WHEN title_custom = 1 THEN title_source
                                        ELSE title END,
                    title = ?, title_custom = 1, updated_at = ?
                WHERE idx = ?
                """,
                (title, _now(), idx),
            )

    def reset_title(self, idx: int) -> None:
        """Undo a rename: put the site's own title back and let scans update it again."""
        with self._db:
            self._db.execute(
                """
                UPDATE chapters SET
                    title = CASE WHEN title_source != '' THEN title_source ELSE title END,
                    title_custom = 0, updated_at = ?
                WHERE idx = ?
                """,
                (_now(), idx),
            )

    def edit_content(self, idx: int, text: str) -> None:
        """Manual edit of a chapter's original text — a correction, or the whole thing.

        The status move is deliberately one-way. A chapter that *gains* text goes
        pending/error -> downloaded, because that is how the user gets original text into
        a hand-written novel: without it the row still reads "Chưa tải" while its content
        is plainly on screen. A chapter that already reads `translated` is left alone —
        flipping it back to "downloaded" would wrongly re-queue it in pending_translation,
        and a text correction is not a re-download.

        Writing an empty string never changes status either, so clearing a chapter
        doesn't dress it up as downloaded.
        """
        with self._db:
            self._db.execute(
                "UPDATE chapters SET content = ?,"
                "  status = CASE WHEN ? != '' AND status IN (?, ?) THEN ? ELSE status END,"
                "  updated_at = ? WHERE idx = ?",
                (
                    text,
                    text,
                    STATUS_PENDING,
                    STATUS_ERROR,
                    STATUS_DOWNLOADED,
                    _now(),
                    idx,
                ),
            )

    def apply_replacements(self, changes: dict[int, dict[str, str]]) -> None:
        """Write find-and-replace results: {idx: {column: new_value}}.

        One transaction for the whole batch (atomic — no half-applied replace across a
        199-chapter novel). Bumps updated_at, never changes status/error. Column names
        are whitelisted because they are interpolated into the SQL; values stay bound.
        """
        with self._db:
            now = _now()
            for idx, cols in changes.items():
                if not cols:
                    continue
                bad = set(cols) - EDITABLE_COLUMNS
                if bad:
                    raise ValueError(f"non-editable column(s): {sorted(bad)}")
                assignments = ", ".join(f"{col} = ?" for col in cols)
                self._db.execute(
                    f"UPDATE chapters SET {assignments}, updated_at = ? WHERE idx = ?",
                    (*cols.values(), now, idx),
                )

    def mark_error(self, idx: int, message: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE chapters SET status = ?, error = ?, updated_at = ? WHERE idx = ?",
                (STATUS_ERROR, message, _now(), idx),
            )

    def save_audio(
        self,
        idx: int,
        rel_path: str,
        voice: str,
        seconds: float,
        source: str = "translated",
        text_hash: str = "",
    ) -> None:
        """Record a generated (or downloaded) audio file against a chapter.

        `text_hash` fingerprints the exact text that was voiced, so a later edit to that
        text can be noticed — see `Chapter.audio_is_stale`. Narration DOWNLOADED from the
        source site passes nothing: it is a different edition rather than a render of this
        text, so no edit here can make it wrong.
        """
        with self._db:
            self._db.execute(
                "UPDATE chapters SET audio_path = ?, audio_voice = ?, audio_source = ?,"
                " audio_seconds = ?, audio_error = '', audio_text_hash = ?, updated_at = ?"
                " WHERE idx = ?",
                (rel_path, voice, source, seconds, text_hash, _now(), idx),
            )

    # ------------------------------------------------------- source audio (059)

    def sync_source_audio(self, entries: list[dict]) -> list[SourceAudio]:
        """Record the site's current release list, preserving anything already downloaded.

        Upserts titles and reading order from a fresh manifest without touching `path`,
        `seconds` or `error`: a re-listed novel must not lose the 1.7 GB already on disk
        just because the site reworded a volume title.
        """
        with self._db:
            for order, entry in enumerate(entries, start=1):
                number = entry.get("chapterNumber")
                if not isinstance(number, int):
                    continue
                title = str(entry.get("title") or f"Mục {number}")
                self._db.execute(
                    "INSERT INTO source_audio (number, title, ord, updated_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(number) DO UPDATE SET title = excluded.title,"
                    " ord = excluded.ord",
                    (number, title, order, _now()),
                )
        return self.source_audio()

    def source_audio(self) -> list[SourceAudio]:
        """Every known release, in the manifest's reading order."""
        return [
            _row_to_source_audio(row)
            for row in self._db.execute(
                "SELECT * FROM source_audio ORDER BY ord, number"
            )
        ]

    def source_audio_at(self, number: int) -> SourceAudio | None:
        row = self._db.execute(
            "SELECT * FROM source_audio WHERE number = ?", (number,)
        ).fetchone()
        return _row_to_source_audio(row) if row is not None else None

    def save_source_audio(self, number: int, rel_path: str, seconds: float) -> None:
        with self._db:
            self._db.execute(
                "UPDATE source_audio SET path = ?, seconds = ?, error = '', updated_at = ?"
                " WHERE number = ?",
                (rel_path, seconds, _now(), number),
            )

    def chapter_summary(self, text_hash: str, prompt_version: int) -> str | None:
        """A cached AI summary of the chapter text hashing to `text_hash`, or None."""
        row = self._db.execute(
            "SELECT summary FROM chapter_summaries WHERE text_hash = ? AND prompt_version = ?",
            (text_hash, prompt_version),
        ).fetchone()
        return row[0] if row else None

    def save_chapter_summary(
        self, text_hash: str, prompt_version: int, summary: str, engine: str = ""
    ) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO chapter_summaries"
                " (text_hash, prompt_version, summary, engine, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (text_hash, prompt_version, summary, engine, _now()),
            )

    def mark_source_audio_error(self, number: int, message: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE source_audio SET error = ?, updated_at = ? WHERE number = ?",
                (message, _now(), number),
            )

    def mark_audio_error(self, idx: int, message: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE chapters SET audio_error = ?, updated_at = ? WHERE idx = ?",
                (message, _now(), idx),
            )

    def clear_audio(
        self, include_downloaded: bool = False, indices: list[int] | None = None
    ) -> int:
        """Reset audio state so the novel can be re-voiced. Returns rows affected.

        Does not delete the audio files — the worker overwrites them. That last part is
        exactly why downloaded narration is spared by default: nothing re-fetches it, so
        clearing its row would orphan the file on disk and lose the only record of where
        it came from, while the following TTS pass writes a *differently* named file. The
        user may also no longer be entitled to fetch it again. Pass True only for a
        deliberate "forget the downloads too".

        `indices` narrows it to specific chapters; None means the whole novel. The narrow
        form is what made a source repair complete in feature 071, when `pending_audio`
        re-queued only on an empty `audio_path`, a voice mismatch or a source mismatch.
        Feature 077 added the fingerprint arm, so a repair that changes the text now
        re-queues the affected chapters on its own — but this stays the explicit way to
        say "forget this audio", and it is still what clears a row whose recording predates
        fingerprints and therefore cannot be judged stale.
        """
        clauses, params = [], [_now()]
        if not include_downloaded:
            clauses.append("audio_source != ?")
            params.append(AUDIO_SOURCE_DOWNLOADED)
        if indices is not None:
            if not indices:
                return 0
            clauses.append(f"idx IN ({','.join('?' * len(indices))})")
            params.extend(indices)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._db:
            return self._db.execute(
                "UPDATE chapters SET audio_path = '', audio_voice = '',"
                " audio_seconds = 0, audio_error = '', audio_text_hash = '',"
                " updated_at = ?" + where,
                tuple(params),
            ).rowcount

    def save_meta_translation(
        self, title: str, description: str, lang: str, author: str = ""
    ) -> None:
        """Persist the translated novel title/description/author into meta.json."""
        self.meta.translated_title = title
        self.meta.translated_description = description
        self.meta.translated_author = author
        self.meta.translated_lang = lang
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(
            translated_title=title, translated_description=description,
            translated_author=author, translated_lang=lang,
        )
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def refresh_meta(self, meta: NovelMeta) -> None:
        """Write a re-scan's scraped fields back into meta.json.

        Without this a re-scan updated the chapter list and nothing else, so a project
        created while a site adapter was buggy kept the wrong title and author **for
        ever** — re-scanning appeared to do nothing and the only cure was deleting the
        project. Found exactly that way on tieuthuyetmang (046).

        Only the SCRAPED fields move. The translated title/description/author, the
        generated tags and the thumbnail prompt are this app's own work, cost real time
        and money to produce, and a scan knows nothing about them — overwriting them with
        a fresh `NovelMeta`'s blank defaults would silently destroy them.
        """
        scraped = {
            "site": meta.site,
            "title": meta.title,
            "author": meta.author,
            "description": meta.description,
            "cover_url": meta.cover_url,
            "source_lang": meta.source_lang,
        }
        for field, value in scraped.items():
            setattr(self.meta, field, value)
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(scraped)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_tags(self, tags: str) -> None:
        """Persist the generated YouTube tag list (comma-joined) into meta.json.

        Re-caps to the 500-char YouTube budget regardless of whether the caller already did —
        this is the single choke point every tags write goes through, so it's the one place
        that must never let an over-budget string reach disk.
        """
        from noveltrans.tts.tags import format_tags, parse_tags

        tags = format_tags(parse_tags(tags))
        self.meta.tags = tags
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(tags=tags)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_thumbnail_prompt(self, prompt: str) -> None:
        """Persist the AI image-generation prompt for the thumbnail into meta.json."""
        self.meta.thumbnail_prompt = prompt
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(thumbnail_prompt=prompt)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def rename_novel(self, title: str, *, pin_slug: str) -> None:
        """Give the novel a new name, and say what its files are called from now on.

        The name is `display_title` — already what `display_name()` and `novel_label()`
        put on the video, the thumbnail, the description, the YouTube title, the tab and
        the picker. Renaming is therefore mostly a matter of *stopping* the filename stem
        from following along, which is what `pin_slug` is for.

        Both fields in **one** write. Two writes leave a window in which the name has
        changed and the stem has not; a crash there would leave every rendered part
        looking for a stem nobody records any more.

        Deliberately does NOT touch `title` or `translated_title`. `refresh_meta` rewrites
        `title` on every re-scan, so an edit there would not survive the day, and
        `translated_title` is the fallback `slug_name()` reads for an unpinned novel.
        """
        title = (title or "").strip()
        self.meta.display_title = title
        self.meta.slug = pin_slug
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(display_title=title, slug=pin_slug)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_display_title(self, title: str) -> None:
        """Rename the novel, keeping its files exactly where they are.

        The display-only half of `rename_novel`: it pins whatever stem the novel resolves
        to *right now*, so the new name reaches every screen while `<stem>.mp4` and its
        `<stem>.upload.json` stay put and stay findable.
        """
        self.rename_novel(title, pin_slug=self.meta.slug_name())

    def _update_meta(self, **fields) -> None:
        """Set these meta fields, in memory and in meta.json, leaving every other key alone."""
        for name, value in fields.items():
            setattr(self.meta, name, value)
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(fields)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_display_description(self, text: str | None) -> None:
        """Keep the user's own description; None goes back to the scraped/translated one."""
        self._update_meta(display_description=text)

    # ------------------------------------------------------------ EPUB cover

    @property
    def epub_cover_path(self) -> Path:
        return self.path / EPUB_COVER_FILE

    @property
    def has_epub_cover(self) -> bool:
        """meta.json decides, not the file: a file with no framing is a leftover."""
        return bool(self.meta.epub_cover) and isinstance(self.meta.epub_cover, dict)

    def save_epub_cover(self, focus, zoom, image=None) -> None:
        """Save the cover's framing and, when `image` (PIL) is given, the picture itself.

        The picture is written aside and swapped in, so a failed write leaves the previous
        cover whole. The `.tmp` name also keeps it out of a OneDrive push.
        """
        if image is not None:
            tmp = self.epub_cover_path.with_name(EPUB_COVER_FILE + ".tmp")
            try:
                image.save(tmp, "JPEG", quality=92)
                os.replace(tmp, self.epub_cover_path)
            finally:
                tmp.unlink(missing_ok=True)
        self._update_meta(epub_cover={"focus": list(focus), "zoom": zoom})

    def clear_epub_cover(self) -> None:
        self._update_meta(epub_cover={})
        try:
            self.epub_cover_path.unlink(missing_ok=True)
        except OSError:
            pass  # held open elsewhere; without the meta entry it is no longer a cover

    def epub_cover_jpeg(self, draft: tuple[int, int] | None = None) -> bytes | None:
        """The cover cut to its framing, or None when the novel has none.

        Raises CoverError when a cover was chosen but its picture is missing or damaged.
        """
        from noveltrans.epub_cover import normalise_cover, render_cover

        if not self.has_epub_cover:
            return None
        framing = self.meta.epub_cover
        image = normalise_cover(self.epub_cover_path, draft)
        return render_cover(image, framing.get("focus"), framing.get("zoom"))

    def pin_slug(self, slug: str) -> None:
        """Record the stem this novel's files are named after, if it has none yet.

        Called by the workers just before the first render or merge writes anything. From
        that moment the novel's filenames are anchored: a later re-translation can change
        `translated_title` freely without moving `<stem>.mp4` out from under the upload
        record that names it. A no-op once set — only a rename repoints a pinned stem.
        """
        if self.meta.slug or not slug:
            return
        self.meta.slug = slug
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(slug=slug)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_video_image_path(self, path: str) -> None:
        """Persist this novel's chosen video background image into meta.json.

        Per-novel, not a single global default: without this, the video tab's image box
        just held whatever was last picked for ANY novel, so switching novels could carry
        the previous novel's background image straight into this one's render.
        """
        path = (path or "").strip()
        self.meta.video_image_path = path
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(video_image_path=path)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_video_settings(self, values: dict) -> None:
        """Merge `values` into this novel's video settings and persist them.

        A merge, not a replace: the Video tab saves one key as you change it, and a
        replace would wipe every other setting the novel had. Same per-novel reasoning
        as `save_video_image_path` — see `noveltrans.video_settings` for why some keys
        are inherited from the user's last-used value and some are deliberately not.
        """
        merged = {**self.meta.video_settings, **values}
        self.meta.video_settings = merged
        # Keep the standalone field in step: it predates video_settings and is still what
        # older builds (and `save_video_image_path`) read, so letting the two disagree
        # would resurrect the very bug this exists to fix.
        if "video_image_path" in merged:
            self.meta.video_image_path = str(merged["video_image_path"] or "")
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(video_settings=merged, video_image_path=self.meta.video_image_path)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_upload_playlist(self, name: str) -> None:
        """Persist this novel's chosen YouTube playlist into meta.json. Same reasoning as
        `save_video_image_path` — one novel's playlist choice must not leak into another's."""
        name = (name or "").strip()
        self.meta.upload_playlist = name
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(upload_playlist=name)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_upload_comment(self, enabled: bool, text: str) -> None:
        """Persist this novel's comment-under-video choice into meta.json (feature 111).
        Same per-novel reasoning as `save_upload_playlist`: one novel's comment must not
        end up under another novel's videos."""
        self.meta.upload_comment_enabled = bool(enabled)
        self.meta.upload_comment = text
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(upload_comment_enabled=bool(enabled), upload_comment=text)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_upload_monetize(self, enabled: bool) -> None:
        """Persist this novel's "turn monetization on" choice into meta.json (feature 117)."""
        self.meta.upload_monetize = bool(enabled)
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(upload_monetize=bool(enabled))
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_upload_visibility(self, key: str) -> None:
        """Persist this novel's chosen YouTube visibility ("private"/"unlisted"/"public"/
        "schedule") into meta.json — same per-novel reasoning as `save_video_image_path`,
        chosen explicitly by the user over the safer "always reset to Riêng tư" default."""
        key = (key or "").strip()
        self.meta.upload_visibility = key
        meta_path = self.path / META_FILE
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data.update(upload_visibility=key)
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def clear_translations(self, indices: list[int] | None = None) -> int:
        """Drop translations so chapters can be re-translated. Returns rows affected.

        `indices` narrows it to specific chapters; None means the whole novel, so the
        "Dịch lại toàn bộ" path is unchanged. The narrow form exists for repairs where
        only some chapters were translated from bad source text (feature 071) — the rest
        of the novel's translations, including any hand edits, must survive untouched.
        """
        sql = (
            "UPDATE chapters SET translated = '', translated_title = '', target_lang = '',"
            "  translator = '', translate_seconds = 0,"
            # the backup belongs to the translation being dropped; keeping it would
            # leave every chapter flagged as rewritten, with an undo that restores
            # text from a translation that no longer exists
            "  translated_raw = '', translated_title_raw = '', translated_fix_raw = '',"
            # a verdict about a translation that no longer exists is worse than no verdict:
            # it would keep the chapter red, and the result view would offer to re-translate
            # a chapter that is already back in the queue
            "  qc_status = '', qc_code = '', qc_reason = '', qc_text_hash = '',"
            "  qc_attempts = 0, qc_address_hash = '',"
            "  status = CASE WHEN content = '' THEN ? ELSE ? END, updated_at = ?"
        )
        params: tuple = (STATUS_PENDING, STATUS_DOWNLOADED, _now())
        if indices is not None:
            if not indices:
                return 0
            sql += f" WHERE idx IN ({','.join('?' * len(indices))})"
            params += tuple(indices)
        with self._db:
            return self._db.execute(sql, params).rowcount

    def reset_errors(self) -> None:
        """Put errored chapters back into the queue (status derived from data)."""
        with self._db:
            self._db.execute(
                "UPDATE chapters SET"
                "  status = CASE WHEN content = '' THEN ? ELSE ? END,"
                "  error = '', updated_at = ?"
                " WHERE status = ?",
                (STATUS_PENDING, STATUS_DOWNLOADED, _now(), STATUS_ERROR),
            )
