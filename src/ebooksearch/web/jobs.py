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

    def start(self, rebuild: bool = False) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            self.state.update(phase="scanning", message="Looking for new and changed books", done=0, total=0,
                              rate=0.0, eta=0, current="", error=None)
            self._again = False
            self._thread = threading.Thread(target=self._loop, args=(rebuild,), daemon=True, name="index-job")
            self._thread.start()
            return True

    def request(self) -> None:
        """Index what is new: now, or right after the run in progress (which may already be past its scan)."""
        if not self.start():
            self._again = True
            if not self.running:  # it finished in between
                self.start()

    def _loop(self, rebuild: bool) -> None:
        self._run(rebuild)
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

    def _run(self, rebuild: bool) -> None:
        state = self.state
        try:
            conn = connect(self.cfg.db_path)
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
            summary = f"Scan: {scan_line}. Indexed {result.indexed} books"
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
