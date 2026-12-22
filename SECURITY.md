# Security

## What ebooksearch assumes

ebooksearch is built for **one person on one machine**. It has **no login and no user
accounts**. Anyone who can send requests to it can:

- search and read every indexed book;
- edit or bulk-edit metadata;
- upload files into the library's `uploads` folder;
- start, pause or rebuild the index;
- make the host machine open a book in its default application.

## How it is protected by default

- The web app listens on `127.0.0.1` only.
- Requests with an unknown `Host` header are refused, which stops DNS-rebinding attacks
  from web pages you visit.
- State-changing requests from another origin are refused, which stops cross-site
  request forgery.
- Books are treated as untrusted input. In the built-in reader, EPUB content is served
  with a Content Security Policy that blocks scripts and every request to another
  host, inside a sandboxed frame.
- Extraction runs in separate worker processes with a time limit per book.
- Uploads accept only known book formats, are size-limited, and never overwrite an
  existing file.
- The app makes no network requests apart from the one-time model download, unless you
  turn on cloud backups. Running OCR downloads Tesseract language data once from
  `github.com/tesseract-ocr/tessdata_fast` if the system has none; no book content is sent
  anywhere.

## If you expose it to other devices

Setting `also_listen` (see [Configuration](docs/configuration.md)) makes the app
reachable from other machines. Do this only on a network where you trust every device,
such as your own VPN. **Never expose it to the public internet**, directly or through a
reverse proxy without authentication in front of it.

## Cloud backups

Setting `backup_remote` uploads your metadata, and by default your book files, to the
storage you name, through rclone. They are uploaded unencrypted unless the destination
is an rclone crypt remote. The credentials live in rclone's own configuration, not in
ebooksearch. See [Backup and restore](docs/backup.md).

## What is out of scope

- Other users of the same machine. Any local process can reach `127.0.0.1`, and the
  data folder is protected only by ordinary file permissions.
- Malicious book files exploiting bugs in the parsing libraries. Keep dependencies
  updated (`uv sync --upgrade`) and do not index files you do not trust.

## Reporting a vulnerability

Please report security problems privately to the maintainer rather than in a public
issue, for example through the repository host's private vulnerability reporting. Include
steps to reproduce and the version (`ebooksearch --version`).
