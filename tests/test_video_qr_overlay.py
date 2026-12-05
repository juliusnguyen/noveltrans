"""Donation QR card beside the logo disc: layout, card rendering, and the settings loader."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from noveltrans.tts.player_skin import PlayerLayout, build_player_skin, build_qr_card
from noveltrans.tts.video import QR_CARD_FONT, QrOverlay, load_qr_overlay, _filtergraph

ASSETS = Path(__file__).resolve().parent.parent / "src" / "noveltrans" / "tts" / "assets"


def _qr_png(path: Path) -> Path:
    # a plain black-on-white square stands in for the QR code
    img = Image.new("RGB", (120, 120), (255, 255, 255))
    for x in range(20, 100):
        for y in range(20, 100):
            if (x // 10 + y // 10) % 2 == 0:
                img.putpixel((x, y), (0, 0, 0))
    img.save(path)
    return path


class TestLayoutWithQr:
    def test_without_qr_the_disc_keeps_its_original_position(self):
        lay = PlayerLayout.of(1920, 1080)
        assert lay.has_qr is False
        assert lay.vinyl_x == round(1920 * 0.740) - round(1080 * 0.139)

    def test_pair_is_centred_on_the_title_axis(self):
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        group_left = lay.vinyl_x
        group_right = lay.qr_x + lay.qr_w
        assert (group_left + group_right) // 2 == lay.title_cx

    def test_disc_and_card_share_one_row(self):
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        assert lay.qr_y == lay.vinyl_y
        assert lay.qr_h == lay.vinyl_size  # card is as tall as the disc: level and flush

    def test_card_sits_right_of_disc_with_a_gap(self):
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        assert lay.qr_x > lay.vinyl_x + lay.vinyl_size
        assert lay.qr_x - (lay.vinyl_x + lay.vinyl_size) == round(1920 * 0.031)

    def test_layout_scales_with_output_size(self):
        small = PlayerLayout.of(960, 540, has_qr=True)
        big = PlayerLayout.of(1920, 1080, has_qr=True)
        assert abs(small.qr_w * 2 - big.qr_w) <= 1
        assert abs(small.vinyl_size * 2 - big.vinyl_size) <= 1


class TestQrCard:
    def test_card_is_exactly_the_requested_box(self, tmp_path):
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        card = build_qr_card(_qr_png(tmp_path / "qr.png"), tmp_path / "card.png",
                             width=lay.qr_w, height=lay.qr_h, bank_name="TESTBANK",
                             account="0000 0000 0000 00", font_path=ASSETS / QR_CARD_FONT)
        assert Image.open(card).size == (lay.qr_w, lay.qr_h)

    def test_corners_are_transparent_and_centre_is_white(self, tmp_path):
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        card = Image.open(build_qr_card(_qr_png(tmp_path / "qr.png"), tmp_path / "card.png",
                                        width=lay.qr_w, height=lay.qr_h, bank_name="X",
                                        account="1", font_path=ASSETS / QR_CARD_FONT)).convert("RGBA")
        assert card.getpixel((0, 0))[3] == 0  # rounded corner is cut out
        assert card.getpixel((lay.qr_w // 2, 3))[:3] == (255, 255, 255)


class TestSkinAndFiltergraph:
    def test_skin_bakes_the_card_at_the_layout_position(self, tmp_path):
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        card_png = build_qr_card(_qr_png(tmp_path / "qr.png"), tmp_path / "card.png",
                                 width=lay.qr_w, height=lay.qr_h, bank_name="TESTBANK",
                                 account="0000 0000 0000 00", font_path=ASSETS / QR_CARD_FONT)
        photo = tmp_path / "photo.png"
        Image.new("RGB", (400, 400), (120, 90, 60)).save(photo)
        skin = Image.open(build_player_skin(photo, tmp_path / "skin.png", width=1920, height=1080,
                                            qr_card=card_png)).convert("RGB")
        # a point inside the card's white margin (above the QR) is white in the skin
        assert skin.getpixel((lay.qr_x + lay.qr_w // 2, lay.qr_y + 4)) == (255, 255, 255)

    def test_filtergraph_moves_the_disc_when_qr_is_on(self):
        off = _filtergraph(1920, 1080, Path("/tmp/s.ass"), Path("/tmp/f"), 100.0)
        on = _filtergraph(1920, 1080, Path("/tmp/s.ass"), Path("/tmp/f"), 100.0, has_qr=True)
        lay = PlayerLayout.of(1920, 1080, has_qr=True)
        assert f"overlay={lay.vinyl_x}:{lay.vinyl_y}" in on
        assert f"overlay={lay.vinyl_x}:{lay.vinyl_y}" not in off


class TestLoadQrOverlay:
    def test_none_when_no_image_is_saved(self):
        assert load_qr_overlay("", "TESTBANK", "1") is None
        assert load_qr_overlay("   ", "", "") is None

    def test_none_when_the_saved_file_is_gone(self, tmp_path):
        assert load_qr_overlay(str(tmp_path / "missing.png"), "X", "1") is None

    def test_builds_overlay_with_trimmed_text(self, tmp_path):
        img = _qr_png(tmp_path / "qr.png")
        assert load_qr_overlay(str(img), "  TESTBANK ", " 0000 ") == QrOverlay(img, "TESTBANK", "0000")
