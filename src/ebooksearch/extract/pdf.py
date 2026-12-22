"""PDF text extraction with page numbers, running-header removal and scan detection."""

from __future__ import annotations

import re
from collections import Counter

from .base import (
    Extracted,
    ExtractionError,
    Segment,
    clean,
    find_isbn,
    sane_title,
    split_authors,
    unreadable_chars,
)

_MARGIN = 0.12  # top/bottom share of the page where headers and footers live
_DIGITS = re.compile(r"\d+")
_ROMAN = re.compile(r"^[ivxlcdm]+$", re.I)


def _margin_key(text: str) -> str:
    return _DIGITS.sub("#", text.casefold())


def _is_page_number(text: str) -> bool:
    core = text.strip(" -–—·.|[]()")
    return core.isdigit() or (len(core) <= 7 and bool(_ROMAN.match(core)))


_WORDS = re.compile(r"\w+")
_COMPOUNDS = re.compile(r"\w+-\w+")
_LINE_HYPHEN = re.compile("(\\w+)([-‐­]) ?\n(\\w+)")


def _dehyphenator(raw_blocks: list[str]):
    """Re-join words split across lines, using the book's own vocabulary to tell
    'employ-/ment' (one word) from 'well-/known' (a compound that keeps its hyphen)."""
    vocab: set[str] = set()
    compounds: set[str] = set()
    for raw in raw_blocks:
        folded = raw.casefold()
        vocab.update(_WORDS.findall(folded))
        compounds.update(_COMPOUNDS.findall(folded))

    def join(m: re.Match) -> str:
        head, hyphen, tail = m.group(1), m.group(2), m.group(3)
        if hyphen == "­":
            return head + tail
        if not tail[0].islower():  # "Jean-/Paul", "pre-/2008"
            return f"{head}-{tail}"
        if (head + tail).casefold() in vocab:
            return head + tail
        if f"{head}-{tail}".casefold() in compounds:
            return f"{head}-{tail}"
        return head + tail

    return lambda raw: _LINE_HYPHEN.sub(join, raw)


def text_flags() -> int:
    import pymupdf

    return pymupdf.TEXT_DEHYPHENATE | pymupdf.TEXT_MEDIABOX_CLIP


def page_blocks(page, textpage=None) -> list[tuple[str, bool]]:
    """A page's text blocks as (raw text, sits in the top or bottom margin)."""
    height = page.rect.height or 1.0
    return [
        (text, y1 <= height * _MARGIN or y0 >= height * (1 - _MARGIN))
        for x0, y0, x1, y1, text, _no, kind in page.get_text("blocks", flags=text_flags(), textpage=textpage)
        if kind == 0
    ]


def _load_ocr(ocr_path: str) -> list:
    """Pages read by `ebooksearch ocr`: per page a list of [text, in_margin], or None to keep the page's own text."""
    import gzip
    import json

    try:
        with gzip.open(ocr_path, "rt", encoding="utf-8") as fh:
            return json.load(fh)["pages"]
    except (OSError, ValueError, KeyError) as exc:
        raise ExtractionError(f"cannot read the saved OCR text: {exc}") from exc


