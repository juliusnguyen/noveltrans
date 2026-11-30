"""The per-novel character-name list: what each Chinese name is written as in Vietnamese.

Stored as `names.json` at the project root, beside `meta.json`, and read back into the
translate run so the same character is spelled the same way in every chapter.

**Why a sidecar and not `meta.json`.** A novel has hundreds of names, while `meta.json` is
read whole on every `NovelProject.open` and rewritten whole by nine different `save_*`
methods — a glossary in there would be re-serialised every time the user saves a YouTube tag
list. It is also read from a worker thread and written from the GUI thread, which is exactly
the split `video_windows.py` already handles this way. And being a plain file at the project
root it is backed up by `onedrive_upload` for free (its `_is_excluded` already drops `*.tmp`,
so the atomic write below never pushes a partial file).

**The merge rule, which is the whole point of the file:**

    A detection never changes `reading` on an entry the user edited, and never removes
    an entry.

(Feature 118 refined the second half: an UNEDITED auto entry the detector no longer finds is
kept but switched off — it was the detector's claim, and the detector has withdrawn it.
Feature 119's 方/萬/万 fix reaches stored lists through the same path.)

Without that, re-scanning a novel would silently undo the user's own corrections — destroying
the one thing this file exists to provide. `auto` records what the detector last produced so
an *unedited* entry can still follow a future improvement to the Hán-Việt table, while an
edited one is pinned. A hand-typed entry survives a detection that cannot see it at all,
which is the escape hatch for names the detector misses (it needs 5+ occurrences, a surname
from a fixed list, and a reading for every character).

Neither `meta.json` re-scans (`refresh_meta`) nor TOC re-scans (`replace_toc`) touch this
file: re-scraping a landing page says nothing about character names. The stored `count` does
go stale as new chapters arrive, so it is presented as "as of the last detection".

Pure: no Qt, no sqlite, no network.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

_FILE_NAME = "names.json"
_VERSION = 1

ORIGIN_AUTO = "auto"
ORIGIN_MANUAL = "manual"

# Feature 121: the list also holds places, sects and items (羽神宗, 凝魂丹). Old files are
# all people. QC, the address table and the foreign-share signal look at people only.
KIND_PERSON = "person"
KIND_PLACE = "place"
KIND_ORG = "org"
KIND_ITEM = "item"
KINDS = (KIND_PERSON, KIND_PLACE, KIND_ORG, KIND_ITEM)

# Anything in these blocks is a Han character. Used to reject a substitution that would put
# Chinese back into the text, or take an empty replacement that would DELETE the name.
_CJK_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x2A6DF))


def _has_cjk(text: str) -> bool:
    return any(any(lo <= ord(c) <= hi for lo, hi in _CJK_RANGES) for c in text)


@dataclass(frozen=True)
class NameEntry:
    """One character name and how this novel writes it."""

    source: str  # the Chinese string — the key
    reading: str  # what actually gets substituted into the text
    auto: str = ""  # what the detector last produced; "" when it could not convert
    edited: bool = False  # the user changed `reading` away from `auto`
    enabled: bool = True  # off = a false positive, kept so a re-detect cannot revive it
    count: int = 0  # occurrences as of the last detection
    origin: str = ORIGIN_AUTO  # "manual" entries survive a detection that misses them
    latin: str = ""  # feature 120: proposed Latin spelling of a transliterated name (Avery)
    kind: str = KIND_PERSON  # feature 121: person / place / org / item
    ai: str = ""  # feature 121: the AI's rendering of a non-person term (Vô Tướng Thần Tông)

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "reading": self.reading,
            "auto": self.auto,
            "edited": self.edited,
            "enabled": self.enabled,
            "count": self.count,
            "origin": self.origin,
            "latin": self.latin,
            "kind": self.kind,
            "ai": self.ai,
        }


def names_path(project_path: Path) -> Path:
    """`names.json`, at the project root."""
    return Path(project_path) / _FILE_NAME


def read_names(project_path: Path) -> list[NameEntry]:
    """Every stored name, or `[]` when the file is missing, empty or unreadable.

    Tolerant by design, like `read_manual_windows`: a hand-edited or truncated file must
    degrade to "no names yet" rather than failing a translate run.
    """
    try:
        raw = names_path(project_path).read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    rows = data.get("names")
    if not isinstance(rows, list):
        return []

    entries: list[NameEntry] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        source = str(row.get("source") or "").strip()
        if not source or source in seen:
            continue
        seen.add(source)
        try:
            count = int(row.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        entries.append(
            NameEntry(
                source=source,
                reading=str(row.get("reading") or "").strip(),
                auto=str(row.get("auto") or "").strip(),
                edited=bool(row.get("edited")),
                enabled=bool(row.get("enabled", True)),
                count=count,
                origin=ORIGIN_MANUAL if row.get("origin") == ORIGIN_MANUAL else ORIGIN_AUTO,
                latin=str(row.get("latin") or "").strip(),
                kind=row.get("kind") if row.get("kind") in KINDS else KIND_PERSON,
                ai=str(row.get("ai") or "").strip(),
            )
        )
    return entries


def _read_header(project_path: Path) -> dict:
    try:
        data = json.loads(names_path(project_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def stored_latin_mode(project_path: Path) -> bool:
    """Feature 120: whether this novel writes transliterated Western names in Latin.

    ON unless the user turned it off. It only ever changes names that look like
    transliterations (艾芙瑞), which measured as none at all in the Chinese-setting novels, so
    the default costs those novels nothing.
    """
    return bool(_read_header(project_path).get("latin_foreign", True))


def stored_content_chapters(project_path: Path) -> int | None:
    """How many chapters had text at the last detection; None when never recorded.

    The translate run re-detects when more chapters have text than this, so a character who
    first appears in a newly downloaded batch still joins the list (feature 120).
    """
    value = _read_header(project_path).get("content_chapters")
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def stored_terms_asked(project_path: Path) -> list[str]:
    """Terms the translate run already asked the AI about (feature 121) — not asked again."""
    value = _read_header(project_path).get("terms_asked")
    return [str(v) for v in value] if isinstance(value, list) else []


def stored_latin_asked(project_path: Path) -> list[str]:
    """Names the translate run already asked the AI to spell in Latin — not asked again."""
    value = _read_header(project_path).get("latin_asked")
    return [str(v) for v in value] if isinstance(value, list) else []


def stored_detector_version(project_path: Path) -> int:
    """The `DETECTOR_VERSION` the stored list was last detected with; 0 when unknown.

    Every file written before feature 118 has no `"detector"` field and so reads as 0, which
    is what makes the translate run re-detect it once with the improved detector.
    """
    try:
        return int(_read_header(project_path).get("detector") or 0)
    except (TypeError, ValueError):
        return 0


def write_names(
    project_path: Path,
    entries: list[NameEntry],
    *,
    chapters_scanned: int = 0,
    detector_version: int | None = None,
    latin_mode: bool | None = None,
    content_chapters: int | None = None,
    latin_asked: list[str] | None = None,
    terms_asked: list[str] | None = None,
) -> None:
    """Overwrite the name list (atomic temp-file + replace).

    `detector_version` is passed only by a path that has just run detection; `None` keeps
    whatever the file already records, so saving hand edits does not mark an old list as
    re-detected.
    """
    if detector_version is None:
        detector_version = stored_detector_version(project_path)
    if latin_mode is None:
        latin_mode = stored_latin_mode(project_path)
    if content_chapters is None:
        content_chapters = stored_content_chapters(project_path)
    if latin_asked is None:
        latin_asked = stored_latin_asked(project_path)
    if terms_asked is None:
        terms_asked = stored_terms_asked(project_path)
    path = names_path(project_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "version": _VERSION,
        "detector": detector_version,
        "latin_foreign": bool(latin_mode),
        "content_chapters": content_chapters,
        "latin_asked": sorted(set(latin_asked)),
        "terms_asked": sorted(set(terms_asked)),
        "detected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "chapters_scanned": chapters_scanned,
        "names": [e.as_dict() for e in entries],
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def machine_reading(entry: NameEntry, latin_mode: bool) -> str:
    """What the machine proposes for this entry — the one definition, used by merge and dialog.

    In Latin mode a transliterated name with a Latin spelling proposes that (Avery); every
    other name proposes its Hán-Việt reading, exactly as without the mode.
    """
    from noveltrans.translators.foreign_names import looks_transliterated

    if entry.kind != KIND_PERSON:
        return entry.ai or entry.auto  # feature 121: the AI's correction, else Hán-Việt
    if latin_mode and entry.latin and looks_transliterated(entry.source):
        return entry.latin
    return entry.auto


def rederive(entries: list[NameEntry], latin_mode: bool) -> list[NameEntry]:
    """Re-point every UNEDITED entry at the machine's proposal for `latin_mode`.

    Used when the Latin option is toggled and when Latin spellings arrive. An edited entry is
    the user's decision and is never touched.
    """
    return [
        e if e.edited else replace(e, reading=machine_reading(e, latin_mode) or e.reading)
        for e in entries
    ]


def latin_candidates(entries: list[NameEntry], skip: set[str] | frozenset = frozenset()) -> list[NameEntry]:
    """Entries that still need a Latin spelling, most frequent first.

    Enabled, not edited by hand, a transliteration, no Latin yet, and not in `skip`.
    """
    from noveltrans.translators.foreign_names import looks_transliterated

    return sorted(
        (
            e for e in entries
            if e.enabled and not e.edited and not e.latin and e.source not in skip
            and looks_transliterated(e.source)
        ),
        key=lambda e: -e.count,
    )


def person_entries(entries: list[NameEntry]) -> list[NameEntry]:
    return [e for e in entries if e.kind == KIND_PERSON]


def person_readings(entries: list[NameEntry]) -> dict[str, str]:
    """`applied_glossary` restricted to people — for QC's name profile and the address table.

    Measured on one xianxia novel: feeding sect names to the QC name profile took its false
    "name spelt differently" flags from 4 to 12 chapters of 520 ("vân thần tông (thường viết
    vũ thần tông)") and would have offered to rewrite one sect into another.
    """
    return applied_glossary(person_entries(entries))


def term_candidates(
    entries: list[NameEntry], skip: set[str] | frozenset = frozenset()
) -> list[NameEntry]:
    """Auto-detected, unedited non-person terms the AI has not rendered yet, most frequent first."""
    return sorted(
        (
            e for e in entries
            if e.kind != KIND_PERSON and not e.edited and e.origin == ORIGIN_AUTO
            and not e.ai and e.source not in skip and (e.enabled or not e.reading)
        ),
        key=lambda e: -e.count,
    )


def set_terms(
    entries: list[NameEntry], renderings: dict[str, str], rejected: set[str]
) -> list[NameEntry]:
    """Apply an AI reply for terms: fill `ai`, switch on what now has a reading, off what the AI
    says is not a proper noun. Edited entries keep their reading; only terms are touched."""
    out: list[NameEntry] = []
    for e in entries:
        if e.kind == KIND_PERSON:
            out.append(e)
        elif e.edited:
            out.append(replace(e, ai=renderings.get(e.source, e.ai)))  # shown, not applied
        elif e.source in renderings:
            ai = renderings[e.source]
            out.append(replace(e, ai=ai, reading=ai, enabled=e.enabled or not e.reading))
        elif e.source in rejected and e.origin == ORIGIN_AUTO:
            out.append(replace(e, enabled=False))
        else:
            out.append(e)
    return out


def set_latin(
    entries: list[NameEntry], proposals: dict[str, str], latin_mode: bool
) -> list[NameEntry]:
    """Store proposed Latin spellings and re-derive the unedited readings."""
    filled = [
        replace(e, latin=proposals[e.source]) if e.source in proposals else e for e in entries
    ]
    return rederive(filled, latin_mode)


def merge_detected(
    stored: list[NameEntry],
    detected: list[tuple[str, str, int]],
    *,
    latin_mode: bool = False,
    kinds: dict[str, str] | None = None,
) -> list[NameEntry]:
    """Fold a fresh detection into the stored list, keeping every user decision.

    **A detection never changes `reading` on an edited entry, and never removes an entry.**

    * in both — refresh `count` and `auto`; take the new reading ONLY if the user has not
      edited this one, so an untouched entry still tracks a better table later;
    * detected only — append it, disabled when there is no reading to substitute;
    * stored only — keep it with `count = 0`. This is what protects a hand-typed name the
      detector cannot see. An unedited AUTO entry is also switched off (feature 118): the
      detector put it there and now rejects it — e.g. 于一 from 集…于一身, which was being
      substituted as "Vu Nhất". It is kept, not removed, so the user can tick it back on.
      Trade-off: an auto entry the user deliberately left on without editing is turned off
      if a later detector stops finding it; a novel's text only grows, so this is rare.
      NOT withdrawn when a detected name extends it or is a prefix of it: that is the same
      person's name changing length as chapters arrive (顧墨染 stored, 顧墨 now detected),
      and switching the longer one off would let the shorter one cut it — "Cố Mặc染".
    """
    found = {source: (reading, count) for source, reading, count in detected}
    merged: list[NameEntry] = []

    for entry in stored:
        hit = found.pop(entry.source, None)
        if hit is None:
            withdrawn = (
                entry.origin == ORIGIN_AUTO
                and not entry.edited
                and not _overlaps_a_detected_name(entry.source, detected)
            )
            merged.append(
                replace(entry, count=0, enabled=False if withdrawn else entry.enabled)
            )
            continue
        auto, count = hit
        reading = (
            entry.reading
            if entry.edited
            else (machine_reading(replace(entry, auto=auto), latin_mode) or entry.reading)
        )
        merged.append(replace(entry, reading=reading, auto=auto, count=count))

    for source, reading, count in detected:
        if source not in found:
            continue  # already merged above
        merged.append(
            NameEntry(
                source=source,
                reading=reading,
                auto=reading,
                edited=False,
                enabled=bool(reading),  # nothing to substitute → off until filled in
                count=count,
                origin=ORIGIN_AUTO,
                # A stored entry keeps the kind it has (the user may have relabelled it).
                kind=(kinds or {}).get(source, KIND_PERSON),
            )
        )
    return merged


def _overlaps_a_detected_name(source: str, detected: list[tuple[str, str, int]]) -> bool:
    return any(d.startswith(source) or source.startswith(d) for d, _r, _c in detected)


def applied_glossary(entries: list[NameEntry]) -> dict[str, str]:
    """`{chinese: vietnamese}` for the entries a translate run should actually substitute.

    The last two guards matter because `apply_glossary` is a blind `str.replace`: an empty
    reading would DELETE every occurrence of the name from the source, and a reading that
    still contains Han characters would both defeat the point and confuse the translator's
    leftover-CJK retry scoring.
    """
    return {
        e.source: e.reading
        for e in entries
        if e.enabled and e.reading and _has_cjk(e.source) and not _has_cjk(e.reading)
    }


def confirmed_glossary(entries: list[NameEntry]) -> dict[str, str]:
    """`{chinese: vietnamese}` for only the names the USER has vouched for.

    A strict subset of `applied_glossary`, and it exists for one caller: translation QC,
    which uses it to check that a chapter spells a character the way the rest of the novel
    does. Substituting a wrong entry costs a cosmetic error; *failing a chapter* over one
    costs a re-translation, so QC is held to a higher standard of evidence than the
    substitution is.

    "Vouched for" means the reading was edited by hand, or the entry was added by hand. The
    auto-detected ones are deliberately excluded: detection is a heuristic with known false
    positives — measured over a real library, checking against every auto entry flagged 38%
    to 94% of chapters per novel, because a "name" like 武者 ("martial artist") or 尹府
    ("the Yin residence") can never appear in a translation and so fails every chapter that
    mentions it. Restricting the check to reviewed entries takes that to zero, and makes
    reviewing the name list buy the user something concrete.
    """
    return {
        e.source: e.reading
        for e in entries
        if e.enabled and e.reading and (e.edited or e.origin == ORIGIN_MANUAL)
        and _has_cjk(e.source) and not _has_cjk(e.reading)
    }


def _detect(corpus: str, latin_mode: bool) -> tuple[list[tuple[str, str, int]], dict[str, str]]:
    """People and (feature 121) Tier A place/sect/item terms, with each detected term's kind.

    In a western-set novel a term's Hán-Việt reading is the wrong proposal (it would be
    translated, not read), so terms arrive with no reading — added switched off until the AI
    pass, or the user, gives them one.
    """
    from noveltrans.translators.foreign_names import SUGGEST_SHARE, foreign_share
    from noveltrans.translators.names import detect_names
    from noveltrans.translators.terms import extract_terms, term_kind, term_reading

    persons = detect_names(corpus, foreign=latin_mode)
    western = foreign_share({n: c for n, _r, c in persons}) >= SUGGEST_SHARE
    terms = extract_terms(corpus, [n for n, _r, _c in persons])
    known = {n for n, _r, _c in persons}
    extra = [
        (t, "" if western else term_reading(t), c)
        for t, c in sorted(terms.items(), key=lambda kv: (-kv[1], kv[0]))
        if t not in known
    ]
    return persons + extra, {t: term_kind(t) for t, _r, _c in extra}


def build_from_project(project, *, latin_mode: bool = False) -> list[NameEntry]:
    """Detect names across the whole novel and wrap them as fresh entries.

    Uses the same corpus join the translate run has always used — titles and bodies of every
    chapter that has content.
    """
    detected, kinds = _detect(_project_corpus(project), latin_mode)
    return merge_detected([], detected, latin_mode=latin_mode, kinds=kinds)


def redetect_project(
    project, stored: list[NameEntry], *, latin_mode: bool = False
) -> list[NameEntry]:
    """Re-run detection over the whole novel and fold it into `stored` (see `merge_detected`)."""
    detected, kinds = _detect(_project_corpus(project), latin_mode)
    return merge_detected(stored, detected, latin_mode=latin_mode, kinds=kinds)


def _project_corpus(project) -> str:
    chapters = [c for c in project.chapters() if c.content]
    return "\n".join(c.title + "\n" + c.content for c in chapters)
