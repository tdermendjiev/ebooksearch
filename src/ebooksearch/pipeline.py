"""Per-book work done in a worker process: extract, detect language, chunk."""

from __future__ import annotations

import re

from .chunker import chunk_segments
from .extract import ExtractionError, extract
from .extract.base import from_filename


def detect_language(sample: str) -> str | None:
    if len(sample) < 200:
        return None
    try:
        from langdetect import DetectorFactory, detect

        DetectorFactory.seed = 0
        return detect(sample).split("-")[0]
    except Exception:
        return None


def _weak_pdf_title(title: str, name_title: str) -> bool:
    """PDF metadata titles are often junk ("CHAPTER 1", "MergedFile", "00 Prelims 1094",
    a one-word slug). Trust the file name instead when it says more and shares nothing with them."""
    if len(name_title.split()) < 3:
        return False
    words = title.split()
    digits = sum(c.isdigit() for c in title) / len(title)
    if len(words) > 2 and digits < 0.2:
        return False
    name_words = set(re.findall(r"[^\W\d_]{4,}", name_title.casefold()))
    return not (set(re.findall(r"[^\W\d_]{4,}", title.casefold())) & name_words)


def process_file(path: str, fmt: str, opts: dict, ocr_path: str | None = None) -> dict:
    """Runs in a worker. Never raises for a bad book: returns status 'failed' instead.
    ocr_path: saved OCR text for a scanned PDF, used in place of its missing text layer."""
    try:
        extracted = extract(path, fmt, opts.get("max_text_file_mb", 64), ocr_path)
    except ExtractionError as exc:
        return {"status": "failed", "error": str(exc)}
    except MemoryError:
        return {"status": "failed", "error": "out of memory while parsing"}
    except Exception as exc:  # a parser bug must not stop the run
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]}

    meta = extracted.meta
    name_title, name_authors = from_filename(path)
    title = meta.get("title")
    if title and fmt == "pdf" and _weak_pdf_title(title, name_title):
        meta["title"] = title = None
    if not title:
        meta["title"] = name_title
        if not meta.get("authors"):
            meta["authors"] = name_authors
    meta.setdefault("authors", [])

    chunks, total_chars = chunk_segments(
        extracted.segments,
        opts.get("chunk_min_tokens", 300),
        opts.get("chunk_max_tokens", 500),
        opts.get("chunk_overlap", 0.15),
    )
    if chunks:
        # Sample the middle of the book: front matter is often in another language.
        mid = len(chunks) // 2
        sample = " ".join(c.text for c in chunks[mid:mid + 3])[:4000]
        detected = detect_language(sample)
        if detected:
            meta["language"] = detected

    status, error = extracted.status, extracted.error
    if status == "indexed" and not chunks:
        status, error = "failed", "no text could be extracted"
    return {
        "status": status,
        "error": error,
        "meta": meta,
        "pages": extracted.pages,
        "total_chars": total_chars,
        "chunks": [c.row() for c in chunks],
    }
