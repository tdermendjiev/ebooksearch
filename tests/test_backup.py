"""Backups: the metadata snapshot, restoring it onto a rebuilt library, and the rclone copy."""

from __future__ import annotations

import os
import shutil

import pytest

from ebooksearch import backup, catalog
from ebooksearch.config import Config
from ebooksearch.db import connect
from ebooksearch.indexer import add_root, index_pending, scan
from test_m1 import library  # noqa: F401  (fixture)


def _book(conn, fmt="epub"):
    return conn.execute("SELECT id FROM books WHERE format=? AND index_status='indexed'", (fmt,)).fetchone()[0]


def test_snapshot_restores_onto_a_fresh_index(library, tmp_path):  # noqa: F811
    conn, cfg, books, _ = library
    book_id = _book(conn)
    catalog.update_book(conn, book_id, {"title": "Twenty Thousand Leagues", "rating": 5, "status": "read",
                                        "notes": "Nemo!"})
    catalog.set_authors(conn, book_id, ["Jules Verne", "A. Translator"])
    catalog.add_tags(conn, [book_id], ["fiction/sea", "favourites"])
    conn.execute("INSERT INTO searches(query, params, name, last_used) VALUES ('kraken', 'mode=hybrid', 'Monsters', 'x')")
    conn.commit()
    cover = cfg.data_dir / "covers" / f"{book_id}.jpg"
    cover.parent.mkdir(parents=True, exist_ok=True)
    cover.write_bytes(b"\xff\xd8 my cover")
    cover.with_suffix(".custom").touch()

    path, created = backup.write_snapshot(conn, cfg)
    assert created and path.parent == cfg.data_dir / "backups"
    assert backup.write_snapshot(conn, cfg) == (path, False)  # nothing changed: no second file
    assert path.stat().st_size < 20_000  # metadata only, no book text

    # A new machine: the same books indexed from scratch, none of the metadata.
    fresh_cfg = Config(data_dir=tmp_path / "fresh", workers=2)
    fresh = connect(fresh_cfg.db_path)
    add_root(fresh, str(books))
    scan(fresh, fresh_cfg)
    index_pending(fresh, fresh_cfg)
    assert catalog.get_book(fresh, _book(fresh))["rating"] is None

    stats = backup.restore(fresh, fresh_cfg, path)
    assert stats.missing == 0 and stats.restored == conn.execute("SELECT count(*) FROM books").fetchone()[0]
    book = catalog.get_book(fresh, _book(fresh))
    assert (book["title"], book["rating"], book["status"], book["notes"]) == ("Twenty Thousand Leagues", 5, "read", "Nemo!")
    assert [a["name"] for a in book["authors"]] == ["Jules Verne", "A. Translator"]
    assert sorted(book["tags"]) == ["favourites", "fiction/sea"]
    assert "title" in book["locked_fields"]  # still protected from rescans
    assert fresh.execute("SELECT name FROM searches WHERE query='kraken'").fetchone()[0] == "Monsters"
    assert (fresh_cfg.data_dir / "covers" / f"{book['id']}.jpg").read_bytes() == b"\xff\xd8 my cover"

    # A book the backup knows but this library lacks is reported, not invented.
    os.remove(books / "Ivan Vazov - Under the Yoke.txt")
    empty_cfg = Config(data_dir=tmp_path / "partial", workers=2)
    partial = connect(empty_cfg.db_path)
    add_root(partial, str(books))
    scan(partial, empty_cfg)
    assert backup.restore(partial, empty_cfg, path).missing == 1

    with pytest.raises(backup.BackupError):
        (tmp_path / "junk.json.gz").write_bytes(b"not gzip")
        backup.restore(fresh, fresh_cfg, tmp_path / "junk.json.gz")


def test_old_snapshots_are_pruned(library):  # noqa: F811
    conn, cfg, _, _ = library
    cfg.backup_keep = 2
    folder = cfg.data_dir / "backups"
    folder.mkdir()
    for day in ("20250101", "20250102", "20250103"):
        (folder / f"metadata-{day}-000000.json.gz").write_bytes(b"old")
    path, created = backup.write_snapshot(conn, cfg)
    assert created and [p.name for p in backup.list_snapshots(cfg)] == ["metadata-20250103-000000.json.gz", path.name]


@pytest.mark.skipif(backup.find_rclone(Config()) is None, reason="rclone is not installed")
def test_upload_copies_metadata_and_books_and_never_deletes(library, tmp_path):  # noqa: F811
    conn, cfg, books, _ = library
    remote = tmp_path / "remote"  # rclone treats a local folder as a remote
    cfg.backup_remote = str(remote)
    (books / "uploads").mkdir()
    (books / "uploads" / ".half.part").write_bytes(b"unfinished upload")

    summary = backup.run(conn, cfg)
    assert "copied metadata and books" in summary and backup.last(conn)["ok"]
    assert len(list((remote / "metadata").glob("metadata-*.json.gz"))) == 1
    assert (remote / "books" / "books" / "sub" / "verne.epub").read_bytes() == (books / "sub" / "verne.epub").read_bytes()
    assert not list(remote.rglob("*.part"))

    os.remove(books / "chronicle.pdf")  # deleting a book here must not delete its backup
    backup.run(conn, cfg)
    assert (remote / "books" / "books" / "chronicle.pdf").exists()

    cfg.backup_books = False
    shutil.rmtree(remote)
    assert "copied metadata to" in backup.run(conn, cfg) and not (remote / "books").exists()

    cfg.backup_remote = "no-such-remote:x"
    with pytest.raises(backup.BackupError):
        backup.run(conn, cfg)
    assert not backup.last(conn)["ok"]
