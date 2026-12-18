"""Split a book into overlapping chunks that remember their page or chapter.

The paragraphs of a book are joined into one text stream; every chunk is an
exact slice of that stream, so a match can be mapped back to a stream offset
(for de-duplicating overlap) and to the page it sits on.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import dataclass

from .extract.base import Segment

_SENTENCE_END = re.compile(r"(?<=[.!?…。！？])[\"'”’»)\]]*\s+")


def est_tokens(text: str) -> int:
    """Cheap token estimate: ~4 UTF-8 bytes per token (so Cyrillic/CJK count heavier)."""
    return (len(text.encode("utf-8")) + 3) // 4


def _pieces(paragraph: str, max_tokens: int):
    """Sentences of a paragraph; a sentence longer than a chunk is cut at word boundaries."""
    last = 0
    spans = []
    for m in _SENTENCE_END.finditer(paragraph):
        spans.append(paragraph[last:m.end()].strip())
        last = m.end()
    spans.append(paragraph[last:].strip())
    for sentence in spans:
        if not sentence:
            continue
        if est_tokens(sentence) <= max_tokens:
            yield sentence
            continue
        words, size = [], 0
        for word in sentence.split(" "):
            cost = est_tokens(word) + 1
            if words and size + cost > max_tokens:
                yield " ".join(words)
                words, size = [], 0
            # A single "word" longer than a chunk (base64, DNA, ...) is cut hard.
            while est_tokens(word) > max_tokens:
                cut = max(1, len(word) * max_tokens // est_tokens(word))
                yield word[:cut]
                word = word[cut:]
            words.append(word)
            size += est_tokens(word) + 1
        if words:
            yield " ".join(words)


@dataclass(slots=True)
class Chunk:
    seq: int
    text: str
    char_start: int
    page_start: int | None
    page_end: int | None
    chapter: str | None
    locs: str | None  # JSON [[offset_in_chunk, page, chapter], ...] if it spans pages/chapters
    n_tokens: int

    def row(self) -> tuple:
        return (self.seq, self.text, self.char_start, self.page_start, self.page_end,
                self.chapter, self.locs, self.n_tokens)


def chunk_segments(
    segments: list[Segment],
    min_tokens: int = 300,
    max_tokens: int = 500,
    overlap: float = 0.15,
) -> tuple[list[Chunk], int]:
    """Return (chunks, total characters in the book's text stream)."""
    parts: list[str] = []
    units: list[tuple[int, int, int, bool, str | None]] = []  # (start, end, tokens, starts_paragraph, chapter)
    marks: list[tuple[int, int | None, str | None]] = []  # (offset, page, chapter)
    pos = 0
    for seg in segments:
        first = True
        for sentence in _pieces(seg.text, max_tokens):
            sep = "" if not units else ("\n\n" if first else " ")
            parts.append(sep)
            pos += len(sep)
            if first and (not marks or marks[-1][1:] != (seg.page, seg.chapter)):
                marks.append((pos, seg.page, seg.chapter))
            parts.append(sentence)
            units.append((pos, pos + len(sentence), est_tokens(sentence), first, seg.chapter))
            pos += len(sentence)
            first = False
    if not units:
        return [], 0
    stream = "".join(parts)
    offsets = [m[0] for m in marks]
    overlap_tokens = int((min_tokens + max_tokens) / 2 * overlap)

    # Pack sentences: cut at a paragraph boundary once min_tokens is reached,
    # otherwise at the last sentence that fits under max_tokens. A new chapter
    # starts a new chunk (no overlap across it) unless the chunk is still tiny.
    chapter_min = min_tokens // 5
    ranges: list[tuple[int, int]] = []  # unit index ranges [i, j)
    i, n = 0, len(units)
    while i < n:
        j, tokens = i, 0
        new_chapter = False
        while j < n:
            unit_tokens, starts_paragraph = units[j][2], units[j][3]
            if j > i and starts_paragraph and tokens >= chapter_min and units[j][4] != units[j - 1][4]:
                new_chapter = True
                break
            if j > i and (tokens + unit_tokens > max_tokens or (tokens >= min_tokens and starts_paragraph)):
                break
            tokens += unit_tokens
            j += 1
        ranges.append((i, j))
        if j >= n:
            break
        if new_chapter:
            i = j
            continue
        k, carried = j, 0
        while k - 1 > i and carried + units[k - 1][2] <= overlap_tokens:
            k -= 1
            carried += units[k][2]
        i = k
    # A tiny tail is folded into the previous chunk instead of standing alone.
    if len(ranges) > 1:
        ti, tj = ranges[-1]
        pi, pj = ranges[-2]
        tail_new = sum(u[2] for u in units[pj:tj])
        if tail_new < min_tokens // 4 and sum(u[2] for u in units[pi:pj]) + tail_new <= max_tokens * 1.2:
            ranges[-2:] = [(pi, tj)]

    chunks: list[Chunk] = []
    for seq, (i, j) in enumerate(ranges):
        start, end = units[i][0], units[j - 1][1]
        first_mark = max(0, bisect_right(offsets, start) - 1)
        last_mark = max(first_mark, bisect_right(offsets, end - 1) - 1)
        page_start, chapter = marks[first_mark][1], marks[first_mark][2]
        page_end = marks[last_mark][1]
        locs = None
        if last_mark > first_mark:
            locs = json.dumps(
                [[max(0, marks[m][0] - start), marks[m][1], marks[m][2]]
                 for m in range(first_mark, last_mark + 1)],
                ensure_ascii=False,
            )
        chunks.append(Chunk(seq, stream[start:end], start, page_start, page_end, chapter, locs,
                            sum(u[2] for u in units[i:j])))
    return chunks, len(stream)
