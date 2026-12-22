# Installation

## Requirements

| | Needed | Notes |
| --- | --- | --- |
| Operating system | Linux | The only platform it has been run on. macOS and Windows are untested; "Open in reader" uses `xdg-open`. |
| Python | 3.12 or newer | `uv` installs it for you if it is missing. |
| [uv](https://docs.astral.sh/uv/) | any recent version | Used to create the environment and run the app. |
| Disk | about 7 GB for the environment, 1.2 GB for the model, plus the index | The index was 34% of the library's size on a text-heavy 5.8 GB library. |
| GPU | optional | An NVIDIA GPU with 2 GB of free memory is plenty. Without one, everything works but semantic indexing is roughly 15 times slower. |

## Install from source

```sh
git clone https://github.com/tdermendjiev/ebooksearch.git
cd ebooksearch
uv sync
uv run ebooksearch --version
```

`uv sync` creates `.venv/` in the project folder and installs the locked dependencies,
including PyTorch with CUDA support.

## First run

```sh
uv run ebooksearch index ~/Books
```

This does three things:

1. **Scan.** Finds book files under the folder and records them in the catalogue.
2. **Extract and index.** Reads the text of each book and builds the keyword index.
   This is fast: hundreds of books per minute.
3. **Embed.** Downloads the embedding model on first use (about 1.2 GB from Hugging
   Face, into the data folder), then computes a vector for every passage. This is the
   slow part: about 150 passages per second on a recent GPU, about 10 on a CPU.

You can search by keyword as soon as step 2 finishes. To skip step 3 entirely, and
never download the model, run `uv run ebooksearch index --no-embed ~/Books`; run
`uv run ebooksearch embed` later if you change your mind.

Then start the web app:

```sh
uv run ebooksearch serve --open
```

It runs at <http://localhost:8377> until you stop it with Ctrl-C. Starting it on login
is not automated yet (see the [roadmap](roadmap.md)).

### Trying it without your own books

```sh
uv run python scripts/fetch_sample_books.py          # 11 public-domain books into ./sample-books
uv run ebooksearch index sample-books
uv run ebooksearch eval eval/sample-queries.tsv
```

## Where things are stored

| What | Where | Safe to delete? |
| --- | --- | --- |
| Your books | wherever they already are | ebooksearch never modifies, moves or renames them |
| Catalogue, keyword index, your metadata | `~/.local/share/ebooksearch/library.db` | No: it holds your tags, ratings and notes. Export them first. |
| Vectors | `~/.local/share/ebooksearch/vectors/` | Yes; `ebooksearch embed` recreates them |
| Embedding model | `~/.local/share/ebooksearch/models/` | Yes; it is downloaded again when needed |
| Covers | `~/.local/share/ebooksearch/covers/` | Yes; they are regenerated |
| Text read from scanned PDFs | `~/.local/share/ebooksearch/ocr/` | Yes, but `ebooksearch ocr` then has to read those books again, which is slow |
| OCR language data | `~/.local/share/ebooksearch/tessdata/` | Yes; it is downloaded again when needed |
| Metadata snapshots | `~/.local/share/ebooksearch/backups/` | They are your backups; see [Backup and restore](backup.md) |
| Settings | `~/.config/ebooksearch/config.toml` | Optional file; see [Configuration](configuration.md) |

Use `--data-dir PATH` or the `EBOOKSEARCH_DATA_DIR` environment variable to keep the
data somewhere else, for example to run a second, separate library.

## GPU and CPU

The device is chosen automatically: CUDA if PyTorch can see a GPU, otherwise the CPU.
Force one with `device = "cpu"` or `device = "cuda"` in the config file. On the GPU the
model runs in half precision and used about 1.2 GB of memory in testing.

To check what you are getting:

```sh
uv run ebooksearch bench
```

## Running offline

Once the model has been downloaded, the app sets Hugging Face's offline mode itself and
makes no network requests, unless you configure cloud [backups](backup.md) or run OCR
without its language data in place (see [Usage](usage.md#scanned-pdfs-ocr)). To move an installation to a machine with no internet access,
copy the `models/` folder from the data folder of a machine that has it.

## Updating

```sh
git pull
uv sync
```

Your index and metadata are kept. If an update changes how text is extracted, run
`uv run ebooksearch rebuild` to re-read every book; your metadata survives a rebuild.

## Uninstalling

Delete the project folder, `~/.local/share/ebooksearch` and `~/.config/ebooksearch`.
Your books are untouched. Books you uploaded through the browser live in an `uploads`
folder inside your library folder, not in the data folder.
