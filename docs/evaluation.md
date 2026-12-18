# Evaluation

Two commands measure the system on *your* library: `bench` for speed and `eval` for
search quality.

## Speed: `ebooksearch bench`

Embeds a sample of passages to measure throughput, then runs queries sampled from your
own passages in each mode and reports median and 95th-percentile latency.

```sh
uv run ebooksearch bench --queries 40
```

## Quality: `ebooksearch eval`

Give it a tab-separated file of queries and the book each should find. It reports, per
mode, how often the right book is in the top 5.

```
# query<TAB>expected title
prisoners chained in a cave mistake shadows on the wall for reality	Republic
whether it is safer for a ruler to be feared than loved	Prince
two modes of thought, one fast and one slow	Thinking, Fast and Slow|Système 1
a specific book by its id	#412
```

- The expected value is a case-insensitive substring of the title.
- `|` separates acceptable alternatives (translations, editions).
- `#412` names a book by its id, as shown in the book's URL.
- Lines starting with `#` are comments.

```sh
uv run ebooksearch eval eval/sample-queries.tsv --show-misses
uv run ebooksearch eval my-queries.tsv -k 10
```

Two files ship with the repository:

- `eval/sample-queries.tsv`: 15 queries for the public-domain sample library fetched by
  `scripts/fetch_sample_books.py`.
- `eval/queries.tsv`: the 30 queries used during development, as a template. It
  expects books that are not included, so it will score near zero on any other library.

**Write your own queries.** The useful test is the kind of question you actually ask:
describe an idea from a book you know, in your own words, without looking at the text.
Queries that reuse the book's phrasing flatter keyword search; queries written by
whoever tuned the ranking flatter the whole system.

## Reference results

One machine: a workstation with an NVIDIA RTX 4500 Ada (24 GB) and NVMe storage. One
library: 651 books, 5.8 GB, 394 PDFs and 257 EPUBs, mostly English with some Bulgarian
and French.

### Indexing

| Measure | Result |
| --- | --- |
| Books indexed | 627 of 651; 24 need OCR, none failed |
| Passages | 432,124 |
| Scan, extract and keyword index | about 50 seconds |
| Embedding, GPU | 48 min 55 s, 147 passages per second, 1.2 GB peak GPU memory |
| Embedding, CPU | about 10 passages per second |
| Index size | 2.06 GB (34% of the library): 1.11 GB SQLite, 0.95 GB vectors |
| Page numbers | 426 of 426 sampled phrases across 150 PDFs reported on the correct page |

### Query latency

40 queries per mode, sampled from the library's own passages.

| Mode | Median | 95th percentile |
| --- | --- | --- |
| Keyword | 12 ms | 59 ms |
| Semantic | 44 ms | 48 ms |
| Hybrid, passages view | 77 ms | 178 ms |
| Hybrid, books view | | 330 ms |
| Hybrid on CPU | 190 to 310 ms per query | |

### Search quality

30 queries, each describing an idea from one book without quoting it.

| Mode | Right book in the top 5 |
| --- | --- |
| Hybrid | 29 of 30 |
| Semantic | 29 of 30 |
| Keyword | 3 of 30 |

Caveats, stated plainly:

- The queries were written by the developer, who knew how the system worked.
- The weight of loose keyword matches in hybrid ranking was tuned on these same 30
  queries; it moved hybrid from 26 to 29. There is no held-out set.
- Keyword search scores low by construction: the queries deliberately avoid the books'
  wording. For queries that quote the text, keyword search is the stronger mode.

On the 11-book sample library, hybrid and semantic search find the right book in the
top 5 for all 15 sample queries, and keyword search for 2. With so few books that says little; it is a smoke test, not a
benchmark.
