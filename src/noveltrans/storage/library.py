"""Library — the folder that holds all NovelProject folders."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from noveltrans.epub_update import similarity
from noveltrans.models import LOCAL_SITE, ChapterRef, NovelMeta, new_local_url
from noveltrans.storage.project import META_FILE, NovelProject

if TYPE_CHECKING:
    from noveltrans.epub_import import EpubBook

DEFAULT_LIBRARY_DIR = Path.home() / "NovelTrans"


@dataclass(frozen=True)
class EpubMatch:
    """A novel in the library that an EPUB file belongs to."""

    path: Path
    name: str
    exact: bool  # this very file was read before, rather than a newer version of it
    score: float


class Library:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def create_project(self, meta: NovelMeta, refs: list[ChapterRef]) -> NovelProject:
        return NovelProject.create(self.root, meta, refs)

    def create_local_project(self, meta: NovelMeta) -> NovelProject:
        """Start a novel the user writes themselves — no site, no TOC, no chapters yet.

        The synthetic URL is what keeps two local novels apart on disk; see
        `new_local_url` for the folder-collision it exists to prevent.
        """
        meta.site = LOCAL_SITE
        if not meta.url:
            meta.url = new_local_url()
        return NovelProject.create(self.root, meta, [])

    def create_imported_project(
        self,
        meta: NovelMeta,
        chapters: list[tuple[str, str]],
        record: Callable[[NovelProject], None] | None = None,
    ) -> NovelProject:
        """Create a local novel already filled with `(title, text)` chapters, or nothing.

        `record` writes anything else the import must not exist without.

        Refuses an existing folder: `NovelProject.create` would overwrite its meta.json,
        and it is also what makes deleting the folder after a failure safe.
        """
        meta.site = LOCAL_SITE
        if not meta.url:
            meta.url = new_local_url()
        folder = NovelProject.folder_for(self.root, meta)
        if folder.exists():
            raise FileExistsError(f"Thư mục truyện đã tồn tại: {folder}")
        project = None
        try:
            project = NovelProject.create(self.root, meta, [])
            project.add_chapters_with_content(chapters)
            if record is not None:
                record(project)
        except BaseException:
            if project is not None:
                project.close()  # Windows will not delete an open database
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return project

    def list_projects(self) -> list[Path]:
        """Project folders sorted by title, without opening their databases."""
        return sorted(
            (p for p in self.root.iterdir() if p.is_dir() and NovelProject.is_project_dir(p)),
            key=lambda p: p.name,
        )

    def project_meta(self, path: Path) -> NovelMeta:
        """Read a project's metadata without opening its database."""
        data = json.loads((Path(path) / META_FILE).read_text(encoding="utf-8"))
        return NovelMeta.from_dict(data)

    def find_by_url(self, url: str) -> Path | None:
        # A blank URL is "I don't know which novel", not "the first one with no URL".
        # Without this, any project whose meta.json lost its url would be adopted by
        # every lookup that came in empty.
        if not url:
            return None
        for path in self.list_projects():
            if self.project_meta(path).url == url:
                return path
        return None

    def find_epub_matches(self, book: EpubBook) -> list[EpubMatch]:
        """Novels imported from this file or an earlier version of it, best match first.

        One damaged project must not stop an import, so it is passed over.
        """
        matches = []
        for path in self.list_projects():
            try:
                if not self.project_meta(path).is_epub_import:
                    continue
                project = NovelProject.open(path)
                try:
                    record = project.epub_record()
                    name = project.meta.display_name()
                finally:
                    project.close()
            except (OSError, ValueError, TypeError, sqlite3.Error):
                continue
            exact = record.knows_file(book.file_hash)
            score = similarity(record, book)
            if exact or score:
                matches.append(EpubMatch(path, name, exact, score))
        return sorted(matches, key=lambda m: (not m.exact, -m.score))

    def delete_project(self, path: Path) -> None:
        path = Path(path)
        if not NovelProject.is_project_dir(path):
            raise ValueError(f"Not a NovelTrans project folder: {path}")
        if path.parent != self.root:
            raise ValueError(f"Refusing to delete a folder outside the library: {path}")
        shutil.rmtree(path)
