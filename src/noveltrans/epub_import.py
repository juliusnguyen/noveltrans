"""Read an EPUB file into chapters, for importing it as a novel. No Qt, no library access.

The spine's documents are joined into one stream of paragraphs, and every table-of-contents
target is a *cut* in it: a chapter runs from one cut to the next. That one rule covers a
file per chapter, several chapters in one file, and one chapter split over several files.

Whatever looks like front matter is returned **unselected, never dropped**: the user
confirms the list, so a wrong guess costs one click rather than a chapter.

`zipfile` + lxml/bs4 instead of ebooklib, whose reader aborts on a single missing image or
on an EPUB3 with no `toc` nav, and says nothing useful about DRM.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import warnings as py_warnings
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from urllib.parse import unquote

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning
from lxml import etree

from noveltrans.errors import EpubImportError
from noveltrans.translators.qc import cjk_ratio

NOTE_FRONT = "không phải chương truyện"
NOTE_EMPTY = "không có chữ"
NOTE_NOT_IN_TOC = "không có trong mục lục"

_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCKS = _HEADINGS | {
    "address", "article", "aside", "blockquote", "body", "br", "center", "dd", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "header", "hr", "li", "main",
    "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "ul",
}  # fmt: skip
# rt/rp are ruby readings: kept, they would repeat every annotated word inside the sentence.
_SKIPPED = {"script", "style", "head", "svg", "rt", "rp"}

_FRONT_TYPES = {"cover", "titlepage", "title-page", "toc", "copyright-page", "colophon"}
# Exact titles only. 序章 / 楔子 / 前言 / 番外 are story text and stay out on purpose.
_FRONT_TITLES = {
    "封面", "书籍信息", "書籍資訊", "書籍信息", "版权信息", "版權信息", "版權資訊", "版权页",
    "版權頁", "目录", "目錄", "简介", "簡介", "内容简介", "內容簡介",
    "cover", "titlepage", "copyright", "contents", "tableofcontents",
    "bìa", "mụclục", "bảnquyền", "giớithiệu",
}  # fmt: skip

_SPACE = re.compile(r"[ \t\r\n\f]+")
_MARKUP = re.compile(r"</?[a-zA-Z][^>]*>")
_HAN_SOURCE_RATIO = 0.3
_LANG_SAMPLE_CHARS = 20_000
_READ_ERRORS = (KeyError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, OSError)


@dataclass
class EpubChapter:
    title: str
    text: str  # paragraphs joined by a blank line, the format scrapers store
    selected: bool = True
    note: str = ""  # why it is not selected


@dataclass
class EpubBook:
    title: str
    author: str
    description: str
    source_lang: str  # "zh" / "vi" / "en", or "" when unknown
    file_hash: str  # sha256 hex of the file
    chapters: list[EpubChapter]
    warnings: list[str] = field(default_factory=list)


@dataclass
class _Block:
    text: str
    level: int  # 1-6 inside a heading, else 0


@dataclass
class _Doc:
    name: str
    linear: bool
    guide_type: str = ""
    front: bool = False
    title: str = ""  # <title>
    start: int = 0  # index of its first block in the stream
    end: int = 0
    anchors: dict[str, int] = field(default_factory=dict)


@dataclass
class _TocEntry:
    label: str
    name: str  # zip entry it points to
    fragment: str
    depth: int
    has_children: bool


@dataclass
class _Cut:
    doc: int
    pos: int
    title: str
    parent: bool = False  # a volume heading: worthless without text of its own
    in_toc: bool = True
    front: bool = False  # sits before everything the TOC lists


def read_epub(
    path: Path, cancelled: Callable[[], bool] = lambda: False
) -> EpubBook | None:
    """Parse `path`. None only when cancelled; raises EpubImportError when unreadable."""
    path = Path(path)
    try:
        with path.open("rb") as handle:
            file_hash = hashlib.file_digest(handle, "sha256").hexdigest()
        with zipfile.ZipFile(path) as archive:
            return _Reader(archive, path.stem, file_hash, cancelled).read()
    except zipfile.BadZipFile as exc:
        raise EpubImportError("File này không phải EPUB hợp lệ (hoặc đã bị hỏng).") from exc
    except OSError as exc:
        raise EpubImportError(f"Không đọc được file: {exc}") from exc


def _squash(text: str) -> str:
    """For comparing titles: no whitespace, no case."""
    return "".join(text.split()).casefold()


def _soup(data: bytes | str) -> BeautifulSoup:
    with py_warnings.catch_warnings():
        # XHTML through the HTML parser is deliberate: it survives malformed markup.
        py_warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        return BeautifulSoup(data, "lxml")


def _local(element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def _all(root, name: str) -> list:
    return [e for e in root.iter() if _local(e) == name]


def _children(element, name: str) -> list:
    return [e for e in element if _local(e) == name]


def _xml_text(element) -> str:
    return "".join(element.itertext()).strip()


def _xml(data: bytes, *, recover: bool = False):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=recover)
    return etree.fromstring(data, parser)


def _walk(root: Tag, base: int = 0) -> tuple[list[_Block], dict[str, int]]:
    """Paragraphs under `root`, and where each id lands (stream index, offset by `base`).

    An id in the middle of a paragraph points at that paragraph's start, so a cut never
    splits one. Iterative, because converted books can nest deeper than Python recurses.
    """
    blocks: list[_Block] = []
    anchors: dict[str, int] = {}
    buffer: list[str] = []
    level = 0

    def flush() -> None:
        text = _SPACE.sub(" ", "".join(buffer)).strip()
        buffer.clear()
        if text:
            blocks.append(_Block(text, level))

    stack: list[tuple[object, bool]] = [(root, False)]
    while stack:
        node, leaving = stack.pop()
        if not isinstance(node, Tag):
            if type(node) is NavigableString:  # not a comment, doctype, …
                buffer.append(str(node))
            continue
        if leaving:
            flush()
            if node.name in _HEADINGS:
                level = 0
            continue
        if node.name in _SKIPPED:
            continue
        if node.name in _BLOCKS:
            flush()
            if node.name in _HEADINGS:
                level = int(node.name[1])
            stack.append((node, True))
        for key in ("id", "name") if node.name == "a" else ("id",):
            if node.get(key):
                anchors.setdefault(str(node[key]), base + len(blocks))
        stack.extend((child, False) for child in reversed(node.contents))
    flush()
    return blocks, anchors


def _strip_title(blocks: list[_Block], title: str) -> list[_Block]:
    """Drop the title from the top of a chapter; anything uncertain is kept."""
    wanted = _squash(title)
    joined = ""
    for i, block in enumerate(blocks):
        if not block.level:
            break
        joined += _squash(block.text)
        if wanted in (_squash(block.text), joined):
            return blocks[i + 1 :]
    if blocks and _squash(blocks[0].text) == wanted:
        return blocks[1:]
    return blocks


class _Reader:
    def __init__(self, archive, stem: str, file_hash: str, cancelled: Callable[[], bool]):
        self.zip = archive
        self.stem = stem
        self.file_hash = file_hash
        self.cancelled = cancelled
        self.warnings: list[str] = []
        self.blocks: list[_Block] = []
        self.docs: list[_Doc] = []
        self.names = {n.replace("\\", "/"): n for n in archive.namelist()}
        self.folded = {n.casefold(): n for n in self.names}

    # ------------------------------------------------------------- zip access

    def _resolve(self, base: str, href: str) -> str:
        """The zip entry `href` (as written inside file `base`) means, or ""."""
        for candidate in (unquote(href), href):
            joined = posixpath.join(posixpath.dirname(base), candidate).lstrip("/")
            name = posixpath.normpath(joined)
            if name in self.names:
                return name
            if name.casefold() in self.folded:
                return self.folded[name.casefold()]
        return ""

    def _target(self, base: str, href: str) -> tuple[str, str]:
        file, _, fragment = href.strip().partition("#")
        return (self._resolve(base, file) if file else base), unquote(fragment)

    def _data(self, name: str) -> bytes:
        return self.zip.read(self.names[name])

    # ------------------------------------------------------------------ read

    def read(self) -> EpubBook | None:
        if any(info.flag_bits & 0x1 for info in self.zip.infolist()):
            raise EpubImportError("File EPUB này có mật khẩu nên không đọc được.")
        opf_name, opf = self._package()
        manifest = {
            item.get("id"): (
                self._resolve(opf_name, item.get("href") or ""),
                item.get("href") or "",
                (item.get("media-type") or "").lower(),
                (item.get("properties") or "").split(),
            )
            for item in _all(opf, "item")
        }
        nav_name = next((m[0] for m in manifest.values() if "nav" in m[3] and m[0]), "")
        ncx_name = self._ncx_name(opf, manifest)

        title = self._metadata(opf, "title")[:1]
        self.book_title = title[0] if title else ""
        self._list_docs(opf, opf_name, manifest, nav_name)
        self._refuse_drm()

        toc = self._first_usable_toc(nav_name, ncx_name)
        listed = {entry.name for entry in toc}
        # Pop-up notes and the like: out of the reading order, so they must not end up
        # glued to whichever chapter they happen to follow in the spine.
        self.docs.sort(key=lambda d: not d.linear and d.name not in listed)

        for doc in self.docs:
            if self.cancelled():
                return None
            self._load_doc(doc)
        if not self.blocks:
            raise EpubImportError("File EPUB này không có chữ nào (có thể chỉ gồm ảnh).")

        chapters = self._chapters(self._cuts(toc))
        return EpubBook(
            title=self.book_title or self.stem,
            author=", ".join(dict.fromkeys(self._metadata(opf, "creator"))),
            description=self._description(opf),
            source_lang=self._language(opf, chapters),
            file_hash=self.file_hash,
            chapters=chapters,
            warnings=self.warnings,
        )

    def _package(self):
        name = ""
        if "META-INF/container.xml" in self.names:
            try:
                container = _xml(self._data("META-INF/container.xml"), recover=True)
                roots = _all(container, "rootfile") if container is not None else []
                name = next(
                    (n for r in roots if (n := self._resolve("", r.get("full-path") or ""))), ""
                )
            except (etree.XMLSyntaxError, *_READ_ERRORS):
                pass
        name = name or next((n for n in self.names if n.lower().endswith(".opf")), "")
        if not name:
            raise EpubImportError("File này không phải EPUB hợp lệ (thiếu file mô tả .opf).")
        try:
            data = self._data(name)
            try:
                return name, _xml(data)
            except etree.XMLSyntaxError:
                root = _xml(data, recover=True)
        except (etree.XMLSyntaxError, *_READ_ERRORS) as exc:
            raise EpubImportError("File EPUB bị hỏng: không đọc được file .opf.") from exc
        if root is None:
            raise EpubImportError("File EPUB bị hỏng: không đọc được file .opf.")
        self.warnings.append("File .opf bị lỗi cú pháp — có thể thiếu chương, hãy kiểm tra lại.")
        return name, root

    @staticmethod
    def _ncx_name(opf, manifest: dict) -> str:
        for spine in _all(opf, "spine"):
            item = manifest.get(spine.get("toc"))
            if item and item[0]:
                return item[0]
        return next(
            (m[0] for m in manifest.values() if m[2] == "application/x-dtbncx+xml" and m[0]), ""
        )

    @staticmethod
    def _metadata(opf, name: str) -> list[str]:
        return [
            text
            for block in _all(opf, "metadata")
            for element in _all(block, name)
            if (text := _xml_text(element))
        ]

    def _description(self, opf) -> str:
        text = next(iter(self._metadata(opf, "description")), "")
        if _MARKUP.search(text):
            text = "\n".join(block.text for block in _walk(_soup(text))[0])
        return text

    def _language(self, opf, chapters: list[EpubChapter]) -> str:
        """What the text IS beats what the metadata claims — converters often leave "en"."""
        sample = ""
        for chapter in sorted(chapters, key=lambda c: not c.selected):
            sample += chapter.text[: _LANG_SAMPLE_CHARS - len(sample)]
            if len(sample) >= _LANG_SAMPLE_CHARS:
                break
        if cjk_ratio(sample) > _HAN_SOURCE_RATIO:
            return "zh"
        declared = next(iter(self._metadata(opf, "language")), "").lower()
        prefix = re.split(r"[-_]", declared)[0]
        return prefix if prefix in ("zh", "vi", "en") else ""

    # -------------------------------------------------------------- documents

    def _list_docs(self, opf, opf_name: str, manifest: dict, nav_name: str) -> None:
        guide = {
            self._target(opf_name, ref.get("href") or "")[0]: (ref.get("type") or "").lower()
            for ref in _all(opf, "reference")
        }
        seen = {nav_name}
        for ref in _all(opf, "itemref"):
            item = manifest.get(ref.get("idref"))
            if item is None:
                continue
            name, href, media, _props = item
            if not name:
                self.warnings.append(f"Thiếu file trong EPUB, đã bỏ qua: {href}")
                continue
            if name in seen or (media and "html" not in media):
                continue
            seen.add(name)
            self.docs.append(
                _Doc(name, linear=ref.get("linear") != "no", guide_type=guide.get(name, ""))
            )
        if not self.docs:
            raise EpubImportError("File EPUB này không có nội dung để đọc.")

    def _refuse_drm(self) -> None:
        """Encrypted chapters are refused; obfuscated fonts are harmless and common."""
        if "META-INF/encryption.xml" not in self.names:
            return
        try:
            root = _xml(self._data("META-INF/encryption.xml"), recover=True)
        except (etree.XMLSyntaxError, *_READ_ERRORS):
            return
        if root is None:
            return
        locked = {self._resolve("", e.get("URI") or "") for e in _all(root, "CipherReference")}
        if any(doc.name in locked for doc in self.docs):
            raise EpubImportError(
                "File EPUB này được bảo vệ bản quyền (DRM) nên không đọc được nội dung."
            )

    def _load_doc(self, doc: _Doc) -> None:
        doc.start = doc.end = len(self.blocks)
        try:
            soup = _soup(self._data(doc.name))
        except _READ_ERRORS:
            self.warnings.append(f"Không đọc được file trong EPUB, đã bỏ qua: {doc.name}")
            return
        doc.title = soup.title.get_text(" ", strip=True) if soup.title else ""
        body = soup.body or soup
        types = set(doc.guide_type.split())
        # Only the page itself or a wrapper around all of it — a type deeper down
        # describes a fragment, not the page.
        wrappers = [body, *body.find_all(["section", "div"], recursive=False)]
        if len(wrappers) <= 2:
            for tag in wrappers:
                types.update(str(tag.get("epub:type") or "").lower().split())
        doc.front = bool(types & _FRONT_TYPES)
        blocks, doc.anchors = _walk(body, base=doc.start)
        self.blocks += blocks
        doc.end = len(self.blocks)

    def _headings(self, doc: _Doc, pos: int) -> list[_Block]:
        """The run of headings that opens the text at `pos`."""
        run = []
        for block in self.blocks[pos : doc.end]:
            if not block.level:
                break
            run.append(block)
        return run

    # -------------------------------------------------------------------- toc

    def _first_usable_toc(self, nav_name: str, ncx_name: str) -> list[_TocEntry]:
        spine = {doc.name for doc in self.docs}
        for name, parse in ((nav_name, self._nav_toc), (ncx_name, self._ncx_toc)):
            if not name:
                continue
            try:
                entries = [e for e in parse(name) if e.name in spine]
            except (etree.XMLSyntaxError, *_READ_ERRORS):
                continue
            if entries:
                return entries
        return []

    def _nav_toc(self, name: str) -> list[_TocEntry]:
        navs = _soup(self._data(name)).find_all("nav")
        nav = next((n for n in navs if "toc" in str(n.get("epub:type") or "").split()), None)
        if nav is None:
            return []
        entries = []
        for link in nav.find_all("a", href=True):
            item = link.find_parent("li")
            entries.append(
                _TocEntry(
                    _SPACE.sub(" ", link.get_text()).strip(),
                    *self._target(name, link["href"]),
                    depth=len(link.find_parents("ol")),
                    has_children=item is not None and item.find("ol") is not None,
                )
            )
        return entries

    def _ncx_toc(self, name: str) -> list[_TocEntry]:
        root = _xml(self._data(name), recover=True)
        entries = []
        for point in _all(root, "navPoint") if root is not None else []:
            content = _children(point, "content")
            if not content:
                continue
            label = "".join(_xml_text(e) for e in _children(point, "navLabel"))
            entries.append(
                _TocEntry(
                    _SPACE.sub(" ", label).strip(),
                    *self._target(name, content[0].get("src") or ""),
                    depth=sum(1 for a in point.iterancestors() if _local(a) == "navPoint"),
                    has_children=bool(_children(point, "navPoint")),
                )
            )
        return entries

    # --------------------------------------------------------------- chapters

    def _cuts(self, toc: list[_TocEntry]) -> list[_Cut]:
        index = {doc.name: i for i, doc in enumerate(self.docs)}
        targets: dict[tuple[int, int], list[_TocEntry]] = {}
        lost: list[_TocEntry] = []
        for entry in toc:
            i = index[entry.name]
            doc = self.docs[i]
            if entry.fragment and entry.fragment not in doc.anchors:
                lost.append(entry)
                continue
            pos = doc.anchors[entry.fragment] if entry.fragment else doc.start
            targets.setdefault((i, pos), []).append(entry)
        for entry in lost:
            i = index[entry.name]
            key = (i, self.docs[i].start)
            if key in targets:
                self.warnings.append(f"Mục lục trỏ sai chỗ, đã bỏ qua: {entry.label}")
            else:
                targets[key] = [entry]

        cuts = [self._toc_cut(key, entries) for key, entries in sorted(targets.items())]
        if not cuts:
            return [
                _Cut(i, doc.start, self._doc_title(doc)) for i, doc in enumerate(self.docs)
            ]

        # Text above the first anchor of the book has no earlier chapter to belong to.
        first = cuts[0].doc
        cuts[0].pos = self.docs[first].start
        listed = {cut.doc for cut in cuts}
        for i, doc in enumerate(self.docs):
            if i in listed:
                continue
            headings = self._headings(doc, doc.start)
            opens_chapter = bool(headings) and headings[0].level <= 3
            if i < first or doc.front or not doc.linear or opens_chapter:
                title = self._doc_title(doc) or (Path(doc.name).stem if i < first else "")
                cuts.append(_Cut(i, doc.start, title, in_toc=False, front=i < first))
        cuts.sort(key=lambda c: (c.doc, c.pos))

        # A TOC that lists only volumes points each one at its first chapter, which would
        # then be named after the volume. The chapters around it carry their own headings.
        for cut, following in pairwise(cuts):
            doc = self.docs[cut.doc]
            if cut.in_toc and not following.in_toc and following.doc == cut.doc + 1:
                headings = self._headings(doc, cut.pos)
                if headings and _squash(cut.title) not in {_squash(h.text) for h in headings}:
                    cut.title = headings[0].text
        return cuts

    def _toc_cut(self, key: tuple[int, int], entries: list[_TocEntry]) -> _Cut:
        """One cut for every entry sharing a target (a volume and its first chapter)."""
        i, pos = key
        headings = {_squash(h.text) for h in self._headings(self.docs[i], pos)}
        _rank, best = max(
            enumerate(entries),
            key=lambda e: (_squash(e[1].label) in headings, e[1].depth, e[0]),
        )
        return _Cut(i, pos, best.label, parent=best.has_children)

    def _doc_title(self, doc: _Doc) -> str:
        headings = self._headings(doc, doc.start)
        if headings:
            return headings[0].text
        return doc.title if _squash(doc.title) != _squash(self.book_title) else ""

    def _chapters(self, cuts: list[_Cut]) -> list[EpubChapter]:
        chapters = []
        ends = [cut.pos for cut in cuts[1:]] + [len(self.blocks)]
        for cut, end in zip(cuts, ends):
            doc = self.docs[cut.doc]
            text = "\n\n".join(
                block.text for block in _strip_title(self.blocks[cut.pos : end], cut.title)
            )
            if cut.parent and not text:
                continue
            note = ""
            if doc.front or not doc.linear or _squash(cut.title) in _FRONT_TITLES:
                note = NOTE_FRONT
            elif not text:
                note = NOTE_EMPTY
            elif cut.front:
                note = NOTE_NOT_IN_TOC
            title = cut.title or f"Chương {len(chapters) + 1}"
            chapters.append(EpubChapter(title, text, selected=not note, note=note))
        return chapters
