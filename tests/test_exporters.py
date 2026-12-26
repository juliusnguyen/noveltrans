import re
import zipfile

import pytest
from docx import Document
from ebooklib import epub

from noveltrans.errors import ExportError
from noveltrans.exporters import get_exporter
from noveltrans.models import Chapter, NovelMeta


@pytest.fixture
def meta() -> NovelMeta:
    return NovelMeta(
        url="https://example.com/novel/1",
        site="example",
        title="Truyện Thử Nghiệm",
        author="Tác Giả A",
        description="Mô tả ngắn.",
    )


@pytest.fixture
def chapters() -> list[Chapter]:
    return [
        Chapter(
            index=0,
            title="第一章",
            url="u0",
            content="原文一\n\n原文二",
            translated="Đoạn một\n\nĐoạn hai",
            translated_title="Chương 1",
            target_lang="vi",
            status="translated",
        ),
        Chapter(
            index=1,
            title="第二章",
            url="u1",
            content="原文三",
            translated="",  # not translated -> skipped when exporting translation
            status="downloaded",
        ),
    ]


class TestTranslatedFrontMatter:
    def test_markdown_uses_translated_meta(self, tmp_path, meta, chapters):
        meta.translated_title = "Vợ Nhỏ Được Cưng Chiều"
        meta.translated_description = "Mô tả đã dịch."
        meta.translated_lang = "vi"
        out = get_exporter("markdown").export(meta, chapters, tmp_path / "book.md")
        text = out.read_text(encoding="utf-8")
        assert text.startswith("# Vợ Nhỏ Được Cưng Chiều")
        assert "*Tên gốc: Truyện Thử Nghiệm*" in text
        assert "Mô tả đã dịch." in text
        assert "Mô tả ngắn." not in text

    def test_original_export_keeps_chinese_meta(self, tmp_path, meta, chapters):
        meta.translated_title = "Vợ Nhỏ"
        meta.translated_description = "Mô tả đã dịch."
        out = get_exporter("markdown").export(
            meta, chapters, tmp_path / "book.md", use_translation=False
        )
        text = out.read_text(encoding="utf-8")
        assert text.startswith("# Truyện Thử Nghiệm")
        assert "Mô tả ngắn." in text

    def test_docx_and_epub_use_translated_title(self, tmp_path, meta, chapters):
        meta.translated_title = "Vợ Nhỏ Được Cưng Chiều"
        meta.translated_description = "Mô tả đã dịch."
        docx_out = get_exporter("docx").export(meta, chapters, tmp_path / "book.docx")
        assert Document(str(docx_out)).core_properties.title == "Vợ Nhỏ Được Cưng Chiều"
        epub_out = get_exporter("epub").export(meta, chapters, tmp_path / "book.epub")
        book = epub.read_epub(str(epub_out))
        assert book.get_metadata("DC", "title")[0][0] == "Vợ Nhỏ Được Cưng Chiều"


class TestMarkdown:
    def test_export_translation(self, tmp_path, meta, chapters):
        out = get_exporter("markdown").export(meta, chapters, tmp_path / "book.md")
        text = out.read_text(encoding="utf-8")
        assert text.startswith("# Truyện Thử Nghiệm")
        assert "**Tác giả:** Tác Giả A" in text
        assert "## Chương 1" in text
        assert "Đoạn một" in text
        # untranslated chapter is skipped and noted
        assert "第二章" not in text.replace("Bỏ qua 1 chương chưa có nội dung: 第二章", "")
        assert "Bỏ qua 1 chương" in text

    def test_export_original(self, tmp_path, meta, chapters):
        out = get_exporter("markdown").export(
            meta, chapters, tmp_path / "book.md", use_translation=False
        )
        text = out.read_text(encoding="utf-8")
        assert "## 第一章" in text and "## 第二章" in text
        assert "原文三" in text

    def test_nothing_to_export(self, tmp_path, meta):
        empty = [Chapter(index=0, title="t", url="u")]
        with pytest.raises(ExportError):
            get_exporter("markdown").export(meta, empty, tmp_path / "book.md")


