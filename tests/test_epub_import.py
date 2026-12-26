"""Reading EPUB files into chapters. Every book is built here, in the shape under test."""

from __future__ import annotations

import zipfile

import pytest

from noveltrans.epub_import import read_epub
from noveltrans.errors import EpubImportError
from noveltrans.exporters.epub import EpubExporter
from noveltrans.models import Chapter, NovelMeta

CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>'
)


def page(body: str, title: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE html>'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        f"<head><title>{title}</title></head><body>{body}</body></html>"
    )


def nav(inner: str) -> str:
    return page(f'<nav epub:type="toc"><ol>{inner}</ol></nav>')


def li(href: str, label: str, inner: str = "") -> str:
    return f'<li><a href="{href}">{label}</a>{f"<ol>{inner}</ol>" if inner else ""}</li>'


def ncx(points: str) -> str:
    return (
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>' + points + "</navMap></ncx>"
    )


def point(src: str, label: str, inner: str = "") -> str:
    return (
        f"<navPoint><navLabel><text>{label}</text></navLabel>"
        f'<content src="{src}"/>{inner}</navPoint>'
    )


def build(
    tmp_path, docs, *, nav_html="", nav_href="nav.xhtml", ncx_xml="", lang="zh-CN",
    metadata=None, manifest="", spine="", extra=None,
):
    """`docs` is an ordered {href: xhtml}, all of them in the spine."""
    items = "".join(
        f'<item id="d{i}" href="{href}" media-type="application/xhtml+xml"/>'
        for i, href in enumerate(docs)
    )
    refs = "".join(f'<itemref idref="d{i}"/>' for i in range(len(docs)))
    files = {f"OEBPS/{href.replace('%20', ' ')}": text for href, text in docs.items()}
    if nav_html:
        items += (
            f'<item id="nav" href="{nav_href}" properties="nav"'
            ' media-type="application/xhtml+xml"/>'
        )
        files[f"OEBPS/{nav_href}"] = nav_html
    if ncx_xml:
        items += '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        files["OEBPS/toc.ncx"] = ncx_xml
    if metadata is None:
        metadata = "<dc:title>书名</dc:title><dc:creator>作者</dc:creator>"
    files["OEBPS/content.opf"] = (
        '<package xmlns="http://www.idpf.org/2007/opf">'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">{metadata}'
        f"<dc:language>{lang}</dc:language></metadata>"
        f"<manifest>{items}{manifest}</manifest><spine>{refs}{spine}</spine></package>"
    )
    files["META-INF/container.xml"] = CONTAINER
    files.update(extra or {})
    path = tmp_path / "book.epub"
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def chapter(n: int) -> str:
    return page(f"<h1>第{n}章 名{n}</h1><p>正文{n}。</p><p>第二段{n}。</p>", f"第{n}章 名{n}")


def rows(book):
    return [(c.title, c.text, c.selected) for c in book.chapters]


# ---------------------------------------------------------------- structure


def test_front_matter_is_unticked_and_a_volume_does_not_repeat_chapter_one(tmp_path):
    path = build(
        tmp_path,
        {
            "cover.xhtml": page('<img src="cover.png"/>', "封面"),
            "info.xhtml": page("<h1>书籍信息</h1><p>作者：某</p>"),
            "c1.xhtml": chapter(1),
            "c2.xhtml": chapter(2),
        },
        nav_html=nav(
            li("cover.xhtml", "封面") + li("info.xhtml", "书籍信息")
            + li("c1.xhtml", "第一卷：默认",
                 li("c1.xhtml", "第1章 名1") + li("c2.xhtml", "第2章 名2"))
        ),
    )
    book = read_epub(path)
    assert rows(book) == [
        ("封面", "", False),
        ("书籍信息", "作者：某", False),
        ("第1章 名1", "正文1。\n\n第二段1。", True),
        ("第2章 名2", "正文2。\n\n第二段2。", True),
    ]
    assert (book.title, book.author, book.source_lang) == ("书名", "作者", "zh")
    assert book.warnings == []


def test_epub2_with_only_an_ncx(tmp_path):
    path = build(
        tmp_path,
        {"c1.xhtml": chapter(1), "c2.xhtml": chapter(2)},
        ncx_xml=ncx(
            point("c1.xhtml", "卷一", point("c1.xhtml", "第1章 名1") + point("c2.xhtml", "第2章 名2"))
        ),
    )
    assert [c.title for c in read_epub(path).chapters] == ["第1章 名1", "第2章 名2"]


def test_links_resolve_from_the_nav_folder_and_percent_encoding(tmp_path):
    path = build(
        tmp_path,
        {"text/c%201.xhtml": chapter(1), "text/c2.xhtml": chapter(2)},
        nav_href="toc/nav.xhtml",
        nav_html=nav(li("../text/c%201.xhtml", "Một") + li("../text/c2.xhtml", "Hai")),
    )
    assert [c.title for c in read_epub(path).chapters] == ["Một", "Hai"]


