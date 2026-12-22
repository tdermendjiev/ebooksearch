"""ebooksearch command line."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time

from . import __version__
from .config import Config
from .db import connect
from .indexer import IndexStats, add_root, finish_index, index_pending, mark_for_reindex, reset_index, scan
from .search import HL_CLOSE, HL_OPEN, MODES, BookHit, Hit, QueryError, effective_mode, parse_query, search


def _eta(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


class _Progress:
    """One status line on a terminal, occasional plain lines otherwise."""

    def __init__(self) -> None:
        self.tty = sys.stderr.isatty()
        self.last = 0.0

    def line(self, text: str, force: bool = False) -> None:
        current = time.monotonic()
        if not force and current - self.last < (0.1 if self.tty else 10):
            return
        self.last = current
        if self.tty:
            width = shutil.get_terminal_size().columns - 1
            sys.stderr.write("\r" + text[:width].ljust(width))
        else:
            sys.stderr.write(text + "\n")
        sys.stderr.flush()

    def clear(self) -> None:
        if self.tty:
            sys.stderr.write("\r" + " " * (shutil.get_terminal_size().columns - 1) + "\r")
            sys.stderr.flush()

    def index(self, stats: IndexStats, path: str) -> None:
        rate = stats.done / stats.seconds if stats.seconds else 0
        remaining = (stats.total - stats.done) / rate if rate else 0
        chunk_rate = stats.chunks / stats.seconds if stats.seconds else 0
        self.line(
            f"[{stats.done}/{stats.total}] {chunk_rate:,.0f} chunks/s  ETA {_eta(remaining)}  "
            f"{os.path.basename(path)}",
            force=stats.done == stats.total,
        )


def _open_semantic(cfg: Config, conn):
    """Load the embedding model and vector store, or explain why that is not possible."""
    try:
        from .vectors import Semantic

        return Semantic(cfg, conn)
    except ImportError as exc:
        print(f"Semantic search is unavailable ({exc}). Run: uv sync", file=sys.stderr)
    except OSError as exc:  # model not downloaded and no network
        print(f"Could not load the embedding model {cfg.embedding_model}: {exc}", file=sys.stderr)
    return None


def _run_embed(conn, cfg: Config) -> int:
    from .vectors import embed_pending

    waiting = conn.execute(
        "SELECT count(*), coalesce(sum(n_chunks), 0) FROM books WHERE embedded=0 AND n_chunks>0 AND deleted_at IS NULL"
    ).fetchone()
    stale = conn.execute("SELECT 1 FROM books WHERE embedded=1 AND (deleted_at IS NOT NULL OR n_chunks=0)").fetchone()
    if not waiting[0] and not stale:
        print("Embed: nothing to embed.")
        return 0
    semantic = _open_semantic(cfg, conn)
    if semantic is None:
        return 1
    progress = _Progress()

    def show(stats) -> None:
        rate = stats.chunks / stats.seconds if stats.seconds else 0
        remaining = (stats.total_chunks - stats.chunks) / rate if rate else 0
        progress.line(
            f"embedding [{stats.books}/{stats.total_books} books] {stats.chunks:,}/{stats.total_chunks:,} chunks  "
            f"{rate:,.0f} chunks/s  ETA {_eta(remaining)}", force=stats.chunks == stats.total_chunks)

    print(f"Embed: {waiting[1]:,} chunks from {waiting[0]} books on {semantic.embedder.device} "
          f"({cfg.embedding_model})", file=sys.stderr)
    stats = embed_pending(conn, semantic.store, semantic.embedder, show)
    progress.clear()
    rate = stats.chunks / stats.seconds if stats.seconds else 0
    print(f"Embed: {stats.chunks:,} chunks from {stats.books} books in {_eta(stats.seconds)} ({rate:,.0f} chunks/s)")
    if stats.interrupted:
        print("Interrupted. Run `ebooksearch embed` to continue where it stopped.")
        return 130
    return 0


def cmd_embed(args, cfg: Config) -> int:
    return _run_embed(connect(cfg.db_path), cfg)


def _run_index(conn, cfg: Config) -> int:
    progress = _Progress()
    stats = scan(conn, cfg, progress.line)
    progress.clear()
    for root in stats.skipped_roots:
        print(f"warning: {root} is missing or empty, skipped (nothing was removed)", file=sys.stderr)
    print(
        f"Scan: {stats.seen} files — {stats.new} new, {stats.changed} changed, "
        f"{stats.relocated} moved/duplicate, {stats.removed} removed, {stats.unchanged} unchanged"
        + (f", {stats.unreadable} unreadable" if stats.unreadable else "")
    )
    result = index_pending(conn, cfg, progress.index)
    progress.clear()
    finish_index(conn, result.chunks)
    if result.total == 0:
        print("Index: nothing to index.")
        return 0
    rate = result.chunks / result.seconds if result.seconds else 0
    print(
        f"Index: {result.done}/{result.total} books in {_eta(result.seconds)} — "
        f"{result.indexed} indexed, {result.needs_ocr} need OCR, {result.drm} DRM, {result.failed} failed; "
        f"{result.chunks:,} chunks ({rate:,.0f}/s)"
    )
    if result.interrupted:
        print("Interrupted. Run the command again to continue where it stopped.")
        return 130
    if result.failed:
        print("Run `ebooksearch problems` to see what failed and why.")
    return 0


def cmd_index(args, cfg: Config) -> int:
    conn = connect(cfg.db_path)
    for folder in args.folders:
        add_root(conn, folder, args.exclude)
    if not conn.execute("SELECT 1 FROM roots").fetchone():
        print("No library folders yet. Use: ebooksearch index <folder>", file=sys.stderr)
        return 2
    if args.retry_failed:
        mark_for_reindex(conn, only_failed=True)
    code = _run_index(conn, cfg)
    if code == 0 and not args.no_embed:
        code = _run_embed(conn, cfg)  # phase 2; keyword search already works
    return code


def cmd_rebuild(args, cfg: Config) -> int:
    conn = connect(cfg.db_path)
    count = reset_index(conn)
    print(f"Queued {count} books for re-indexing (catalogue metadata is kept).")
    code = _run_index(conn, cfg)
    return _run_embed(conn, cfg) if code == 0 else code


def cmd_ocr(args, cfg: Config) -> int:
    from . import ocr

    conn = connect(cfg.db_path)
    books = ocr.pending(conn, cfg, redo=args.redo, book_ids=args.book)
    if not books:
        print("OCR: no scanned books are waiting. (--redo reads the ones already done again.)")
        return 0
    languages = [code.strip() for code in args.languages.split(",") if code.strip()] if args.languages else None
    progress = _Progress()

    def show(stats, path: str) -> None:
        rate = stats.pages / stats.seconds if stats.seconds else 0
        remaining = (stats.total_pages - stats.pages) / rate if rate else 0
        progress.line(
            f"OCR [{stats.books}/{stats.total_books} books] {stats.pages:,}/{stats.total_pages:,} pages  "
            f"{rate:.1f} pages/s  ETA {_eta(remaining)}  {os.path.basename(path)}",
            force=stats.pages == stats.total_pages)

    print(f"OCR: {len(books)} scanned books, languages: {', '.join(languages or cfg.ocr_languages)}", file=sys.stderr)
    try:
        stats = ocr.run(conn, cfg, books, show, languages=languages,
                        say=lambda line: print(f"  {line}", file=sys.stderr, flush=True))
    except ocr.OcrError as exc:
        print(f"OCR cannot run: {exc}", file=sys.stderr)
        return 1
    progress.clear()
    print(f"OCR: read {stats.pages:,} pages of {stats.books} books in {_eta(stats.seconds)}"
          + (f"; {stats.failed_pages} pages could not be read" if stats.failed_pages else ""))
    for line in stats.errors:
        print(f"  failed: {line}", file=sys.stderr)
    if stats.interrupted:
        print("Interrupted. Run `ebooksearch ocr` to continue with the books that are left.")
    code = _run_index(conn, cfg)  # the books that were read are now searchable by keyword
    if code == 0 and not args.no_embed:
        code = _run_embed(conn, cfg)
    return 130 if stats.interrupted else code or (1 if stats.errors else 0)


def cmd_backup(args, cfg: Config) -> int:
    from . import backup

    conn = connect(cfg.db_path)
    if args.no_books:
        cfg.backup_books = False
    try:
        print(backup.run(conn, cfg, progress=lambda line: print(f"  {line}", flush=True), do_upload=not args.no_upload))
    except backup.BackupError as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_restore(args, cfg: Config) -> int:
    from . import backup

    conn = connect(cfg.db_path)
    try:
        path = args.file or (backup.list_snapshots(cfg) or [None])[-1]
        if path is None:
            print(f"No backups in {backup.backups_dir(cfg)}; name a file.", file=sys.stderr)
            return 1
        stats = backup.restore(conn, cfg, path)
    except backup.BackupError as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        return 1
    print(f"Restored metadata for {stats.restored} books from the backup of {stats.created}"
          f" ({stats.searches} saved searches, {stats.covers} covers).")
    if stats.missing:
        print(f"{stats.missing} books in the backup are not in this library, so they were skipped. Put the files in a"
              " library folder, run 'ebooksearch index', then restore again. First few:")
        for title in stats.missing_titles[:10]:
            print(f"  {title}")
    return 0


def _paint(snippet: str, colour: bool) -> str:
    if colour:
        return snippet.replace(HL_OPEN, "\x1b[1;33m").replace(HL_CLOSE, "\x1b[0m")
    return snippet.replace(HL_OPEN, "«").replace(HL_CLOSE, "»")


def _location(hit: Hit) -> str:
    parts = []
    if hit.page is not None:
        parts.append(f"p. {hit.page}")
    if hit.chapter:
        parts.append(hit.chapter if len(hit.chapter) <= 70 else hit.chapter[:69] + "…")
    if hit.page is None:
        parts.append(f"{hit.position:.0%}")
    return " · ".join(parts)


def _heading(title: str, authors: list[str], fmt: str, colour: bool) -> str:
    text = title + (f" — {', '.join(authors)}" if authors else "")
    return (f"\x1b[1m{text}\x1b[0m" if colour else text) + f"  [{fmt}]"


def cmd_search(args, cfg: Config) -> int:
    if not cfg.db_path.exists():
        print("Nothing indexed yet. Use: ebooksearch index <folder>", file=sys.stderr)
        return 2
    conn = connect(cfg.db_path)
    query = " ".join(args.query)
    try:
        from .vectors import has_vectors

        # Only pay for loading the model when this query will actually use it.
        mode = effective_mode(parse_query(query), args.mode, has_vectors(conn))
        semantic = _open_semantic(cfg, conn) if mode != "keyword" else None
        if mode == "semantic" and semantic is None:
            return 1
        started = time.perf_counter()
        result = search(conn, query, limit=args.limit, group_by_book=args.books, book_id=args.book,
                        mode=mode if semantic else "keyword", semantic=semantic)
    except QueryError as exc:
        print(f"Query error: {exc}", file=sys.stderr)
        return 2
    elapsed = (time.perf_counter() - started) * 1000
    if args.json:
        print(result.to_json())
        return 0
    colour = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    dim = (lambda s: f"\x1b[2m{s}\x1b[0m") if colour else (lambda s: s)
    if not result.hits and not result.books:
        print("No matches.")
        return 1
    if result.hits:
        for n, hit in enumerate(result.hits, 1):
            why = "" if result.mode == "keyword" else f"  ({hit.matched})"
            print(f"{n:>2}. {_heading(hit.title, hit.authors, hit.format, colour)}  {dim(_location(hit) + why)}")
            print(f"    {_paint(hit.snippet, colour)}")
            print(dim(f"    #{hit.book_id}  {hit.path}"))
            print()
    for n, book in enumerate(result.books, 1):
        book: BookHit
        count = f"  {book.matches} match{'es' if book.matches != 1 else ''}" if book.matches else ""
        print(f"{n:>2}. {_heading(book.title, book.authors, book.format, colour)}{dim(count)}")
        for hit in book.passages:
            print(f"    {dim(_location(hit) + ':')} {_paint(hit.snippet, colour)}")
        print(dim(f"    #{book.book_id}  {book.path}"))
        print()
    summary = f"{result.total_books} book{'s' if result.total_books != 1 else ''}"
    if result.total_passages:
        summary = f"{result.total_passages:,} passages in " + summary
    print(dim(f"{summary} · {result.mode} · {elapsed:.0f} ms"))
    if result.not_embedded:
        print(dim(f"{result.not_embedded:,} books not yet in the semantic index"))
    return 0


def cmd_status(args, cfg: Config) -> int:
    print(f"Data folder: {cfg.data_dir}")
    if not cfg.db_path.exists():
        print("Nothing indexed yet.")
        return 0
    conn = connect(cfg.db_path)
    for root in conn.execute("SELECT path, exclude FROM roots ORDER BY id"):
        files = conn.execute(
            "SELECT count(*) FROM files f JOIN roots r ON r.id=f.root_id WHERE r.path=?", (root["path"],)
        ).fetchone()[0]
        print(f"Library folder: {root['path']} ({files} files)")
    total = conn.execute("SELECT count(*) FROM books WHERE deleted_at IS NULL").fetchone()[0]
    print(f"Books: {total}")
    for row in conn.execute(
        "SELECT index_status, count(*) AS n FROM books WHERE deleted_at IS NULL GROUP BY 1 ORDER BY 2 DESC"
    ):
        print(f"  {row['index_status']:<12}{row['n']:>8}")
    kept = conn.execute("SELECT count(*) FROM books WHERE deleted_at IS NOT NULL").fetchone()[0]
    if kept:
        print(f"  (metadata kept for {kept} removed books, {cfg.deleted_retention_days} days)")
    chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    size = sum(p.stat().st_size for p in cfg.data_dir.glob("library.db*"))
    library = conn.execute(
        "SELECT coalesce(sum(size), 0) FROM books WHERE deleted_at IS NULL"
    ).fetchone()[0]
    share = f" ({size / library:.1%} of the {library / 1e9:.2f} GB library)" if library else ""
    embedded = conn.execute(
        "SELECT count(*), coalesce(sum(n_chunks), 0) FROM books WHERE embedded=1 AND deleted_at IS NULL"
    ).fetchone()
    model = conn.execute("SELECT value FROM meta WHERE key='embedding_model'").fetchone()
    vectors = sum(f.stat().st_size for f in cfg.vectors_dir.rglob("*") if f.is_file()) if cfg.vectors_dir.exists() else 0
    size += vectors
    share = f" ({size / library:.1%} of the {library / 1e9:.2f} GB library)" if library else ""
    print(f"Chunks: {chunks:,}")
    print(f"Embedded: {embedded[1]:,} chunks from {embedded[0]} books" + (f" ({model[0]})" if model else ""))
    print(f"Index size: {size / 1e6:,.1f} MB{share}, of which vectors {vectors / 1e6:,.1f} MB")
    return 0


def cmd_problems(args, cfg: Config) -> int:
    if not cfg.db_path.exists():
        print("Nothing indexed yet.")
        return 0
    conn = connect(cfg.db_path)
    rows = conn.execute(
        "SELECT b.index_status, b.index_error, b.format,"
        " (SELECT path FROM files f WHERE f.book_id=b.id ORDER BY f.id LIMIT 1) AS path"
        " FROM books b WHERE b.deleted_at IS NULL AND b.index_status IN ('failed','needs_ocr','drm','unsupported')"
        " ORDER BY b.index_status, path"
    ).fetchall()
    if not rows:
        print("No indexing problems.")
        return 0
    for row in rows:
        reason = row["index_error"] or (
            f".{row['format']} is listed in the catalogue but not indexed yet"
            if row["index_status"] == "unsupported" else ""
        )
        print(f"{row['index_status']:<12}{row['path']}\n{'':<12}{reason}")
    return 0


def _percentile(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * q))]


def cmd_bench(args, cfg: Config) -> int:
    import random

    conn = connect(cfg.db_path)
    semantic = _open_semantic(cfg, conn)
    rows = conn.execute("SELECT text FROM chunks ORDER BY random() LIMIT 2048").fetchall()
    if not rows:
        print("Nothing indexed yet.")
        return 1
    texts = [r["text"] for r in rows]
    if semantic:
        semantic.embedder.encode_docs(texts[:64])  # warm-up
        started = time.perf_counter()
        semantic.embedder.encode_docs(sorted(texts, key=len))
        took = time.perf_counter() - started
        print(f"Embedding: {len(texts) / took:,.0f} chunks/s on {semantic.embedder.device} "
              f"(batch {semantic.embedder.batch_size}, {cfg.embedding_model})")
        try:
            import torch

            if semantic.embedder.device == "cuda":
                print(f"Peak VRAM used by this process: {torch.cuda.max_memory_allocated() / 2**30:.1f} GB")
        except ImportError:
            pass
    # Queries made from the library itself: a short run of words from random passages.
    rng = random.Random(7)
    queries = []
    for text in texts:
        words = [w for w in text.split() if w.isalpha()]
        if len(words) > 30:
            start = rng.randrange(len(words) - 6)
            queries.append(" ".join(words[start:start + rng.choice((2, 3, 5))]))
        if len(queries) >= args.queries:
            break
    chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    print(f"Query latency over {len(queries)} queries, {chunks:,} chunks (passages view / books view):")
    for mode in MODES:
        if mode != "keyword" and semantic is None:
            continue
        line = []
        for grouped in (False, True):
            times = []
            for query in queries:
                started = time.perf_counter()
                search(conn, query, limit=20, group_by_book=grouped, mode=mode, semantic=semantic)
                times.append((time.perf_counter() - started) * 1000)
            line.append(f"p50 {_percentile(times, 0.5):.0f} ms, p95 {_percentile(times, 0.95):.0f} ms")
        print(f"  {mode:<9}{line[0]}  /  {line[1]}")
    return 0


def cmd_eval(args, cfg: Config) -> int:
    from .db import fold

    conn = connect(cfg.db_path)
    cases = []
    with open(args.file, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if line.strip() and not line.startswith("#") and "\t" in line:
                query, expected = line.split("\t", 1)
                cases.append((query.strip(), expected.strip()))
    semantic = _open_semantic(cfg, conn)

    def is_expected(book, expected: str) -> bool:
        if expected.startswith("#"):
            return book.book_id == int(expected[1:])
        return any(fold(option.strip()) in fold(book.title) for option in expected.split("|"))

    for mode in MODES:
        if mode != "keyword" and semantic is None:
            continue
        found, misses = 0, []
        for query, expected in cases:
            try:
                books = search(conn, query, limit=args.k, group_by_book=True, mode=mode, semantic=semantic).books
            except QueryError:
                books = []
            if any(is_expected(b, expected) for b in books):
                found += 1
            else:
                misses.append((query, expected, books[0].title if books else "-"))
        print(f"{mode:<9}{found}/{len(cases)} = {found / len(cases):.0%} with the right book in the top {args.k}")
        if args.show_misses:
            for query, expected, got in misses:
                print(f"    miss: {query!r} -> wanted {expected!r}, top was {got!r}")
    return 0


def cmd_serve(args, cfg: Config) -> int:
    import uvicorn

    from .web.app import create_app

    if args.port:
        cfg.port = args.port
    import socket

    def listen(address: str) -> socket.socket:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((address, cfg.port))
        except OSError:
            sock.close()
            raise
        return sock

    try:
        sockets = [listen(cfg.host)]
    except OSError:
        print(f"Port {cfg.port} is already in use by another program. "
              f"Pick another one: ebooksearch serve --port {cfg.port + 1}", file=sys.stderr)
        return 1
    url = f"http://{'localhost' if cfg.host == '127.0.0.1' else cfg.host}:{cfg.port}"
    print(f"Library search is running at {url}  (Ctrl-C to stop)")
    for address in cfg.also_listen:
        if address == cfg.host:
            continue
        try:
            sockets.append(listen(address))
            shown = f"[{address}]" if ":" in address else address
            print(f"  also at http://{shown}:{cfg.port}  (no login: every device that can reach it has full access)")
        except OSError as exc:  # e.g. Tailscale is not up; localhost still works
            print(f"  could not listen on {address}: {exc.strerror or exc}", file=sys.stderr)
    if args.open:
        import webbrowser

        webbrowser.open(url)
    app = create_app(cfg)
    app.state.backups.watch()  # the daily metadata backup
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    server.run(sockets=sockets)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ebooksearch", description="Private search engine for your ebooks.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--data-dir", help="where the index lives (default: ~/.local/share/ebooksearch)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", help="scan library folders and index new or changed books")
    p.add_argument("folders", nargs="*", help="folders to add to the library (none = rescan known folders)")
    p.add_argument("--exclude", action="append", metavar="GLOB", help="skip paths matching this pattern")
    p.add_argument("--workers", type=int, help="parallel extraction processes")
    p.add_argument("--retry-failed", action="store_true", help="try failed books again")
    p.add_argument("--no-embed", action="store_true", help="keyword index only, skip the embedding phase")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("search", help="search inside the books")
    p.add_argument("query", nargs="+")
    p.add_argument("-n", "--limit", type=int, default=10)
    p.add_argument("--books", action="store_true", help="group results per book")
    p.add_argument("--book", type=int, metavar="ID", help="search inside one book")
    p.add_argument("-m", "--mode", choices=MODES, default="hybrid",
                   help="hybrid (default) uses keyword only for exact syntax or before anything is embedded")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("embed", help="embed books that are not in the semantic index yet")
    p.set_defaults(func=cmd_embed)
    p = sub.add_parser("bench", help="measure embedding speed and query latency")
    p.add_argument("--queries", type=int, default=40, help="sample queries per mode")
    p.set_defaults(func=cmd_bench)
    p = sub.add_parser("eval", help="score a query test set: TSV of query<TAB>expected title (or #book-id)")
    p.add_argument("file")
    p.add_argument("-k", type=int, default=5)
    p.add_argument("--show-misses", action="store_true")
    p.set_defaults(func=cmd_eval)
    p = sub.add_parser("serve", help="start the web app on this machine")
    p.add_argument("--port", type=int)
    p.add_argument("--open", action="store_true", help="open the browser")
    p.set_defaults(func=cmd_serve)
    p = sub.add_parser("status", help="library and index summary")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("problems", help="books that could not be indexed, with reasons")
    p.set_defaults(func=cmd_problems)
    p = sub.add_parser("ocr", help="read scanned PDFs (the ones listed as 'needs OCR') so they become searchable")
    p.add_argument("--languages", metavar="CODES", help="Tesseract codes, e.g. eng,bul (default: ocr_languages)")
    p.add_argument("--redo", action="store_true", help="also read again the books that were already done")
    p.add_argument("--book", type=int, action="append", metavar="ID", help="only this book (repeatable)")
    p.add_argument("--workers", type=int, help="parallel OCR processes")
    p.add_argument("--no-embed", action="store_true", help="keyword index only, skip the embedding phase")
    p.set_defaults(func=cmd_ocr)
    p = sub.add_parser("backup", help="snapshot your metadata, and copy it and the books to backup_remote if set")
    p.add_argument("--no-upload", action="store_true", help="write the snapshot on this machine only")
    p.add_argument("--no-books", action="store_true", help="upload the metadata snapshots but not the book files")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="put tags, ratings, notes etc. from a backup back onto this library's books")
    p.add_argument("file", nargs="?", help="a metadata-*.json.gz file (default: the newest local backup)")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("rebuild", help="re-extract and re-index every book (metadata is kept)")
    p.add_argument("--workers", type=int)
    p.set_defaults(func=cmd_rebuild)

    args = parser.parse_args(argv)
    cfg = Config.load(args.data_dir)
    if getattr(args, "workers", None):
        cfg.workers = args.workers
    try:
        return args.func(args, cfg)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
