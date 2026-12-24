"""Pure find-and-replace over chapter text — no Qt, no sqlite.

Powers the Dịch tab's "Tìm & thay thế" dialog. Kept GUI-free and I/O-free so the
count/replace logic is fully unit-tested on plain `Chapter` objects; the dialog does
the previewing and the storage layer does the writing.

Literal (non-regex) substring replace with an optional case-sensitivity flag. Two
passes share one code path: `scan` previews per-chapter match counts, and the dialog
applies the pre-computed new values so what the user saw is exactly what gets written.

`MatchWalk` is the other way through the same matches: one at a time, deciding replace or
skip at each. It re-reads the text before every action, so it tolerates hand edits made
between two decisions.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from noveltrans.models import Chapter

# Field ids — these are BOTH Chapter attribute names AND chapters-table column names
# (they coincide for these four), so the same string works for reading here and for
# the storage UPDATE.
FIELD_TITLE = "title"  # original source title — reverts on a TOC re-scan
FIELD_CONTENT = "content"  # original body
FIELD_TRANSLATED = "translated"  # translated body
FIELD_TRANSLATED_TITLE = "translated_title"

ALL_FIELDS = (FIELD_TITLE, FIELD_CONTENT, FIELD_TRANSLATED, FIELD_TRANSLATED_TITLE)


# The order the panes show them in, which is the order a walk visits them.
_READING_ORDER = (FIELD_TRANSLATED_TITLE, FIELD_TRANSLATED, FIELD_TITLE, FIELD_CONTENT)


@dataclass(frozen=True)
class FieldChange:
    """One field of one chapter, before and after — only built when count > 0."""

    field: str
    old: str
    new: str
    count: int


@dataclass(frozen=True)
class ChapterMatch:
    """A chapter with at least one match across the selected fields."""

    index: int
    label: str  # for the breakdown list, e.g. "Chương 12 — <title>"
    count: int  # total across all changed fields
    changes: list[FieldChange]


def _pattern(search: str, case_sensitive: bool) -> re.Pattern[str]:
    return re.compile(re.escape(search), 0 if case_sensitive else re.IGNORECASE)


def apply_to_text(
    text: str, search: str, replacement: str, case_sensitive: bool
) -> tuple[str, int]:
    """Replace every literal occurrence of `search`. Returns (new_text, count).

    An empty `search` is a no-op — there is no such thing as replacing "nothing".
    """
    if not search:
        return text, 0
    # A function replacer inserts `replacement` verbatim: a bare string would let
    # backslash escapes / \g<...> in the replacement be read as group references.
    return _pattern(search, case_sensitive).subn(lambda _m: replacement, text)


def scan(
    chapters: Iterable[Chapter],
    search: str,
    replacement: str,
    fields: Sequence[str],
    *,
    case_sensitive: bool,
) -> list[ChapterMatch]:
    """Preview pass: per-chapter matches across `fields`, in index order.

    Returns only chapters with at least one match. Each `FieldChange` already carries
    the computed `new` value, so the caller applies without re-searching.
    """
    if not search or not fields:
        return []

    matches: list[ChapterMatch] = []
    for chapter in chapters:
        changes: list[FieldChange] = []
        for field in fields:
            old = getattr(chapter, field, "") or ""
            new, count = apply_to_text(old, search, replacement, case_sensitive)
            if count:
                changes.append(FieldChange(field=field, old=old, new=new, count=count))
        if changes:
            total = sum(c.count for c in changes)
            label = f"Chương {chapter.index + 1} — {chapter.title}".rstrip(" —")
            matches.append(
                ChapterMatch(index=chapter.index, label=label, count=total, changes=changes)
            )
    return matches


def total_matches(matches: list[ChapterMatch]) -> int:
    return sum(m.count for m in matches)


def chapter_count(matches: list[ChapterMatch]) -> int:
    return len(matches)


# -- one match at a time ---------------------------------------------------------


def find_next(
    text: str, search: str, start: int, *, case_sensitive: bool
) -> tuple[int, int] | None:
    """The (start, end) of the first match at or after `start`, or None."""
    if not search:
        return None
    found = _pattern(search, case_sensitive).search(text, start)
    return found.span() if found else None


def rebase(old: str, new: str, start: int, end: int) -> tuple[int, bool]:
    """Where the span `old[start:end]` sits in `new`, and whether it survived intact.

    Everything between the common prefix and the common suffix counts as edited. A span
    outside that region just shifts; one touching it is reported as not intact, with the
    position to resume searching from. Two edits either side of the span read as one big
    edit across it — the caller then asks again rather than writing over unseen text.
    """
    shortest = min(len(old), len(new))
    prefix = 0
    while prefix < shortest and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < shortest - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    if end <= prefix:
        return start, True
    if start >= len(old) - suffix:
        return start + len(new) - len(old), True
    return min(prefix, start), False


@dataclass(frozen=True)
class Hit:
    """One match, located in the field text it was found in."""

    index: int
    field: str
    start: int
    end: int
    text: str  # the whole field as last read


@dataclass(frozen=True)
class _Decision:
    target: int  # position in MatchWalk._targets
    start: int
    original: str  # the matched text, in its original case
    text_after: str  # the whole field once the decision was carried out
    replaced: bool


class MatchWalk:
    """Visit matches in reading order; replace or skip each, with real undo.

    Writes happen immediately, through `write`. Searching resumes after the inserted
    text, so a replacement that contains the search text is never found again.
    """

    def __init__(
        self,
        matches: list[ChapterMatch],
        search: str,
        replacement: str,
        *,
        case_sensitive: bool,
        read: Callable[[int, str], str | None],  # None = the chapter is gone
        write: Callable[[int, str, str], None],
    ):
        self._search = search
        self._replacement = replacement
        self._case_sensitive = case_sensitive
        self._read = read
        self._write = write
        self._targets: list[tuple[int, str]] = []
        for match in matches:
            matched = {change.field for change in match.changes}
            self._targets += [(match.index, f) for f in _READING_ORDER if f in matched]
        self._target = 0
        self._history: list[_Decision] = []
        self.current: Hit | None = None
        self.replaced = 0
        self.skipped = 0
        self._seek(0, 0)

    @property
    def can_go_back(self) -> bool:
        return bool(self._history)

    def sync(self) -> bool:
        """Re-read the current match's field. False if the match itself was edited.

        In that case `current` has already moved to the next match from there.
        """
        hit = self.current
        if hit is None:
            return False
        text = self._read(hit.index, hit.field)
        if text is None:
            self._seek(self._target + 1, 0)
            return False
        if text == hit.text:
            return True
        start, intact = rebase(hit.text, text, hit.start, hit.end)
        if not intact:
            self._seek(self._target, start)
            return False
        self.current = Hit(hit.index, hit.field, start, start + hit.end - hit.start, text)
        return True

    def replace(self) -> bool:
        """Replace the current match and move on. False = it was edited; nothing written."""
        if not self.sync():
            return False
        hit = self.current
        text = hit.text[: hit.start] + self._replacement + hit.text[hit.end :]
        self._write(hit.index, hit.field, text)
        self._remember(hit, text, replaced=True)
        self.replaced += 1
        self._seek(self._target, hit.start + len(self._replacement))
        return True

    def skip(self) -> bool:
        """Leave the current match and move on. False = it was edited; not counted."""
        if not self.sync():
            return False
        hit = self.current
        self._remember(hit, hit.text, replaced=False)
        self.skipped += 1
        self._seek(self._target, hit.end)
        return True

    def back(self) -> bool:
        """Return to the previous decision, undoing it if it was a replacement.

        False = moved back, but the replaced text has been edited (or its chapter
        deleted) since, so it was left as it is.
        """
        if not self._history:
            return False
        last = self._history.pop()
        index, field = self._targets[last.target]
        length = len(self._replacement if last.replaced else last.original)
        text = self._read(index, field)
        start, intact = 0, False
        if text is not None:
            start, intact = rebase(last.text_after, text, last.start, last.start + length)
        if not last.replaced:
            self.skipped -= 1
        elif intact:
            self._write(index, field, text[:start] + last.original + text[start + length :])
            self.replaced -= 1
        self._seek(last.target, start)
        return intact or not last.replaced

    def _remember(self, hit: Hit, text_after: str, *, replaced: bool) -> None:
        original = hit.text[hit.start : hit.end]
        self._history.append(_Decision(self._target, hit.start, original, text_after, replaced))

    def _seek(self, target: int, start: int) -> None:
        """Make the first match at or after (target, start) current, or None at the end."""
        self.current = None
        self._target = target
        while self._target < len(self._targets):
            index, field = self._targets[self._target]
            text = self._read(index, field)
            if text is not None:
                span = find_next(text, self._search, start, case_sensitive=self._case_sensitive)
                if span is not None:
                    self.current = Hit(index, field, *span, text)
                    return
            self._target += 1
            start = 0