def test_an_empty_nav_falls_back_to_the_ncx(tmp_path):
    path = build(
        tmp_path, {"c1.xhtml": chapter(1)}, nav_html=nav(""),
        ncx_xml=ncx(point("c1.xhtml", "Từ NCX")),
    )
    assert read_epub(path).chapters[0].title == "Từ NCX"


def test_no_toc_means_one_chapter_per_file(tmp_path):
    path = build(
        tmp_path,
        {
            "a.xhtml": chapter(1),
            "b.xhtml": page("<p>乙</p>", "标题乙"),
            "c.xhtml": page("<p>丙</p>", "书名"),  # only the book's own title
        },
    )
    assert [c.title for c in read_epub(path).chapters] == ["第1章 名1", "标题乙", "Chương 3"]


def test_several_chapters_in_one_file(tmp_path):
    path = build(
        tmp_path,
        {
            "a.xhtml": page('<h2 id="x">甲</h2><p>一</p><h2 id="y">乙</h2><p>二</p>'),
            "b.xhtml": page('<p>二续</p><h2 id="z">丙</h2><p>三</p>'),
        },
        nav_html=nav(li("a.xhtml#x", "甲") + li("a.xhtml#y", "乙") + li("b.xhtml#z", "丙")),
    )
    assert [(c.title, c.text) for c in read_epub(path).chapters] == [
        ("甲", "一"), ("乙", "二\n\n二续"), ("丙", "三"),
    ]


def test_a_missing_anchor_uses_the_file_start_only_when_it_is_free(tmp_path):
    path = build(
        tmp_path,
        {"c1.xhtml": chapter(1), "c2.xhtml": chapter(2)},
        nav_html=nav(
            li("c1.xhtml", "第1章 名1") + li("c1.xhtml#gone", "Lạc") + li("c2.xhtml#gone", "Hai")
        ),
    )
    book = read_epub(path)
    assert [c.title for c in book.chapters] == ["第1章 名1", "Hai"]
    assert len(book.warnings) == 1 and "Lạc" in book.warnings[0]


def test_files_outside_the_toc(tmp_path):
    path = build(
        tmp_path,
        {
            "pre.xhtml": page("<p>前</p>"),
            "c1.xhtml": chapter(1),
            "c1b.xhtml": page("<p>续</p>"),
            "c2.xhtml": chapter(2),
        },
        nav_html=nav(li("c1.xhtml", "第1章 名1")),
    )
    assert rows(read_epub(path)) == [
        ("pre", "前", False),
        ("第1章 名1", "正文1。\n\n第二段1。\n\n续", True),
        ("第2章 名2", "正文2。\n\n第二段2。", True),
    ]


def test_a_toc_of_volumes_does_not_rename_their_first_chapter(tmp_path):
    path = build(
        tmp_path,
        {f"c{n}.xhtml": chapter(n) for n in range(1, 5)},
        nav_html=nav(li("c1.xhtml", "第一卷") + li("c3.xhtml", "第二卷")),
    )
    assert [c.title for c in read_epub(path).chapters] == [f"第{n}章 名{n}" for n in range(1, 5)]


def test_notes_outside_the_reading_order_do_not_join_a_chapter(tmp_path):
    path = build(
        tmp_path,
        {"c1.xhtml": chapter(1)},
        nav_html=nav(li("c1.xhtml", "第1章 名1") + li("c2.xhtml", "第2章 名2")),
        manifest='<item id="n" href="notes.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>',
        spine='<itemref idref="n" linear="no"/><itemref idref="c2"/>',
        extra={"OEBPS/notes.xhtml": page("<p>注</p>"), "OEBPS/c2.xhtml": chapter(2)},
    )
    assert [(c.text, c.selected) for c in read_epub(path).chapters] == [
        ("正文1。\n\n第二段1。", True), ("正文2。\n\n第二段2。", True), ("注", False),
    ]


def test_epub_type_marks_front_matter(tmp_path):
    path = build(
        tmp_path,
        {
            "t.xhtml": page('<section epub:type="titlepage"><p>某书</p></section>'),
            "c1.xhtml": chapter(1),
        },
    )
    assert [c.selected for c in read_epub(path).chapters] == [False, True]


# --------------------------------------------------------------------- text


@pytest.mark.parametrize(
    ("label", "body", "expected"),
    [
        ("第1章 名", "<h1>第1章 名</h1><p>文</p>", "文"),
        ("第1章 名", "<h1>第1章</h1><h2>名</h2><p>文</p>", "文"),
        ("第1章 名", "<h1>第1章<br/>名</h1><p>文</p>", "文"),
        ("第1章 名", "<h1>第一卷</h1><h2>第1章 名</h2><p>文</p>", "文"),
        ("第1章 名", "<p>第1章 名</p><p>文</p>", "文"),
        ("第1章 名", "<p>第1章 名字很长</p><p>文</p>", "第1章 名字很长\n\n文"),
        ("第1章 名", "<h1>别的</h1><p>文</p>", "别的\n\n文"),
        ("X", "甲<br/>乙<div>丙<div>丁</div>戊</div>", "甲\n\n乙\n\n丙\n\n丁\n\n戊"),
        ("X", "<p><ruby>漢<rp>(</rp><rt>han</rt><rp>)</rp></ruby>字</p>", "漢字"),
        ("X", "<p>\u3000\u3000甲&nbsp;\n  b</p><p>&nbsp;</p><!-- no -->", "甲\xa0 b"),
        ("X", "<script/><p>甲</p><style>p{}</style>", "甲"),
    ],
)
def test_body_text(tmp_path, label, body, expected):
    path = build(tmp_path, {"c.xhtml": page(body)}, nav_html=nav(li("c.xhtml", label)))
    assert read_epub(path).chapters[0].text == expected


