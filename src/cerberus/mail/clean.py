"""Cleaning a mail before any model reads it (plain code, no model).

- HTML → the text a person would actually see: hidden elements (display:none, font-size:0,
  white-on-white is not detectable without rendering, tiny/transparent text, off-screen) are dropped and counted.
- The plain and HTML parts are compared; a big difference is flagged (an injection can hide in
  the part you never see).
- Invisible characters (zero-width, direction marks, Unicode tag characters) are removed and counted.
- Quoted earlier mails ("On … wrote:", "Am … schrieb", "Στις … έγραψε", Outlook headers, "> ") are cut.
  Forwarded mails are kept whole: there the forwarded part IS the content.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser

MAX_CHARS = 6000

INVISIBLE = re.compile(
    "[­᠎​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")
BLOCK_TAGS = {"p", "div", "br", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6",
              "blockquote", "section", "article", "header", "footer", "hr", "pre", "td", "th"}
VOID_TAGS = {"br", "img", "hr", "meta", "link", "input", "area", "base", "col", "embed", "source", "track", "wbr"}
DROP_TAGS = {"script", "style", "head", "title", "template", "noscript", "svg", "object", "iframe"}
HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?\s*(?:;|$|!)|max-height\s*:\s*0|(?:^|;)\s*height\s*:\s*0(?:px)?\s*(?:;|$)"
    r"|(?:left|top|text-indent)\s*:\s*-\d{3,}", re.I)

QUOTE_HEADERS = [
    re.compile(r"^\s*On .{0,300}?\s+wrote:\s*$", re.M | re.S),
    re.compile(r"^\s*Am .{0,300}?\s+schrieb .{0,200}?:\s*$", re.M | re.S),
    re.compile(r"^\s*Στις .{0,300}?\s+έγραψε:\s*$", re.M | re.S),
    re.compile(r"^\s*Le .{0,300}?\s+a écrit\s*:\s*$", re.M | re.S),
    re.compile(r"^\s*-{2,}\s*(Original Message|Ursprüngliche Nachricht|Αρχικό μήνυμα)\s*-{2,}", re.M | re.I),
    re.compile(r"^\s*(From|Von|Από)\s*:\s.+\n\s*(Sent|Gesendet|Στάλθηκε|Date|Datum|Ημερομηνία)\s*:", re.M),
    re.compile(r"^_{10,}\s*\n\s*(From|Von|Από)\s*:", re.M),
]


FORWARD_MARKER = re.compile(r"^\s*-{2,}\s*(Forwarded message|Weitergeleitete Nachricht|Προωθημένο μήνυμα|"
                            r"Begin forwarded message)\s*:?\s*-{0,}", re.M | re.I)
FORWARD_SUBJECT = re.compile(r"^\s*(fwd?|wg|πρθ|προωθ\w*)\s*:", re.I)


def is_forward(subject: str | None, text: str) -> bool:
    return bool(FORWARD_SUBJECT.match(subject or "") or FORWARD_MARKER.search(text))


@dataclass
class Cleaned:
    text: str
    flags: dict = field(default_factory=dict)


# Font size is inherited, and the nearest element that sets one wins (as in a browser). Mail templates (MJML: booking.com,
# LinkedIn) set font-size:0 on table cells to close the gaps between columns and give the text inside its own size, so a
# zero size only hides the text it actually applies to. Unreadably small sizes count as zero, so "font-size:0" with
# "1px" text inside stays hidden. em and % are relative to the parent: inside a zero-size element they stay zero.
FONT_SIZE = re.compile(r"font-size\s*:\s*([\d.]+|[a-z-]+)\s*(px|pt|em|rem|%)?", re.I)
TINY_BELOW = {"px": 6.0, "pt": 5.0, "em": 0.4, "rem": 0.4, "%": 40.0}


def _tiny_font(style: str, parent_tiny: bool) -> bool:
    """Whether the text of an element with this style is too small to read (inherited if it sets no size)."""
    m = FONT_SIZE.search(style or "")
    if not m:
        return parent_tiny
    value, unit = m.group(1).lower(), (m.group(2) or "px").lower()
    if not (value[0].isdigit() or value[0] == "."):
        return parent_tiny if value in ("inherit", "unset", "smaller") else False    # medium, small, large, …
    try:
        tiny = float(value) < TINY_BELOW[unit]
    except ValueError:
        return parent_tiny
    return tiny or (parent_tiny and unit in ("em", "%"))


class _Visible(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[tuple[str, bool, bool]] = []  # (tag, hidden-from-here, its text too small to read)
        self.hidden_chars = 0

    def _hidden(self) -> bool:
        return any(h for _, h, _ in self.stack) or bool(self.stack and self.stack[-1][2])

    def _nl(self) -> None:
        if self.out and not self.out[-1].endswith("\n"):
            self.out.append("\n")

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        hidden = (tag in DROP_TAGS or "hidden" in a or bool(HIDDEN_STYLE.search(a.get("style", "")))
                  or a.get("aria-hidden") == "true" and tag not in ("img", "svg", "span", "i"))
        if tag in BLOCK_TAGS and not self._hidden():
            self._nl()
        if tag in VOID_TAGS:
            return
        self.stack.append((tag, hidden, _tiny_font(a.get("style", ""), bool(self.stack and self.stack[-1][2]))))

    def handle_startendtag(self, tag, attrs):
        if tag in BLOCK_TAGS and not self._hidden():
            self._nl()

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in BLOCK_TAGS and not self._hidden():
            self._nl()

    def handle_data(self, data):
        if self._hidden():
            if self.stack and self.stack[-1][0] not in ("script", "style", "head", "title"):
                self.hidden_chars += len(data.strip())
            elif self.stack and any(t not in DROP_TAGS for t, h, _ in self.stack if h):
                self.hidden_chars += len(data.strip())
            return
        self.out.append(data)


def html_visible_text(html: str) -> tuple[str, int]:
    p = _Visible()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - broken HTML: keep what we have
        pass
    return "".join(p.out), p.hidden_chars


def strip_invisible(text: str) -> tuple[str, int]:
    found = INVISIBLE.findall(text)
    text = INVISIBLE.sub("", text)
    # other control characters except newline and tab
    cleaned = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc")
    return cleaned, len(found) + (len(text) - len(cleaned))


def normalize_ws(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def cut_quotes(text: str) -> tuple[str, bool]:
    cut_at = len(text)
    for pat in QUOTE_HEADERS:
        m = pat.search(text)
        if m and m.start() > 0:
            cut_at = min(cut_at, m.start())
    out = text[:cut_at]
    lines = out.split("\n")
    kept = [ln for ln in lines if not ln.lstrip().startswith(">")]
    cut = cut_at < len(text) or len(kept) < len(lines)
    return "\n".join(kept).rstrip(), cut


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w{3,}", text.lower())}


def parts_differ(plain: str, html_text: str) -> float:
    """Share of words that appear in only one of the two parts (0 = same, 1 = completely different)."""
    a, b = _words(plain), _words(html_text)
    if len(a) < 20 or len(b) < 20:
        return 0.0
    return 1 - len(a & b) / len(a | b)


def clean_mail(text_body: str | None, html_body: str | None, subject: str | None = None) -> Cleaned:
    flags: dict = {}
    plain = text_body or ""
    if html_body:
        visible, hidden = html_visible_text(html_body)
        if hidden:
            flags["hidden_html_chars"] = hidden
        if plain.strip():
            diff = parts_differ(normalize_ws(plain), normalize_ws(visible))
            if diff > 0.5:
                flags["parts_differ"] = round(diff, 2)
        source = visible if visible.strip() else plain
    else:
        source = plain
    text, invisible = strip_invisible(source)
    if invisible:
        flags["invisible_chars"] = invisible
    text = normalize_ws(text)
    if is_forward(subject, text):
        flags["forwarded"] = True
    else:
        text, cut = cut_quotes(text)
        if cut:
            flags["quotes_cut"] = True
    text = normalize_ws(text)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rstrip() + " …"
        flags["truncated"] = True
    return Cleaned(text, flags)


def clean_line(value: str | None, limit: int = 300) -> str:
    """Subject or name: one line, invisible characters removed, length limited."""
    text, _ = strip_invisible(value or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]
