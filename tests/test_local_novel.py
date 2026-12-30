"""Novels the user writes themselves — identity, chapter add/delete, status."""

from __future__ import annotations

import pytest

from noveltrans.epub_import import EpubBook, EpubChapter
from noveltrans.epub_update import import_entries, plan_update
from noveltrans.errors import StaleEpubUpdateError
from noveltrans.models import (
    STATUS_DOWNLOADED,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_TRANSLATED,
    NovelMeta,
    epub_url,
    new_local_url,
)
from noveltrans.scrapers import HttpClient, adapter_for_url
from noveltrans.storage import Library, NovelProject
from noveltrans.tts.merge import plan_merge_windows


def _local_meta(title: str = "Truyện của tôi") -> NovelMeta:
    return NovelMeta(url="", site="", title=title, source_lang="vi")


# ------------------------------------------------------------------- identity


def test_two_local_novels_with_the_same_title_get_different_folders(library_dir):
    # The whole reason the URL is a uuid rather than "": the project folder hashes
    # meta.url, so a blank URL would give both novels the same folder and merge the
    # second one's chapters into the first one's chapters.db.
    library = Library(library_dir)
    first = library.create_local_project(_local_meta())
    second = library.create_local_project(_local_meta())
    assert first.path != second.path
    first.close()
    second.close()
    assert len(library.list_projects()) == 2


