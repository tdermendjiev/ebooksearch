# ebooksearch

**A private search engine for your own ebook library.** It reads the full text of your
PDFs and EPUBs, finds passages by exact words *or by meaning*, and opens the book at
the spot. Everything runs on your machine: no cloud, no account, no telemetry.

![Search results for an idea described in the reader's own words](docs/images/search.png)

*Searching a sample library of public-domain books for "prisoners chained in a cave
mistake shadows for reality". None of those words need to be in the book.*

## Why

File search only matches file names. Remembering *which book* discussed an idea, when
you have forgotten the exact words, usually means opening books one by one. ebooksearch
indexes every paragraph of every book, so you can ask for "that argument about why
some countries stay poor" and land on the page.

## Features

- **Three search modes.** Keyword (SQLite FTS5: phrases, `AND`/`OR`/`NOT`, prefixes,
  `NEAR`), semantic (embeddings on your GPU or CPU), and hybrid, which fuses the two.
- **Results you can act on.** Book, page or chapter, and a highlighted snippet. PDFs
  open in the browser at the page; EPUBs open in a built-in reader, scrolled to the
  passage.
- **A library catalogue.** Authors, tags, read status, rating, notes and series, editable
  in the browser. Any search can be filtered by them: `status:unread tag:history tulips`.
- **"More like this."** Find passages or whole books similar to the one in front of you.
- **Incremental indexing.** New, changed, moved, renamed and deleted files are picked up
  without a rebuild. A book is identified by its content, so moving it loses nothing.
- **Upload from the browser.** Drop book files onto the Library page from any device
  that can reach the app.
- **Scanned books too.** OCR reads PDFs that are only page images, in the languages you
  choose, so they are searchable like the rest.
- **Backups.** A daily snapshot of your metadata, and an optional copy of metadata and
  books to cloud storage such as pCloud through rclone.
- **Yours.** Book files are only ever read, never modified. Your metadata survives a
  full index rebuild and can be exported as CSV or JSON.

| Reading a hit inside the book | The library |
| --- | --- |
| ![The built-in EPUB reader opened at a matching passage](docs/images/reader.png) | ![The library as a grid of covers](docs/images/library.png) |

## Quick start

You need Linux, Python 3.12+ and [uv](https://docs.astral.sh/uv/). An NVIDIA GPU makes
semantic indexing fast, but is optional.

```sh
git clone https://github.com/tdermendjiev/ebooksearch.git
cd ebooksearch
uv sync

# No books at hand? Fetch 11 public-domain ones (about 32 MB).
uv run python scripts/fetch_sample_books.py

uv run ebooksearch index sample-books    # or: uv run ebooksearch index ~/Books
uv run ebooksearch serve --open          # http://localhost:8377
```

The first `index` downloads the embedding model (about 1.2 GB) into the data folder.
After that, nothing uses the network unless you turn on cloud backups or run OCR, which
downloads Tesseract language data once if the system has none. See [Installation](docs/installation.md) for
details, GPU notes and how to run keyword-only.

From the command line:

```sh
uv run ebooksearch search 'a ruler asking whether to be feared or loved'
uv run ebooksearch search '"invisible hand" author:smith' --mode keyword
uv run ebooksearch status
```

## How well does it work?

Measured on the author's library of 651 books (5.8 GB of PDFs and EPUBs, 432,000
passages) with an RTX 4500 Ada:

| | Result |
| --- | --- |
| Keyword index of the whole library | about 50 seconds |
| Semantic index of the whole library | 49 minutes (147 passages per second) |
| Keyword query, 95th percentile | 59 ms |
| Hybrid query, 95th percentile | 178 ms |
| Right book in the top 5 for 30 "idea" queries | hybrid 29, semantic 29, keyword 3 |

The 30 queries were written by the developer and one ranking weight was tuned on them,
so read the last row as optimistic. [Evaluation](docs/evaluation.md) explains how to
measure it on your own library with your own queries.

## Documentation

- [Installation](docs/installation.md): requirements, GPU and CPU, updating, uninstalling
- [Usage](docs/usage.md): the web app, the command line, query syntax
- [Configuration](docs/configuration.md): every setting, including access from other devices
- [Backup and restore](docs/backup.md): local snapshots, copying to cloud storage, restoring
- [Architecture](docs/architecture.md): how indexing and search work, and why
- [Evaluation](docs/evaluation.md): benchmarks and how to score search quality
- [Roadmap](docs/roadmap.md): what is built, what is next, known limitations
- [Contributing](CONTRIBUTING.md) and [Security](SECURITY.md)

## Privacy

- The web app listens on `127.0.0.1` only, unless you explicitly list other addresses.
- The only network request the app makes by itself is the one-time model download.
  Running OCR for the first time downloads language data (a few MB) if Tesseract's is
  not already installed.
- Uploading backups to cloud storage is available but off until you configure it.
- Books opened in the built-in reader are served with scripts and all requests to other
  machines blocked, so a book cannot phone home.
- There is no login. If you expose the app on a network, everyone on that network has
  full access. Read [Security](SECURITY.md) first.

## Status

Version 0.5: keyword, semantic and hybrid search, the web app, metadata editing, the EPUB
reader, uploads, backups and OCR for scanned PDFs work. MOBI/AZW3/FB2/DJVU/DOCX text, a file
watcher and Calibre/Goodreads import are on the [roadmap](docs/roadmap.md). It has been
developed and tested on one Linux workstation; expect rough edges elsewhere.

## Licence

[AGPL-3.0-or-later](LICENSE). ebooksearch builds on PyMuPDF, which is AGPL-licensed, so
the same terms apply to the whole application.

ebooksearch does not remove DRM and does not help you obtain books. Index what you own.
