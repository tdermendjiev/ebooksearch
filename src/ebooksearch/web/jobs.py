"""Background indexing for the web app: scan -> extract + keyword index -> embed.

One job at a time. Progress is kept in a plain dict the UI polls; pausing sets a
flag that the indexer checks between books, so it stops cleanly and can resume.
"""

from __future__ import annotations

import threading
import time
import traceback

from ..config import Config
from ..db import connect
from ..indexer import finish_index, index_pending, reset_index, scan


class IndexJob:
    def __init__(self, cfg: Config, get_semantic, semantic_error=lambda: None):
        self.cfg = cfg
        self.semantic_error = semantic_error
        self.get_semantic = get_semantic  # callable returning vectors.Semantic or None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._again = False
        self._lock = threading.Lock()
        self.state: dict = {"phase": "idle", "message": "", "done": 0, "total": 0, "rate": 0.0,
                            "eta": 0, "current": "", "error": None, "finished_at": None}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, rebuild: bool = False, ocr: bool = False) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            self.state.update(phase="scanning", message="Looking for new and changed books", done=0, total=0,
                              rate=0.0, eta=0, current="", error=None)
            self._again = False
            self._thread = threading.Thread(target=self._loop, args=(rebuild, ocr), daemon=True, name="index-job")
            self._thread.start()
            return True

    def request(self) -> None:
        """Index what is new: now, or right after the run in progress (which may already be past its scan)."""
        if not self.start():
            self._again = True
            if not self.running:  # it finished in between
                self.start()

    def _loop(self, rebuild: bool, ocr: bool) -> None:
        self._run(rebuild, ocr)
        while self._again and not self._stop.is_set():
            self._again = False
            self.state.update(phase="scanning", message="Looking for new and changed books", done=0, total=0,
                              rate=0.0, eta=0, current="", error=None)
            self._run(False)

    def pause(self) -> None:
        if self.running:
            self._again = False
            self._stop.set()
            self.state["message"] = "Pausing after the current book…"

    def _read_scans(self, conn) -> str:
        """OCR the scanned PDFs; the books it reads are then indexed like new ones."""
        from .. import ocr

        state = self.state
        books = ocr.pending(conn, self.cfg)
        if not books:
            return "No scanned books are waiting for OCR. "
        state.update(phase="ocr", message=f"Reading {len(books)} scanned books (OCR)", unit="pages")

        def on_pages(s, path):
            rate = s.pages / s.seconds if s.seconds else 0
            state.update(done=s.pages, total=s.total_pages, current=path, rate=0,
                         eta=int((s.total_pages - s.pages) / rate) if rate else 0,
                         message=f"Reading scanned books (OCR): {s.books} of {s.total_books} done")

        stats = ocr.run(conn, self.cfg, books, on_pages, should_stop=self._stop.is_set,
                        say=lambda line: state.update(message=line))
        state.update(done=0, total=0, eta=0, current="")
        line = f"OCR: read {stats.pages:,} pages of {stats.books} scanned books"
        if stats.errors:
            line += f"; {len(stats.errors)} could not be read ({stats.errors[0]})"
        return line + ". "

    def _run(self, rebuild: bool, ocr: bool = False) -> None:
        state = self.state
        try:
            conn = connect(self.cfg.db_path)
            ocr_line = self._read_scans(conn) if ocr else ""
            if rebuild:
                state["message"] = "Wiping the text index (catalogue is kept)"
                reset_index(conn)
            stats = scan(conn, self.cfg, lambda msg: state.update(message=msg))
            scan_line = (f"{stats.new} new, {stats.changed} changed, {stats.relocated} moved, "
                         f"{stats.removed} removed")
            if stats.skipped_roots:
                scan_line += f"; unreachable: {', '.join(stats.skipped_roots)}"

            def on_book(s, path):
                rate = s.done / s.seconds if s.seconds else 0
                state.update(done=s.done, total=s.total, current=path, rate=round(s.chunks / (s.seconds or 1)),
                             eta=int((s.total - s.done) / rate) if rate else 0)

            state.update(phase="extracting", message=f"Reading books ({scan_line})", unit="books")
            result = index_pending(conn, self.cfg, on_book, should_stop=self._stop.is_set)
            finish_index(conn, result.chunks)
            summary = f"{ocr_line}Scan: {scan_line}. Indexed {result.indexed} books"
            if result.failed or result.needs_ocr:
                summary += f" ({result.failed} failed, {result.needs_ocr} need OCR)"

            if not result.interrupted and not self._stop.is_set():
                waiting = conn.execute(
                    "SELECT count(*) FROM books WHERE embedded=0 AND n_chunks>0 AND deleted_at IS NULL"
                ).fetchone()[0]
                stale = conn.execute(
                    "SELECT 1 FROM books WHERE embedded=1 AND (deleted_at IS NOT NULL OR n_chunks=0)"
                ).fetchone()
                if waiting or stale:
                    state.update(phase="embedding", message="Loading the embedding model", done=0, total=0,
                                 current="", unit="passages")
                    semantic = self.get_semantic(wait=True)
                    if semantic is None:
                        summary += (". Semantic index skipped: the embedding model could not be loaded"
                                    f" ({self.semantic_error() or 'unknown reason'})")
                    else:
                        from ..vectors import embed_pending

                        def on_group(s):
                            rate = s.chunks / s.seconds if s.seconds else 0
                            state.update(done=s.chunks, total=s.total_chunks, rate=round(rate),
                                         eta=int((s.total_chunks - s.chunks) / rate) if rate else 0,
                                         message=f"Embedding passages ({s.books}/{s.total_books} books)")

                        embedded = embed_pending(conn, semantic.store, semantic.embedder, on_group,
                                                 should_stop=self._stop.is_set)
                        summary += f", embedded {embedded.chunks:,} passages"
            unfinished = conn.execute(
                "SELECT count(*) FROM books WHERE deleted_at IS NULL AND (index_status='pending'"
                " OR (embedded=0 AND n_chunks>0))").fetchone()[0]
            if self._stop.is_set() and unfinished:
                summary = (f"Paused with {unfinished} books still to do. " + summary
                           + ". Start again to continue where it stopped")
            state.update(phase="idle", message=summary, current="", finished_at=time.time())
            conn.close()
        except Exception as exc:  # shown in the UI instead of dying silently
            traceback.print_exc()
            state.update(phase="idle", error=f"{type(exc).__name__}: {exc}", message="Indexing stopped with an error")


