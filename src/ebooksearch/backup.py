"""Backups: a snapshot of everything you typed in, and an optional copy to a remote.

The index can always be rebuilt from the books, so it is never backed up. What
cannot be rebuilt is the catalogue: tags, ratings, notes, read status, edited
titles and authors, saved searches, covers you replaced. A snapshot is one small
gzipped JSON file keyed by each book's content hash, so it can be restored onto
a freshly built index on any machine.

Uploading is opt-in (`backup_remote`) and is the one feature that sends data off
this machine. It shells out to rclone, which the user configures themselves.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import __version__
from .config import Config
from .db import now

FORMAT = 1
BOOK_FIELDS = (
    "title", "language", "publisher", "year", "isbn", "series", "series_index", "description",
    "status", "progress", "rating", "notes", "date_started", "date_finished", "date_added",
)


class BackupError(Exception):
    pass


# ---------------------------------------------------------------- snapshot ----


def snapshot(conn: sqlite3.Connection, cfg: Config) -> dict:
    books = []
    for row in conn.execute("SELECT * FROM books ORDER BY hash"):
        book = {"hash": row["hash"], "format": row["format"], "size": row["size"]}
        book.update({name: row[name] for name in BOOK_FIELDS})
        book["locked_fields"] = json.loads(row["locked_fields"])
        book["authors"] = [r[0] for r in conn.execute(
            "SELECT a.name FROM book_authors ba JOIN authors a ON a.id=ba.author_id"
            " WHERE ba.book_id=? ORDER BY ba.position, a.name", (row["id"],))]
        book["tags"] = [r[0] for r in conn.execute(
            "SELECT t.name FROM book_tags bt JOIN tags t ON t.id=bt.tag_id WHERE bt.book_id=? ORDER BY t.name",
            (row["id"],))]
        book["files"] = [r[0] for r in conn.execute(
            "SELECT path FROM files WHERE book_id=? ORDER BY path", (row["id"],))]
        if row["deleted_at"]:
            book["deleted_at"] = row["deleted_at"]
        cover = cfg.data_dir / "covers" / f"{row['id']}.jpg"
        if cover.with_suffix(".custom").exists() and cover.exists():
            book["cover_jpeg"] = base64.b64encode(cover.read_bytes()).decode("ascii")
        books.append(book)
    return {
        "format": FORMAT,
        "books": books,
        "searches": [dict(r) for r in conn.execute(
            "SELECT query, params, name, last_used FROM searches WHERE name IS NOT NULL ORDER BY name, query")],
        "library_folders": [dict(r) for r in conn.execute("SELECT path, include, exclude FROM roots ORDER BY path")],
    }


def backups_dir(cfg: Config) -> Path:
    return cfg.data_dir / "backups"


def list_snapshots(cfg: Config) -> list[Path]:
    return sorted(backups_dir(cfg).glob("metadata-*.json.gz"))


def write_snapshot(conn: sqlite3.Connection, cfg: Config) -> tuple[Path, bool]:
    """Write today's snapshot. Returns (file, created); nothing is written if nothing changed."""
    data = snapshot(conn, cfg)
    body = json.dumps(data, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    folder = backups_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    existing = list_snapshots(cfg)
    if existing:
        try:
            if _load(existing[-1]).get("content_sha256") == digest:
                return existing[-1], False
        except BackupError:
            pass  # an unreadable last snapshot is one more reason to write a new one
    wrapped = {"app": "ebooksearch", "version": __version__, "created": now(), "content_sha256": digest, **data}
    path = folder / f"metadata-{time.strftime('%Y%m%d-%H%M%S')}.json.gz"
    temp = path.with_suffix(".tmp")
    with gzip.open(temp, "wt", encoding="utf-8") as fh:
        json.dump(wrapped, fh, ensure_ascii=False)
    os.replace(temp, path)
    for old in list_snapshots(cfg)[:-max(1, cfg.backup_keep)]:
        old.unlink(missing_ok=True)
    return path, True


def _load(path: Path) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, EOFError) as exc:
        raise BackupError(f"{path} is not a readable ebooksearch backup: {exc}") from exc
    if not isinstance(data, dict) or data.get("app") != "ebooksearch" or "books" not in data:
        raise BackupError(f"{path} is not an ebooksearch backup")
    if data.get("format", 0) > FORMAT:
        raise BackupError(f"{path} was written by a newer version of ebooksearch")
    return data


# ----------------------------------------------------------------- restore ----


@dataclass
class RestoreStats:
    created: str = ""
    restored: int = 0
    missing: int = 0  # books in the backup whose files are not in this library
    searches: int = 0
    covers: int = 0
    missing_titles: list[str] = field(default_factory=list)


