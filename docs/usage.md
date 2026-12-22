# Usage

## The web app

Start it with `uv run ebooksearch serve` and open <http://localhost:8377>.

### Search

Type a question, an idea or exact words. Two switches sit under the search box:

- **Hybrid / Keyword / Semantic** chooses how matches are found (see below).
- **Passages / Books** shows individual passages, or groups them per book.

Each result shows the book, the page (PDF) or chapter and position (EPUB), a
highlighted snippet, and why it matched: words, meaning, or both.

| Action | What it does |
| --- | --- |
| *Open at page N* | Opens the PDF in the browser's viewer at that page |
| *Open in the book* | Opens the EPUB in the built-in reader, scrolled to the passage |
| *More like this* | Passages across the library that are similar in meaning |
| *Only this book* | Repeats the search inside that one book |
| *Save this search* | Keeps the query on the search home page |

The sidebar narrows results by read status, tag, author, format, language, decade,
rating and folder. Keyboard: `/` focuses the search box, `↑`/`↓` (or `j`/`k`) move
between results, `Enter` opens one.

### The three modes

| Mode | Finds | Use it when |
| --- | --- | --- |
| **Hybrid** (default) | Passages that match the words, the meaning, or both, fused into one ranking | Almost always |
| **Keyword** | Passages containing every word you typed | You remember the exact words or a name |
| **Semantic** | Passages closest in meaning, whatever words they use | You remember the idea but not the wording |

Hybrid quietly becomes keyword-only when the query uses exact-match syntax (quotes,
`AND`/`OR`/`NOT`, `-word`, `prefix*`, `NEAR`), because that syntax asks for exactness.

### Library

A grid of covers or a table, sortable by title, author, date added, rating, status,
year and length. Tick books to edit several at once: set the read status, add or remove
tags, or set the authors.

**Add books** uploads files from the device you are browsing on; you can also drop
files anywhere on the page. Uploads are stored in an `uploads` folder inside your first
library folder and indexed immediately. A book you already have is recognised by its
content and not stored twice.

### A book's page

Every field is editable and saves as you change it: title, authors, tags (nested tags
use `/`, as in `history/rome`), read status, rating, notes, series, year, language,
publisher, ISBN, and the cover. A field you edit is locked, so a later rescan will not
overwrite it with the file's own metadata. The page also lists similar books.

### The EPUB reader

*Read in browser* on a book's page, or *Open in the book* on a search hit. A chapter
menu, `←`/`→` buttons (and arrow keys) and a position counter move through the book.
The book keeps its own typography and follows the app's light or dark theme.

### Settings

- **Indexing:** scan and index now, pause, or rebuild the index. Progress, speed and
  remaining time are shown while it runs.
- **Library folders:** add or remove folders, and set patterns to exclude.
- **Indexing problems:** books that could not be indexed, with the reason for each, and a
  button to read scanned PDFs with OCR.
- **Backup:** when the last backup ran and where it went, and a button to back up now.
- **Export:** the catalogue with all your metadata as CSV or JSON.

## Query syntax

| Syntax | Meaning | Example |
| --- | --- | --- |
| `word word` | Every word must appear in the passage (keyword mode) | `tulip mania` |
| `"exact phrase"` | The words in this order | `"invisible hand"` |
| `OR`, `AND`, `NOT`, `( )` | Boolean logic | `(tulip OR bubble) NOT bitcoin` |
| `-word` | Exclude | `python -snake` |
| `prefix*` | Words starting with | `econom*` |
| `NEAR(a b, 10)` | Both words within 10 words of each other | `NEAR(risk reward, 8)` |

Matching ignores case and accents: `cafe` finds *café*.

### Filters

Filters can be added to any query in any mode, or used alone to list books.

| Filter | Example |
| --- | --- |
| `author:` | `author:kahneman`, `author:"le guin"` |
| `title:` | `title:"wealth of nations"` |
| `tag:` | `tag:history` (also matches nested `history/rome`) |
| `status:` | `status:unread`, `reading`, `read`, `abandoned` |
| `format:` | `format:pdf` |
| `lang:` | `lang:fr` |
| `year:` | `year:1999`, `year:>2000`, `year:1990..2000` |
| `rating:` | `rating:>3` |
| `folder:` | `folder:papers` |
| `index:` | `index:needs_ocr`, `failed`, `drm`, `unsupported` |