class TestDocx:
    def test_export_structure(self, tmp_path, meta, chapters):
        out = get_exporter("docx").export(meta, chapters, tmp_path / "book.docx")
        document = Document(str(out))
        texts = [p.text for p in document.paragraphs]
        headings = [
            p.text for p in document.paragraphs if p.style.name.startswith("Heading 1")
        ]
        assert "Truyện Thử Nghiệm" in texts
        assert headings == ["Chương 1"]
        assert "Đoạn một" in texts and "Đoạn hai" in texts
        assert document.core_properties.title == "Truyện Thử Nghiệm"


class TestEpub:
    def test_export_structure(self, tmp_path, meta, chapters):
        out = get_exporter("epub").export(meta, chapters, tmp_path / "book.epub")
        book = epub.read_epub(str(out))
        assert book.get_metadata("DC", "title")[0][0] == "Truyện Thử Nghiệm"
        assert book.get_metadata("DC", "language")[0][0] == "vi"
        docs = [
            i for i in book.get_items() if isinstance(i, epub.EpubHtml) and i.file_name.startswith("chap_")
        ]
        assert len(docs) == 1  # only the translated chapter
        content = docs[0].content
        body = content.decode("utf-8") if isinstance(content, bytes) else str(content)
        assert "Chương 1" in body and "Đoạn một" in body
        # working TOC
        assert len(book.toc) == 1

    def test_original_language_is_zh(self, tmp_path, meta, chapters):
        out = get_exporter("epub").export(
            meta, chapters, tmp_path / "book.epub", use_translation=False
        )
        book = epub.read_epub(str(out))
        assert book.get_metadata("DC", "language")[0][0] == "zh"


class TestChapterNumbering:
    """number_chapters prepends 'Chương N: ' to the title (N = index + 1), unless the
    title already opens with its own chapter marker (no doubled number)."""

    def _num(self, chapter, use_translation=True):
        from noveltrans.exporters.base import chapter_text

        return chapter_text(chapter, use_translation, number_chapters=True).title

    def test_prepends_number_to_plain_title(self):
        ch = Chapter(
            index=4,
            title="第五章 真名",
            url="u",
            content="原文",
            translated="Thân thể.",
            translated_title="On Jianyong gặp nạn",  # no leading number
            status="translated",
        )
        from noveltrans.exporters.base import chapter_text

        text = chapter_text(ch, use_translation=True, number_chapters=True)
        assert text.title == "Chương 5: On Jianyong gặp nạn"  # number + parsed title
        assert text.body == "Thân thể."  # body untouched

    def test_guard_skips_vietnamese_marker(self):
        ch = Chapter(index=0, title="t", url="u", content="c", translated="b",
                     translated_title="Chương 1: Trường học", status="translated")
        assert self._num(ch) == "Chương 1: Trường học"  # not "Chương 1: Chương 1: …"

    def test_guard_skips_chinese_marker(self):
        ch = Chapter(index=2, title="第三章 真名", url="u", content="原文", status="downloaded")
        assert self._num(ch, use_translation=False) == "第三章 真名"  # left as-is

    def test_guard_skips_english_marker(self):
        ch = Chapter(index=1, title="t", url="u", content="c", translated="b",
                     translated_title="Chapter 2 - The Fight", status="translated")
        assert self._num(ch) == "Chapter 2 - The Fight"

    def test_markdown_headings_are_numbered(self, tmp_path, meta):
        chs = [
            Chapter(index=0, title="第一章", url="u0", content="a", translated="Đoạn một",
                    translated_title="Mở đầu", target_lang="vi", status="translated"),
        ]
        out = get_exporter("markdown").export(
            meta, chs, tmp_path / "book.md", number_chapters=True
        )
        text = out.read_text(encoding="utf-8")
        assert "## Chương 1: Mở đầu" in text
        assert "Đoạn một" in text  # body preserved

    def test_numbering_is_gap_preserving(self, tmp_path, meta):
        # index 1 has no content → skipped; the surrounding chapters keep 1 and 3
        gapped = [
            Chapter(index=0, title="Mở đầu", url="u0", content="A", status="downloaded"),
            Chapter(index=1, title="Trống", url="u1", content="", status="pending"),
            Chapter(index=2, title="Kết", url="u2", content="C", status="downloaded"),
        ]
        out = get_exporter("markdown").export(
            meta, gapped, tmp_path / "book.md", use_translation=False, number_chapters=True
        )
        text = out.read_text(encoding="utf-8")
        assert "## Chương 1: Mở đầu" in text and "## Chương 3: Kết" in text
        assert "Chương 2" not in text  # skipped chapter is not renumbered away

    def test_epub_toc_is_numbered(self, tmp_path, meta):
        chs = [
            Chapter(index=0, title="第一章", url="u0", content="a", translated="Đoạn một",
                    translated_title="Mở đầu", target_lang="vi", status="translated"),
        ]
        out = get_exporter("epub").export(meta, chs, tmp_path / "book.epub", number_chapters=True)
        book = epub.read_epub(str(out))
        assert [item.title for item in book.toc] == ["Chương 1: Mở đầu"]

    def test_default_keeps_parsed_title(self, tmp_path, meta, chapters):
        # regression: without the flag, an original-language export keeps the real title
        out = get_exporter("markdown").export(
            meta, chapters, tmp_path / "book.md", use_translation=False
        )
        text = out.read_text(encoding="utf-8")
        assert "## 第一章" in text  # parsed title preserved
        assert "Chương 1:" not in text  # no numbering applied


