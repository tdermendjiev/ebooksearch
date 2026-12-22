"""OCR for scanned PDFs: read the page images with Tesseract and save the text.

PyMuPDF has Tesseract built in, so only its language data files are needed; they are
downloaded once to <data_dir>/tessdata. The text of each book is saved under
<data_dir>/ocr/<content hash>.json.gz, and the normal indexer uses it in place of the
missing text layer, so a rebuild never repeats the OCR. Book files are only read.
"""

from __future__ import annotations

import gzip
import json
import multiprocessing
import os
import re
import sqlite3
import time
import urllib.request
from concurrent.futures import FIRST_COMPLETED, TimeoutError as FutureTimeout, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .config import Config
from .extract.base import unreadable_chars

TESSDATA_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/{lang}.traineddata"
DPI = 300
PAGES_PER_TASK = 4
PAGE_TIMEOUT = 90  # seconds per page before the worker is killed
_LANG = re.compile(r"^[A-Za-z_]{3,20}$")
_WORDY = re.compile(r"[^\W_]")

# langdetect code -> Tesseract code, for picking one language per book.
ISO_TO_TESS = {
    "en": "eng", "bg": "bul", "fr": "fra", "de": "deu", "es": "spa", "it": "ita", "pt": "por", "nl": "nld",
    "ru": "rus", "uk": "ukr", "mk": "mkd", "pl": "pol", "cs": "ces", "sk": "slk", "ro": "ron", "hu": "hun",
    "el": "ell", "tr": "tur", "sv": "swe", "da": "dan", "no": "nor", "fi": "fin", "hr": "hrv", "sl": "slv",
    "ca": "cat", "la": "lat",
}


class OcrError(Exception):
    """OCR cannot run; the message says what to do."""


# ----------------------------------------------------------- language data ----


def tessdata_dir(cfg: Config) -> Path:
    return cfg.data_dir / "tessdata"


def _has_all(folder: str | os.PathLike, languages: list[str]) -> bool:
    return all(os.path.isfile(os.path.join(folder, f"{lang}.traineddata")) for lang in languages)


def find_tessdata(cfg: Config, languages: list[str]) -> str | None:
    """The folder that holds the data for all these languages: ours, or a system Tesseract's."""
    own = tessdata_dir(cfg)
    if _has_all(own, languages):
        return str(own)
    try:
        import pymupdf

        system = pymupdf.get_tessdata()
    except Exception:
        system = None
    return system if system and _has_all(system, languages) else None


def ensure_languages(cfg: Config, languages: list[str], say: Callable[[str], None] = lambda _line: None) -> str:
    """Return the language data folder, downloading what is missing (a few MB per language)."""
    bad = [lang for lang in languages if not _LANG.match(lang)]
    if bad or not languages:
        raise OcrError(f"ocr_languages must be Tesseract language codes such as eng, bul, fra; got {bad or 'nothing'}")
    found = find_tessdata(cfg, languages)
    if found:
        return found
    own = tessdata_dir(cfg)
    own.mkdir(parents=True, exist_ok=True)
    for lang in languages:
        target = own / f"{lang}.traineddata"
        if target.is_file():
            continue
        url = TESSDATA_URL.format(lang=lang)
        say(f"Downloading OCR language data for '{lang}'")
        part = target.with_suffix(".part")
        try:
            with urllib.request.urlopen(url, timeout=60) as response, open(part, "wb") as fh:
                while block := response.read(1 << 20):
                    fh.write(block)
            os.replace(part, target)
        except Exception as exc:
            part.unlink(missing_ok=True)
            raise OcrError(
                f"could not download the OCR language data for '{lang}' ({exc}). Check the language code and the"
                f" network, or put {lang}.traineddata from {url} into {own}"
            ) from exc
    return str(own)


# ------------------------------------------------------------ in a worker ----


def _has_text_layer(page) -> bool:
    """A page whose own text is usable is left alone."""
    from .extract.pdf import text_flags

    text = page.get_text("text", flags=text_flags())
    chars = len(text) - text.count(" ") - text.count("\n")
    return chars >= 200 and unreadable_chars(text) <= 0.3 * chars


def _read_page(page, language: str, tessdata: str) -> list[list]:
    from .extract.pdf import page_blocks, text_flags

    textpage = page.get_textpage_ocr(flags=text_flags(), language=language, dpi=DPI, full=True, tessdata=tessdata)
    blocks = []
    for text, in_margin in page_blocks(page, textpage):
        solid = len(text) - text.count(" ") - text.count("\n")
        # Pictures and diagrams come out as stray punctuation.
        if solid and len(_WORDY.findall(text)) >= 0.5 * solid:
            blocks.append([text, int(in_margin)])
    return blocks


