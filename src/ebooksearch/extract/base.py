"""Shared types and text helpers for the format extractors."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path


@dataclass(slots=True)
class Segment:
    """One paragraph of book text with where it came from."""

    text: str
    page: int | None = None  # 1-based, fixed-layout formats only
    chapter: str | None = None


@dataclass
class Extracted:
    status: str = "indexed"  # indexed | needs_ocr | drm
    error: str | None = None
    meta: dict = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)
    pages: int | None = None


class ExtractionError(Exception):
    """A book could not be parsed; the message is shown in the problems list."""


_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f­​﻿]")
_SPACES = re.compile(r"\s+")

# Characters PDFs emit for glyphs they cannot name: the replacement character
# (table-of-contents dot leaders, broken fonts) and the private-use area. Adobe's
# private-use small caps and old-style digits are real letters, so they are kept.
_UNMAPPED = {cp: " " for cp in range(0xE000, 0xF900)}
_UNMAPPED[0xFFFD] = " "
_UNMAPPED.update({0xF761 + i: chr(ord("a") + i) for i in range(26)})
_UNMAPPED.update({0xF730 + i: chr(ord("0") + i) for i in range(10)})


def unreadable_chars(text: str) -> int:
    """How many characters of raw extracted text carry no meaning."""
    return sum(1 for ch in text if ch == "�" or ("" <= ch <= "" and _UNMAPPED[ord(ch)] == " "))


def clean(text: str) -> str:
    """Normalise a paragraph: NFKC (expands ligatures), no control or unmapped chars, single spaces."""
    text = unicodedata.normalize("NFKC", text).translate(_UNMAPPED)
    text = _CONTROL.sub("", text)
    return _SPACES.sub(" ", text).strip()


def decode(data: bytes) -> str:
    """Decode bytes of unknown encoding."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    from charset_normalizer import from_bytes

    best = from_bytes(data[:2_000_000]).best()
    encoding = best.encoding if best else "latin-1"
    return data.decode(encoding, errors="replace")


# ---------------------------------------------------------------- metadata ----

_BAD_TITLE = re.compile(
    r"^(untitled|unknown|microsoft word|powerpoint|slide \d|document\d*$|title$|djvu document|safari$)|"
    r"\.(docx?|pdf|indd|qxd|tex|dvi|ps|rtf|pptx?|xlsx?|pmd|fm)$",
    re.I,
)
_JUNK_SUFFIX = re.compile(r"\s*[\(\[](z-lib(\.org)?|libgen[^)\]]*|b-ok[^)\]]*)[\)\]]", re.I)
# Download-site tags left at the end of file names: "… tlib", "… tlibrary sk 1lib sk tlib sk", "… PDFDrive 1".
_JUNK_TAIL = re.compile(
    r"(?:\s+(?:[tz]-?lib(?:rary)?(?:org|sk)?|1lib(?:sk)?|pdfdrive|libgen)(?:\s+(?:sk|org|com))?)+(?:\s+\d)?\s*$", re.I
)
_NOT_AUTHORS = {"administrator", "admin", "user", "owner", "unknown", "author", "anonymous", "none", "null",
                "default", "pc", "home", "scanner", "calibre"}


def sane_title(title: str | None) -> str | None:
    if not title:
        return None
    title = clean(title)
    if len(title) < 3 or not any(c.isalpha() for c in title) or _BAD_TITLE.search(title):
        return None
    return title


def split_authors(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    items = raw if isinstance(raw, list) else re.split(r"\s*(?:;|&|\band\b|\|)\s*", raw)
    out: list[str] = []
    for item in items:
        item = clean(item)
        parts = [p.strip() for p in item.split(",") if p.strip()]
        if len(parts) == 2 and all(len(p.split()) <= 2 for p in parts):
            names = [f"{parts[1]} {parts[0]}"]  # "Last, First"
        elif len(parts) > 2:
            names = parts  # "A B, C D, E F"
        else:
            names = [item]
        for name in names:
            name = name.strip(" ;,")
            wordy = sum(c.isalpha() or c in " .'-’" for c in name)
            # Reject software/user names and mis-encoded strings such as "4<8=8AB@0B>@".
            if (1 < len(name) <= 120 and wordy >= 0.8 * len(name) and name.casefold() not in _NOT_AUTHORS
                    and name not in out):
                out.append(name)
    return out[:20]


def sort_name(name: str) -> str:
    words = name.split()
    return name if len(words) < 2 else f"{words[-1]}, {' '.join(words[:-1])}"


def _looks_like_person(text: str) -> bool:
    words = text.replace(",", " ").split()
    return (
        1 < len(words) <= 4
        and not any(c.isdigit() for c in text)
        and all(w[0].isupper() for w in words)
    )


def from_filename(path: str | Path) -> tuple[str, list[str]]:
    """Guess (title, authors) from a file name such as 'Author Name - Title.pdf'."""
    stem = Path(path).stem
    stem = _JUNK_SUFFIX.sub("", stem)
    if " " not in stem:
        stem = stem.replace("_", " ").replace(".", " ")
    stem = clean(stem.replace("_", " ").replace("+", " "))
    stem = _JUNK_TAIL.sub("", stem) or stem
    parts = [p.strip() for p in stem.split(" - ")]
    if len(parts) == 2 and all(parts):
        if _looks_like_person(parts[0]):
            return parts[1], split_authors(parts[0])
        if _looks_like_person(parts[1]):
            return parts[0], split_authors(parts[1])
    return stem or Path(path).name, []


_ISBN = re.compile(r"ISBN(?:-1[03])?:?\s*((?:97[89][\s-]?)?(?:\d[\s-]?){9}[\dXx])")


def find_isbn(text: str) -> str | None:
    m = _ISBN.search(text)
    if not m:
        return None
    digits = re.sub(r"[\s-]", "", m.group(1)).upper()
    return digits if len(digits) in (10, 13) else None


def parse_year(value: str | None) -> int | None:
    if not value:
        return None
    m = re.search(r"(1[4-9]\d\d|20\d\d)", value)
    return int(m.group(1)) if m else None


# -------------------------------------------------------------------- HTML ----

_BLOCK = {
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "tr",
    "section", "article", "aside", "header", "footer", "figcaption", "dt", "dd",
    "table", "ul", "ol", "dl", "hr", "body", "title", "caption",
}
_HEADINGS = {"h1", "h2", "h3"}
_SKIP = {"script", "style", "head", "svg", "math", "nav"}


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[tuple[str, bool]] = []  # (text, is_heading)
        self.title: str | None = None
        self._buf: list[str] = []
        self._skip = 0
        self._heading = False
        self._in_title = False

    def _flush(self) -> None:
        text = clean("".join(self._buf))
        self._buf.clear()
        if text:
            self.paragraphs.append((text, self._heading))

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
            return
        if tag == "body":
            self._skip = 0  # tolerate an unclosed <head>
        if tag in _SKIP:
            self._skip += 1
        elif tag in _BLOCK:
            self._flush()
            self._heading = tag in _HEADINGS
        elif tag == "br":
            self._buf.append(" ")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK:
            self._flush()
            self._heading = False

    def handle_data(self, data):
        if self._in_title:
            self.title = clean((self.title or "") + data) or None
        elif not self._skip:
            self._buf.append(data)

    def close(self):
        super().close()
        self._flush()


def html_paragraphs(markup: str) -> tuple[list[tuple[str, bool]], str | None]:
    """Return ([(paragraph, is_heading), ...], <title>) for an (X)HTML document."""
    parser = _HTMLText()
    parser.feed(markup)
    parser.close()
    return parser.paragraphs, parser.title
