"""Plain text, Markdown and HTML files."""

from __future__ import annotations

import os
import re

from .base import Extracted, ExtractionError, Segment, clean, decode, html_paragraphs, sane_title

_PARA_BREAK = re.compile(r"\n[ \t]*\n+")
_MD_HEADING = re.compile(r"^#{1,3}\s+(.+?)\s*#*$")


def _read(path: str, max_mb: int) -> str:
    size = os.path.getsize(path)
    if size > max_mb * 1024 * 1024:
        raise ExtractionError(f"text file is {size / 1e6:.0f} MB, larger than the {max_mb} MB limit")
    with open(path, "rb") as fh:
        data = fh.read()
    if b"\x00" in data[:4096] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ExtractionError("binary data in a text file")
    return decode(data)


def extract_text(path: str, fmt: str, max_mb: int = 64) -> Extracted:
    raw = _read(path, max_mb)
    out = Extracted()

    if fmt == "html":
        paragraphs, title = html_paragraphs(raw)
        out.meta["title"] = sane_title(title)
        chapter = None
        for text, is_heading in paragraphs:
            if is_heading and len(text) <= 200:
                chapter = text
            out.segments.append(Segment(text, chapter=chapter))
        return out

    chapter = None
    for block in _PARA_BREAK.split(raw.replace("\r\n", "\n").replace("\r", "\n")):
        if fmt == "md":
            heading = _MD_HEADING.match(block.strip().split("\n", 1)[0])
            if heading:
                chapter = clean(heading.group(1))
                if out.meta.get("title") is None and block.lstrip().startswith("# "):
                    out.meta["title"] = sane_title(chapter)
        text = clean(block)
        if text:
            out.segments.append(Segment(text, chapter=chapter))
    return out
