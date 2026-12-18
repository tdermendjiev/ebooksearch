"""Adding a book from the browser.

An upload is written into one folder of the library and then picked up by the
ordinary scan, exactly as if the file had been copied there by hand. Nothing
that is already on disk is overwritten or renamed.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import threading
import unicodedata
import uuid

from ..config import INDEXABLE, KNOWN_EXTENSIONS, Config
from ..indexer import add_root

_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')
_KEEP_FREE = 1 << 30  # never fill the disk to the last gigabyte
_name_lock = threading.Lock()


class UploadRejected(Exception):
    pass


def upload_dir(conn: sqlite3.Connection, cfg: Config) -> str:
    """Where uploads go: `upload_dir` from the config, else an `uploads` folder in the first library folder."""
    if cfg.upload_dir:
        path = os.path.realpath(os.path.expanduser(cfg.upload_dir))
    else:
        roots = [r["path"] for r in conn.execute("SELECT path FROM roots ORDER BY id") if os.path.isdir(r["path"])]
        path = os.path.join(roots[0], "uploads") if roots else str(cfg.data_dir / "uploads")
    os.makedirs(path, exist_ok=True)
    roots = [r["path"] for r in conn.execute("SELECT path FROM roots")]
    if not any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots):
        add_root(conn, path)  # a folder outside the library has to be scanned to be seen
    return path


def safe_name(name: str) -> str:
    """A plain file name from whatever the browser sent; raises if it is not a book format."""
    name = unicodedata.normalize("NFC", name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = " ".join(_BAD_CHARS.sub(" ", name).split()).lstrip(". ")
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext not in KNOWN_EXTENSIONS:
        raise UploadRejected(f"not a book format this library knows ({ext or 'no extension'})")
    stem = stem.strip() or "book"
    while len((stem + ext).encode("utf-8")) > 200:
        stem = stem[:-1]
    return stem + ext


def looks_wrong(first_bytes: bytes, ext: str) -> str | None:
    if ext == ".pdf" and b"%PDF" not in first_bytes[:1024]:
        return "this is not a PDF file"
    if ext == ".epub" and not first_bytes.startswith(b"PK"):
        return "this is not an EPUB file"
    return None


class Incoming:
    """One upload being received: written to a hidden temporary file and hashed as it arrives."""

    def __init__(self, conn: sqlite3.Connection, cfg: Config, name: str, expected: int | None = None):
        from blake3 import blake3

        self.name = safe_name(name)
        self.ext = os.path.splitext(self.name)[1].lower()
        self.limit = cfg.max_upload_mb * 1024 * 1024
        if expected is not None and expected > self.limit:
            raise UploadRejected(f"larger than the {cfg.max_upload_mb} MB limit")
        self.folder = upload_dir(conn, cfg)
        if shutil.disk_usage(self.folder).free < (expected or 0) + _KEEP_FREE:
            raise UploadRejected("not enough free disk space")
        self.temp = os.path.join(self.folder, f".{uuid.uuid4().hex}.part")  # dot-files are never scanned
        self.fh = open(self.temp, "wb")
        self.hasher = blake3()
        self.size = 0
        self.max_mb = cfg.max_upload_mb

    def write(self, data: bytes) -> None:
        if self.size == 0:
            problem = looks_wrong(data, self.ext)
            if problem:
                raise UploadRejected(problem)
        self.size += len(data)
        if self.size > self.limit:
            raise UploadRejected(f"larger than the {self.max_mb} MB limit")
        self.fh.write(data)
        self.hasher.update(data)

    def discard(self) -> None:
        self.fh.close()
        try:
            os.unlink(self.temp)
        except OSError:
            pass

    def finish(self, conn: sqlite3.Connection) -> dict:
        """Keep the file unless the library already has this exact book."""
        self.fh.close()
        if self.size == 0:
            self.discard()
            raise UploadRejected("the file is empty")
        known = conn.execute("SELECT id, title FROM books WHERE hash=? AND deleted_at IS NULL",
                             (self.hasher.hexdigest(),)).fetchone()
        if known:
            self.discard()
            return {"status": "duplicate", "name": self.name, "book_id": known["id"], "title": known["title"]}
        stem, ext = os.path.splitext(self.name)
        with _name_lock:
            target, n = os.path.join(self.folder, self.name), 1
            while os.path.lexists(target):
                n += 1
                target = os.path.join(self.folder, f"{stem} ({n}){ext}")
            os.rename(self.temp, target)
        return {"status": "added", "name": os.path.basename(target), "path": target,
                "indexable": ext in INDEXABLE}