class TestRegistry:
    def test_unknown(self):
        with pytest.raises(ExportError):
            get_exporter("pdf")


class TestSourceNote:
    """A hand-written novel must not carry a "Nguồn:" line into the user's own book."""

    def _local_meta(self) -> NovelMeta:
        return NovelMeta(
            url="local://3f9cdeadbeef",
            site="local",
            title="Truyện Của Tôi",
            author="Tôi",
            source_lang="vi",
        )

    def _local_chapters(self) -> list[Chapter]:
        return [Chapter(index=0, title="Chương 1", url="", content="Nội dung tôi viết.")]

    @pytest.mark.parametrize("name", ["markdown", "docx", "epub"])
    def test_local_export_omits_the_synthetic_url(self, tmp_path, name):
        exporter = get_exporter(name)
        out = exporter.export(
            self._local_meta(),
            self._local_chapters(),
            tmp_path / f"local{exporter.extension}",
            use_translation=False,
        )
        blob = out.read_bytes()
        assert b"local://" not in blob
        assert "Nguồn:".encode() not in blob

    def test_scraped_export_still_prints_the_source(self, tmp_path, meta, chapters):
        out = get_exporter("markdown").export(meta, chapters, tmp_path / "s.md")
        assert "Nguồn: https://example.com/novel/1" in out.read_text(encoding="utf-8")


