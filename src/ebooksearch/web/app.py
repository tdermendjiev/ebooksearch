"""The local web app: Search, Library, Book detail, Settings."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from .. import __version__, catalog
from ..config import KNOWN_EXTENSIONS, Config
from ..db import connect, now
from ..indexer import add_root
from ..search import (
    FILTER_FIELDS,
    HL_CLOSE,
    HL_OPEN,
    MODES,
    Filter,
    QueryError,
    _word_spans,
    parse_query,
    search,
    similar_hits,
)
from ..extract.base import ExtractionError
from . import epubview, uploads
from .covers import make_cover, placeholder_svg
from .. import backup, ocr
from .jobs import BackupJob, IndexJob

HERE = Path(__file__).parent
PAGE_SIZE = 20
LIBRARY_PAGE = 60
STATUS_LABELS = {"unread": "Unread", "reading": "Reading", "read": "Read", "abandoned": "Abandoned"}
FACET_LABELS = {"status": "Read status", "tag": "Tags", "author": "Authors", "format": "Format",
                "lang": "Language", "year": "Year", "rating": "Rating", "folder": "Folder",
                "index": "Index status"}


def _highlight(snippet: str) -> Markup:
    return Markup(str(escape(snippet)).replace(HL_OPEN, "<mark>").replace(HL_CLOSE, "</mark>"))


def _duration(seconds: int) -> str:
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


INDEX_LABELS = {"indexed": "Indexed", "needs_ocr": "Needs OCR", "failed": "Failed", "drm": "DRM-protected",
                "unsupported": "Not indexable yet", "pending": "Waiting"}


def facet_key(name: str, value) -> str:
    return f"year:{value}..{value + 9}" if name == "year" else f"{name}:{value}"


def facet_label(name: str, value) -> str:
    if name == "status":
        return STATUS_LABELS.get(value, value)
    if name == "year":
        return f"{value}s"
    if name == "rating":
        return "★" * int(value)
    if name == "folder":
        return str(value).rstrip("/").split("/")[-1]
    if name == "index":
        return INDEX_LABELS.get(value, value)
    return str(value)


def _facet_filters(values: list[str]) -> list[Filter]:
    filters = []
    for value in values:
        name, _, rest = value.partition(":")
        if name in FILTER_FIELDS and rest:
            filters.append(Filter(name, rest))
    return filters


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="ebooksearch", docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["hl"] = _highlight
    templates.env.filters["duration"] = _duration
    templates.env.filters["q"] = lambda s: quote(str(s), safe="")
    templates.env.tests["prefixed"] = lambda value, prefix: str(value).startswith(prefix)
    templates.env.globals.update(version=__version__, STATUS_LABELS=STATUS_LABELS, FACET_LABELS=FACET_LABELS,
                                 MODES=MODES, facet_key=facet_key, facet_label=facet_label)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    local = threading.local()

    def db():
        conn = getattr(local, "conn", None)
        if conn is None:
            conn = local.conn = connect(cfg.db_path)
        return conn

    # ---- the embedding model is loaded once, in the background
    sem_state = {"semantic": None, "error": None, "loading": False}
    sem_lock = threading.Lock()

    def get_semantic(wait: bool = False):
        if sem_state["semantic"] is not None or (sem_state["error"] and not wait):
            return sem_state["semantic"]
        if not wait and not sem_state["loading"]:
            from ..vectors import has_vectors

            if not has_vectors(db()):  # nothing embedded yet: no reason to load the model
                return None
        if not wait:
            if not sem_state["loading"]:
                threading.Thread(target=get_semantic, kwargs={"wait": True}, daemon=True).start()
            return None
        with sem_lock:
            if sem_state["semantic"] is None:
                sem_state["loading"] = True
                try:
                    from ..vectors import Semantic

                    sem_state["semantic"] = Semantic(cfg, connect(cfg.db_path))
                    sem_state["error"] = None
                except Exception as exc:
                    sem_state["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    sem_state["loading"] = False
        return sem_state["semantic"]

    job = IndexJob(cfg, get_semantic, lambda: sem_state["error"])
    app.state.job, app.state.get_semantic, app.state.cfg = job, get_semantic, cfg
    backups = app.state.backups = BackupJob(cfg)

    # Start loading the model in the background if there is a semantic index.
    threading.Thread(target=get_semantic, daemon=True).start()

    # ---- only this machine may talk to the app, and other sites cannot post to it
    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower().rstrip(".")
        if host not in cfg.allowed_hosts:
            return PlainTextResponse("This app does not answer to that address.", status_code=403)
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            if origin and origin.split("://", 1)[-1] != request.headers.get("host"):
                return PlainTextResponse("Cross-site request refused.", status_code=403)
        return await call_next(request)

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        conn = db()
        ctx.setdefault("nav", name.split(".")[0])
        ctx["job"] = job.state
        ctx["library_size"] = conn.execute("SELECT count(*) FROM books WHERE deleted_at IS NULL").fetchone()[0]
        return templates.TemplateResponse(request, name, ctx)

    def tags_for(book_ids: list[int]) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        if book_ids:
            marks = ",".join("?" * len(book_ids))
            for r in db().execute(
                f"SELECT bt.book_id, t.name FROM book_tags bt JOIN tags t ON t.id=bt.tag_id"
                f" WHERE bt.book_id IN ({marks}) ORDER BY t.name", book_ids):
                out.setdefault(r[0], []).append(r[1])
        return out

    # ------------------------------------------------------------- search ----

    @app.get("/", response_class=HTMLResponse)
    def search_page(request: Request, q: str = "", mode: str = "hybrid", view: str = "passages",
                    f: list[str] = Query(default=[]), book: int | None = None, p: int = 1):
        conn = db()
        mode = mode if mode in MODES else "hybrid"
        view = view if view in ("passages", "books") else "passages"
        ctx: dict = {"q": q, "mode": mode, "view": view, "selected": f, "book_scope": None, "p": max(1, p),
                     "result": None, "error": None, "facets": {}, "elapsed": 0, "tags": {}, "has_more": False}
        if book is not None:
            ctx["book_scope"] = catalog.get_book(conn, book)
        active = bool(q.strip() or f or book is not None)
        if active:
            semantic = get_semantic()
            started = time.perf_counter()
            try:
                result = search(
                    conn, q, limit=PAGE_SIZE + 1, group_by_book=(view == "books"), book_id=book,
                    mode=mode if semantic is not None else ("keyword" if mode == "hybrid" else mode),
                    semantic=semantic, extra_filters=_facet_filters(f), offset=(ctx["p"] - 1) * PAGE_SIZE,
                )
                items = result.books if (view == "books" or not result.hits) else result.hits
                ctx["has_more"] = len(items) > PAGE_SIZE
                del items[PAGE_SIZE:]
                ctx["result"] = result
                ctx["facets"] = catalog.facets(conn, result.book_ids) if result.book_ids else {}
                ids = [h.book_id for h in result.hits] + [b.book_id for b in result.books]
                ctx["tags"] = tags_for(list(set(ids)))
                if q.strip() and ctx["p"] == 1 and (result.hits or result.books):
                    params = urlencode([("mode", mode), ("view", view), *[("f", x) for x in f]])
                    with conn:
                        conn.execute(
                            "INSERT INTO searches(query, params, last_used) VALUES (?,?,?)"
                            " ON CONFLICT(query, params) DO UPDATE SET last_used=excluded.last_used",
                            (q.strip(), params, now()))
            except QueryError as exc:
                ctx["error"] = str(exc)
            ctx["elapsed"] = (time.perf_counter() - started) * 1000
            ctx["semantic_note"] = (
                "The embedding model is still loading; showing keyword results." if sem_state["loading"]
                and mode != "keyword" else sem_state["error"] if mode == "semantic" else None)
        else:
            ctx["recent"] = conn.execute(
                "SELECT * FROM searches WHERE name IS NULL ORDER BY last_used DESC LIMIT 12").fetchall()
            ctx["saved"] = conn.execute("SELECT * FROM searches WHERE name IS NOT NULL ORDER BY name").fetchall()
            ctx["shelf"] = catalog.list_books(conn, [Filter("status", "reading")], sort="added", limit=8)[0]
        ctx["active"] = active
        base = [("q", q), ("mode", mode), ("view", view)] + ([("book", book)] if book is not None else [])
        ctx["url_for_facets"] = lambda values, **over: "/?" + urlencode(
            [(k, over.get(k, v)) for k, v in base] + [("f", x) for x in values])
        name = "_results.html" if request.headers.get("x-partial") else "search.html"
        return page(request, name, nav="search", **ctx)

    @app.get("/similar", response_class=HTMLResponse)
    def similar_page(request: Request, chunk: int):
        conn = db()
        semantic = get_semantic(wait=True)
        source = conn.execute(
            "SELECT c.*, b.title FROM chunks c JOIN books b ON b.id=c.book_id WHERE c.id=?", (chunk,)).fetchone()
        if source is None:
            raise HTTPException(404, "That passage is no longer in the index.")
        hits = similar_hits(conn, semantic.like_chunk(chunk, 40), 20) if semantic else []
        return page(request, "similar.html", nav="search", source=source, hits=hits,
                    tags=tags_for(list({h.book_id for h in hits})),
                    note=None if semantic else "Semantic search is not available yet.")

    @app.post("/api/searches")
    async def save_search(request: Request):
        body = await request.json()
        query, params = (body.get("query") or "").strip(), body.get("params") or ""
        name = (body.get("name") or "").strip() or None
        if not query and "f=" not in params:
            raise HTTPException(400, "Nothing to save.")
        with db() as conn:
            conn.execute(
                "INSERT INTO searches(query, params, name, last_used) VALUES (?,?,?,?)"
                " ON CONFLICT(query, params) DO UPDATE SET name=excluded.name", (query, params, name, now()))
        return {"ok": True}

    @app.post("/api/searches/{search_id}/delete")
    def delete_search(search_id: int):
        with db() as conn:
            conn.execute("DELETE FROM searches WHERE id=?", (search_id,))
        return {"ok": True}

    # ------------------------------------------------------------ library ----

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request, q: str = "", sort: str = "title", layout: str = "grid",
                     f: list[str] = Query(default=[]), p: int = 1):
        conn = db()
        filters = _facet_filters(f)
        books, total = catalog.list_books(conn, filters, q, sort, LIBRARY_PAGE, (max(1, p) - 1) * LIBRARY_PAGE)
        ids = catalog.matching_ids(conn, filters, q)
        base = [("q", q), ("sort", sort), ("layout", layout)]
        return page(
            request, "library.html", books=books, total=total, q=q, sort=sort, layout=layout, selected=f,
            p=max(1, p), pages=max(1, -(-total // LIBRARY_PAGE)), facets=catalog.facets(conn, ids),
            sorts=list(catalog.SORTS), all_tags=catalog.all_tags(conn),
            upload_types=",".join(sorted(KNOWN_EXTENSIONS)),
            url_for_facets=lambda values, **over: "/library?" + urlencode(
                [(k, over.get(k, v)) for k, v in base] + [("f", x) for x in values]
                + ([("p", over["p"])] if "p" in over else [])),
        )

    @app.post("/api/bulk")
    async def bulk(request: Request):
        body = await request.json()
        ids = [int(i) for i in body.get("ids") or []]
        if not ids:
            raise HTTPException(400, "No books selected.")
        try:
            count = catalog.bulk_update(
                db(), ids, status=body.get("status") or None, add=body.get("add") or None,
                remove=body.get("remove") or None, authors=body.get("authors") or None,
                rating=body.get("rating") or None)
        except catalog.CatalogError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "count": count}

    # --------------------------------------------------------------- book ----

    def book_or_404(book_id: int) -> dict:
        book = catalog.get_book(db(), book_id)
        if book is None:
            raise HTTPException(404, "No such book.")
        return book

    @app.get("/book/{book_id}", response_class=HTMLResponse)
    def book_page(request: Request, book_id: int):
        conn = db()
        book = book_or_404(book_id)
        similar = []
        semantic = get_semantic()
        if semantic is not None and book["embedded"]:
            seen: dict[int, dict] = {}
            for hit in similar_hits(conn, semantic.like_book(book_id, 300), 300, exclude_book=book_id):
                entry = seen.setdefault(hit.book_id, {"hit": hit, "count": 0})
                entry["count"] += 1
            similar = sorted(seen.values(), key=lambda e: -e["count"])[:8]
        return page(request, "book.html", nav="library", book=book, similar=similar,
                    all_tags=catalog.all_tags(conn),
                    semantic_ready=semantic is not None)

    @app.post("/api/book/{book_id}")
    async def edit_book(book_id: int, request: Request):
        body = await request.json()
        conn = db()
        try:
            if "authors" in body:
                catalog.set_authors(conn, book_id, body.pop("authors") or [])
            if "add_tags" in body or "remove_tags" in body:
                catalog.add_tags(conn, [book_id], body.pop("add_tags", None) or [])
                catalog.remove_tags(conn, [book_id], body.pop("remove_tags", None) or [])
            if body:
                catalog.update_book(conn, book_id, body)
        except catalog.CatalogError as exc:
            raise HTTPException(400, str(exc)) from exc
        book = book_or_404(book_id)
        return {"ok": True, "book": {k: book[k] for k in (*catalog.EDITABLE, "tags")},
                "authors": [a["name"] for a in book["authors"]]}

    @app.post("/api/authors/merge")
    async def merge(request: Request):
        body = await request.json()
        catalog.merge_authors(db(), int(body["keep"]), int(body["drop"]))
        return {"ok": True}

    @app.get("/file/{book_id}")
    def book_file(book_id: int):
        """The book itself, for the browser's PDF viewer (/file/7#page=120)."""
        book = book_or_404(book_id)
        path = next((p for p in book["files"] if os.path.isfile(p)), None)
        if path is None:
            raise HTTPException(404, "The file is not on disk (or is a folder); use Open instead.")
        media = {"pdf": "application/pdf", "epub": "application/epub+zip", "txt": "text/plain; charset=utf-8",
                 "md": "text/plain; charset=utf-8", "html": "text/plain; charset=utf-8"}.get(book["format"])
        return FileResponse(path, media_type=media or "application/octet-stream",
                            content_disposition_type="inline", filename=os.path.basename(path))

    @app.post("/api/open/{book_id}")
    async def open_book(book_id: int, request: Request):
        """Open the book in the system's default reader, or show it in the file manager."""
        body = await request.json()
        book = book_or_404(book_id)
        path = next((p for p in book["files"] if os.path.exists(p)), None)
        if path is None:
            raise HTTPException(404, "The file is no longer where it was. Rescan the library.")
        target = os.path.dirname(path) if body.get("what") == "folder" else path
        try:
            subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as exc:
            raise HTTPException(500, f"Could not open it: {exc}") from exc
        return {"ok": True}

    @app.get("/read/{book_id}", response_class=HTMLResponse)
    def read_page(request: Request, book_id: int, chunk: int | None = None, q: str = ""):
        """A passage in context, for formats the browser cannot open at a position."""
        conn = db()
        book = book_or_404(book_id)
        target = conn.execute("SELECT seq FROM chunks WHERE id=? AND book_id=?", (chunk, book_id)).fetchone()
        seq = target["seq"] if target else 0
        rows = conn.execute(
            "SELECT * FROM chunks WHERE book_id=? AND seq BETWEEN ? AND ? ORDER BY seq",
            (book_id, seq - 2, seq + 2)).fetchall()
        try:
            words = parse_query(q).words if q else []
        except QueryError:
            words = []
        passages, covered = [], -1
        for row in rows:
            text, start = row["text"], row["char_start"]
            if covered > start:  # drop the part already shown by the previous chunk (overlap)
                text = text[covered - start:]
            covered = max(covered, start + len(row["text"]))
            parts, cursor = [], 0
            for s, e in _word_spans(text, words):
                parts += [escape(text[cursor:s]), Markup("<mark>"), escape(text[s:e]), Markup("</mark>")]
                cursor = e
            parts.append(escape(text[cursor:]))
            html = Markup("").join(parts)
            passages.append({"row": row, "html": Markup(str(html).replace("\n\n", "</p><p>")),
                             "is_target": row["id"] == chunk})
        n = book["n_chunks"] or 1
        return page(request, "read.html", nav="library", book=book, passages=passages, q=q,
                    prev=rows[0]["id"] if rows and rows[0]["seq"] > 0 else None,
                    next=rows[-1]["id"] if rows and rows[-1]["seq"] < n - 1 else None,
                    position=seq / n)

    # ------------------------------------------------------ EPUB in the browser ----

    def epub_path(book: dict) -> str:
        if book["format"] != "epub":
            raise HTTPException(404, "This book is not an EPUB.")
        path = next((p for p in book["files"] if os.path.exists(p)), None)
        if path is None:
            raise HTTPException(404, "The file is no longer where it was. Rescan the library.")
        return path

    @app.get("/epub/{book_id}", response_class=HTMLResponse)
    def epub_page(request: Request, book_id: int, chunk: int | None = None, q: str = "", at: int | None = None):
        """The whole book, chapter by chapter, opened at a search hit when one is given."""
        book = book_or_404(book_id)
        try:
            items = epubview.reading_order(epub_path(book))
        except ExtractionError as exc:
            raise HTTPException(404, f"This EPUB cannot be opened: {exc}") from exc
        if not items:
            raise HTTPException(404, "This EPUB has no readable chapters.")
        start, find = 0, None
        row = db().execute("SELECT text FROM chunks WHERE id=? AND book_id=?", (chunk, book_id)).fetchone() \
            if chunk is not None else None
        if row:
            located = epubview.locate(items, row["text"])
            if located:
                start, find = located
        if at is not None and 0 <= at < len(items) and not find:
            start = at
        try:
            words = parse_query(q).words if q else []
        except QueryError:
            words = []
        state = {
            "base": f"/epub/{book_id}/f/",
            "spine": [quote(path, safe="/") for path, _title, _text in items],
            "start": start, "find": find, "words": words,
        }
        chapters, last = [], None
        for index, (_path, title, _text) in enumerate(items):
            if title and title != last:
                chapters.append((index, title))
                last = title
        return page(request, "epub.html", nav="library", book=book, chapters=chapters, count=len(items),
                    state=Markup(json.dumps(state).replace("<", "\\u003c")))

    @app.get("/epub/{book_id}/f/{name:path}")
    def epub_member(book_id: int, name: str):
        """One file from inside the book. Scripts and anything off this machine are blocked."""
        try:
            data, media = epubview.member(epub_path(book_or_404(book_id)), name)
        except (KeyError, ExtractionError) as exc:
            raise HTTPException(404, "No such file in this book.") from exc
        return Response(data, media_type=media, headers=epubview.SAFE_HEADERS)

    @app.get("/cover/{book_id}")
    def cover(book_id: int):
        conn = db()
        row = conn.execute("SELECT title, format FROM books WHERE id=?", (book_id,)).fetchone()
        if row is None:
            raise HTTPException(404)
        cached = cfg.data_dir / "covers" / f"{book_id}.jpg"
        missing = cached.with_suffix(".none")
        if not cached.exists() and not missing.exists():
            path = conn.execute("SELECT path FROM files WHERE book_id=? ORDER BY id LIMIT 1", (book_id,)).fetchone()
            if not (path and os.path.exists(path[0]) and make_cover(path[0], row["format"], cached)):
                missing.parent.mkdir(parents=True, exist_ok=True)
                missing.touch()
        if cached.exists():
            return FileResponse(cached, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})
        return Response(placeholder_svg(row["title"] or "Untitled"), media_type="image/svg+xml",
                        headers={"Cache-Control": "max-age=3600"})

    @app.post("/api/book/{book_id}/cover")
    async def replace_cover(book_id: int, file: UploadFile):
        import pymupdf

        book_or_404(book_id)
        data = await file.read()
        if len(data) > 20 * 1024 * 1024:
            raise HTTPException(400, "Image is larger than 20 MB.")
        try:
            pix = pymupdf.Pixmap(data)
            if pix.alpha or pix.colorspace is None or pix.colorspace.n != 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            if pix.alpha:
                pix = pymupdf.Pixmap(pix, 0)
        except Exception as exc:
            raise HTTPException(400, "That file is not an image this app can read.") from exc
        out = cfg.data_dir / "covers" / f"{book_id}.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(pix.tobytes("jpeg", jpg_quality=85))
        out.with_suffix(".none").unlink(missing_ok=True)
        out.with_suffix(".custom").touch()  # a cover you chose is part of your metadata backup
        return {"ok": True}

    # ----------------------------------------------------------- settings ----

    def index_summary() -> dict:
        conn = db()
        counts = dict(conn.execute(
            "SELECT index_status, count(*) FROM books WHERE deleted_at IS NULL GROUP BY 1").fetchall())
        embedded = conn.execute(
            "SELECT count(*), coalesce(sum(n_chunks),0) FROM books WHERE embedded=1 AND deleted_at IS NULL").fetchone()
        waiting = conn.execute(
            "SELECT count(*) FROM books WHERE embedded=0 AND n_chunks>0 AND deleted_at IS NULL").fetchone()[0]
        chunks = conn.execute("SELECT coalesce(sum(n_chunks),0) FROM books WHERE deleted_at IS NULL").fetchone()[0]
        return {"counts": counts, "books": sum(counts.values()), "chunks": chunks, "embedded_books": embedded[0],
                "embedded_chunks": embedded[1], "not_embedded": waiting, "running": job.running,
                "state": job.state, "semantic": "ready" if sem_state["semantic"] else
                "loading" if sem_state["loading"] else (sem_state["error"] or "not loaded")}

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        conn = db()
        roots = [dict(r) | {"files": conn.execute("SELECT count(*) FROM files WHERE root_id=?", (r["id"],)).fetchone()[0],
                            "exclude": json.loads(r["exclude"]), "reachable": os.path.isdir(r["path"])}
                 for r in conn.execute("SELECT * FROM roots ORDER BY id")]
        problems = conn.execute(
            "SELECT b.id, b.title, b.index_status, b.index_error, b.format,"
            " (SELECT path FROM files f WHERE f.book_id=b.id ORDER BY f.id LIMIT 1) AS path FROM books b"
            " WHERE b.deleted_at IS NULL AND b.index_status IN ('failed','needs_ocr','drm','unsupported')"
            " ORDER BY b.index_status, b.title").fetchall()
        db_size = sum(p.stat().st_size for p in cfg.data_dir.glob("library.db*"))
        vec_size = sum(f.stat().st_size for f in cfg.vectors_dir.rglob("*") if f.is_file()) \
            if cfg.vectors_dir.exists() else 0
        return page(request, "settings.html", roots=roots, problems=problems, summary=index_summary(), cfg=cfg,
                    backup=backup_summary(), backup_dir=str(backup.backups_dir(cfg)),
                    rclone=backup.find_rclone(cfg), ocr_waiting=len(ocr.pending(conn, cfg)),
                    db_size=db_size, vec_size=vec_size,
                    library_bytes=conn.execute(
                        "SELECT coalesce(sum(size),0) FROM books WHERE deleted_at IS NULL").fetchone()[0])

    @app.get("/api/index")
    def index_state():
        return index_summary()

    @app.post("/api/index")
    async def index_action(request: Request):
        action = (await request.json()).get("action")
        if action == "start":
            job.start()
        elif action == "rebuild":
            job.start(rebuild=True)
        elif action == "ocr":
            job.start(ocr=True)
        elif action == "pause":
            job.pause()
        else:
            raise HTTPException(400, "Unknown action.")
        return index_summary()

    def backup_summary() -> dict:
        info = backup.last(db())
        return {"running": backups.running, "message": backups.state["message"], "error": backups.state["error"],
                "last": info["at"], "last_result": info["result"], "last_ok": info["ok"],
                "remote": cfg.backup_remote, "books": cfg.backup_books, "snapshots": len(backup.list_snapshots(cfg))}

    @app.get("/api/backup")
    def backup_state():
        return backup_summary()

    @app.post("/api/backup")
    def backup_now():
        backups.start()
        return backup_summary()

    @app.post("/api/upload")
    async def upload_book(request: Request, name: str = ""):
        """One book file as the request body. It lands in the uploads folder and is indexed like any other."""
        length = request.headers.get("content-length")
        incoming = None
        try:
            incoming = uploads.Incoming(db(), cfg, name, int(length) if length and length.isdigit() else None)
            async for block in request.stream():
                if block:
                    incoming.write(block)
            result = incoming.finish(db())
        except uploads.UploadRejected as exc:
            if incoming:
                incoming.discard()
            raise HTTPException(400, f"{name or 'File'}: {exc}.") from exc
        except BaseException:  # the browser went away mid-upload: leave nothing half-written behind
            if incoming:
                incoming.discard()
            raise
        if result["status"] == "added":
            job.request()
        return result

    @app.post("/api/roots")
    async def add_library_folder(request: Request):
        body = await request.json()
        path = os.path.expanduser((body.get("path") or "").strip())
        if not path or not os.path.isdir(path):
            raise HTTPException(400, f"Not a folder on this machine: {path or '(empty)'}")
        exclude = [x.strip() for x in (body.get("exclude") or "").splitlines() if x.strip()]
        add_root(db(), path, exclude)
        return {"ok": True}

    @app.post("/api/roots/{root_id}")
    async def edit_library_folder(root_id: int, request: Request):
        body = await request.json()
        with db() as conn:
            if body.get("delete"):
                conn.execute("DELETE FROM roots WHERE id=?", (root_id,))
            else:
                exclude = [x.strip() for x in (body.get("exclude") or "").splitlines() if x.strip()]
                conn.execute("UPDATE roots SET exclude=? WHERE id=?", (json.dumps(exclude), root_id))
        return {"ok": True}

    @app.get("/export.{kind}")
    def export(kind: str):
        """All catalogue metadata, for backup or use elsewhere."""
        conn = db()
        books, _ = catalog.list_books(conn, limit=10_000_000)
        fields = ["id", "title", "authors", "tags", "status", "rating", "progress", "date_started",
                  "date_finished", "notes", "series", "series_index", "publisher", "year", "isbn", "language",
                  "format", "pages", "size", "hash", "files", "date_added", "index_status"]
        rows = [{k: ([a["name"] for a in b["authors"]] if k == "authors" else b[k]) for k in fields} for b in books]
        if kind == "json":
            return JSONResponse(rows, headers={"Content-Disposition": 'attachment; filename="ebooksearch-library.json"'})
        if kind != "csv":
            raise HTTPException(404)
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: "; ".join(v) if isinstance(v, list) else v for k, v in row.items()})
        return PlainTextResponse(out.getvalue(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="ebooksearch-library.csv"'})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)
        return templates.TemplateResponse(
            request, "error.html", {"nav": "", "message": exc.detail, "status": exc.status_code,
                                    "job": job.state, "library_size": 0}, status_code=exc.status_code)

    return app


def parse_params(params: str) -> dict:
    """A saved search's stored query string -> {'mode':…, 'view':…, 'f':[…]}"""
    out: dict = {"f": []}
    for key, value in parse_qsl(params):
        if key == "f":
            out["f"].append(value)
        else:
            out[key] = value
    return out
