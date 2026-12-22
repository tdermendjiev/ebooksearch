"""Format extractors: file -> metadata + paragraphs with page/chapter."""

from __future__ import annotations

from .base import Extracted, ExtractionError, Segment

__all__ = ["Extracted", "ExtractionError", "Segment", "extract"]


def extract(path: str, fmt: str, max_text_file_mb: int = 64, ocr_path: str | None = None) -> Extracted:
    if fmt == "pdf":
        from .pdf import extract_pdf

        return extract_pdf(path, ocr_path)
    if fmt == "epub":
        from .epub import extract_epub

        return extract_epub(path)
    if fmt in ("txt", "md", "html"):
        from .text import extract_text

        return extract_text(path, fmt, max_text_file_mb)
    raise ExtractionError(f"no extractor for format {fmt!r}")