def _front_text(path) -> str:
    """Everything a reader sees before chapter one, whatever the format."""
    if path.suffix == ".docx":
        return "\n".join(p.text for p in Document(str(path)).paragraphs)
    if path.suffix == ".epub":
        with zipfile.ZipFile(path) as archive:
            return archive.read("EPUB/intro.xhtml").decode("utf-8")
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["markdown", "docx", "epub"])
class TestUserEditedInfo:
    """Feature 145: a renamed novel and an edited description reach the exported book."""

    def _export(self, name, tmp_path, meta, chapters, **kwargs):
        exporter = get_exporter(name)
        return exporter.export(meta, chapters, tmp_path / f"b{exporter.extension}", **kwargs)

    @pytest.mark.parametrize("use_translation", [True, False])
    def test_the_new_name_wins_in_both_editions(
        self, tmp_path, meta, chapters, name, use_translation
    ):
        meta.title, meta.translated_title, meta.display_title = "原名", "Tên Dịch", "Tên Mới"
        out = self._export(name, tmp_path, meta, chapters, use_translation=use_translation)
        text = _front_text(out)
        assert "Tên Mới" in text
        assert "Tên Dịch" not in text
        assert "Tên gốc: 原名" in text
        if name == "epub":
            book = epub.read_epub(str(out))
            assert book.get_metadata("DC", "title")[0][0] == "Tên Mới"
        if name == "docx":
            assert Document(str(out)).core_properties.title == "Tên Mới"

    def test_a_blank_name_is_no_name(self, tmp_path, meta, chapters, name):
        meta.translated_title, meta.display_title = "Tên Dịch", "  "
        assert "Tên Dịch" in _front_text(self._export(name, tmp_path, meta, chapters))

    def test_a_vietnamese_source_does_not_print_its_tagged_title(
        self, tmp_path, meta, chapters, name
    ):
        meta.title, meta.display_title, meta.source_lang = "[ĐM/EDIT] X", "X", "vi"
        out = self._export(name, tmp_path, meta, chapters, use_translation=False)
        assert "Tên gốc" not in _front_text(out)
        assert "ĐM/EDIT" not in _front_text(out)

    def test_an_original_export_without_a_rename_is_unchanged(
        self, tmp_path, meta, chapters, name
    ):
        meta.translated_title = "Tên Dịch"
        text = _front_text(self._export(name, tmp_path, meta, chapters, use_translation=False))
        assert meta.title in text and "Tên gốc" not in text

    @pytest.mark.parametrize("use_translation", [True, False])
    def test_the_edited_description_wins(self, tmp_path, meta, chapters, name, use_translation):
        meta.translated_title, meta.translated_description = "Tên Dịch", "Mô tả đã dịch."
        meta.display_description = "Dòng một.\n\nDòng <hai>."
        out = self._export(name, tmp_path, meta, chapters, use_translation=use_translation)
        text = _front_text(out)
        assert "Dòng một." in text
        assert "Mô tả đã dịch." not in text and "Mô tả ngắn." not in text
        if name == "epub":
            assert "<p>Dòng một.</p>" in text and "<p>Dòng &lt;hai&gt;.</p>" in text

    def test_a_description_can_be_left_out(self, tmp_path, meta, chapters, name):
        meta.display_description = ""
        assert "Mô tả ngắn." not in _front_text(self._export(name, tmp_path, meta, chapters))

    def test_a_cover_is_accepted_by_every_format(self, tmp_path, meta, chapters, name):
        assert self._export(name, tmp_path, meta, chapters, cover=b"jpeg").is_file()


class TestEpubCover:
    def _parts(self, path):
        with zipfile.ZipFile(path) as archive:
            files = {n: archive.read(n) for n in archive.namelist()}
        return files, files["EPUB/content.opf"].decode("utf-8")

    def test_cover_is_declared_for_epub2_and_epub3_and_comes_first(
        self, tmp_path, meta, chapters
    ):
        out = get_exporter("epub").export(
            meta, chapters, tmp_path / "b.epub", use_translation=False, cover=b"jpeg-bytes"
        )
        files, opf = self._parts(out)
        assert files["EPUB/cover.jpg"] == b"jpeg-bytes"
        assert 'properties="cover-image"' in opf
        assert 'name="cover"' in opf and 'content="cover-img"' in opf
        spine = re.findall(r"<itemref ([^>]*)>", opf)
        assert 'idref="cover"' in spine[0] and 'linear="no"' not in spine[0]
        page = files["EPUB/cover.xhtml"].decode("utf-8")
        assert 'src="cover.jpg"' in page and "max-width: 100%" in page
        assert "cover.xhtml" not in files["EPUB/nav.xhtml"].decode("utf-8")
        assert "cover.xhtml" not in files["EPUB/toc.ncx"].decode("utf-8")

    def test_no_cover_leaves_no_trace(self, tmp_path, meta, chapters):
        files, opf = self._parts(get_exporter("epub").export(meta, chapters, tmp_path / "b.epub"))
        assert "cover" not in opf
        assert not [n for n in files if "cover" in n]