def test_a_self_closing_title_does_not_swallow_the_page(tmp_path):
    html = page("<p>甲</p>").replace("<title></title>", "<title/>")
    assert read_epub(build(tmp_path, {"c.xhtml": html})).chapters[0].text == "甲"


def test_metadata_is_cleaned_up(tmp_path):
    path = build(
        tmp_path, {"c.xhtml": page("<p>xin chào</p>")}, lang="vi-VN",
        metadata="<dc:creator>A</dc:creator><dc:creator>B</dc:creator>"
        "<dc:description>&lt;p&gt;Một&lt;/p&gt;&lt;p&gt;Hai&lt;/p&gt;</dc:description>",
    )
    book = read_epub(path)
    assert (book.title, book.author, book.description) == ("book", "A, B", "Một\nHai")
    assert book.source_lang == "vi"


def test_chinese_text_wins_over_a_wrong_language_tag(tmp_path):
    assert read_epub(build(tmp_path, {"c.xhtml": chapter(1)}, lang="en")).source_lang == "zh"


# ------------------------------------------------------------------ failure


def test_not_a_zip(tmp_path):
    path = tmp_path / "x.epub"
    path.write_text("chỉ là chữ", encoding="utf-8")
    with pytest.raises(EpubImportError):
        read_epub(path)


def test_a_zip_without_an_opf(tmp_path):
    path = tmp_path / "x.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a.txt", "a")
    with pytest.raises(EpubImportError, match="opf"):
        read_epub(path)


def test_a_book_with_no_text(tmp_path):
    with pytest.raises(EpubImportError):
        read_epub(build(tmp_path, {"c.xhtml": page('<img src="a.png"/>')}))


def _encryption(uri: str) -> dict[str, str]:
    return {
        "META-INF/encryption.xml": "<encryption><EncryptedData><CipherData>"
        f'<CipherReference URI="{uri}"/></CipherData></EncryptedData></encryption>'
    }


def test_drm_is_refused_but_an_obfuscated_font_is_not(tmp_path):
    docs = {"c1.xhtml": chapter(1)}
    with pytest.raises(EpubImportError, match="DRM"):
        read_epub(build(tmp_path, docs, extra=_encryption("OEBPS/c1.xhtml")))
    assert read_epub(build(tmp_path, docs, extra=_encryption("OEBPS/font.otf"))).chapters


def test_missing_files_are_survivable(tmp_path):
    path = build(
        tmp_path, {"c1.xhtml": chapter(1)},
        manifest='<item id="img" href="gone.png" media-type="image/png"/>'
        '<item id="g" href="gone.xhtml" media-type="application/xhtml+xml"/>',
        spine='<itemref idref="g"/>',
    )
    book = read_epub(path)
    assert len(book.chapters) == 1
    assert len(book.warnings) == 1 and "gone.xhtml" in book.warnings[0]


def test_cancelling_returns_none(tmp_path):
    assert read_epub(build(tmp_path, {"c1.xhtml": chapter(1)}), lambda: True) is None


def test_our_own_export_reads_back(tmp_path):
    chapters = [
        Chapter(index=i, title=f"第{i + 1}章", url="", content=f"甲{i}\n\n乙{i}") for i in range(3)
    ]
    meta = NovelMeta(url="local://x", site="local", title="书", author="某", description="介")
    path = EpubExporter().export(meta, chapters, tmp_path / "o.epub", use_translation=False)
    book = read_epub(path)
    assert [(c.title, c.text) for c in book.chapters if c.selected] == [
        (c.title, c.content) for c in chapters
    ]
    assert [c.selected for c in book.chapters] == [False, True, True, True]


def test_our_own_export_with_a_cover_imports_the_same_chapters(tmp_path):
    meta = NovelMeta(url="local://x", site="local", title="T", source_lang="vi")
    chapters = [
        Chapter(index=i, title=f"Chương {i + 1}", url="", content=f"Nội dung {i}.")
        for i in range(2)
    ]

    def selected(name, cover):
        path = tmp_path / name
        EpubExporter().export(meta, chapters, path, use_translation=False, cover=cover)
        return [row for row in rows(read_epub(path)) if row[2]]

    assert selected("b.epub", b"jpeg") == selected("a.epub", None)
    assert [title for title, _text, _on in selected("b.epub", b"jpeg")] == [
        "Chương 1", "Chương 2",
    ]