Put `-` in front of a filter to negate it: `-status:read -format:pdf`.

## The command line

Every command accepts `--data-dir PATH` before the command name.

| Command | What it does |
| --- | --- |
| `ebooksearch index [FOLDER ...]` | Add folders, scan for changes, index and embed. With no folder: rescan the known ones. Options: `--exclude GLOB`, `--workers N`, `--retry-failed`, `--no-embed`. |
| `ebooksearch search QUERY` | Search. Options: `-m hybrid\|keyword\|semantic`, `--books`, `--book ID`, `-n LIMIT`, `--json`. |
| `ebooksearch embed` | Embed books that are not in the semantic index yet. |
| `ebooksearch serve` | Start the web app. Options: `--port`, `--open`. |
| `ebooksearch status` | Counts, index size, what is embedded. |
| `ebooksearch problems` | Books that could not be indexed, with reasons. |
| `ebooksearch rebuild` | Re-read and re-embed every book. Your metadata is kept. |
| `ebooksearch ocr` | Read scanned PDFs so they become searchable, then index and embed them. Options: `--languages eng,bul`, `--redo`, `--book ID`, `--workers N`, `--no-embed`. See [Scanned PDFs](#scanned-pdfs-ocr). |
| `ebooksearch backup` | Snapshot your metadata, and copy it and the books to the configured remote. Options: `--no-upload`, `--no-books`. See [Backup and restore](backup.md). |
| `ebooksearch restore [FILE]` | Put the metadata from a snapshot back onto the library's books. |
| `ebooksearch bench` | Embedding speed and query latency on your library. |
| `ebooksearch eval FILE` | Score a set of test queries. See [Evaluation](evaluation.md). |

Run them through uv from the project folder: `uv run ebooksearch status`.

## Formats

| Format | Status |
| --- | --- |
| PDF with a text layer | Indexed, with page numbers |
| EPUB (files, and unpacked `.epub` folders as Apple Books stores them) | Indexed, with chapters |
| TXT, Markdown, HTML | Indexed |
| Scanned PDFs without a text layer | Listed as "needs OCR" until you run OCR; then indexed, with page numbers |
| MOBI, AZW3, FB2, DJVU, DOCX, RTF | Listed in the catalogue; text not indexed yet |
| CBZ, CBR | Listed only |
| DRM-protected files | Listed and marked; never indexed |

## Scanned PDFs (OCR)

A PDF made of page images, or one whose text layer is unreadable, is listed as "needs
OCR". Run `ebooksearch ocr`, or press **Read scanned books (OCR)** under Indexing problems
in Settings, to read the page images with Tesseract. The books are then indexed and
embedded like any other, and hits open at the right page.

- **Languages.** Set the languages your scanned books are in with `ocr_languages` in the
  [configuration](configuration.md), as Tesseract codes: `ocr_languages = ["eng", "bul", "fra"]`.
  With more than one, the language of each book is worked out from a few sample pages.
  A book read with the wrong language comes out as nonsense; fix the setting and run
  `ebooksearch ocr --redo --book ID`.
- **Language data.** Tesseract itself is built into PyMuPDF, so nothing has to be
  installed. If the system has no Tesseract language data, the files (a few MB per
  language) are downloaded once into the data folder.
- **Speed.** Roughly one to four seconds per page per processor core. All cores are used.
- **It is done once.** The text is saved in the data folder, so `rebuild` does not repeat
  the OCR. Use `--redo` to read books again.
- **Quality.** Clean scans of printed text read well. Formulas, diagrams, handwriting
  and tables do not. A book where OCR finds no text stays listed as "needs OCR" and is
  not tried again unless you use `--redo`.

## Things worth knowing

- A file that is moved or renamed keeps its metadata, because books are identified by
  content hash. Two copies of the same file are one book.
- A book that disappears from disk is hidden, and its metadata is kept for 30 days in
  case the file comes back.
- `rebuild` re-embeds everything, which takes as long as the first run.
- Pausing during embedding takes effect between batches, so it can take up to half a
  minute.