def _open(path: str):
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    if multiprocessing.current_process().name != "MainProcess":
        # Tesseract prints its own remarks ("Line cannot be recognized!!") over the progress line.
        with open(os.devnull, "w") as null:
            os.dup2(null.fileno(), 2)
    return pymupdf.open(path)


def ocr_pages(path: str, start: int, stop: int, language: str, tessdata: str) -> tuple[list, int, str | None]:
    """Read pages [start, stop). Per page: None (it has its own text) or its blocks.
    Also returns how many pages could not be read, and the first reason."""
    pages: list = []
    failed, reason = 0, None
    with _open(path) as doc:
        for number in range(start, stop):
            try:
                page = doc[number]
                pages.append(None if _has_text_layer(page) else _read_page(page, language, tessdata))
            except Exception as exc:
                pages.append([])
                failed += 1
                reason = reason or f"{type(exc).__name__}: {exc}"[:300]
    return pages, failed, reason


def detect_book_language(path: str, n_pages: int, language: str, tessdata: str) -> str | None:
    """Read a few pages from the middle with every configured language and say which one it is."""
    from .extract.pdf import page_blocks
    from .pipeline import detect_language

    sample = []
    with _open(path) as doc:
        for number in sorted({int(n_pages * share) for share in (0.3, 0.5, 0.7)}):
            try:
                page = doc[min(number, n_pages - 1)]
                blocks = page_blocks(page) if _has_text_layer(page) else _read_page(page, language, tessdata)
                sample.append(" ".join(text for text, _ in blocks))
            except Exception:
                continue
    return detect_language(" ".join(sample)[:6000])


def language_for(detected: str | None, languages: list[str]) -> str:
    """One language (plus English for the odd foreign term) reads better and faster than all at once."""
    tess = ISO_TO_TESS.get(detected or "")
    if tess in languages:
        return tess if tess == "eng" or "eng" not in languages else f"{tess}+eng"
    return "+".join(languages)


# ----------------------------------------------------------------- the run ----


def cache_path(cfg: Config, book_hash: str) -> Path:
    return cfg.ocr_dir / f"{book_hash}.json.gz"


def pending(conn: sqlite3.Connection, cfg: Config, redo: bool = False, book_ids: Iterable[int] | None = None) -> list:
    """Scanned PDFs that have not been through OCR. redo: also those that have. book_ids: exactly these."""
    rows = conn.execute(
        "SELECT b.id, b.hash, b.pages, b.title, b.index_status,"
        " (SELECT path FROM files f WHERE f.book_id=b.id ORDER BY f.id LIMIT 1) AS path"
        " FROM books b WHERE b.deleted_at IS NULL AND b.format='pdf' ORDER BY b.pages, b.id"
    ).fetchall()
    wanted = set(book_ids) if book_ids else None
    out = []
    for row in rows:
        if not row["path"]:
            continue
        if wanted is not None:
            if row["id"] in wanted:
                out.append(row)
            continue
        done = cache_path(cfg, row["hash"]).is_file()
        if (row["index_status"] == "needs_ocr" and (redo or not done)) or (redo and done):
            out.append(row)
    return out


@dataclass
class OcrStats:
    total_books: int = 0
    total_pages: int = 0
    books: int = 0
    pages: int = 0
    failed_pages: int = 0
    seconds: float = 0.0
    interrupted: bool = False
    errors: list[str] = field(default_factory=list)  # one line per book that could not be read at all


class _Book:
    def __init__(self, row, n_pages: int):
        self.row, self.n_pages = row, n_pages
        self.language = ""
        self.pages: list = [None] * n_pages
        self.left = n_pages
        self.read = self.failed = 0
        self.reason: str | None = None


def _page_count(path: str) -> int:
    try:
        with _open(path) as doc:
            return doc.page_count
    except Exception:
        return 0


