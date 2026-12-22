# Backup and restore

The index can always be rebuilt from your books, so it is never backed up. Two things
cannot be rebuilt:

- **Your metadata:** tags, ratings, notes, read status, edited titles and authors, saved
  searches, and covers you replaced.
- **The books themselves.**

ebooksearch snapshots the first automatically, and can copy both to cloud storage or
another disk if you ask it to.

## Local snapshots (on by default)

While the web app is running, a snapshot of your metadata is written to
`~/.local/share/ebooksearch/backups/` once every 24 hours. Each one is a single gzipped
JSON file of a few hundred kilobytes, named `metadata-YYYYMMDD-HHMMSS.json.gz`. A new
file is written only when something changed, and the newest 30 are kept.

Take one at any time from **Settings → Backup → Back up now**, or:

```sh
uv run ebooksearch backup
```

A snapshot on the same disk as the library does not protect you from losing that disk.
For that, set up a remote.

## Copying backups off the machine (opt-in)

> This is the one feature that sends your data to another machine. It is off until you
> set `backup_remote`. Files are uploaded as they are, without encryption, so the
> storage provider can read them. If that matters, point `backup_remote` at an
> [rclone crypt](https://rclone.org/crypt/) remote instead.

Uploads are done by [rclone](https://rclone.org/), which supports pCloud, Google Drive,
Dropbox, S3, Backblaze, SFTP, a plain folder on another disk, and many more.

1. **Install rclone** (<https://rclone.org/install/>) and check that `rclone version`
   works.
2. **Connect it to your storage.** For pCloud:

   ```sh
   rclone config create pcloud pcloud
   ```

   A browser window opens for you to log in to pCloud and approve access. If your
   account is in pCloud's EU region, add `hostname=eapi.pcloud.com` to the end of that
   command. On a machine without a browser, follow rclone's
   [remote setup](https://rclone.org/remote_setup/) instructions.

   Check it: `rclone lsd pcloud:` should list your top-level folders.
3. **Tell ebooksearch where to put backups**, in `~/.config/ebooksearch/config.toml`:

   ```toml
   backup_remote = "pcloud:ebooksearch"
   ```

4. **Run the first backup** and watch it:

   ```sh
   uv run ebooksearch backup
   ```

   The first run uploads every book, so it takes as long as your connection needs for
   the size of your library. Later runs send only new and changed files. Restart the
   web app so that its daily backup uses the new setting.

What ends up on the remote:

```
ebooksearch/
  metadata/   metadata-20261218-150207.json.gz, ...
  books/
    <name of each library folder>/   your book files, in the same layout
```

Files are only ever **added or updated** on the remote, never deleted. Removing a book
from your library does not remove it from the backup; tidy the remote by hand if you
want to.

To upload the metadata snapshots but not the books, set `backup_books = false`, or run
`uv run ebooksearch backup --no-books` once.

## Restoring

Metadata is matched to books by their content, not by file name or location, so it can
be restored onto a new machine, a reorganised library, or a rebuilt index.

On a new machine:

```sh
# 1. Get the books back (skip if you still have them).
rclone copy pcloud:ebooksearch/books ~/Books

# 2. Index them.
uv run ebooksearch index ~/Books/*

# 3. Get the snapshots back and restore the newest one.
rclone copy pcloud:ebooksearch/metadata ~/.local/share/ebooksearch/backups
uv run ebooksearch restore
```

`restore` with no argument uses the newest local snapshot; give it a file to pick
another: `uv run ebooksearch restore path/to/metadata-20261201-090000.json.gz`.

Restoring **replaces** the metadata of every book that is in both the snapshot and the
library with the snapshot's version, including tags and authors. Books in the library
that the snapshot does not know are left alone. Books in the snapshot whose files are
missing are listed and skipped; add the files, index, and restore again.

## Settings

| Key | Default | Meaning |
| --- | --- | --- |
| `backup_interval_hours` | `24` | How often the running web app takes a backup. `0` turns the automatic backup off. |
| `backup_keep` | `30` | How many local snapshots to keep. |
| `backup_remote` | empty | An rclone destination such as `pcloud:ebooksearch`. Empty means nothing is uploaded. |
| `backup_books` | `true` | Also copy the book files to the remote. |
| `rclone_path` | `rclone` | The rclone program to run, if it is not on your `PATH`. |

The automatic backup runs only while the web app is running. To back up on a schedule
without it, call `ebooksearch backup` from cron or a systemd timer.
