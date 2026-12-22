# Changelog

## 0.4.0

- Backups: a daily snapshot of all personal metadata, `ebooksearch backup` and
  `ebooksearch restore`, a Backup section in Settings, and an optional copy of metadata
  and books to any rclone destination (`backup_remote`).

## 0.3.2

First public version.

- Keyword search over PDF, EPUB, plain text, Markdown and HTML, with page and chapter
  locations, phrase, boolean, prefix and proximity syntax, and metadata filters.
- Semantic and hybrid search with a local embedding model on GPU or CPU.
- Web app: search with facets, library views, metadata editing, bulk edits, saved
  searches, covers, export, indexing controls.
- Built-in EPUB reader that opens at the matching passage.
- Uploading books from the browser.
- Optional listening on extra addresses for private-network access.
- Command line: `index`, `search`, `embed`, `serve`, `status`, `problems`, `rebuild`,
  `bench`, `eval`.