def extract_pdf(path: str, ocr_path: str | None = None) -> Extracted:
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    try:
        doc = pymupdf.open(path)
    except Exception as exc:  # corrupt or not really a PDF
        raise ExtractionError(f"cannot open PDF: {exc}") from exc

    with doc:
        if doc.needs_pass and not doc.authenticate(""):
            return Extracted(status="drm", error="password-protected PDF")

        info = doc.metadata or {}
        meta = {
            "title": sane_title(info.get("title")),
            "authors": split_authors(info.get("author")),
        }
        n_pages = doc.page_count

        # Chapter per page from the outline (top two levels).
        toc: list[tuple[int, str]] = []
        try:
            for level, title, page_no, *_ in doc.get_toc(simple=True):
                title = clean(title)
                if level <= 2 and title and page_no >= 1:
                    toc.append((page_no, title))
        except Exception:
            pass
        toc.sort(key=lambda t: t[0])

        ocr_pages = _load_ocr(ocr_path) if ocr_path else []
        raw_pages: list[tuple[list[tuple[str, bool]], bool]] = []  # per page: ([(raw, near_edge)], has_images)
        for number, page in enumerate(doc):
            read = ocr_pages[number] if number < len(ocr_pages) else None
            if read is not None:
                raw_pages.append(([(text, bool(edge)) for text, edge in read], False))
            else:
                raw_pages.append((page_blocks(page), bool(page.get_images())))

    all_raw = [raw for blocks, _ in raw_pages for raw, _ in blocks]
    raw_chars = sum(len(raw) - raw.count(" ") - raw.count("\n") for raw in all_raw)
    garbage = sum(unreadable_chars(raw) for raw in all_raw)
    if raw_chars and garbage > 0.3 * raw_chars:
        return Extracted(
            status="needs_ocr", pages=n_pages, meta=meta,
            error="the text layer is unreadable (broken font encoding)",
        )
    dehyphenate = _dehyphenator(all_raw)
    del all_raw

    pages: list[list[tuple[str, bool]]] = []  # per page: [(text, in_margin)]
    textless_with_images = 0
    for raw_blocks, has_images in raw_pages:
        blocks: list[tuple[str, bool]] = []
        chars = 0
        for raw, near_edge in raw_blocks:
            text = clean(dehyphenate(raw))
            if not text:
                continue
            chars += len(text)
            blocks.append((text, near_edge and len(text) <= 150))
        if chars < 25 and has_images:
            textless_with_images += 1
        pages.append(blocks)
    del raw_pages

    # Running headers/footers: short margin blocks whose digit-normalised text
    # repeats on several pages. Bare page numbers in the margin always go.
    repeats = Counter(
        key for blocks in pages for key in {_margin_key(t) for t, m in blocks if m}
    )
    # Boilerplate placed outside the margin band (deep footers, side notes): the
    # same short line on a third of all pages is not body text wherever it sits.
    everywhere = Counter(
        key for blocks in pages for key in {_margin_key(t) for t, _ in blocks if len(t) <= 150}
    )
    boilerplate_pages = max(8, 0.3 * len(pages))
    segments: list[Segment] = []
    toc_i, chapter = 0, None
    for page_no, blocks in enumerate(pages, start=1):
        while toc_i < len(toc) and toc[toc_i][0] <= page_no:
            chapter = toc[toc_i][1]
            toc_i += 1
        last = len(blocks) - 1
        for position, (text, in_margin) in enumerate(blocks):
            if position in (0, last) and len(text) <= 6 and _is_page_number(text):
                continue  # page number as the first or last thing on the page
            if len(text) <= 150 and everywhere[_margin_key(text)] >= boilerplate_pages:
                continue
            if in_margin and (_is_page_number(text) or repeats[_margin_key(text)] >= 3):
                continue
            # Some PDFs (double-spaced papers, narrow columns) give every line its own
            # block: a block that plainly continues the previous one is the same paragraph.
            previous = segments[-1] if segments else None
            if (previous and previous.page == page_no and text[0].islower()
                    and previous.text[-1] not in ".!?:;…\"”»)]"):
                previous.text = clean(dehyphenate(previous.text + "\n" + text))
                continue
            segments.append(Segment(text, page=page_no, chapter=chapter))

    out = Extracted(meta=meta, segments=segments, pages=n_pages)
    total_chars = sum(len(s.text) for s in segments)
    if ocr_path:
        if total_chars < 200:
            out.status = "needs_ocr"
            out.error = "OCR found no readable text (the pages may be pictures, or in a language that is not set up)"
    elif n_pages and (textless_with_images > n_pages / 2 or (total_chars < 200 and textless_with_images)):
        out.status = "needs_ocr"
        out.error = f"{textless_with_images} of {n_pages} pages are scans without a text layer"
    elif n_pages >= 3 and total_chars < 100 * n_pages:
        out.status = "needs_ocr"
        out.error = f"almost no text: {total_chars // n_pages} characters per page over {n_pages} pages"
    front = " ".join(s.text for s in segments[:200])[:30_000]
    meta["isbn"] = find_isbn(front)
    return out
