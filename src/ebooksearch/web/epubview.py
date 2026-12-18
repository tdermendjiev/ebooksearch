"""Serving an EPUB (a zip or an unpacked folder) to the browser, file by file.

The book's own pages are shown as they are, but with scripts and every request
to another machine blocked, so opening a book can never send anything anywhere.
"""

from __future__ import annotations

import mimetypes
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from functools import lru_cache

from ..extract import epub
from ..extract.base import decode

SAFE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self' data:; script-src 'none'; object-src 'none'; style-src 'self' 'unsafe-inline'; "
        "form-action 'none'; frame-ancestors 'self'; base-uri 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, max-age=3600",
}

_XHTML_ROOT = "{http://www.w3.org/1999/xhtml}html"
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_SELF_CLOSED = re.compile(r"<([A-Za-z][\w:.-]*)((?:\s[^<>]*?)?)\s*/>")
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>")
_NEEDLE = 60


def reading_order(path: str) -> list[tuple[str, str | None, str]]:
    """[(file inside the book, TOC title, plain text)]; cached until the book changes on disk."""
    return _reading_order(path, os.stat(path).st_mtime_ns)


@lru_cache(maxsize=4)
def _reading_order(path: str, _mtime: int):
    return epub.reading_order(path)


def squash(text: str) -> str:
    """Text with all white space removed, the form passages are compared in (also in reader.js)."""
    return "".join(unicodedata.normalize("NFKC", text).split())


def locate(items, chunk_text: str) -> tuple[int, dict] | None:
    """Which chapter file holds this passage, and what the page should look for to scroll to it."""
    text = squash(chunk_text)
    if not text:
        return None
    squashed = None
    for offset in (0, len(text) // 3, 2 * len(text) // 3):
        needle = text[offset:offset + _NEEDLE]
        if len(needle) < 12:
            continue
        if squashed is None:
            squashed = [squash(body) for _path, _title, body in items]
        for index, body in enumerate(squashed):
            if needle in body:
                return index, {"needle": needle, "before": offset, "length": len(text)}
    return None


def member(path: str, name: str) -> tuple[bytes, str]:
    data = epub.read_member(path, name)
    media = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if name.lower().endswith((".xhtml", ".html", ".htm", ".xml")) and media != "image/svg+xml":
        if name.lower().endswith(".xml") and b"<html" not in data[:4000].lower():
            return data, "text/plain; charset=utf-8"
        return _page(data)
    if media in ("text/javascript", "application/javascript"):  # never run; CSP blocks it anyway
        media = "text/plain"
    if media.startswith("text/") and "charset" not in media:
        media += "; charset=utf-8"
    return data, media


def _page(data: bytes) -> tuple[bytes, str]:
    """A chapter. Well-formed XHTML is served as such; anything else as forgiving HTML."""
    try:
        if ET.fromstring(data).tag == _XHTML_ROOT:
            return data, "application/xhtml+xml"
    except ET.ParseError:
        pass
    # As HTML, <title/> or <div/> would swallow the rest of the page: spell them out.
    markup = _XML_DECL.sub("", decode(data), count=1)
    markup = _SELF_CLOSED.sub(
        lambda m: m.group(0) if m.group(1).lower() in _VOID else f"<{m.group(1)}{m.group(2)}></{m.group(1)}>",
        markup)
    return markup.encode("utf-8"), "text/html; charset=utf-8"
