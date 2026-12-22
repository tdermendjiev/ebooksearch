"""Scanner (find new/changed/moved/deleted files) and indexer (extract + keyword index).

Book files are only ever opened for reading.
"""

from __future__ import annotations

import fnmatch
import json
import multiprocessing
import os
import sqlite3
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, NamedTuple

from .config import INDEXABLE, KNOWN_EXTENSIONS, Config
from .db import now
from .extract.base import from_filename, sort_name
from .pipeline import process_file

# Fields the indexer may fill in, unless the user has edited (locked) them.
AUTO_FIELDS = ("title", "language", "publisher", "year", "isbn", "series", "series_index", "description")


def is_epub_folder(path: str) -> bool:
    """An unpacked EPUB (how Apple Books stores them): a folder that is one book."""
    return path.lower().endswith(".epub") and os.path.isfile(os.path.join(path, "META-INF", "container.xml"))


def _folder_files(path: str) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        found += [os.path.join(dirpath, name) for name in sorted(filenames) if name != ".DS_Store"]
    return found


class Signature(NamedTuple):
    """Cheap change check: total size and newest modification time."""

    st_size: int
    st_mtime_ns: int


def signature(path: str) -> Signature:
    if not os.path.isdir(path):
        st = os.stat(path)
        return Signature(st.st_size, st.st_mtime_ns)
    size, newest = 0, 0
    for name in _folder_files(path):
        st = os.stat(name)
        size += st.st_size
        newest = max(newest, st.st_mtime_ns)
    return Signature(size, newest)


def hash_file(path: str) -> str:
    """Content hash = the book's identity. For a book folder: names and bytes of every file in it."""
    from blake3 import blake3

    hasher = blake3()
    is_folder = os.path.isdir(path)
    for name in _folder_files(path) if is_folder else [path]:
        if is_folder:
            hasher.update(os.path.relpath(name, path).encode("utf-8", "surrogateescape") + b"\0")
        with open(name, "rb") as fh:
            while block := fh.read(1 << 20):
                hasher.update(block)
    return hasher.hexdigest()


# ------------------------------------------------------------------- roots ----


def add_root(conn: sqlite3.Connection, path: str, exclude: list[str] | None = None) -> int:
    path = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(path):
        raise SystemExit(f"not a folder: {path}")
    row = conn.execute("SELECT id, exclude FROM roots WHERE path=?", (path,)).fetchone()
    if row is None:
        cur = conn.execute("INSERT INTO roots(path, exclude) VALUES (?, ?)", (path, json.dumps(exclude or [])))
        conn.commit()
        return cur.lastrowid
    if exclude:
        merged = sorted(set(json.loads(row["exclude"])) | set(exclude))
        conn.execute("UPDATE roots SET exclude=? WHERE id=?", (json.dumps(merged), row["id"]))
        conn.commit()
    return row["id"]


# -------------------------------------------------------------------- scan ----


@dataclass
class ScanStats:
    seen: int = 0
    unchanged: int = 0
    new: int = 0
    changed: int = 0
    relocated: int = 0  # moved, renamed or duplicate copies of a known book
    removed: int = 0
    unreadable: int = 0
    skipped_roots: list[str] = field(default_factory=list)


def _walk(root: str, include: list[str], exclude: list[str], skip_ext: set[str]):
    def wanted(path: str) -> bool:
        if any(fnmatch.fnmatch(path, pat) for pat in exclude):
            return False
        return not include or any(fnmatch.fnmatch(path, pat) for pat in include)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        keep = []
        for d in sorted(dirnames):
            path = os.path.join(dirpath, d)
            if d.startswith(".") or d in ("node_modules", "__pycache__", "site-packages", "__MACOSX"):
                continue
            if any(fnmatch.fnmatch(path + "/", pat) for pat in exclude):
                continue
            if is_epub_folder(path):  # one book, not a folder of HTML files
                if ".epub" not in skip_ext and wanted(path):
                    yield path, "epub"
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            ext = os.path.splitext(name)[1].lower()
            if ext not in KNOWN_EXTENSIONS or ext in skip_ext or name.startswith("."):
                continue
            path = os.path.join(dirpath, name)
            if wanted(path):
                yield path, KNOWN_EXTENSIONS[ext]


