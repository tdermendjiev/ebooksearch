"""Milestone 1 acceptance: correct pages for phrase/boolean queries, moves re-index nothing."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pymupdf
import pytest

from ebooksearch.chunker import chunk_segments, est_tokens
from ebooksearch.config import Config
from ebooksearch.db import connect
from ebooksearch.extract.base import Segment, from_filename, split_authors
from ebooksearch.indexer import add_root, index_pending, mark_for_reindex, scan
from ebooksearch.search import QueryError, parse_query, search

FILLER = (
    "The harbour lay quiet under a pale sky while the fishermen mended their nets. "
    "Nobody spoke of the storm that had passed, yet everyone remembered it well. "
)
SECRETS = {
    3: "The lighthouse keeper buried a brass sextant beneath the fig tree.",
    17: "Octavia whispered that the zeppelin would leave at midnight from Varna.",
    29: "A crimson salamander guarded the manuscript of the forgotten cartographer.",
}


def make_pdf(path: Path, pages: int = 30) -> None:
    doc = pymupdf.open()
    for n in range(1, pages + 1):
        page = doc.new_page()  # A4: 595 x 842
        page.insert_text((72, 40), "The Chronicle of Saltwater Bay", fontsize=9)
        page.insert_text((290, 820), str(n), fontsize=9)
        body = FILLER * 6 + SECRETS.get(n, "") + " " + FILLER * 4
        page.insert_textbox(pymupdf.Rect(72, 90, 523, 720), body, fontsize=10)
    doc.set_metadata({"title": "The Chronicle of Saltwater Bay", "author": "Marin, Elena"})
    doc.save(path)
    doc.close()


def make_epub(path: Path) -> None:
    chapters = {
        "ch1.xhtml": ("Départ", "Le capitaine Némo observait l'océan depuis la passerelle. " * 30),
        "ch2.xhtml": ("Tempête", "La tempête éclata près de l'île mystérieuse, où dormait un kraken argenté. " * 30),
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
                   '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                   "</rootfiles></container>")
        items = "".join(f'<item id="c{i}" href="{name}" media-type="application/xhtml+xml"/>'
                        for i, name in enumerate(chapters))
        refs = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
        z.writestr("OEBPS/content.opf",
                   '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata '
                   'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Vingt mille lieues</dc:title>'
                   "<dc:creator>Jules Verne</dc:creator><dc:language>fr</dc:language>"
                   "<dc:date>1870-01-01</dc:date></metadata>"
                   f"<manifest>{items}</manifest><spine>{refs}</spine></package>")
        for name, (title, text) in chapters.items():
            z.writestr(f"OEBPS/{name}",
                       f"<html><head><title>x</title><style>p{{}}</style></head><body><h1>{title}</h1>"
                       f"<p>{text}</p></body></html>")


@pytest.fixture()
def library(tmp_path):
    books = tmp_path / "books"
    (books / "sub").mkdir(parents=True)
    make_pdf(books / "chronicle.pdf")
    make_epub(books / "sub" / "verne.epub")
    (books / "Ivan Vazov - Under the Yoke.txt").write_text(
        ("Бай Марко вечеряше със семейството си на двора. " * 40 + "\n\n") * 5, encoding="utf-8")
    (books / "broken.pdf").write_bytes(b"%PDF-1.4 this is not really a pdf")
    (books / "comic.cbz").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    cfg = Config(data_dir=tmp_path / "data", workers=2)
    conn = connect(cfg.db_path)
    add_root(conn, str(books))
    scan(conn, cfg)
    stats = index_pending(conn, cfg)
    return conn, cfg, books, stats


def test_index_run(library):
    conn, _cfg, _books, stats = library
    assert (stats.indexed, stats.failed) == (3, 1)  # broken.pdf is reported, not fatal
    statuses = dict(conn.execute("SELECT format, index_status FROM books WHERE format='cbz'").fetchall())
    assert statuses == {"cbz": "unsupported"}
    error = conn.execute("SELECT index_error FROM books WHERE index_status='failed'").fetchone()[0]
    assert error


def test_metadata(library):
    conn, *_ = library
    row = conn.execute("SELECT * FROM books WHERE format='pdf' AND index_status='indexed'").fetchone()
    assert row["title"] == "The Chronicle of Saltwater Bay" and row["pages"] == 30 and row["language"] == "en"
    authors = [r[0] for r in conn.execute("SELECT name FROM authors ORDER BY name")]
    assert authors == ["Elena Marin", "Ivan Vazov", "Jules Verne"]
    epub = conn.execute("SELECT * FROM books WHERE format='epub'").fetchone()
    assert (epub["title"], epub["year"], epub["language"]) == ("Vingt mille lieues", 1870, "fr")
    txt = conn.execute("SELECT * FROM books WHERE format='txt'").fetchone()
    assert (txt["title"], txt["language"]) == ("Under the Yoke", "bg")


@pytest.mark.parametrize("page,phrase", [
    (3, '"brass sextant beneath the fig tree"'),
    (17, '"zeppelin would leave at midnight"'),
    (29, '"crimson salamander"'),
])
def test_phrase_returns_correct_page(library, page, phrase):
    conn, *_ = library
    result = search(conn, phrase)
    assert [h.page for h in result.hits] == [page]  # one hit, overlap de-duplicated
    assert "\x02" in result.hits[0].snippet


def test_boolean_prefix_near(library):
    conn, *_ = library
    pages = lambda q: sorted(h.page for h in search(conn, q, limit=50).hits)
    assert pages("sextant OR zeppelin") == [3, 17]
    assert pages("sextant AND zeppelin") == []
    assert pages("(sextant OR zeppelin OR salamander) NOT midnight") == [3, 29]
    assert pages("salamander -sextant") == [29]
    assert pages("cartogr*") == [29]
    assert pages("NEAR(zeppelin midnight, 6)") == [17]
    assert pages("NEAR(zeppelin sextant, 6)") == []
    assert pages("ZEPPELIN varna") == [17]


def test_running_headers_are_stripped(library):
    conn, *_ = library
    # The header is on all 30 pages; had it been indexed it would match everywhere.
    assert search(conn, '"Chronicle of Saltwater Bay"').total_passages == 0


def test_epub_chapter_and_accents(library):
    conn, *_ = library
    result = search(conn, "kraken argente")  # no accents typed
    assert result.hits and result.hits[0].chapter == "Tempête" and result.hits[0].page is None
    assert search(conn, "nemo ocean").hits[0].chapter == "Départ"
    assert search(conn, "марко вечеряше").hits[0].title == "Under the Yoke"


def test_filters(library):
    conn, *_ = library
    assert search(conn, "salamander author:marin format:pdf lang:en").total_books == 1
    assert search(conn, "salamander author:verne").total_books == 0
    assert search(conn, "kraken year:<1900 status:unread").total_books == 1
    assert search(conn, "kraken -format:epub").total_books == 0
    assert [b.title for b in search(conn, "format:epub").books] == ["Vingt mille lieues"]
    books = search(conn, "harbour OR kraken OR марко", group_by_book=True).books
    assert len(books) == 3 and all(b.matches >= 1 and b.passages for b in books)


def test_bad_queries():
    for query in ["-only", "NOT x", "status:finished foo", "(a b", "year:soon x"]:
        with pytest.raises(QueryError):
            parse_query(query)
    assert parse_query('he said "unfinished').match == '("he" AND "said" AND "unfinished")'


def test_move_reindexes_nothing(library):
    conn, cfg, books, _ = library
    before = conn.execute("SELECT id, last_indexed FROM books WHERE format='pdf' AND index_status='indexed'").fetchone()
    conn.execute("UPDATE books SET rating=5, notes='keep me' WHERE id=?", (before["id"],))
    conn.commit()
    (books / "moved").mkdir()
    shutil.move(books / "chronicle.pdf", books / "moved" / "renamed chronicle.pdf")
    stats = scan(conn, cfg)
    assert (stats.new, stats.changed, stats.relocated, stats.removed) == (0, 0, 1, 1)
    assert index_pending(conn, cfg).total == 0
    after = conn.execute("SELECT * FROM books WHERE id=?", (before["id"],)).fetchone()
    assert (after["rating"], after["notes"], after["deleted_at"]) == (5, "keep me", None)
    hit = search(conn, "salamander").hits[0]
    assert hit.path.endswith("moved/renamed chronicle.pdf") and hit.page == 29


def test_duplicate_is_one_book(library):
    conn, cfg, books, _ = library
    shutil.copy(books / "sub" / "verne.epub", books / "copy of verne.epub")
    stats = scan(conn, cfg)
    assert stats.relocated == 1 and index_pending(conn, cfg).total == 0
    assert conn.execute("SELECT count(*) FROM books WHERE format='epub'").fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM files f JOIN books b ON b.id=f.book_id WHERE b.format='epub'").fetchone()[0] == 2


def test_delete_keeps_metadata_and_restores(library):
    conn, cfg, books, _ = library
    book_id = conn.execute("SELECT id FROM books WHERE format='epub'").fetchone()[0]
    conn.execute("UPDATE books SET rating=4 WHERE id=?", (book_id,))
    conn.commit()
    stash = books.parent / "verne.epub"
    shutil.move(books / "sub" / "verne.epub", stash)
    assert scan(conn, cfg).removed == 1
    assert search(conn, "kraken").total_passages == 0
    shutil.move(stash, books / "back.epub")
    scan(conn, cfg)
    assert index_pending(conn, cfg).indexed == 1
    row = conn.execute("SELECT id, rating FROM books WHERE format='epub'").fetchone()
    assert (row["id"], row["rating"]) == (book_id, 4)
    assert search(conn, "kraken").total_passages > 0


def test_changed_file_and_locked_fields(library):
    conn, cfg, books, _ = library
    book_id = conn.execute("SELECT id FROM books WHERE format='txt'").fetchone()[0]
    conn.execute("UPDATE books SET title='My title', locked_fields='[\"title\"]' WHERE id=?", (book_id,))
    conn.commit()
    path = books / "Ivan Vazov - Under the Yoke.txt"
    path.write_text(path.read_text(encoding="utf-8") + "\n\nНова глава за чорбаджи Юрдан.", encoding="utf-8")
    stats = scan(conn, cfg)
    assert stats.changed == 1 and index_pending(conn, cfg).indexed == 1
    assert search(conn, "чорбаджи юрдан").hits[0].book_id == book_id
    assert conn.execute("SELECT title FROM books WHERE id=?", (book_id,)).fetchone()[0] == "My title"


def test_rebuild_keeps_metadata(library):
    conn, cfg, *_ = library
    conn.execute("UPDATE books SET status='read', rating=3")
    conn.commit()
    assert mark_for_reindex(conn) == 4
    index_pending(conn, cfg)
    assert conn.execute("SELECT count(*) FROM books WHERE status='read' AND rating=3").fetchone()[0] == 5
    assert search(conn, "salamander").hits[0].page == 29


def test_missing_root_removes_nothing(library):
    conn, cfg, books, _ = library
    shutil.move(books, books.parent / "unmounted")
    stats = scan(conn, cfg)
    assert stats.skipped_roots and stats.removed == 0
    assert search(conn, "salamander").total_passages == 1


def test_unpacked_epub_folder_is_one_book(library):
    conn, cfg, books, _ = library
    folder = books / "Apple Books" / "Verne unpacked.epub"
    folder.mkdir(parents=True)
    with zipfile.ZipFile(books / "sub" / "verne.epub") as z:
        z.extractall(folder)
    (folder / "OEBPS" / "ch2.xhtml").write_text(
        "<html><body><h1>Tempête</h1><p>" + "Un calmar géant surgit des profondeurs abyssales. " * 40
        + "</p></body></html>", encoding="utf-8")
    macos = books / "__MACOSX"
    macos.mkdir()
    (macos / "._junk.pdf").write_bytes(b"\x00\x05\x16\x07")
    stats = scan(conn, cfg)
    assert stats.new == 1  # the folder is one book; its HTML files are not books
    assert index_pending(conn, cfg).indexed == 1
    hit = search(conn, "calmar geant").hits[0]
    assert (hit.title, hit.chapter) == ("Vingt mille lieues", "Tempête") and hit.path == str(folder)
    assert scan(conn, cfg).unchanged == 6 and index_pending(conn, cfg).total == 0


def test_chunk_sizes_and_overlap():
    paragraph = " ".join(f"Sentence number {i} talks about nothing in particular." for i in range(40))
    segments = [Segment(paragraph, page=p) for p in range(1, 21)]
    chunks, total = chunk_segments(segments)
    assert len(chunks) > 10 and total > 0
    for chunk in chunks[:-1]:
        assert 250 <= est_tokens(chunk.text) <= 520
    for a, b in zip(chunks, chunks[1:]):
        assert a.char_start < b.char_start < a.char_start + len(a.text)  # they overlap
        assert b.page_start >= a.page_start
    huge = chunk_segments([Segment("word " * 20000)])[0]
    assert max(est_tokens(c.text) for c in huge) <= 520


def test_name_helpers():
    assert from_filename("/x/Ursula K. Le Guin - The Dispossessed (z-lib.org).epub") == (
        "The Dispossessed", ["Ursula K. Le Guin"])
    assert from_filename("/x/some_scanned_book.pdf") == ("some scanned book", [])
    assert split_authors("Knuth, Donald") == ["Donald Knuth"]
    assert split_authors("A. Author; B. Writer & C. Poet") == ["A. Author", "B. Writer", "C. Poet"]


class FakeSemantic:
    """Stands in for the model + vector store: 'finds' chunks containing a trigger word."""

    def __init__(self, conn, trigger):
        self.conn, self.trigger, self.calls = conn, trigger, []

    def query(self, text, k, book_ids=None):
        self.calls.append((text, book_ids))
        rows = self.conn.execute(
            "SELECT id, book_id FROM chunks WHERE text LIKE ? ORDER BY id", (f"%{self.trigger}%",)).fetchall()
        return [(r["id"], 0.9) for r in rows if book_ids is None or r["book_id"] in book_ids][:k]


def test_hybrid_fuses_keyword_and_semantic(library):
    conn, *_ = library
    for book_id, in conn.execute("SELECT id FROM books WHERE n_chunks > 0").fetchall():
        conn.execute("UPDATE books SET embedded=1 WHERE id=?", (book_id,))
    fake = FakeSemantic(conn, "kraken")
    # Natural-language query: no chunk holds all the words, the meaning-based side still finds it.
    result = search(conn, "sea monster sleeping near an island", mode="hybrid", semantic=fake)
    assert result.mode == "hybrid" and result.hits[0].chapter == "Tempête"
    assert result.hits[0].matched == "semantic" and fake.calls[-1][0] == "sea monster sleeping near an island"
    # Both sides agree on the zeppelin page: it is ranked first and labelled as such.
    fake.trigger = "zeppelin"
    top = search(conn, "zeppelin midnight", mode="hybrid", semantic=fake).hits[0]
    assert (top.page, top.matched) == (17, "both")
    # Exact syntax means exact matching: the model is not consulted.
    calls = len(fake.calls)
    assert search(conn, '"crimson salamander"', mode="hybrid", semantic=fake).mode == "keyword"
    assert len(fake.calls) == calls
    # Metadata filters reach the semantic side too.
    assert search(conn, "zeppelin lang:fr", mode="semantic", semantic=fake).hits == []
    assert fake.calls[-1][1] is not None and len(fake.calls[-1][1]) == 1
    books = search(conn, "zeppelin harbour", mode="hybrid", semantic=fake, group_by_book=True).books
    assert books[0].title == "The Chronicle of Saltwater Bay" and books[0].passages
    assert search(conn, "zeppelin", mode="hybrid").mode == "keyword"  # nothing embedded: plain keyword