def _in_pool(pool, tasks: Iterable[tuple], window: int, should_stop):
    """Run (key, function, args, timeout) tasks a bounded number at a time; yield (key, result, error)."""
    from pebble import ProcessExpired

    queue = iter(tasks)
    in_flight: dict = {}
    while True:
        if should_stop and should_stop():
            raise KeyboardInterrupt
        while len(in_flight) < window:
            task = next(queue, None)
            if task is None:
                break
            key, function, args, timeout = task
            in_flight[pool.schedule(function, args=args, timeout=timeout)] = key
        if not in_flight:
            return
        finished, _ = wait(in_flight, timeout=1.0, return_when=FIRST_COMPLETED)
        for future in finished:
            key = in_flight.pop(future)
            try:
                yield key, future.result(), None
            except FutureTimeout:
                yield key, None, "timed out"
            except ProcessExpired as exc:
                yield key, None, f"the OCR engine crashed (exit code {exc.exitcode})"
            except Exception as exc:
                yield key, None, f"{type(exc).__name__}: {exc}"[:300]


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    books: list,
    progress: Callable[[OcrStats, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    languages: list[str] | None = None,
    say: Callable[[str], None] = lambda _line: None,
) -> OcrStats:
    """OCR these books (rows from pending()) and queue each finished one for indexing.
    Safe to interrupt: a book is either saved whole or not at all."""
    from pebble import ProcessPool

    languages = list(languages or cfg.ocr_languages)
    tessdata = ensure_languages(cfg, languages, say)
    todo = [_Book(row, row["pages"] or _page_count(row["path"])) for row in books]
    stats = OcrStats(total_books=len(todo), total_pages=sum(b.n_pages for b in todo))
    for book in [b for b in todo if not b.n_pages]:
        stats.errors.append(f"{book.row['path']}: cannot be opened")
    todo = [b for b in todo if b.n_pages]
    if not todo:
        return stats

    started = time.monotonic()
    workers = max(1, min(cfg.workers, -(-stats.total_pages // PAGES_PER_TASK)))
    # Tesseract's own threads only fight with our one-process-per-core.
    thread_limit = os.environ.get("OMP_THREAD_LIMIT")
    os.environ["OMP_THREAD_LIMIT"] = "1"
    # "spawn": see indexer.index_pending.
    pool = ProcessPool(max_workers=workers, max_tasks=100, context=multiprocessing.get_context("spawn"))
    try:
        every = "+".join(languages)
        if len(languages) > 1:
            say("Working out the language of each book")
            detect = ((book, detect_book_language, (book.row["path"], book.n_pages, every, tessdata), PAGE_TIMEOUT * 3)
                      for book in todo)
            for book, detected, _error in _in_pool(pool, detect, workers, should_stop):
                book.language = language_for(detected, languages)
        for book in todo:
            book.language = book.language or every

        def page_tasks():
            for book in todo:
                for start in range(0, book.n_pages, PAGES_PER_TASK):
                    stop = min(start + PAGES_PER_TASK, book.n_pages)
                    yield ((book, start, stop), ocr_pages, (book.row["path"], start, stop, book.language, tessdata),
                           PAGE_TIMEOUT * (stop - start))

        for (book, start, stop), result, error in _in_pool(pool, page_tasks(), workers * 2, should_stop):
            if error:
                pages, failed, reason = [[] for _ in range(start, stop)], stop - start, error
            else:
                pages, failed, reason = result
            book.pages[start:stop] = pages
            book.read += sum(page is not None for page in pages)
            book.failed += failed
            book.reason = book.reason or reason
            book.left -= stop - start
            stats.pages += stop - start
            if not book.left:
                _finish(conn, cfg, book, stats)
            stats.seconds = time.monotonic() - started
            if progress:
                progress(stats, book.row["path"])
    except KeyboardInterrupt:
        stats.interrupted = True
        pool.stop()
    else:
        pool.close()
    finally:
        pool.join(timeout=10)
        if thread_limit is None:
            os.environ.pop("OMP_THREAD_LIMIT", None)
        else:
            os.environ["OMP_THREAD_LIMIT"] = thread_limit
    stats.seconds = time.monotonic() - started
    return stats


def _finish(conn: sqlite3.Connection, cfg: Config, book: _Book, stats: OcrStats) -> None:
    if book.read and book.failed >= book.read:  # nothing worked: a setup problem, not an unreadable book
        stats.errors.append(f"{book.row['path']}: {book.reason}")
        return
    stats.failed_pages += book.failed
    target = cache_path(cfg, book.row["hash"])
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    with gzip.open(part, "wt", encoding="utf-8") as fh:
        json.dump({"version": 1, "languages": book.language, "dpi": DPI, "failed_pages": book.failed,
                   "pages": book.pages}, fh, ensure_ascii=False)
    os.replace(part, target)
    conn.execute("UPDATE books SET index_status='pending', index_error=NULL WHERE id=?", (book.row["id"],))
    conn.commit()
    stats.books += 1
