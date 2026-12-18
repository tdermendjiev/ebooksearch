# Contributing

Thanks for your interest. Bug reports, fixes for badly extracted books, and work on
[roadmap](docs/roadmap.md) items are all welcome.

## Setting up

```sh
git clone https://github.com/tdermendjiev/ebooksearch.git
cd ebooksearch
uv sync
uv run pytest
```

The tests build a tiny library (a PDF, an EPUB, a text file, a broken file) in a
temporary folder and run the real pipeline over it. They do not download the embedding
model and do not need a GPU; semantic search is exercised with a stand-in.

To work with real books without touching your own index, point the app at a scratch
data folder:

```sh
uv run python scripts/fetch_sample_books.py
export EBOOKSEARCH_DATA_DIR=/tmp/ebooksearch-dev
uv run ebooksearch index sample-books
uv run ebooksearch serve --port 8400
```

## Reporting a book that extracts badly

Extraction problems are the most useful bug reports. Please include:

- the output of `uv run ebooksearch problems`, if the book is listed there;
- what is wrong: missing text, wrong page numbers, garbled words, headers mixed into
  the text, wrong title or author;
- how the file was produced, if you know (scanner, publisher, converter).

**Do not attach copyrighted books to public issues.** A public-domain file that shows
the same problem, or a description, is enough to start.

## Making changes

- Keep the promises in the README: book files are never modified, nothing leaves the
  machine, personal metadata survives a rebuild. A change that weakens one of these
  needs discussion first.
- Add or extend a test for behaviour you change. `tests/test_m1.py` covers the indexing
  and search pipeline; `tests/test_web.py` covers the web app.
- If you change ranking, run `ebooksearch eval` before and after and include both
  results. See [Evaluation](docs/evaluation.md).
- If you change extraction or chunking, say whether existing indexes need a `rebuild`.
- Match the style of the code around you: type hints, short docstrings that say why,
  no new dependencies without a reason.

## Licence

By contributing you agree that your contribution is licensed under
[AGPL-3.0-or-later](LICENSE), the licence of the project.
