"""SQLite catalogue + FTS5 keyword index (library.db)."""

from __future__ import annotations

import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS roots (
    id      INTEGER PRIMARY KEY,
    path    TEXT NOT NULL UNIQUE,
    include TEXT NOT NULL DEFAULT '[]',   -- JSON list of glob patterns
    exclude TEXT NOT NULL DEFAULT '[]'
);

-- One row per distinct file content (hash). User metadata lives here and is
-- never touched by an index rebuild; fields named in locked_fields are never
-- overwritten by the indexer either.
CREATE TABLE IF NOT EXISTS books (
    id            INTEGER PRIMARY KEY,
    hash          TEXT NOT NULL UNIQUE,
    format        TEXT NOT NULL,
    size          INTEGER NOT NULL,
    title         TEXT,
    language      TEXT,
    publisher     TEXT,
    year          INTEGER,
    isbn          TEXT,
    series        TEXT,
    series_index  REAL,
    description   TEXT,
    pages         INTEGER,
    total_chars   INTEGER,
    n_chunks      INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'unread',   -- unread|reading|read|abandoned
    progress      REAL,
    rating        INTEGER,
    notes         TEXT,
    date_started  TEXT,
    date_finished TEXT,
    locked_fields TEXT NOT NULL DEFAULT '[]',
    date_added    TEXT NOT NULL,
    last_indexed  TEXT,
    -- pending|indexed|needs_ocr|drm|failed|unsupported
    index_status  TEXT NOT NULL DEFAULT 'pending',
    index_error   TEXT,
    embedded      INTEGER NOT NULL DEFAULT 0,       -- 1 when this book's chunks are in the vector store
    deleted_at    TEXT
);
CREATE INDEX IF NOT EXISTS books_index_status ON books(index_status);

-- Where a book lives on disk. The same hash in two places = one book, two rows.
CREATE TABLE IF NOT EXISTS files (
    id       INTEGER PRIMARY KEY,
    book_id  INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    root_id  INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
    path     TEXT NOT NULL UNIQUE,
    size     INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS files_book ON files(book_id);

CREATE TABLE IF NOT EXISTS authors (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    sort_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS book_authors (
    book_id   INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES authors(id) ON DELETE CASCADE,
    position  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (book_id, author_id)
);
CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS book_tags (
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    tag_id  INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (book_id, tag_id)
);

-- Recent searches (name IS NULL) and saved smart collections (named).
CREATE TABLE IF NOT EXISTS searches (
    id        INTEGER PRIMARY KEY,
    query     TEXT NOT NULL,
    params    TEXT NOT NULL DEFAULT '',   -- mode, view and facet selections as a URL query string
    name      TEXT,
    last_used TEXT NOT NULL,
    UNIQUE (query, params)
);

-- Derived index: can be wiped and rebuilt from the book files at any time.
CREATE TABLE IF NOT EXISTS chunks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused: vectors are keyed by it
    book_id    INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    text       TEXT NOT NULL,
    char_start INTEGER NOT NULL,   -- offset in the book's text stream
    page_start INTEGER,
    page_end   INTEGER,
    chapter    TEXT,
    locs       TEXT,               -- JSON [[offset_in_chunk, page, chapter], ...] when a chunk spans pages/chapters
    n_tokens   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_book ON chunks(book_id, seq);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, content='chunks', content_rowid='id',
    tokenize="unicode61 remove_diacritics 2"
);
-- Term statistics (document frequency), used to drop stop-words from loose matching.
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vocab USING fts5vocab(chunks_fts, row);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
"""


def fold(value: str | None) -> str | None:
    """Case- and accent-insensitive form of a string, for comparisons."""
    if value is None:
        return None
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: Path, check_same_thread: bool = True) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA cache_size=-262144")  # 256 MB page cache
    conn.create_function("fold", 1, fold, deterministic=True)
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.commit()
    elif int(row["value"]) != SCHEMA_VERSION:
        raise SystemExit(
            f"{db_path} has schema version {row['value']}, this build expects {SCHEMA_VERSION}"
        )
    return conn
