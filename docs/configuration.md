# Configuration

ebooksearch needs no configuration. To change a default, create
`~/.config/ebooksearch/config.toml` (or `$XDG_CONFIG_HOME/ebooksearch/config.toml`).
Unknown keys are rejected with an error, so typos are caught.

```toml
# Example: keep the index on another disk and use fewer CPU cores.
data_dir = "/mnt/big/ebooksearch"
workers = 8
```

## Settings

### Storage

| Key | Default | Meaning |
| --- | --- | --- |
| `data_dir` | `~/.local/share/ebooksearch` | Where the catalogue, index, vectors, model and covers live. Also settable with `--data-dir` or `EBOOKSEARCH_DATA_DIR`. |
| `upload_dir` | empty | Where books uploaded in the browser are stored. Empty means an `uploads` folder inside the first library folder. |
| `max_upload_mb` | `1024` | Largest file accepted as an upload. |
| `deleted_retention_days` | `30` | How long the metadata of a book that vanished from disk is kept. |

### Backup

`backup_interval_hours`, `backup_keep`, `backup_remote`, `backup_books` and `rclone_path`
are described in [Backup and restore](backup.md).

### Indexing

| Key | Default | Meaning |
| --- | --- | --- |
| `workers` | CPU cores minus one | Parallel processes for text extraction. |
| `file_timeout` | `120` | Seconds allowed per book before extraction is abandoned and the book marked as failed. |
| `max_text_file_mb` | `64` | Plain-text files larger than this are not treated as books. |
| `skip_extensions` | `[]` | Extensions to ignore, for example `[".txt", ".md", ".html"]` when a folder mixes books with notes. |
| `chunk_min_tokens`, `chunk_max_tokens` | `300`, `500` | Size of the passages books are cut into. |
| `chunk_overlap` | `0.15` | Share of each passage repeated at the start of the next. |
| `ocr_languages` | `["eng"]` | Languages of your scanned PDFs, as Tesseract codes, for example `["eng", "bul", "fra"]`. See [Scanned PDFs](usage.md#scanned-pdfs-ocr). |

Changing the chunk settings only affects books indexed afterwards; run
`ebooksearch rebuild` to apply them to the whole library.

### Semantic search

| Key | Default | Meaning |
| --- | --- | --- |
| `embedding_model` | `Qwen/Qwen3-Embedding-0.6B` | A sentence-transformers model name. Changing it requires `ebooksearch rebuild`; other models are untested. |
| `device` | `auto` | `auto`, `cuda` or `cpu`. |
| `embed_batch_size` | `64` | Most passages per batch. |
| `embed_token_budget` | `2048` | Most padded tokens per batch. Lower it if the GPU runs out of memory. |
| `embed_max_tokens` | `640` | Passages are truncated to this many model tokens. |

### Web app

| Key | Default | Meaning |
| --- | --- | --- |
| `host` | `127.0.0.1` | The address the app listens on. |
| `port` | `8377` | The port. `ebooksearch serve --port N` overrides it. |
| `also_listen` | `[]` | Extra addresses of this machine to listen on. |
| `host_names` | `[]` | Extra names the app may be addressed by. |

## Access from other devices

By default only the machine running ebooksearch can open it. Requests whose `Host`
header is not a known name or address are refused, which also protects against DNS
rebinding attacks from web pages.

To reach it from your other devices over a private network such as Tailscale or
WireGuard, list this machine's address on that network, and any names you use for it:

```toml
also_listen = ["100.64.0.10"]                        # this machine's address on the private network
host_names = ["bookbox", "bookbox.example.ts.net"]   # optional
```

Restart the app. It keeps answering on `localhost` and now also on
`http://100.64.0.10:8377`. If the address is not available at start-up (the VPN is
down), the app says so and runs on localhost only.

**There is no login.** Anyone who can reach that address can search, edit metadata,
upload files and start a rebuild. Only list addresses on a network where you trust
every device, and never put the app on the public internet. See
[Security](../SECURITY.md).

An alternative that needs no configuration is an SSH tunnel:
`ssh -L 8377:localhost:8377 you@your-machine`, then open `http://localhost:8377` on the
device you are connecting from.