def test_create_local_project_marks_site_and_url(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    assert project.meta.site == "local"
    assert project.meta.url.startswith("local://")
    assert project.meta.is_local
    project.close()
    # …and survives a round-trip through meta.json
    assert NovelProject.open(project.path).meta.is_local


def test_a_scraped_meta_is_not_local(sample_meta):
    assert not sample_meta.is_local


def test_is_local_holds_if_either_field_survives():
    assert NovelMeta(url="", site="local", title="T").is_local
    assert NovelMeta(url=new_local_url(), site="", title="T").is_local


def test_no_adapter_ever_claims_a_local_url():
    # If one did, the download path would try to fetch a novel that only exists on disk.
    assert adapter_for_url(new_local_url(), HttpClient(delay_seconds=0)) is None


def test_find_by_url_refuses_a_blank_url(library_dir, sample_meta, sample_refs):
    library = Library(library_dir)
    library.create_project(sample_meta, sample_refs).close()
    assert library.find_by_url("") is None


def test_find_by_url_finds_a_local_project(library_dir):
    library = Library(library_dir)
    project = library.create_local_project(_local_meta())
    url, path = project.meta.url, project.path
    project.close()
    assert library.find_by_url(url) == path


# --------------------------------------------------------------- add chapters


def test_add_chapters_on_an_empty_project_starts_at_zero(library_dir):
    # MAX(idx) over an empty table is NULL, not 0 — a fresh local novel has no rows.
    project = Library(library_dir).create_local_project(_local_meta())
    assert project.add_chapters(["Chương 1"]) == [0]
    assert [c.index for c in project.chapters()] == [0]
    project.close()


def test_add_chapters_appends_strips_and_drops_blanks(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["A"])
    assert project.add_chapters(["  B  ", "", "   ", "C"]) == [1, 2]
    assert [c.title for c in project.chapters()] == ["A", "B", "C"]
    project.close()


def test_add_chapters_with_nothing_usable_writes_nothing(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    assert project.add_chapters(["", "   "]) == []
    assert project.chapters() == []
    project.close()


def test_new_chapters_have_no_url_and_start_pending(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1"])
    chapter = project.chapter(0)
    assert chapter.url == ""  # the column is NOT NULL — never None
    assert chapter.status == STATUS_PENDING
    project.close()


# ------------------------------------------------------------ delete chapters


def test_delete_chapter_removes_the_row_and_returns_it(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["A", "B", "C"])
    deleted = project.delete_chapter(1)
    assert deleted.title == "B"
    assert [c.index for c in project.chapters()] == [0, 2]  # a gap, on purpose
    project.close()


def test_delete_chapter_on_a_missing_index_returns_none(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    assert project.delete_chapter(7) is None
    project.close()


def test_add_after_deleting_a_middle_chapter_does_not_fill_the_gap(library_dir):
    # Filling idx 1 would adopt the deleted chapter's audio filename (0002-…) as this
    # chapter's, and its slot in any already-rendered video part.
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["A", "B", "C"])
    project.delete_chapter(1)
    assert project.add_chapters(["D"]) == [3]
    assert [c.index for c in project.chapters()] == [0, 2, 3]
    project.close()


def test_deleting_the_last_chapter_frees_its_number_for_reuse(library_dir):
    # The documented limit of MAX(idx)+1: nothing remembers a trimmed tail, so the next
    # chapter takes the number back. Safe because the tab unlinks the deleted chapter's
    # audio and cues, so there is no stale take left for the new chapter to inherit.
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["A", "B", "C"])
    project.delete_chapter(2)
    assert project.add_chapters(["D"]) == [2]
    project.close()


def test_merge_windows_still_batch_by_chapter_number_across_a_gap(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters([f"C{i}" for i in range(1, 5)])
    for idx in range(4):
        project.save_audio(idx, f"audio/{idx}.mp3", "v1", 1.0, source="original")
    project.delete_chapter(1)
    windows = plan_merge_windows(project.chapters(), "v1", "batch", batch=2)
    # Batches are the number ranges 1..2 and 3..4. The missing chapter 2 leaves the
    # first batch holding one chapter instead of pulling chapter 3 back into it.
    assert [(w.first_num, w.last_num) for w in windows] == [(1, 1), (3, 4)]
    assert [[c.index for c in w.chapters] for w in windows] == [[0], [2, 3]]
    project.close()


# ------------------------------------------------- edit_content status promotion


def test_edit_content_promotes_pending_to_downloaded(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1"])
    project.edit_content(0, "Nội dung tôi viết.")
    assert project.chapter(0).status == STATUS_DOWNLOADED
    project.close()


def test_edit_content_promotes_error_to_downloaded(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1"])
    project.mark_error(0, "boom")
    project.edit_content(0, "Nội dung.")
    assert project.chapter(0).status == STATUS_DOWNLOADED
    project.close()


def test_edit_content_never_demotes_a_translated_chapter(library_dir, sample_meta, sample_refs):
    # A text correction is not a re-download; demoting would re-queue it for translation.
    project = NovelProject.create(library_dir, sample_meta, sample_refs)
    project.save_content(0, "原文")
    project.save_translation(0, "Tên", "Bản dịch", "vi")
    project.edit_content(0, "原文 đã sửa")
    assert project.chapter(0).status == STATUS_TRANSLATED
    project.close()


def test_clearing_content_leaves_the_status_alone(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1"])
    project.edit_content(0, "")
    assert project.chapter(0).status == STATUS_PENDING
    project.close()


def test_edit_content_feeds_counts_and_the_audio_queue(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1", "Chương 2"])
    project.edit_content(0, "Nội dung tôi viết.")
    assert project.counts()["downloaded"] == 1
    pending = project.pending_audio("v1", use_translation=False)
    assert [c.index for c in pending] == [0]
    project.close()


def test_edit_content_queues_the_chapter_for_translation(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1"])
    project.edit_content(0, "Nội dung.")
    assert [c.index for c in project.pending_translation("en")] == [0]
    project.close()


def test_edit_content_survives_a_reopen(library_dir):
    project = Library(library_dir).create_local_project(_local_meta())
    project.add_chapters(["Chương 1", "Chương 2"])
    project.edit_content(1, "Nội dung chương hai.")
    path = project.path
    project.close()

    reopened = NovelProject.open(path)
    assert reopened.meta.is_local
    chapter = reopened.chapter(1)
    assert chapter.content == "Nội dung chương hai."
    assert chapter.status == STATUS_DOWNLOADED
    assert reopened.chapter(0).status == STATUS_PENDING
    assert STATUS_ERROR not in {c.status for c in reopened.chapters()}
    reopened.close()


# ------------------------------------------------------------- EPUB import


def _epub_meta(title: str = "Sách") -> NovelMeta:
    return NovelMeta(url=epub_url("ab" * 32), site="", title=title, source_lang="zh")


def test_an_imported_novel_is_ready_to_translate(library_dir):
    project = Library(library_dir).create_imported_project(
        _epub_meta(), [("第1章", "甲"), ("", "乙")]
    )
    chapters = project.chapters()
    assert [(c.index, c.title, c.content) for c in chapters] == [
        (0, "第1章", "甲"), (1, "Chương 2", "乙"),
    ]
    assert {c.status for c in chapters} == {STATUS_DOWNLOADED}
    assert {c.url for c in chapters} == {""}
    assert len(project.pending_translation("vi")) == 2
    assert project.pending_download() == []
    assert project.meta.is_local and project.meta.is_epub_import
    project.close()


def test_a_failed_import_leaves_nothing_behind(library_dir, monkeypatch):
    def boom(self, chapters):
        raise RuntimeError("disk full")

    monkeypatch.setattr(NovelProject, "add_chapters_with_content", boom)
    with pytest.raises(RuntimeError):
        Library(library_dir).create_imported_project(_epub_meta(), [("a", "b")])
    assert list(library_dir.iterdir()) == []


def test_an_import_never_overwrites_an_existing_novel(library_dir):
    library = Library(library_dir)
    project = library.create_imported_project(_epub_meta(), [("a", "b")])
    project.close()
    before = (project.path / "meta.json").read_bytes()
    with pytest.raises(FileExistsError):
        library.create_imported_project(_epub_meta(), [("c", "d")])
    assert (project.path / "meta.json").read_bytes() == before


def test_epub_url_is_stable_per_file_and_unique_per_copy():
    assert epub_url("ab" * 32) == epub_url("ab" * 32)
    assert epub_url("ab" * 32, copy=True) != epub_url("ab" * 32, copy=True)


# ------------------------------------------------------- EPUB update (146)


def _epub_book(n: int, digest: str = "ab", title: str = "Sách") -> EpubBook:
    chapters = [EpubChapter("Bìa", "", selected=False, note="không có chữ")]
    chapters += [EpubChapter(f"第{i}章", f"正文{i}") for i in range(1, n + 1)]
    return EpubBook(title, "", "", "zh", digest * 32, chapters)


def _import(library, book, *, record=True, copy=False) -> NovelProject:
    chosen = [i for i, c in enumerate(book.chapters) if c.selected]
    meta = _epub_meta()
    meta.url = epub_url(book.file_hash, copy=copy)
    return library.create_imported_project(
        meta,
        [(book.chapters[i].title, book.chapters[i].text) for i in chosen],
        (
            lambda p: p.save_epub_record(
                book.file_hash, "/x/a.epub", book.title, import_entries(book, chosen)
            )
        ) if record else None,
    )


def _apply(project, book, record=None):
    record = record or project.epub_record()
    plan = plan_update(record, book)
    chosen = [i for i, item in enumerate(plan.items) if item.checked]
    return project.apply_epub_update(
        record,
        [(plan.items[i].chapter.title, plan.items[i].chapter.text) for i in chosen],
        plan.entries(chosen),
        file_hash=book.file_hash, path="/x/b.epub", book_title=book.title,
    )


@pytest.mark.parametrize("recorded", [True, False])
def test_an_epub_update_appends_and_touches_nothing_else(library_dir, recorded):
    project = _import(Library(library_dir), _epub_book(3), record=recorded)
    assert project.epub_record().legacy is not recorded
    project.save_translation(0, "Một", "nội dung", "vi", "test")
    project.edit_title(1, "Tên khác")
    project.delete_chapter(0 if not recorded else 2)
    before = {c.index: c for c in project.chapters()}
    meta_bytes = (project.path / "meta.json").read_bytes()

    added = _apply(project, _epub_book(5, "cd"))

    after = {c.index: c for c in project.chapters()}
    assert {i: after[i] for i in before} == before
    assert [after[i].title for i in added] == ["第4章", "第5章"]
    assert {after[i].status for i in added} == {STATUS_DOWNLOADED}
    assert (project.path / "meta.json").read_bytes() == meta_bytes
    record = project.epub_record()
    assert not record.legacy and record.path == "/x/b.epub"
    assert record.knows_file("ab" * 32) and record.knows_file("cd" * 32)
    project.close()


def test_a_failed_epub_update_rolls_everything_back(library_dir, monkeypatch):
    project = _import(Library(library_dir), _epub_book(2))
    before, record = project.chapters(), project.epub_record()

    def boom(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(project, "_write_epub_record", boom)
    with pytest.raises(RuntimeError):
        _apply(project, _epub_book(4, "cd"))
    assert project.chapters() == before and project.epub_record() == record
    project.close()


def test_an_epub_update_refuses_a_novel_that_changed_meanwhile(library_dir):
    project = _import(Library(library_dir), _epub_book(2))
    stale = project.epub_record()
    other = NovelProject.open(project.path)
    _apply(other, _epub_book(4, "cd"))
    other.close()
    with pytest.raises(StaleEpubUpdateError):
        _apply(project, _epub_book(4, "cd"), stale)
    assert len(project.chapters()) == 4
    _apply(project, _epub_book(5, "ef"))  # the refusal left no transaction open
    assert len(project.chapters()) == 5
    project.close()


def test_an_older_database_gains_the_epub_tables(library_dir):
    project = _import(Library(library_dir), _epub_book(2), record=False)
    project._db.executescript("DROP TABLE epub_entries; DROP TABLE epub_files;")
    project.close()
    reopened = NovelProject.open(project.path)
    assert reopened.epub_record().legacy
    reopened.close()


def test_find_epub_matches(library_dir):
    library = Library(library_dir)
    first = _import(library, _epub_book(3))
    _apply(first, _epub_book(4, "cd"))
    first.close()
    copy = _import(library, _epub_book(3), copy=True)
    copy.close()
    (library.create_local_project(_local_meta())).close()

    def found(book):
        return [(m.path, m.exact) for m in library.find_epub_matches(book)]

    assert sorted(found(_epub_book(3))) == sorted([(first.path, True), (copy.path, True)])
    assert found(_epub_book(4, "cd")) == [(first.path, True), (copy.path, False)]
    assert {exact for _, exact in found(_epub_book(6, "ef"))} == {False}
    stranger = _epub_book(3, "99", title="Khác")
    for chapter in stranger.chapters[1:]:
        chapter.text += "异"
    assert found(stranger) == []

    (copy.path / "meta.json").write_text("{", encoding="utf-8")
    assert found(_epub_book(4, "cd")) == [(first.path, True)]