def _initial_status(fmt: str) -> str:
    return "pending" if fmt in INDEXABLE.values() else "unsupported"


def _apply_file(conn, root_id: int, path: str, st: Signature, digest: str, fmt: str, stats: ScanStats):
    """Record one new or changed file. Decides whether any (re)indexing is needed."""
    file_row = conn.execute("SELECT id, book_id FROM files WHERE path=?", (path,)).fetchone()
    book = conn.execute("SELECT id, deleted_at FROM books WHERE hash=?", (digest,)).fetchone()
    if book:
        # Known content at a new path: moved, renamed or a duplicate. Nothing to index.
        book_id = book["id"]
        if book["deleted_at"]:
            # Came back within the retention window: metadata is intact, text is re-read.
            conn.execute(
                "UPDATE books SET deleted_at=NULL, index_status=?, index_error=NULL WHERE id=?",
                (_initial_status(fmt), book_id),
            )
            stats.new += 1
        else:
            stats.relocated += 1
    elif file_row and conn.execute(
        "SELECT count(*) FROM files WHERE book_id=?", (file_row["book_id"],)
    ).fetchone()[0] == 1:
        # Same path, new content, no other copy: keep the catalogue record, re-index.
        book_id = file_row["book_id"]
        conn.execute(
            "UPDATE books SET hash=?, size=?, format=?, index_status=?, index_error=NULL WHERE id=?",
            (digest, st.st_size, fmt, _initial_status(fmt), book_id),
        )
        stats.changed += 1
    else:
        title, _ = from_filename(path)
        book_id = conn.execute(
            "INSERT INTO books(hash, format, size, title, date_added, index_status) VALUES (?,?,?,?,?,?)",
            (digest, fmt, st.st_size, title, now(), _initial_status(fmt)),
        ).lastrowid
        stats.new += 1
    if file_row:
        conn.execute(
            "UPDATE files SET book_id=?, root_id=?, size=?, mtime_ns=? WHERE id=?",
            (book_id, root_id, st.st_size, st.st_mtime_ns, file_row["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO files(book_id, root_id, path, size, mtime_ns) VALUES (?,?,?,?,?)",
            (book_id, root_id, path, st.st_size, st.st_mtime_ns),
        )


def scan(conn: sqlite3.Connection, cfg: Config, progress: Callable[[str], None] | None = None) -> ScanStats:
    """Bring the files table in line with what is on disk for every library folder."""
    stats = ScanStats()
    say = progress or (lambda _msg: None)
    skip_ext = {e.lower() for e in cfg.skip_extensions}
    for root in conn.execute("SELECT * FROM roots ORDER BY id").fetchall():
        root_path = root["path"]
        # An unmounted drive must not look like "every book was deleted".
        try:
            reachable = os.path.isdir(root_path) and any(True for _ in os.scandir(root_path))
        except OSError:
            reachable = False
        if not reachable:
            stats.skipped_roots.append(root_path)
            continue

        known = {
            r["path"]: (r["size"], r["mtime_ns"])
            for r in conn.execute("SELECT path, size, mtime_ns FROM files WHERE root_id=?", (root["id"],))
        }
        present: set[str] = set()
        to_hash: list[tuple[str, str, Signature]] = []
        for path, fmt in _walk(root_path, json.loads(root["include"]), json.loads(root["exclude"]), skip_ext):
            try:
                st = signature(path)
            except OSError:
                stats.unreadable += 1
                continue
            stats.seen += 1
            present.add(path)
            if known.get(path) == (st.st_size, st.st_mtime_ns):
                stats.unchanged += 1
            else:
                to_hash.append((path, fmt, st))
            if stats.seen % 500 == 0:
                say(f"scanning {root_path}: {stats.seen} files")

        def _hash(item):
            try:
                return item, hash_file(item[0])
            except OSError:
                return item, None

        done = 0
        with ThreadPoolExecutor(max_workers=min(16, cfg.workers)) as pool:
            for (path, fmt, st), digest in pool.map(_hash, to_hash):
                done += 1
                if digest is None:
                    stats.unreadable += 1
                    present.discard(path)
                    continue
                _apply_file(conn, root["id"], path, st, digest, fmt, stats)
                if done % 50 == 0:
                    conn.commit()
                    say(f"hashing {done}/{len(to_hash)}")
        gone = [p for p in known if p not in present]
        conn.executemany("DELETE FROM files WHERE path=?", [(p,) for p in gone])
        stats.removed += len(gone)
        conn.commit()

    # Books with no file left: hide them and drop their text, keep the metadata
    # for the retention period in case the file comes back.
    if not stats.skipped_roots:
        orphans = [r[0] for r in conn.execute(
            "SELECT id FROM books WHERE deleted_at IS NULL AND id NOT IN (SELECT book_id FROM files)"
        )]
        for book_id in orphans:
            conn.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
            conn.execute("UPDATE books SET deleted_at=?, n_chunks=0 WHERE id=?", (now(), book_id))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=cfg.deleted_retention_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        conn.execute("DELETE FROM books WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
        conn.commit()
    return stats


# ------------------------------------------------------------------- index ----


def _set_authors(conn, book_id: int, names: list[str]) -> None:
    conn.execute("DELETE FROM book_authors WHERE book_id=?", (book_id,))
    for position, name in enumerate(names):
        row = conn.execute("SELECT id FROM authors WHERE name=?", (name,)).fetchone()
        author_id = row["id"] if row else conn.execute(
            "INSERT INTO authors(name, sort_name) VALUES (?, ?)", (name, sort_name(name))
        ).lastrowid
        conn.execute(
            "INSERT OR IGNORE INTO book_authors(book_id, author_id, position) VALUES (?,?,?)",
            (book_id, author_id, position),
        )


def store_result(conn: sqlite3.Connection, book_id: int, result: dict) -> int:
    """Write one book's extraction result in a single transaction. Returns chunks written."""
    with conn:
        conn.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
        if result["status"] == "failed":
            conn.execute(
                "UPDATE books SET index_status='failed', index_error=?, n_chunks=0, embedded=0, last_indexed=?"
                " WHERE id=?",
                (result["error"], now(), book_id),
            )
            return 0
        locked = set(json.loads(
            conn.execute("SELECT locked_fields FROM books WHERE id=?", (book_id,)).fetchone()[0]
        ))
        meta = result["meta"]
        sets, params = [], []
        for name in AUTO_FIELDS:
            if name not in locked and meta.get(name) is not None:
                sets.append(f"{name}=?")
                params.append(meta[name])
        sets += ["embedded=0", "pages=?", "total_chars=?", "n_chunks=?", "index_status=?", "index_error=?",
                 "last_indexed=?"]
        params += [result["pages"], result["total_chars"], len(result["chunks"]),
                   result["status"], result["error"], now(), book_id]
        conn.execute(f"UPDATE books SET {', '.join(sets)} WHERE id=?", params)
        if "authors" not in locked:  # also when none were found: a re-index must not keep stale ones
            _set_authors(conn, book_id, meta.get("authors") or [])
        conn.executemany(
            "INSERT INTO chunks(book_id, seq, text, char_start, page_start, page_end, chapter, locs, n_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            [(book_id, *row) for row in result["chunks"]],
        )
    return len(result["chunks"])


@dataclass
class IndexStats:
    total: int = 0
    done: int = 0
    indexed: int = 0
    failed: int = 0
    needs_ocr: int = 0
    drm: int = 0
    chunks: int = 0
    seconds: float = 0.0
    interrupted: bool = False


def index_pending(
    conn: sqlite3.Connection,
    cfg: Config,
    progress: Callable[[IndexStats, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> IndexStats:
    """Extract and keyword-index every pending book. Safe to interrupt and re-run."""
    from pebble import ProcessExpired, ProcessPool

    pending = conn.execute(
        "SELECT b.id, b.format, b.hash,"
        " (SELECT path FROM files f WHERE f.book_id=b.id ORDER BY f.id LIMIT 1) AS path"
        " FROM books b WHERE b.index_status='pending' AND b.deleted_at IS NULL ORDER BY b.size"
    ).fetchall()
    pending = [r for r in pending if r["path"]]
    stats = IndexStats(total=len(pending))
    if not pending:
        return stats
    opts = {
        "max_text_file_mb": cfg.max_text_file_mb,
        "chunk_min_tokens": cfg.chunk_min_tokens,
        "chunk_max_tokens": cfg.chunk_max_tokens,
        "chunk_overlap": cfg.chunk_overlap,
    }
    started = time.monotonic()
    workers = max(1, min(cfg.workers, len(pending)))
    queue = iter(pending)
    in_flight: dict = {}
    # max_tasks recycles workers so a parser memory leak cannot grow without bound.
    # "spawn": workers start clean instead of forking this process, which in the web
    # app has threads and an initialised GPU (forking those can deadlock).
    pool = ProcessPool(max_workers=workers, max_tasks=50, context=multiprocessing.get_context("spawn"))
    try:
        while True:
            if should_stop and should_stop():
                raise KeyboardInterrupt  # paused from the UI: same clean stop as Ctrl-C
            # Bounded window: finished results are written and dropped right away.
            while len(in_flight) < workers * 2:
                row = next(queue, None)
                if row is None:
                    break
                # A scanned PDF that has been through OCR is indexed from the saved text.
                ocr_path = cfg.ocr_dir / f"{row['hash']}.json.gz" if row["format"] == "pdf" else None
                future = pool.schedule(
                    process_file, timeout=cfg.file_timeout,
                    args=(row["path"], row["format"], opts, str(ocr_path) if ocr_path and ocr_path.is_file() else None),
                )
                in_flight[future] = row
            if not in_flight:
                break
            finished, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in finished:
                row = in_flight.pop(future)
                try:
                    result = future.result()
                except FutureTimeout:
                    result = {"status": "failed", "error": f"timed out after {cfg.file_timeout} s"}
                except ProcessExpired as exc:
                    result = {"status": "failed", "error": f"parser crashed (exit code {exc.exitcode})"}
                except Exception as exc:
                    result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]}
                stats.chunks += store_result(conn, row["id"], result)
                stats.done += 1
                setattr(stats, result["status"], getattr(stats, result["status"]) + 1)
                stats.seconds = time.monotonic() - started
                if progress:
                    progress(stats, row["path"])
    except KeyboardInterrupt:
        stats.interrupted = True
        pool.stop()
    else:
        pool.close()
    finally:
        pool.join(timeout=10)
    stats.seconds = time.monotonic() - started
    return stats


def reset_index(conn: sqlite3.Connection) -> int:
    """Wipe the derived text index and queue every book again. The catalogue is untouched."""
    from .db import SCHEMA

    # Chunk ids must never be reused (vectors are keyed by them), so the counter survives the wipe.
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='chunks'").fetchone()
    conn.executescript(
        "DROP TRIGGER IF EXISTS chunks_ai; DROP TRIGGER IF EXISTS chunks_ad;"
        "DROP TABLE IF EXISTS chunks_vocab; DROP TABLE IF EXISTS chunks_fts; DROP TABLE IF EXISTS chunks;"
    )
    conn.executescript(SCHEMA)
    if row:
        conn.execute("DELETE FROM sqlite_sequence WHERE name='chunks'")
        conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('chunks', ?)", (row[0],))
    cur = conn.execute(
        "UPDATE books SET index_status='pending', index_error=NULL, n_chunks=0, embedded=0"
        " WHERE deleted_at IS NULL AND index_status != 'unsupported'"
    )
    conn.commit()
    conn.execute("VACUUM")
    return cur.rowcount


def finish_index(conn: sqlite3.Connection, chunks_written: int) -> None:
    """Housekeeping after an index run: merge FTS segments after big runs, shrink the WAL."""
    if chunks_written >= 20_000:
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('optimize')")
        conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def mark_for_reindex(conn: sqlite3.Connection, only_failed: bool = False) -> int:
    """Queue books for re-extraction. User metadata is untouched."""
    where = "index_status='failed'" if only_failed else "index_status NOT IN ('unsupported', 'pending')"
    cur = conn.execute(f"UPDATE books SET index_status='pending', index_error=NULL WHERE deleted_at IS NULL AND {where}")
    conn.commit()
    return cur.rowcount
