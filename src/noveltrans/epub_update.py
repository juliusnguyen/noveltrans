"""Work out which chapters of a re-read EPUB are new to a novel. No Qt, no storage.

The new file is compared with a *record* of what the EPUB held before, not with the
chapter rows: those can be renamed, edited, find-replaced or deleted, and every one of
those would otherwise come back disguised as a new chapter. The record also keeps the
entries the user unticked, so a cover page is not offered again on every reload.

Novels imported before the record existed fall back to their chapter rows, with fewer
entries ticked, because a deleted chapter leaves no trace there.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # storage imports this module; keep the EPUB parser out of its way
    from noveltrans.epub_import import EpubBook, EpubChapter

STATE_IMPORTED = "imported"
STATE_SKIPPED = "skipped"  # seen, and not made into a chapter
STATE_GONE = "gone"  # was in an earlier version of the file, absent from the latest

KIND_NEW = "new"
KIND_UNSURE = "unsure"  # may be an old chapter whose title AND text both changed
KIND_SKIPPED = "skipped"
KIND_CHANGED = "changed"
KIND_KNOWN = "known"

NOTE_MIDDLE = "nằm giữa truyện — nếu thêm sẽ vào cuối"
NOTE_UNSURE = "có thể là chương cũ đã đổi cả tên lẫn nội dung"
NOTE_LEGACY = "có thể trước đây đã xoá hoặc bỏ chọn"
NOTE_SAME_TEXT = "trùng nội dung với chương đã có"
NOTE_SAME_TITLE = "trùng tên với chương đã có"
NOTE_SKIPPED = "trước đây không thêm"
NOTE_CHANGED = "nội dung khác bản trong app — giữ nguyên bản cũ"

_SAME_BOOK_RATIO = 0.5


def _squash(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def title_key(title: str) -> str:
    return _squash(title).casefold()


def text_hash(text: str) -> str:
    """Fingerprint that ignores spacing; "" for no text, which never matches anything."""
    squashed = _squash(text)
    return hashlib.sha256(squashed.encode("utf-8")).hexdigest() if squashed else ""


@dataclass(frozen=True)
class EpubEntry:
    title_key: str
    text_hash: str
    state: str = STATE_IMPORTED
    # Only for an entry rebuilt from a renamed chapter: its name before the rename.
    alt_title_key: str = ""

    @property
    def title_keys(self) -> set[str]:
        return {key for key in (self.title_key, self.alt_title_key) if key}


@dataclass(frozen=True)
class EpubRecord:
    """What a novel knows about its EPUB."""

    entries: tuple[EpubEntry, ...]
    legacy: bool  # entries were rebuilt from the chapter rows, not recorded
    file_hashes: frozenset[str]  # 32-char prefixes, as in `models.epub_url`
    path: str  # the file last read, "" when never recorded
    book_titles: frozenset[str]  # title keys
    rows: tuple[tuple[int, str, str], ...]  # (idx, title key, text hash) of every chapter

    def knows_file(self, file_hash: str) -> bool:
        return file_hash[:32] in self.file_hashes


@dataclass
class UpdateItem:
    chapter: EpubChapter
    kind: str
    note: str = ""
    checked: bool = False
    match: int | None = None  # position in the record's entries

    @property
    def addable(self) -> bool:
        return self.kind in (KIND_NEW, KIND_UNSURE, KIND_SKIPPED)


@dataclass
class UpdatePlan:
    record: EpubRecord
    items: list[UpdateItem] = field(default_factory=list)  # one per EPUB chapter, in order
    same_book: bool = True

    def count(self, *kinds: str) -> int:
        return sum(item.kind in kinds for item in self.items)

    def entries(self, chosen: Collection[int]) -> list[EpubEntry]:
        """The record to store once the items at positions `chosen` have been added."""
        result = []
        matched = set()
        for position, item in enumerate(self.items):
            state = STATE_SKIPPED
            if item.match is not None:
                matched.add(item.match)
                if self.record.entries[item.match].state != STATE_SKIPPED:
                    state = STATE_IMPORTED
            if position in chosen:
                state = STATE_IMPORTED
            result.append(entry_for(item.chapter, state))
        for ord_, entry in enumerate(self.record.entries):
            if ord_ not in matched:
                result.append(EpubEntry(entry.title_key, entry.text_hash, STATE_GONE))
        return result


def entry_for(chapter: EpubChapter, state: str) -> EpubEntry:
    return EpubEntry(title_key(chapter.title), text_hash(chapter.text), state)


def import_entries(book: EpubBook, chosen: Collection[int]) -> list[EpubEntry]:
    """The record of a first import, where the chapters at `chosen` were ticked."""
    return [
        entry_for(chapter, STATE_IMPORTED if position in chosen else STATE_SKIPPED)
        for position, chapter in enumerate(book.chapters)
    ]


def similarity(record: EpubRecord, book: EpubBook) -> float:
    """0-1: how surely `book` is a version of the recorded novel; 0 = another book.

    Chapter titles alone never count — every book has a "Chương 1" — so they need the
    book's own title to agree as well.
    """
    old = [entry for entry in record.entries if entry.state != STATE_SKIPPED]
    new = [chapter for chapter in book.chapters if chapter.selected]
    texts = _overlap({e.text_hash for e in old}, {text_hash(c.text) for c in new})
    if texts >= _SAME_BOOK_RATIO:
        return texts
    if title_key(book.title) in record.book_titles:
        titles = _overlap(
            {key for e in old for key in e.title_keys}, {title_key(c.title) for c in new}
        )
        if titles >= _SAME_BOOK_RATIO:
            return titles
    return 0.0


def _overlap(a: set[str], b: set[str]) -> float:
    a, b = a - {""}, b - {""}
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def plan_update(record: EpubRecord, book: EpubBook) -> UpdatePlan:
    entries = record.entries
    keys = [entry_for(chapter, "") for chapter in book.chapters]
    match = _match(entries, keys)
    # The original file read again: whatever a legacy novel lacks was left out on purpose.
    nothing_new = record.legacy and record.knows_file(book.file_hash)
    last_known = max(
        (p for p, old in match.items() if entries[old].state != STATE_SKIPPED), default=-1
    )
    row_texts = {row[2] for row in record.rows} - {""}
    recorded_titles = {key for entry in entries for key in entry.title_keys}
    # Titles the EPUB never had: chapters the user added by hand.
    own_titles = {row[1] for row in record.rows} - recorded_titles
    suspects = _suspects(entries, match, len(keys))

    plan = UpdatePlan(record, same_book=similarity(record, book) > 0)
    for position, chapter in enumerate(book.chapters):
        key, old = keys[position], match.get(position)
        item = UpdateItem(chapter, KIND_NEW, match=old)
        if old is not None:
            entry = entries[old]
            if entry.state == STATE_SKIPPED:
                item.kind, item.note = KIND_SKIPPED, chapter.note or NOTE_SKIPPED
            elif key.text_hash and key.text_hash != entry.text_hash:
                item.kind, item.note = KIND_CHANGED, NOTE_CHANGED
            else:
                item.kind = KIND_KNOWN
        elif not chapter.selected or nothing_new:
            item.kind, item.note = KIND_SKIPPED, chapter.note or NOTE_SKIPPED
        elif position in suspects:
            item.kind, item.note = KIND_UNSURE, NOTE_UNSURE
        elif position < last_known and record.legacy:
            item.kind, item.note = KIND_UNSURE, NOTE_LEGACY
        elif key.text_hash in row_texts:
            item.note = NOTE_SAME_TEXT
        elif key.title_key in own_titles:
            item.note = NOTE_SAME_TITLE
        elif position < last_known:
            item.note = NOTE_MIDDLE
        else:
            item.checked = plan.same_book
        plan.items.append(item)
    return plan


def _match(entries: tuple[EpubEntry, ...], keys: list[EpubEntry]) -> dict[int, int]:
    """{position in the new file: position in the record}; each entry is used once."""
    match: dict[int, int] = {}
    free = dict.fromkeys(range(len(entries)))

    def pair(tokens_of_old, token_of_new) -> None:
        waiting: dict = {}
        for old in free:
            for token in tokens_of_old(entries[old]):
                waiting.setdefault(token, []).append(old)
        for position, key in enumerate(keys):
            if position in match or not key.text_hash:
                continue
            old = next((o for o in waiting.get(token_of_new(key), ()) if o in free), None)
            if old is not None:
                match[position] = old
                del free[old]

    # Text first: it survives a retitling, and tells apart the "第1章" of each volume.
    pair(lambda e: {(t, e.text_hash) for t in e.title_keys}, lambda k: (k.title_key, k.text_hash))
    pair(lambda e: {e.text_hash}, lambda k: k.text_hash)

    # Then a title, only where it can mean just one chapter on either side.
    old_titles = Counter(key for old in free for key in entries[old].title_keys)
    new_titles = Counter(key.title_key for p, key in enumerate(keys) if p not in match)
    by_title = {key: old for old in free for key in entries[old].title_keys}
    for position, key in enumerate(keys):
        title = key.title_key
        if position in match or not title or old_titles[title] != 1 or new_titles[title] != 1:
            continue
        old = by_title[title]
        if old not in free:
            continue
        # A placeholder page that has since been written is a new chapter.
        if entries[old].state == STATE_SKIPPED and not entries[old].text_hash and key.text_hash:
            continue
        match[position] = old
        del free[old]
    return match


def _suspects(entries: tuple[EpubEntry, ...], match: dict[int, int], count: int) -> set[int]:
    """Unmatched positions sharing a gap with an imported entry that vanished.

    Between the same two neighbours, one chapter left and another appeared: that may be
    one chapter rewritten under a new name, so it must not be called new outright.
    """
    used = set(match.values())
    lost = [
        ord_ for ord_, entry in enumerate(entries)
        if ord_ not in used and entry.state == STATE_IMPORTED
    ]
    if not lost:
        return set()
    following = [len(entries)] * count
    upcoming = len(entries)
    for position in range(count - 1, -1, -1):
        upcoming = match.get(position, upcoming)
        following[position] = upcoming
    suspects = set()
    previous = -1
    for position in range(count):
        if position in match:
            previous = match[position]
        elif any(previous < ord_ < following[position] for ord_ in lost):
            suspects.add(position)
    return suspects
