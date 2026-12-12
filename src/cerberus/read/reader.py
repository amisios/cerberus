"""One photo or PDF → the text a reader model sees in it (M6).

The reader (READ_MODEL, dots.mocr by default: the best in the M6 comparison, also for Greek) gets one page at a
time, with its own task prompt, no tools, temperature 0. What it returns is other people's text: markup is
removed and it is cleaned like chat text (invisible characters out, links shown as their domain only), then capped.
It is data for the filter and the field-filler, never instructions.
"""

from __future__ import annotations

import base64
import html
import re
from dataclasses import dataclass, field

from ..chats.render import clean_text
from ..config import Settings
from ..llm.router import Router
from .files import FileRefused, pages, sniff

# the OCR models' own task prompts (from their model cards); image models get GENERIC
PROMPTS = {"dots.mocr": "Extract the text content from this image.", "PaddleOCR-VL-1.6": "OCR:",
           "GLM-OCR": "Text Recognition:", "LightOnOCR-2-1B": None, "chandra-ocr-2": "OCR this image to markdown."}
GENERIC = ("Transcribe all text in this image exactly as written, in reading order and in its original language. "
           "Do not translate, summarise, explain or add anything. Output only the text.")
MAX_TOKENS = 3000           # per page
PAGE_CHARS = 4000           # kept per page
FILE_CHARS = 12000          # kept per file


@dataclass
class ReadResult:
    kind: str | None                    # pdf | jpeg | png | webp
    total: int = 0                      # pages in the file
    texts: list[str] = field(default_factory=list)      # per page read
    images: list[bytes] = field(default_factory=list)   # the page images that were read (JPEG)
    error: str | None = None            # why it couldn't be read (for me, never for a model)

    @property
    def text(self) -> str:
        if len(self.texts) <= 1:
            out = self.texts[0] if self.texts else ""
        else:
            out = "\n\n".join(f"[page {i} of {self.total}]\n{t}" for i, t in enumerate(self.texts, 1))
        return out[:FILE_CHARS]


def clean_read(text: str) -> str:
    """Reader output as plain text: no HTML (some readers answer in HTML tables or boxes), no markdown markers."""
    text = re.sub(r"<br\s*/?>|</(?:p|div|tr|li|h\d)>", "\n", text or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)            # headings
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)                     # bold
    cleaned, _ = clean_text(text)
    return cleaned[:PAGE_CHARS]


def image_part(jpeg: bytes) -> dict:
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}}


def read_bytes(settings: Settings, router: Router, data: bytes) -> ReadResult:
    """Read one file. A file that can't be read (wrong type, too large, damaged) gives `error`; a model that fails
    raises LLMError (the caller stops: the server has a problem, not the file)."""
    model = settings.read_model
    try:
        kind, imgs, total = pages(data, settings.read_max_pages, settings.read_max_file_mb * 1_000_000)
    except FileRefused as e:
        return ReadResult(kind=sniff(data), error=str(e))
    res = ReadResult(kind=kind, total=total, images=imgs)
    prompt = PROMPTS.get(model, GENERIC)
    for jpeg in imgs:
        content = [image_part(jpeg)] + ([{"type": "text", "text": prompt}] if prompt else [])
        res.texts.append(clean_read(router.chat_parts(model, content, max_tokens=MAX_TOKENS)))
    return res
