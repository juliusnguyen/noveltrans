"""The EPUB cover image (feature 145): cleaning it up, cutting it, and keeping it on disk."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from noveltrans.epub_cover import MAX_SOURCE_SIDE, normalise_cover, render_cover
from noveltrans.errors import CoverError
from noveltrans.models import NovelMeta
from noveltrans.onedrive_upload import collect_payload
from noveltrans.storage import NovelProject


def _close(a, b, tolerance=12) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b))


def _halves(size=(1200, 600)) -> Image.Image:
    """Left half red, right half blue."""
    image = Image.new("RGB", size, "red")
    image.paste("blue", (size[0] // 2, 0, size[0], size[1]))
    return image


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


@pytest.fixture
def project(library_dir, sample_meta, sample_refs):
    project = NovelProject.create(library_dir, sample_meta, sample_refs)
    yield project
    project.close()


# ------------------------------------------------------------ the image itself


def test_a_phone_photo_is_turned_upright(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6  # stored sideways, to be shown rotated 90° clockwise
    _halves((200, 100)).save(tmp_path / "p.jpg", exif=exif)
    image = normalise_cover(tmp_path / "p.jpg")
    assert image.size == (100, 200)
    assert _close(image.getpixel((50, 20)), (255, 0, 0))


@pytest.mark.parametrize("mode", ["RGBA", "LA"])
def test_transparency_becomes_white(tmp_path, mode):
    Image.new(mode, (60, 90)).save(tmp_path / "p.png")
    image = normalise_cover(tmp_path / "p.png")
    assert image.mode == "RGB"
    assert image.getpixel((30, 45)) == (255, 255, 255)


def test_a_transparent_palette_image_becomes_white(tmp_path):
    Image.new("P", (60, 90), 0).save(tmp_path / "p.png", transparency=0)
    assert normalise_cover(tmp_path / "p.png").getpixel((30, 45)) == (255, 255, 255)


def test_a_huge_image_is_scaled_down(tmp_path):
    Image.new("RGB", (6000, 3000)).save(tmp_path / "p.png")
    assert normalise_cover(tmp_path / "p.png").size == (MAX_SOURCE_SIDE, MAX_SOURCE_SIDE // 2)


def test_unreadable_files_raise_cover_error(tmp_path, monkeypatch):
    (tmp_path / "p.jpg").write_bytes(b"not an image")
    Image.new("RGB", (300, 300), "red").save(tmp_path / "ok.png")
    (tmp_path / "cut.png").write_bytes((tmp_path / "ok.png").read_bytes()[:200])
    for name in ("p.jpg", "cut.png", "missing.jpg"):
        with pytest.raises(CoverError):
            normalise_cover(tmp_path / name)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)  # a decompression bomb
    with pytest.raises(CoverError):
        normalise_cover(tmp_path / "ok.png")


@pytest.mark.parametrize(
    ("size", "zoom", "expected"),
    [
        ((3000, 4000), 1.0, (1600, 2400)),  # capped
        ((300, 450), 1.0, (300, 450)),  # small: not enlarged
        ((1200, 600), 2.0, (200, 300)),
    ],
)
def test_cover_is_two_by_three_and_never_enlarged(size, zoom, expected):
    assert _open(render_cover(Image.new("RGB", size), (0.5, 0.5), zoom)).size == expected


def test_framing_chooses_the_part_shown():
    def middle(focus, zoom):
        return _open(render_cover(_halves(), focus, zoom)).getpixel((50, 75))

    assert _close(middle((0.0, 0.5), 1.0), (255, 0, 0))
    assert _close(middle((1.0, 0.5), 1.0), (0, 0, 255))


# ------------------------------------------------------------ in the project folder


def test_save_reframe_and_remove(project):
    assert project.epub_cover_jpeg() is None
    project.save_epub_cover((0.0, 0.5), 1.0, _halves())
    reopened = NovelProject.open(project.path)
    assert _close(_open(reopened.epub_cover_jpeg()).getpixel((50, 75)), (255, 0, 0))

    stored = project.epub_cover_path.read_bytes()
    reopened.save_epub_cover((1.0, 0.5), 1.0)
    assert _close(_open(reopened.epub_cover_jpeg()).getpixel((50, 75)), (0, 0, 255))
    assert project.epub_cover_path.read_bytes() == stored  # the picture is kept whole

    reopened.clear_epub_cover()
    assert reopened.epub_cover_jpeg() is None
    assert not project.epub_cover_path.exists()
    assert json.loads((project.path / "meta.json").read_text(encoding="utf-8"))["epub_cover"] == {}
    reopened.close()


def test_a_failed_replacement_keeps_the_old_cover(project, monkeypatch):
    project.save_epub_cover((0.0, 0.5), 1.0, _halves())
    before = project.epub_cover_path.read_bytes()

    def refuse(*_args):
        raise PermissionError("in use")

    monkeypatch.setattr("noveltrans.storage.project.os.replace", refuse)
    with pytest.raises(OSError):
        project.save_epub_cover((0.5, 0.5), 2.0, Image.new("RGB", (100, 100)))
    assert project.epub_cover_path.read_bytes() == before
    assert project.meta.epub_cover == {"focus": [0.0, 0.5], "zoom": 1.0}
    assert not list(project.path.glob("*.tmp"))


def test_a_missing_or_damaged_picture_is_an_error_not_no_cover(project):
    project.save_epub_cover((0.5, 0.5), 1.0, _halves())
    project.epub_cover_path.write_bytes(b"junk")
    with pytest.raises(CoverError):
        project.epub_cover_jpeg()
    project.epub_cover_path.unlink()
    with pytest.raises(CoverError):
        project.epub_cover_jpeg()


def test_a_hand_edited_framing_falls_back_to_the_centre(project):
    project.save_epub_cover((0.5, 0.5), 1.0, _halves())
    expected = project.epub_cover_jpeg()
    project.meta.epub_cover = {"focus": "x", "zoom": None}
    assert project.epub_cover_jpeg() == expected


def test_the_cover_is_backed_up_but_its_temp_file_is_not(project):
    project.save_epub_cover((0.5, 0.5), 1.0, _halves())
    project.epub_cover_path.with_name("epub_cover.jpg.tmp").write_bytes(b"x")
    names = str(collect_payload(project.path))
    assert "epub_cover.jpg" in names
    assert "epub_cover.jpg.tmp" not in names


# ------------------------------------------------------------ description


def test_an_edited_description_survives_a_rescan_and_a_translation(project):
    project.save_display_description("Của tôi")
    project.save_epub_cover((0.5, 0.5), 1.0, _halves())
    fresh = NovelMeta(url=project.meta.url, site="example", title="T", description="mới")
    project.refresh_meta(fresh)
    project.save_meta_translation("Tên", "bản dịch mới", "vi")
    meta = project.reload_meta()
    assert meta.shown_description() == meta.prompt_description() == "Của tôi"
    assert meta.epub_cover

    project.save_display_description(None)
    assert project.reload_meta().shown_description() == "bản dịch mới"
    project.save_display_description("")
    assert project.reload_meta().shown_description() == ""


def test_a_prompt_never_gets_the_untranslated_description(sample_meta):
    assert sample_meta.shown_description() == sample_meta.description
    assert sample_meta.prompt_description() == ""


def test_an_older_meta_json_has_neither_field():
    meta = NovelMeta.from_dict({"url": "u", "site": "s", "title": "T"})
    assert meta.display_description is None and meta.epub_cover == {}
