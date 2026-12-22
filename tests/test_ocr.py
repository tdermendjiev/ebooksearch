"""OCR: scanned PDFs are found, read, indexed from the saved text, and stay read across a rebuild."""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from ebooksearch import ocr
from ebooksearch.config import Config
from ebooksearch.db import connect
from ebooksearch.indexer import add_root, index_pending, reset_index, scan
from ebooksearch.search import search
from ebooksearch.web.app import create_app

LINES = [
    "The harbour lay quiet under a pale sky while the fishermen",
    "mended their nets and nobody spoke of the storm that had",
    "passed, yet everyone remembered it well enough to be afraid.",
]
SECRET = "A crimson salamander guarded the forgotten manuscript."


def make_scan(path: Path, pages: int = 4, secret_page: int = 3) -> None:
    """A PDF whose pages are pictures of text, like a scanned book."""
    out = pymupdf.open()
    for number in range(1, pages + 1):
        typeset = pymupdf.open()
        page = typeset.new_page()
        lines = LINES * 4 + ([SECRET] if number == secret_page else []) + LINES * 2
        for row, line in enumerate(lines):
            page.insert_text((72, 100 + 24 * row), line, fontsize=14)
        picture = page.get_pixmap(dpi=150)
        out.new_page().insert_image(pymupdf.Rect(0, 0, 595, 842), pixmap=picture)
    out.save(path)


@pytest.fixture()
def scans(tmp_path):
    books = tmp_path / "books"
    books.mkdir()
    make_scan(books / "scanned.pdf")
    cfg = Config(data_dir=tmp_path / "data", workers=2)
    conn = connect(cfg.db_path)
    add_root(conn, str(books))
    scan(conn, cfg)
    index_pending(conn, cfg)
    return conn, cfg


def _status(conn) -> tuple:
    return tuple(conn.execute("SELECT index_status, index_error FROM books").fetchone())


def _save(cfg, conn, pages: list) -> None:
    target = ocr.cache_path(cfg, conn.execute("SELECT hash FROM books").fetchone()[0])
    target.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(target, "wt", encoding="utf-8") as fh:
        json.dump({"version": 1, "pages": pages}, fh)
    conn.execute("UPDATE books SET index_status='pending'")
    conn.commit()


def test_saved_ocr_text_is_indexed_with_pages_and_survives_a_rebuild(scans):
    conn, cfg = scans
    assert _status(conn)[0] == "needs_ocr"
    assert [row["title"] for row in ocr.pending(conn, cfg)] == ["scanned"]

    body = "\n".join(LINES * 6) + "\n"
    pages = [[["Running Head\n", 1], [body, 0], [f"{n}\n", 1]] for n in range(1, 5)]
    pages[2].insert(2, ["The lighthouse keeper buried a brass sex-\ntant beneath the fig tree.\n", 0])
    _save(cfg, conn, pages)
    assert index_pending(conn, cfg).indexed == 1
    assert ocr.pending(conn, cfg) == []  # done; only --redo reads it again
    assert len(ocr.pending(conn, cfg, redo=True)) == 1

    hit = search(conn, '"brass sextant"').hits[0]  # the line-end hyphen is joined
    assert hit.page == 3
    assert not search(conn, '"running head"').hits  # repeated headers are dropped as for any PDF

    reset_index(conn)
    scan(conn, cfg)
    assert index_pending(conn, cfg).indexed == 1  # no second OCR needed
    assert search(conn, "sextant").hits[0].page == 3


def test_ocr_that_finds_nothing_is_reported_and_not_retried(scans):
    conn, cfg = scans
    _save(cfg, conn, [[], [], [], []])
    assert index_pending(conn, cfg).needs_ocr == 1
    status, error = _status(conn)
    assert status == "needs_ocr" and "OCR found no readable text" in error
    assert ocr.pending(conn, cfg) == []


def test_one_language_per_book():
    assert ocr.language_for("bg", ["eng", "bul", "fra"]) == "bul+eng"
    assert ocr.language_for("en", ["eng", "bul"]) == "eng"
    assert ocr.language_for("fr", ["fra"]) == "fra"
    assert ocr.language_for(None, ["eng", "bul"]) == "eng+bul"  # unknown: try them all
    assert ocr.language_for("de", ["eng", "bul"]) == "eng+bul"


def test_missing_language_data_is_explained(scans, monkeypatch):
    conn, cfg = scans
    with pytest.raises(ocr.OcrError, match="language codes"):
        ocr.ensure_languages(cfg, ["../etc"])

    def offline(*_args, **_kwargs):
        raise OSError("no network")

    monkeypatch.setattr(ocr.urllib.request, "urlopen", offline)
    monkeypatch.setattr(ocr, "find_tessdata", lambda *_: None)
    with pytest.raises(ocr.OcrError, match="could not download"):
        ocr.run(conn, cfg, ocr.pending(conn, cfg), languages=["xyz"])
    assert _status(conn)[0] == "needs_ocr" and not list(ocr.tessdata_dir(cfg).glob("*"))


def test_settings_page_offers_ocr(scans):
    conn, cfg = scans
    client = TestClient(create_app(cfg), base_url="http://localhost:8765")
    assert 'id="btn-ocr"' in client.get("/settings").text
    _save(cfg, conn, [[], [], [], []])
    index_pending(conn, cfg)
    assert 'id="btn-ocr"' not in client.get("/settings").text


def _tessdata() -> str:
    try:
        return pymupdf.get_tessdata() or ""
    except Exception:
        return ""


@pytest.mark.skipif(not os.path.isfile(os.path.join(_tessdata(), "eng.traineddata")),
                    reason="needs Tesseract's English data: install tesseract-ocr or set TESSDATA_PREFIX")
def test_real_ocr_end_to_end(scans):
    conn, cfg = scans
    seen = []
    stats = ocr.run(conn, cfg, ocr.pending(conn, cfg), progress=lambda s, path: seen.append(s.pages))
    assert (stats.books, stats.pages, stats.failed_pages, stats.errors) == (1, 4, 0, [])
    assert seen[-1] == 4
    assert index_pending(conn, cfg).indexed == 1
    hit = search(conn, '"crimson salamander"').hits[0]
    assert hit.page == 3
    assert conn.execute("SELECT language FROM books").fetchone()[0] == "en"