def restore(conn: sqlite3.Connection, cfg: Config, path: str | os.PathLike) -> RestoreStats:
    """Put the metadata from a snapshot back onto the books of this library, matched by content."""
    from .catalog import add_tags, set_authors

    data = _load(Path(path))
    stats = RestoreStats(created=data.get("created", ""))
    for book in data["books"]:
        row = conn.execute("SELECT id FROM books WHERE hash=?", (book["hash"],)).fetchone()
        if row is None:
            if not book.get("deleted_at"):
                stats.missing += 1
                stats.missing_titles.append(book.get("title") or book["hash"][:12])
            continue
        book_id = row["id"]
        fields = [name for name in BOOK_FIELDS if name in book and (name != "date_added" or book[name])]
        locked = book.get("locked_fields", [])
        set_authors(conn, book_id, book.get("authors", []))
        with conn:
            conn.execute("DELETE FROM book_tags WHERE book_id=?", (book_id,))
        add_tags(conn, [book_id], book.get("tags", []))
        with conn:
            conn.execute(
                f"UPDATE books SET {', '.join(f'{name}=?' for name in fields)}, locked_fields=? WHERE id=?",
                [*(book[name] for name in fields), json.dumps(locked), book_id])
        if book.get("cover_jpeg"):
            cover = cfg.data_dir / "covers" / f"{book_id}.jpg"
            cover.parent.mkdir(parents=True, exist_ok=True)
            cover.write_bytes(base64.b64decode(book["cover_jpeg"]))
            cover.with_suffix(".custom").touch()
            cover.with_suffix(".none").unlink(missing_ok=True)
            stats.covers += 1
        stats.restored += 1
    with conn:
        conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT tag_id FROM book_tags)")
        conn.execute("DELETE FROM authors WHERE id NOT IN (SELECT author_id FROM book_authors)")
        for s in data.get("searches", []):
            conn.execute(
                "INSERT INTO searches(query, params, name, last_used) VALUES (?,?,?,?)"
                " ON CONFLICT(query, params) DO UPDATE SET name=excluded.name",
                (s["query"], s.get("params", ""), s["name"], s.get("last_used") or now()))
            stats.searches += 1
    return stats


# ------------------------------------------------------------------ upload ----


def find_rclone(cfg: Config) -> str | None:
    return shutil.which(cfg.rclone_path) or shutil.which("rclone", path=os.path.expanduser("~/.local/bin"))


def remote_targets(conn: sqlite3.Connection, cfg: Config) -> list[tuple[str, str]]:
    """(local folder, remote folder) pairs: the snapshots, then each library folder."""
    base = cfg.backup_remote.rstrip("/")
    pairs = [(str(backups_dir(cfg)), f"{base}/metadata")]
    if cfg.backup_books:
        used: set[str] = set()
        for row in conn.execute("SELECT path FROM roots ORDER BY id"):
            if not os.path.isdir(row["path"]):
                continue
            name = os.path.basename(row["path"].rstrip(os.sep)) or "library"
            unique, n = name, 1
            while unique in used:
                n += 1
                unique = f"{name}-{n}"
            used.add(unique)
            pairs.append((row["path"], f"{base}/books/{unique}"))
    return pairs


def upload(conn: sqlite3.Connection, cfg: Config, progress: Callable[[str], None] | None = None,
           should_stop: Callable[[], bool] | None = None) -> list[str]:
    """Copy snapshots and books to the remote. Files are only ever added or updated there, never deleted."""
    if not cfg.backup_remote:
        raise BackupError("no backup_remote is set in the config file")
    rclone = find_rclone(cfg)
    if rclone is None:
        raise BackupError("rclone is not installed (or rclone_path is wrong)")
    done = []
    for local, remote in remote_targets(conn, cfg):
        if progress:
            progress(f"Copying {local} to {remote}")
        # Snapshots: only finished ones. Books: everything except half-received browser uploads.
        only = ["--include", "metadata-*.json.gz"] if remote.endswith("/metadata") else ["--exclude", ".*.part"]
        command = [rclone, "copy", local, remote, *only, "--transfers", "4", "--stats", "2s", "--stats-one-line", "-v"]
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                errors="replace")
        tail: list[str] = []
        for line in proc.stderr:
            line = line.strip()
            if not line:
                continue
            tail = (tail + [line])[-5:]
            if progress and "ETA" in line:  # rclone's one-line statistics
                progress(f"{os.path.basename(local.rstrip(os.sep))}: {line.split(':', 3)[-1].strip()}")
            if should_stop and should_stop():
                proc.terminate()
        if proc.wait() != 0:
            raise BackupError(f"rclone could not copy to {remote}: " + " | ".join(tail[-3:]))
        done.append(remote)
    return done


# ------------------------------------------------------------- one full run ----


def run(conn: sqlite3.Connection, cfg: Config, progress: Callable[[str], None] | None = None,
        do_upload: bool = True, should_stop: Callable[[], bool] | None = None) -> str:
    """Snapshot, then upload if a remote is configured. Returns a one-line summary and records it."""
    path, created = write_snapshot(conn, cfg)
    summary = f"Saved {path.name}" if created else f"Nothing changed since {path.name}"
    try:
        if do_upload and cfg.backup_remote:
            remotes = upload(conn, cfg, progress, should_stop)
            what = "metadata and books" if len(remotes) > 1 else "metadata"
            summary += f"; copied {what} to {cfg.backup_remote}"
        elif not cfg.backup_remote:
            summary += " (on this machine only: no backup_remote is set)"
    except BackupError as exc:
        _record(conn, f"{summary}; upload FAILED: {exc}", ok=False)
        raise
    _record(conn, summary, ok=True)
    return summary


def _record(conn: sqlite3.Connection, summary: str, ok: bool) -> None:
    with conn:
        for key, value in (("last_backup", now()), ("last_backup_ts", str(int(time.time()))),
                           ("last_backup_result", summary),
                           ("last_backup_ok", "1" if ok else "0")):
            conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, value))


def last(conn: sqlite3.Connection) -> dict:
    rows = dict(conn.execute("SELECT key, value FROM meta WHERE key LIKE 'last_backup%'").fetchall())
    return {"at": rows.get("last_backup"), "ts": int(rows.get("last_backup_ts") or 0),
            "result": rows.get("last_backup_result"),
            "ok": rows.get("last_backup_ok") != "0"}
