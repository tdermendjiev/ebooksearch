#!/usr/bin/env python3
"""Download a small public-domain library to try ebooksearch with.

    uv run python scripts/fetch_sample_books.py            # into ./sample-books
    uv run python scripts/fetch_sample_books.py ~/Books/samples

The EPUBs come from Project Gutenberg (public domain in the United States); the PDF
is a U.S. government publication (not subject to copyright in the United States).
Check the rules where you live before redistributing them. Nothing is bundled in
this repository; the files are fetched from their publishers when you run this.
"""

from __future__ import annotations

import sys
import time
import urllib.request
from pathlib import Path

GUTENBERG = "https://www.gutenberg.org/ebooks/{id}.epub3.images"
BOOKS = [
    # (file name, source URL)
    ("Mary Shelley - Frankenstein.epub", GUTENBERG.format(id=84)),
    ("Jane Austen - Pride and Prejudice.epub", GUTENBERG.format(id=1342)),
    ("Charles Darwin - On the Origin of Species.epub", GUTENBERG.format(id=1228)),
    ("Adam Smith - The Wealth of Nations.epub", GUTENBERG.format(id=3300)),
    ("Plato - The Republic.epub", GUTENBERG.format(id=1497)),
    ("Marcus Aurelius - Meditations.epub", GUTENBERG.format(id=2680)),
    ("Henry David Thoreau - Walden.epub", GUTENBERG.format(id=205)),
    ("Sun Tzu - The Art of War.epub", GUTENBERG.format(id=132)),
    ("Herman Melville - Moby Dick.epub", GUTENBERG.format(id=2701)),
    ("Niccolo Machiavelli - The Prince.epub", GUTENBERG.format(id=1232)),
    ("NIST - Artificial Intelligence Risk Management Framework.pdf",
     "https://nvlpubs.nist.gov/nistpubs/ai/NIST.AI.100-1.pdf"),
]


def main() -> int:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "sample-books").expanduser()
    target.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name, url in BOOKS:
        path = target / name
        if path.exists() and path.stat().st_size > 0:
            print(f"have     {name}")
            continue
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "ebooksearch-sample-fetch/1.0"})
            with urllib.request.urlopen(request, timeout=60) as response:
                data = response.read()
            magic = b"%PDF" if name.endswith(".pdf") else b"PK"
            if not data.startswith(magic):
                raise ValueError("the server did not return a book file")
            path.write_bytes(data)
            print(f"fetched  {name}  ({len(data) / 1e6:.1f} MB)")
        except Exception as exc:  # one missing book should not stop the rest
            failed += 1
            print(f"FAILED   {name}: {exc}", file=sys.stderr)
        time.sleep(1)  # be polite to the publishers' servers
    print(f"\n{len(BOOKS) - failed} of {len(BOOKS)} books are in {target}")
    print(f"Next:  uv run ebooksearch index {target}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
