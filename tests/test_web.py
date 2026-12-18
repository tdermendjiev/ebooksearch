"""Milestone 3: the web UI, metadata editing, facets, and edits surviving a rebuild."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ebooksearch import catalog
from ebooksearch.indexer import index_pending, reset_index, scan
from ebooksearch.search import Filter, search
from ebooksearch.web.app import create_app
from test_m1 import library  # noqa: F401  (fixture)


@pytest.fixture()
def client(library):  # noqa: F811
    conn, cfg, books, _ = library
    return TestClient(create_app(cfg), base_url="http://localhost:8765"), conn, cfg


def _id(conn, fmt):
    return conn.execute("SELECT id FROM books WHERE format=? AND index_status='indexed'", (fmt,)).fetchone()[0]


def test_pages_render(client):
    c, conn, _ = client
    assert "Search inside" in c.get("/").text
    page = c.get("/?q=crimson+salamander").text
    assert "<mark>salamander</mark>" in page and "#page=29" in page  # opens the PDF at the page
    assert 'class="hit book"' in c.get("/?q=salamander&view=books").text
    assert "needs at least one word" in c.get("/?q=-only").text  # a query error is explained, not a 500
    assert "Nothing matched" in c.get("/?q=qqqzzz").text
    for url in ("/library", "/library?layout=table&sort=author", "/settings", "/export.csv", "/export.json",
                f"/book/{_id(conn, 'pdf')}", f"/cover/{_id(conn, 'pdf')}", f"/cover/{_id(conn, 'epub')}"):
        assert c.get(url).status_code == 200, url
    assert c.get(f"/file/{_id(conn, 'pdf')}").headers["content-type"] == "application/pdf"
    assert c.get("/book/9999").status_code == 404
    chunk = conn.execute("SELECT id, book_id FROM chunks WHERE text LIKE '%kraken%'").fetchone()
    reader = c.get(f"/read/{chunk['book_id']}?chunk={chunk['id']}&q=kraken").text
    assert 'id="target"' in reader and "<mark>kraken</mark>" in reader


def test_every_field_is_editable_and_survives_a_rebuild(client):
    c, conn, cfg = client
    book_id = _id(conn, "pdf")
    edits = {
        "title": "My Chronicle", "language": "de", "publisher": "Self", "year": 1999, "isbn": "9780000000002",
        "series": "Bay", "series_index": 2.0, "status": "read", "progress": 80.0, "rating": 5,
        "notes": "underlined the salamander bit", "date_started": "2026-01-02", "date_finished": "2026-02-03",
    }
    body = edits | {"authors": ["Ada Writer", "Bo Poet"], "add_tags": ["history/ancient", "fiction"]}
    assert c.post(f"/api/book/{book_id}", json=body).status_code == 200
    assert c.post(f"/api/book/{book_id}", json={"rating": 7}).status_code == 400
    assert c.post(f"/api/book/{book_id}", json={"hash": "x"}).status_code == 400  # system fields are read-only

    reset_index(conn)  # full rebuild: every book re-read from disk
    scan(conn, cfg)
    assert index_pending(conn, cfg).indexed == 3
    book = catalog.get_book(conn, book_id)
    assert {k: book[k] for k in edits} == edits
    assert [a["name"] for a in book["authors"]] == ["Ada Writer", "Bo Poet"]
    assert book["tags"] == ["fiction", "history/ancient"] and book["pages"] == 30
    assert search(conn, "salamander").hits[0].title == "My Chronicle"


def test_filters_combine_with_every_mode(client):
    c, conn, _ = client
    pdf, epub = _id(conn, "pdf"), _id(conn, "epub")
    catalog.add_tags(conn, [pdf], ["history/ancient"])
    catalog.update_book(conn, pdf, {"status": "read", "rating": 4})

    class Fake:  # semantic side: returns every chunk, so only the filters decide
        def query(self, text, k, book_ids=None):
            rows = conn.execute("SELECT id, book_id FROM chunks ORDER BY id").fetchall()
            return [(r["id"], 0.5) for r in rows if book_ids is None or r["book_id"] in book_ids][:k]

    conn.execute("UPDATE books SET embedded=1 WHERE n_chunks>0")
    conn.commit()
    for mode in ("keyword", "hybrid", "semantic"):
        kw = dict(mode=mode, semantic=Fake(), limit=50)
        assert {h.book_id for h in search(conn, "harbour tag:history status:read rating:>=4", **kw).hits} == {pdf}
        assert {h.book_id for h in search(conn, "kraken", extra_filters=[Filter("format", "epub")], **kw).hits} == {epub}
        assert search(conn, "harbour status:unread format:pdf", **kw).hits == []
        assert search(conn, "harbour -tag:history format:pdf", **kw).hits == []
    # the same through the UI: a facet selection narrows the results
    page = c.get("/?q=harbour+OR+kraken&mode=keyword&f=tag:history").text
    assert "The Chronicle of Saltwater Bay" in page and "Vingt mille lieues" not in page
    assert "history/ancient" in c.get("/library?f=status:read").text


def test_bulk_edit_and_saved_search(client):
    c, conn, _ = client
    ids = [r[0] for r in conn.execute("SELECT id FROM books WHERE index_status='indexed'")]
    r = c.post("/api/bulk", json={"ids": ids, "status": "reading", "add": ["shelf-a"], "authors": ["Group Author"]})
    assert r.json() == {"ok": True, "count": 3}
    assert conn.execute(
        "SELECT count(*) FROM books WHERE status='reading' AND date_started IS NOT NULL").fetchone()[0] == 3
    assert c.post("/api/bulk", json={"ids": ids[:1], "remove": ["shelf-a"]}).status_code == 200
    assert len(catalog.matching_ids(conn, [Filter("tag", "shelf-a")])) == 2
    assert len(catalog.matching_ids(conn, [Filter("author", "group")])) == 3
    assert c.post("/api/bulk", json={"ids": []}).status_code == 400
    c.post("/api/searches", json={"query": "salamander", "params": "mode=keyword", "name": "Lizards"})
    assert "Lizards" in c.get("/").text


def test_only_localhost_and_no_cross_site_posts(client):
    c, conn, _ = client
    assert c.get("/", headers={"host": "attacker.example"}).status_code == 403
    r = c.post(f"/api/book/{_id(conn, 'pdf')}", json={"rating": 1}, headers={"origin": "http://attacker.example"})
    assert r.status_code == 403


def test_epub_opens_in_the_browser(client):
    c, conn, _ = client
    import json
    import re

    chunk = conn.execute("SELECT c.id, c.book_id FROM chunks c JOIN books b ON b.id=c.book_id"
                         " WHERE b.format='epub' AND c.text LIKE '%kraken%'").fetchone()
    assert f"/epub/{chunk['book_id']}?chunk={chunk['id']}" in c.get("/?q=kraken").text  # hits link to the reader
    assert f'href="/epub/{chunk["book_id"]}"' in c.get(f"/book/{chunk['book_id']}").text
    page = c.get(f"/epub/{chunk['book_id']}?chunk={chunk['id']}&q=kraken")
    assert page.status_code == 200
    state = json.loads(re.search(r'<script id="epub-state"[^>]*>(.*?)</script>', page.text, re.S).group(1))
    assert state["find"]["needle"] and state["words"] == ["kraken"]
    # the chapter the reader opens at is the one holding the passage, served with scripts blocked
    chapter = c.get(state["base"] + state["spine"][state["start"]])
    assert chapter.status_code == 200 and "kraken" in chapter.text.lower()
    assert "html" in chapter.headers["content-type"]
    assert "script-src 'none'" in chapter.headers["content-security-policy"]
    assert c.get(state["base"] + "..%2F..%2F..%2Flibrary.db").status_code == 404
    assert c.get(state["base"] + "no/such/file.xhtml").status_code == 404
    assert c.get(f"/epub/{_id(conn, 'pdf')}").status_code == 404


def test_upload_adds_a_book_without_touching_existing_files(client):
    c, conn, cfg = client
    import os

    c.app.state.job.request = lambda: None  # indexing is run by hand below
    root = conn.execute("SELECT path FROM roots").fetchone()[0]
    before = {os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs}
    text = ("The zeppelin drifted over the quiet marshes at dawn. " * 40).encode()

    added = c.post("/api/upload?name=..%2F..%2Fevil%2FZeppelin%20notes.txt", content=text).json()
    assert added["status"] == "added" and added["name"] == "Zeppelin notes.txt"
    assert added["path"] == os.path.join(root, "uploads", "Zeppelin notes.txt")  # inside the library, name made safe
    scan(conn, cfg)
    index_pending(conn, cfg)
    assert [h.title for h in search(conn, "zeppelin marshes").hits] == ["Zeppelin notes"]

    again = c.post("/api/upload?name=same%20book.txt", content=text).json()  # same content: not stored twice
    assert again["status"] == "duplicate" and again["book_id"]
    other = c.post("/api/upload?name=Zeppelin%20notes.txt", content=text + b" More.").json()  # same name: kept apart
    assert other["name"] == "Zeppelin notes (2).txt"

    for name, body in (("virus.exe", b"MZ"), ("fake.pdf", b"not a pdf at all"), ("empty.txt", b"")):
        r = c.post(f"/api/upload?name={name}", content=body)
        assert r.status_code == 400 and r.json()["error"], name
    cfg.max_upload_mb = 0
    assert c.post("/api/upload?name=big.txt", content=text).status_code == 400
    after = {os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs}
    assert after - before == {added["path"], os.path.join(root, "uploads", other["name"])}  # nothing else written
    assert c.post("/api/upload?name=x.txt", content=text, headers={"Origin": "http://evil.example"}).status_code == 403
    assert "Add books" in c.get("/library").text
