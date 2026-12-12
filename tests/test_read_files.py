"""M6: photos and PDFs → page images (type from the bytes, limits, PDF pages, upright photos)."""

import io

import pytest
from PIL import Image

from cerberus.read import files
from cerberus.read.files import FileRefused


def png(w=400, h=300, color=(200, 30, 30), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, (w, h), color if mode == "RGB" else 1).save(buf, "PNG")
    return buf.getvalue()


def pdf(n_pages: int) -> bytes:
    imgs = [Image.new("RGB", (595, 842), (255, 255, 255)) for _ in range(n_pages)]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:], resolution=72)
    return buf.getvalue()


def jpeg_rotated() -> bytes:
    """A 400×200 photo whose EXIF says: turn it 90° to show it (as phones store portrait photos)."""
    img = Image.new("RGB", (400, 200), (10, 120, 10))
    exif = Image.Exif()
    exif[0x0112] = 6                                  # orientation: rotate 90° clockwise
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def size(jpeg: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(jpeg)).size


def test_type_comes_from_the_bytes():
    assert files.sniff(png()) == "png"
    assert files.sniff(pdf(1)) == "pdf"
    assert files.sniff(jpeg_rotated()) == "jpeg"
    assert files.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"
    assert files.sniff(b"<html><script>") is None
    assert files.sniff(b"PK\x03\x04 word document") is None


def test_a_photo_becomes_one_upright_jpeg_page():
    kind, pages, total = files.pages(jpeg_rotated(), max_pages=5, max_bytes=10_000_000)
    assert (kind, total, len(pages)) == ("jpeg", 1, 1)
    assert pages[0][:3] == b"\xff\xd8\xff" and size(pages[0]) == (200, 400)      # turned upright


def test_large_pictures_are_scaled_down():
    _, pages, _ = files.pages(png(5000, 2500), max_pages=5, max_bytes=10_000_000)
    assert size(pages[0]) == (files.MAX_SIDE, files.MAX_SIDE // 2)


def test_a_pdf_gives_at_most_max_pages_and_says_how_many_it_has():
    kind, pages, total = files.pages(pdf(7), max_pages=5, max_bytes=10_000_000)
    assert (kind, total, len(pages)) == ("pdf", 7, 5)
    w, h = size(pages[0])
    assert h == round(842 * 150 / 72) or abs(h - 842 * 150 / 72) <= 1                # rendered at 150 dpi


@pytest.mark.parametrize("data, why", [
    (b"", "empty"),
    (b"hello, this is text", "not a photo"),
    (b"%PDF-1.7 broken", "can't be opened"),
])
def test_refused_files(data, why):
    with pytest.raises(FileRefused, match=why):
        files.pages(data, max_pages=5, max_bytes=10_000_000)


def test_too_many_bytes_or_pixels_are_refused():
    with pytest.raises(FileRefused, match="larger than"):
        files.pages(png(), max_pages=5, max_bytes=100)
    with pytest.raises(FileRefused, match="too large"):
        files.pages(png(9000, 9000, mode="1"), max_pages=5, max_bytes=50_000_000)   # 81 Mpx, small file
