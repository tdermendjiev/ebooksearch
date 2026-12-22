# Architecture

ebooksearch is one Python package with a command line and a small web app. It keeps two
stores side by side: a SQLite database for the catalogue, the text and the keyword
index, and a LanceDB table for the vectors. There are no services to run and nothing
outside the data folder.

```mermaid
flowchart LR
    subgraph Indexing
        A[Library folders] -->|scan, BLAKE3 hash| B[Catalogue]
        B -->|worker processes| C[Extract text<br/>PDF, EPUB, text]
        C --> D[Chunker<br/>300-500 token passages]
        D --> E[(SQLite<br/>chunks + FTS5)]
        D -->|GPU or CPU| F[Embedder<br/>Qwen3-Embedding-0.6B]
        F --> G[(LanceDB<br/>vectors)]
    end
    subgraph Search
        Q[Query] --> P[Parser<br/>syntax + filters]
        P --> K[Keyword search<br/>FTS5 BM25]
        P --> S[Semantic search<br/>nearest vectors]
        K --> R[Reciprocal Rank Fusion]
        S --> R
        R --> H[Hits: book, page or chapter, snippet]
    end
    E --> K
    G --> S
    B -. metadata filters .-> K
    B -. metadata filters .-> S
```

## Modules

| Module | Role |
| --- | --- |
| `config.py` | Defaults plus one optional TOML file |
| `db.py` | The SQLite schema and connection setup |
| `indexer.py` | Scanner, and the parallel extract-and-store loop |
| `extract/` | One extractor per format: `pdf.py`, `epub.py`, `text.py` |
| `chunker.py` | Cuts a book's paragraphs into overlapping passages |
| `pipeline.py` | What one worker process does for one book |
| `embedder.py` | Loads the embedding model and encodes passages and queries |
| `vectors.py` | The LanceDB store and the embedding loop |
| `search.py` | Query parser, keyword and semantic search, fusion, snippets |
| `catalog.py` | Metadata editing, tags, facets, bulk edits |
| `ocr.py` | Reads scanned PDFs with Tesseract and saves the text per book |
| `backup.py` | Metadata snapshots, restore, and the optional rclone upload |
| `cli.py` | The `ebooksearch` command |
| `web/app.py` | FastAPI routes and server-rendered pages |
| `web/jobs.py` | The background indexing and backup jobs behind the Settings page |
| `web/epubview.py` | Serves an EPUB to the browser, file by file |
| `web/uploads.py` | Receives uploaded books |
| `web/covers.py` | Cover thumbnails |

## Indexing

### Scanning and identity

The scanner walks each library folder and compares every file's size and modification
time with what it saw last time. Only new or changed files are hashed. **A book's
identity is the BLAKE3 hash of its content**, not its path, which gives three properties
for free:

- a moved or renamed file is the same book, and nothing is re-indexed;
- two copies of a file are one book with two locations;
- a file whose content changes is re-indexed, but keeps its catalogue record.

An unpacked EPUB (a folder ending in `.epub`, as Apple Books stores them) is hashed as
a whole and treated as one book. A book whose files are all gone is hidden and its
metadata kept for 30 days.

### Extraction

Extraction runs in a pool of worker processes (pebble), one book per task, with a
per-book timeout so that one broken file cannot stall the run. Workers are recycled
periodically to bound memory, and are started with `spawn` so that they never inherit
the web server's threads or GPU state.

**PDF** (PyMuPDF) takes the most care, because PDFs store layout, not text:

- Text is read block by block, per page, so every paragraph knows its page number.
- Words hyphenated across line breaks are rejoined using the book's own vocabulary:
  `employ-` + `ment` is joined only if `employment` occurs elsewhere in the book.
- Running headers, footers and page numbers are removed: text in the top and bottom
  margin bands that repeats across pages, and boilerplate that appears on a large share
  of pages.
- Blocks are merged when the PDF stores one line per block.
- Pages with images but no text, or text that is mostly unreadable glyphs (a broken
  font mapping), mark the book as **needs OCR** instead of indexing garbage.
- OCR is a separate, explicit step. `ocr.py` renders each page without a usable text
  layer at 300 dpi, reads it with the Tesseract built into PyMuPDF, a few pages per
  worker process, and saves the text blocks per book under `ocr/<content hash>.json.gz`.
  The extractor then uses those blocks in place of the page's own, so OCR text goes
  through the same header removal, dehyphenation and chunking, and a rebuild reuses it.
- Chapter titles come from the PDF's outline when it has one.

**EPUB** is read from the zip or the unpacked folder: metadata from the OPF package,
reading order from the spine, chapter titles from the navigation document or NCX.
Encryption other than font obfuscation is treated as DRM, and the book is listed but
not indexed.

**Plain text, Markdown and HTML** are decoded with encoding detection and split into
paragraphs.

### Chunking

