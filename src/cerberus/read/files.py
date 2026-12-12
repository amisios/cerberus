"""Photos and PDFs → page images a reader model can read (M6).

These files come from other people (a poster, a mail attachment), so:
- the type comes from the file's first bytes, never from its name or the sender's content type;
- JPEG, PNG, WebP and PDF only; size, page and pixel limits (decompression bombs);
- a PDF is rendered page by page (pypdfium2) and read like a photo: only what a person sees counts, the PDF's own
  text layer (which can hold invisible text) is not used;
- rendering runs in a child process with a time limit, so a broken or hostile PDF can't hang the worker.

Every page comes back as a JPEG, at most MAX_SIDE pixels on its longer side, turned upright.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys

MAX_SIDE = 2000                 # pixels on the longer side of a page image
PDF_DPI = 150
MAX_PIXELS = 50_000_000         # an image larger than this is refused (decompression bomb)
JPEG_QUALITY = 90
RENDER_TIMEOUT_S = 120


class FileRefused(ValueError):
    """The file isn't a readable photo or PDF; the message says why (shown to me, never to a model)."""


def sniff(data: bytes) -> str | None:
    """'pdf', 'jpeg', 'png', 'webp' — or None."""
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _jpeg(img) -> bytes:
    from PIL import Image

    img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=JPEG_QUALITY)
    return buf.getvalue()


def _image_page(data: bytes) -> bytes:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > MAX_PIXELS:
                raise FileRefused("the picture is too large")
            img.load()
            return _jpeg(ImageOps.exif_transpose(img))
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
        raise FileRefused("the picture is too large") from e
    except OSError as e:
        raise FileRefused("the picture can't be opened") from e


def _pdf_pages(data: bytes, max_pages: int) -> tuple[list[bytes], int]:
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        raise FileRefused("the PDF can't be opened (damaged or protected by a password)") from e
    try:
        total = len(pdf)
        out = []
        for i in range(min(max_pages, total)):
            page = pdf[i]
            w, h = page.get_size()                       # points (1/72 inch)
            scale = min(PDF_DPI / 72, MAX_SIDE / max(w, h, 1))
            if w * h * scale * scale > MAX_PIXELS:
                raise FileRefused("a page of the PDF is too large")
            out.append(_jpeg(page.render(scale=scale).to_pil()))
        return out, total
    finally:
        pdf.close()


def pages_inline(data: bytes, max_pages: int) -> tuple[str, list[bytes], int]:
    """(kind, JPEG per page, total pages in the file) — in this process. Prefer `pages`."""
    kind = sniff(data)
    if kind is None:
        raise FileRefused("not a photo (JPEG, PNG, WebP) or a PDF")
    if kind == "pdf":
        imgs, total = _pdf_pages(data, max_pages)
        if not imgs:
            raise FileRefused("the PDF has no pages")
        return kind, imgs, total
    return kind, [_image_page(data)], 1


def pages(data: bytes, max_pages: int, max_bytes: int, timeout: float = RENDER_TIMEOUT_S) -> tuple[str, list[bytes], int]:
    """Like pages_inline, in a child process with a time limit and size limits."""
    if not data:
        raise FileRefused("the file is empty")
    if len(data) > max_bytes:
        raise FileRefused(f"the file is larger than {max_bytes // 1_000_000} MB")
    if sniff(data) is None:
        raise FileRefused("not a photo (JPEG, PNG, WebP) or a PDF")
    try:
        done = subprocess.run([sys.executable, "-m", "cerberus.read.files", str(max_pages)], input=data,
                              capture_output=True, timeout=timeout, preexec_fn=_limits)
    except subprocess.TimeoutExpired as e:
        raise FileRefused("reading the file took too long") from e
    if done.returncode != 0:
        raise FileRefused("the file can't be read")
    out = json.loads(done.stdout)
    if "refused" in out:
        raise FileRefused(out["refused"])
    return out["kind"], [base64.b64decode(p) for p in out["pages"]], out["total"]


def _limits():                                       # in the child: at most 2 GB of memory (Linux)
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
    except (ImportError, ValueError, OSError):
        pass


def _child() -> None:
    max_pages = int(sys.argv[1])
    data = sys.stdin.buffer.read()
    try:
        kind, imgs, total = pages_inline(data, max_pages)
        print(json.dumps({"kind": kind, "total": total, "pages": [base64.b64encode(p).decode() for p in imgs]}))
    except FileRefused as e:
        print(json.dumps({"refused": str(e)}))


if __name__ == "__main__":
    _child()
