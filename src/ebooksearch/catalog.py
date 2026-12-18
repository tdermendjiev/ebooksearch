"""The library catalogue: reading and editing book metadata.

Anything the user edits is recorded in books.locked_fields, so the indexer
never overwrites it on a rescan or rebuild.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date

from .db import fold
from .extract.base import sort_name
from .search import STATUSES, Filter, filter_sql

# field -> (type, user-editable)
EDITABLE = {
    "title": str, "language": str, "publisher": str, "year": int, "isbn": str,
    "series": str, "series_index": float, "description": str,
    "status": str, "progress": float, "rating": int, "notes": str,
    "date_started": str, "date_finished": str,
}
SORTS = {
    "title": "fold(b.title)",
    "author": "(SELECT min(a.sort_name) FROM book_authors ba JOIN authors a ON a.id=ba.author_id"
              " WHERE ba.book_id=b.id) IS NULL, (SELECT min(fold(a.sort_name)) FROM book_authors ba"
              " JOIN authors a ON a.id=ba.author_id WHERE ba.book_id=b.id)",
    "added": "b.date_added DESC, b.id DESC",
    "rating": "b.rating IS NULL, b.rating DESC",
    "status": "CASE b.status WHEN 'reading' THEN 0 WHEN 'unread' THEN 1 WHEN 'read' THEN 2 ELSE 3 END",
    "year": "b.year IS NULL, b.year DESC",
    "pages": "b.pages IS NULL, b.pages DESC",
}


class CatalogError(ValueError):
    pass


def _lock(conn: sqlite3.Connection, book_id: int, *names: str) -> None:
    row = conn.execute("SELECT locked_fields FROM books WHERE id=?", (book_id,)).fetchone()
    if row is None:
        raise CatalogError(f"no book #{book_id}")
    locked = sorted(set(json.loads(row[0])) | set(names))
    conn.execute("UPDATE books SET locked_fields=? WHERE id=?", (json.dumps(locked), book_id))


def _coerce(name: str, value):
    kind = EDITABLE[name]
    if value is None or (isinstance(value, str) and not value.strip()):
        if name in ("title", "status"):
            raise CatalogError(f"{name} cannot be empty")
        return None
    try:
        value = kind(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError) as exc:
        raise CatalogError(f"{name}: expected a {'number' if kind is not str else 'text'}") from exc
    if name == "status" and value not in STATUSES:
        raise CatalogError(f"status must be one of {', '.join(STATUSES)}")
    if name == "rating" and not 1 <= value <= 5:
        raise CatalogError("rating must be 1 to 5")
    if name == "progress" and not 0 <= value <= 100:
        raise CatalogError("progress is a percentage from 0 to 100")
    if name in ("date_started", "date_finished"):
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise CatalogError(f"{name}: expected a date like 2026-01-31") from exc
    return value


def update_book(conn: sqlite3.Connection, book_id: int, fields: dict) -> None:
    """Set catalogue fields on one book; the edited fields become locked."""
    unknown = set(fields) - set(EDITABLE)
    if unknown:
        raise CatalogError(f"not editable: {', '.join(sorted(unknown))}")
    values = {name: _coerce(name, value) for name, value in fields.items()}
    if not values:
        return
    current = conn.execute("SELECT status, date_started, date_finished FROM books WHERE id=?", (book_id,)).fetchone()
    if current is None:
        raise CatalogError(f"no book #{book_id}")
    # Changing the read status stamps the dates, unless they are set explicitly.
    new_status = values.get("status")
    if new_status and new_status != current["status"]:
        today = date.today().isoformat()
        if new_status == "reading" and not current["date_started"]:
            values.setdefault("date_started", today)
        if new_status == "read":
            values.setdefault("date_finished", today)
            values.setdefault("progress", 100.0)
    with conn:
        conn.execute(
            f"UPDATE books SET {', '.join(f'{name}=?' for name in values)} WHERE id=?",
            [*values.values(), book_id],
        )
        _lock(conn, book_id, *values)


def set_authors(conn: sqlite3.Connection, book_id: int, names: list[str]) -> None:
    names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    with conn:
        conn.execute("DELETE FROM book_authors WHERE book_id=?", (book_id,))
        for position, name in enumerate(names):
            row = conn.execute("SELECT id FROM authors WHERE name=?", (name,)).fetchone()
            author_id = row[0] if row else conn.execute(
                "INSERT INTO authors(name, sort_name) VALUES (?, ?)", (name, sort_name(name))
            ).lastrowid
            conn.execute("INSERT OR IGNORE INTO book_authors VALUES (?,?,?)", (book_id, author_id, position))
        _lock(conn, book_id, "authors")
        conn.execute("DELETE FROM authors WHERE id NOT IN (SELECT author_id FROM book_authors)")


def merge_authors(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> None:
    """Fold a duplicate author into another ("Tolkien, J.R.R." into "J. R. R. Tolkien")."""
    if keep_id == drop_id:
        return
    with conn:
        conn.execute("UPDATE OR IGNORE book_authors SET author_id=? WHERE author_id=?", (keep_id, drop_id))
        conn.execute("DELETE FROM authors WHERE id=?", (drop_id,))


def _tag_name(name: str) -> str:
    return "/".join(part.strip() for part in name.strip().strip("/").split("/") if part.strip())


def add_tags(conn: sqlite3.Connection, book_ids: list[int], names: list[str]) -> None:
    with conn:
        for name in filter(None, (_tag_name(n) for n in names)):
            row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
            tag_id = row[0] if row else conn.execute("INSERT INTO tags(name) VALUES (?)", (name,)).lastrowid
            conn.executemany("INSERT OR IGNORE INTO book_tags VALUES (?,?)", [(b, tag_id) for b in book_ids])
        for book_id in book_ids:
            _lock(conn, book_id, "tags")


def remove_tags(conn: sqlite3.Connection, book_ids: list[int], names: list[str]) -> None:
    with conn:
        for name in filter(None, (_tag_name(n) for n in names)):
            row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
            if row:
                conn.executemany("DELETE FROM book_tags WHERE book_id=? AND tag_id=?", [(b, row[0]) for b in book_ids])
        conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT tag_id FROM book_tags)")


def bulk_update(conn: sqlite3.Connection, book_ids: list[int], *, status: str | None = None,
                add: list[str] | None = None, remove: list[str] | None = None,
                authors: list[str] | None = None, rating: int | None = None) -> int:
    """Apply the same change to many books (FR-25)."""
    for book_id in book_ids:
        fields = {k: v for k, v in (("status", status), ("rating", rating)) if v not in (None, "")}
        if fields:
            update_book(conn, book_id, fields)
        if authors:
            set_authors(conn, book_id, authors)
    if add:
        add_tags(conn, book_ids, add)
    if remove:
        remove_tags(conn, book_ids, remove)
    return len(book_ids)


# ------------------------------------------------------------------ reading ----


def _attach(conn: sqlite3.Connection, books: list[dict]) -> list[dict]:
    by_id = {b["id"]: b for b in books}
    for b in books:
        b["authors"], b["tags"], b["files"] = [], [], []
    ids = list(by_id)
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            f"SELECT ba.book_id, a.id, a.name FROM book_authors ba JOIN authors a ON a.id=ba.author_id"
            f" WHERE ba.book_id IN ({marks}) ORDER BY ba.position", part):
            by_id[r[0]]["authors"].append({"id": r[1], "name": r[2]})
        for r in conn.execute(
            f"SELECT bt.book_id, t.name FROM book_tags bt JOIN tags t ON t.id=bt.tag_id"
            f" WHERE bt.book_id IN ({marks}) ORDER BY fold(t.name)", part):
            by_id[r[0]]["tags"].append(r[1])
        for r in conn.execute(f"SELECT book_id, path FROM files WHERE book_id IN ({marks}) ORDER BY id", part):
            by_id[r[0]]["files"].append(r[1])
    return books


def get_book(conn: sqlite3.Connection, book_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM books WHERE id=? AND deleted_at IS NULL", (book_id,)).fetchone()
    if row is None:
        return None
    book = _attach(conn, [dict(row)])[0]
    book["locked_fields"] = json.loads(book["locked_fields"])
    return book


def _where(filters: list[Filter], text: str | None) -> tuple[str, list]:
    where, params = filter_sql(filters)
    if text and text.strip():
        # Quick filter over what identifies a book: title, authors, series, notes.
        like = "%" + fold(text.strip()).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += (
            " AND (fold(b.title) LIKE ? ESCAPE '\\' OR fold(coalesce(b.notes,'')) LIKE ? ESCAPE '\\'"
            " OR fold(coalesce(b.series,'')) LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM book_authors ba"
            " JOIN authors a ON a.id=ba.author_id WHERE ba.book_id=b.id AND fold(a.name) LIKE ? ESCAPE '\\'))"
        )
        params += [like] * 4
    return where, params


def list_books(conn: sqlite3.Connection, filters: list[Filter] | None = None, text: str | None = None,
               sort: str = "title", limit: int = 60, offset: int = 0) -> tuple[list[dict], int]:
    where, params = _where(filters or [], text)
    order = SORTS.get(sort, SORTS["title"])
    total = conn.execute(f"SELECT count(*) FROM books b WHERE b.deleted_at IS NULL{where}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT b.* FROM books b WHERE b.deleted_at IS NULL{where} ORDER BY {order}, fold(b.title), b.id"
        " LIMIT ? OFFSET ?", [*params, limit, offset],
    ).fetchall()
    return _attach(conn, [dict(r) for r in rows]), total


def matching_ids(conn: sqlite3.Connection, filters: list[Filter] | None = None, text: str | None = None) -> list[int]:
    where, params = _where(filters or [], text)
    return [r[0] for r in conn.execute(f"SELECT b.id FROM books b WHERE b.deleted_at IS NULL{where}", params)]


def facets(conn: sqlite3.Connection, book_ids: list[int] | None = None, top: int = 12) -> dict[str, list[tuple]]:
    """Counts per facet value, over the given books (None = the whole library)."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS facet_ids(id INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM facet_ids")
    if book_ids is None:
        conn.execute("INSERT INTO facet_ids SELECT id FROM books WHERE deleted_at IS NULL")
    else:
        conn.executemany("INSERT OR IGNORE INTO facet_ids VALUES (?)", [(b,) for b in book_ids])
    base = "FROM books b JOIN facet_ids f ON f.id=b.id"

    def counts(sql: str, limit: int = top) -> list[tuple]:
        return [tuple(r) for r in conn.execute(sql + f" LIMIT {limit}")]

    result = {
        "status": counts(f"SELECT b.status, count(*) {base} GROUP BY 1 ORDER BY 2 DESC"),
        "format": counts(f"SELECT b.format, count(*) {base} GROUP BY 1 ORDER BY 2 DESC"),
        "lang": counts(f"SELECT b.language, count(*) {base} WHERE b.language IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"),
        "rating": counts(f"SELECT b.rating, count(*) {base} WHERE b.rating IS NOT NULL GROUP BY 1 ORDER BY 1 DESC"),
        "tag": counts(
            "SELECT t.name, count(*) FROM book_tags bt JOIN tags t ON t.id=bt.tag_id JOIN facet_ids f"
            " ON f.id=bt.book_id GROUP BY t.id ORDER BY 2 DESC, fold(t.name)", 30),
        "author": counts(
            "SELECT a.name, count(*) FROM book_authors ba JOIN authors a ON a.id=ba.author_id JOIN facet_ids f"
            " ON f.id=ba.book_id GROUP BY a.id ORDER BY 2 DESC, fold(a.sort_name)"),
        "year": counts(
            f"SELECT (b.year / 10) * 10, count(*) {base} WHERE b.year IS NOT NULL GROUP BY 1 ORDER BY 1 DESC"),
        "folder": counts(
            "SELECT r.path, count(DISTINCT fl.book_id) FROM files fl JOIN roots r ON r.id=fl.root_id"
            " JOIN facet_ids f ON f.id=fl.book_id GROUP BY r.id ORDER BY 2 DESC"),
        "index": counts(f"SELECT b.index_status, count(*) {base} GROUP BY 1 ORDER BY 2 DESC"),
    }
    conn.commit()
    return result


def all_tags(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM tags ORDER BY fold(name)")]


def all_authors(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT a.id, a.name, a.sort_name, count(ba.book_id) AS books FROM authors a"
        " LEFT JOIN book_authors ba ON ba.author_id=a.id GROUP BY a.id ORDER BY fold(a.sort_name)")]