class BackupJob:
    """Runs a backup in the background: when asked, and once per interval while the app is up."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.state: dict = {"running": False, "message": "", "error": None}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self.state.update(running=True, message="Saving a snapshot of your metadata", error=None)
            self._thread = threading.Thread(target=self._run, daemon=True, name="backup-job")
            self._thread.start()
            return True

    def _run(self) -> None:
        from .. import backup

        try:
            conn = connect(self.cfg.db_path)
            try:
                summary = backup.run(conn, self.cfg, progress=lambda line: self.state.update(message=line))
            finally:
                conn.close()
            self.state.update(running=False, message=summary)
        except Exception as exc:  # shown on the Settings page
            if not isinstance(exc, backup.BackupError):
                traceback.print_exc()
            self.state.update(running=False, error=str(exc), message="The backup did not finish")

    def watch(self) -> None:
        """Start the daily check. It waits a minute first, so a quick restart does not trigger a backup."""
        if self.cfg.backup_interval_hours <= 0:
            return

        def loop() -> None:
            from .. import backup

            time.sleep(60)
            while True:
                try:
                    conn = connect(self.cfg.db_path)
                    due = time.time() - backup.last(conn)["ts"] >= self.cfg.backup_interval_hours * 3600
                    has_books = conn.execute("SELECT 1 FROM books LIMIT 1").fetchone() is not None
                    conn.close()
                    if due and has_books:
                        self.start()
                except Exception:
                    traceback.print_exc()
                time.sleep(600)

        threading.Thread(target=loop, daemon=True, name="backup-watch").start()
