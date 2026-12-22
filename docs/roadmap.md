# Roadmap

Nothing here is a promise or has a date. Items are roughly in the order they are
likely to be done.

## Built

- **Keyword search core.** Scanner with content-hash identity, PDF/EPUB/text
  extraction, chunking with exact page and chapter locations, FTS5 index, query syntax
  and metadata filters, command line.
- **Semantic and hybrid search.** GPU embedding with CPU fallback, LanceDB vector store,
  Reciprocal Rank Fusion, "more like this", benchmark and evaluation commands.
- **Web app.** Search with facets, library grid and table, per-book metadata editing
  with locked fields, bulk edits, saved searches, covers, CSV/JSON export, indexing
  controls, light and dark themes.
- **Reading and adding books in the browser.** Built-in EPUB reader that opens at the
  matching passage; PDFs open at the page; upload by button or drag and drop.
- **Private-network access.** Opt-in listening on extra addresses, for use over a VPN.
- **Backups.** Daily metadata snapshots, restore by content hash, and an optional copy
  of metadata and books to cloud storage through rclone.
- **OCR for scanned PDFs.** Tesseract through PyMuPDF, one language per book, text saved
  so it is done once.

## Next

- **More formats.** Text extraction for MOBI, AZW3, FB2, DOCX, RTF and DJVU. They are
  already listed in the catalogue.
- **File watcher.** Index new books as they appear, instead of on the next scan.
- **Import from Calibre and Goodreads.** Tags, ratings, read status and series.
- **Start on login.** A systemd user service and a one-command installer.
- **A password option** for when the app is reachable from other devices.
- **Encrypted backups** without needing to set up an rclone crypt remote by hand.

## Later

- **Better OCR.** An optional GPU model for poor scans, formulas and tables.
- **A reranker.** An optional cross-encoder pass over the top results.
- **Stemming per language** in the keyword index.
- **A smaller index.** Options include fewer vector dimensions, product quantisation at
  every size, and less chunk overlap. The target is under 20% of the library's size;
  it is currently about 34%.
- **Reader improvements.** Remembering the reading position, and search inside the
  open book.
- **Highlights and annotations** as searchable content.
- **macOS and Windows** support.
- **Answers with citations.** A local language model that answers a question from the
  retrieved passages. Only if it can run fully offline.

## Not planned

- Cloud sync, accounts or hosted versions.
- DRM removal.
- Finding or downloading books.

## Known issues

- Titles and authors from poorly tagged files can be wrong (for example an author
  recorded as "Emperor of Rome Marcus Aurelius"). Edit them on the book's page; edits
  stick.
- The EPUB reader highlights every query word, including short common ones like "in".
- A query word with punctuation or a footnote number attached in the text
  (`corporations.77`) is not highlighted in the reader.
- Pausing during embedding takes effect between batches, up to half a minute.
- `rebuild` re-embeds every book even when only extraction changed.
- The interactive parts of the pages (inline editing, bulk edits, keyboard navigation)
  are covered by API tests but have had little testing across browsers.
- Automated tests cover the pipeline and the web API, not the embedding model itself.