A book becomes a stream of paragraphs, which is cut into passages of 300 to 500 tokens
with about 15% overlap. Cuts fall on paragraph or sentence boundaries, and always at a
chapter boundary. Each passage is an exact slice of the stream and records where its
parts came from, so a match deep inside a passage that spans two pages still reports
the right page.

Passages are stored in SQLite with an FTS5 index over them. The tokenizer folds case
and strips diacritics, so `cafe` matches *café*. FTS5 is used in external-content mode:
the text is stored once, in the `chunks` table.

### Embedding

Each passage is encoded by
[Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) into a
1024-dimensional vector, stored as 16-bit floats in LanceDB and keyed by the passage's
row id. On a GPU the model runs in half precision.

Batches are built by sorting passages by token count and filling each batch up to a
token budget. Padding every batch to its longest member is what makes naive batching
slow; this roughly tripled throughput.

Keyword indexing and embedding are separate phases. Keyword search works as soon as the
first finishes, and the second can be interrupted and resumed per book.

## Search

### Parsing

A query is parsed into three parts: an FTS5 match expression, a list of metadata
filters (`author:`, `tag:`, `status:`, ...), and the plain words for highlighting.
Filters become SQL conditions on the catalogue and apply in every mode.

### Keyword

FTS5 with BM25 ranking. A plain query requires every word in the same passage.

### Semantic

The query is encoded with the model's query instruction, and the nearest passages are
fetched from LanceDB, restricted to the books that pass the metadata filters. Below
200,000 vectors the search is exact (brute force is fast enough); above that an IVF-PQ
index is built.

### Hybrid

Hybrid runs both and merges the rankings with **Reciprocal Rank Fusion**: each passage
scores `1 / (60 + rank)` in every list it appears in, and the scores are added.

A plain keyword search requires all words, which often returns nothing for a query
phrased as an idea. So hybrid adds a third, weaker list: passages matching *any* of the
query's rare words (those appearing in at most 3% of passages), weighted at 0.35. This
rescues queries with one distinctive word without letting common words drown the
semantic ranking.

Queries that use exact-match syntax skip fusion and run as keyword searches.

## The catalogue

Each book has a record with file-derived metadata (title, authors, year, language,
publisher, ISBN, series) and personal metadata (tags, read status, rating, notes,
dates). When you edit a field, its name is added to the book's list of locked fields,
and the indexer never overwrites a locked field. Rebuilding the index drops and
recreates only the passage tables, so personal metadata survives.

## Backups

A snapshot is one gzipped JSON file holding, for every book, its content hash and all
catalogue fields, authors, tags and locked fields, plus saved searches and replaced
covers. Because books are keyed by hash, a snapshot restores onto any index built from
the same files, wherever they now live. Uploading is delegated to rclone, so the app
holds no cloud credentials; it runs `rclone copy`, which never deletes on the remote.

## The web app

FastAPI with server-rendered Jinja templates and a small amount of plain JavaScript; no
build step and no front-end framework. Indexing started from the browser runs in a
background thread, one job at a time, and the page polls its progress.

**Security model.** The app has no login and is meant for one person on one machine.

- It binds to `127.0.0.1`, plus any addresses listed explicitly in the configuration.
- A middleware refuses requests whose `Host` header is not a known name (this blocks DNS
  rebinding) and refuses state-changing requests whose `Origin` is another site (this
  blocks cross-site request forgery).
- Book content is untrusted. EPUB pages are served with a Content Security Policy that
  forbids scripts and all requests to other hosts, and are shown in a sandboxed frame.
- Uploads are restricted to known book formats, written under a temporary hidden name,
  and never overwrite an existing file.

## Design choices

| Choice | Why |
| --- | --- |
| SQLite FTS5 for keyword search | No service to run, transactional with the catalogue, fast enough: 59 ms at the 95th percentile over 432,000 passages. |
| LanceDB for vectors | Embedded, on-disk, supports filtering by book before the nearest-neighbour search. |
| Passage-level indexing | A hit can point at a page, and a passage is a unit an embedding model represents well. |
| Content hash as identity | Libraries get reorganised; metadata should not be lost when they are. |
| A small embedding model | Indexes a 650-book library in under an hour on one GPU, works on a CPU, and uses about 1.2 GB of GPU memory. |
| Server-rendered pages | Fast, works without a build step, easy to read and change. |

## Known limitations

- OCR reads printed text only; formulas, diagrams and tables in scanned books come out
  badly or not at all.
- The keyword index does no stemming, so `invest` does not match `investing` unless you
  write `invest*`. Semantic search covers much of this gap.
- The index is larger than planned: about a third of the library's size, half of it
  vectors.
- Metadata is only as good as what the files contain. Titles and authors taken from
  poorly tagged PDFs are sometimes wrong and need editing by hand.
- Tables, formulas and multi-column layouts in PDFs can come out in the wrong order.
