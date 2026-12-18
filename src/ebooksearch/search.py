"""Keyword search: query syntax -> FTS5 MATCH + metadata filters -> ranked passages."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field

from .db import fold

HL_OPEN, HL_CLOSE = "\x02", "\x03"

FILTER_FIELDS = ("author", "tag", "title", "status", "format", "year", "lang", "rating", "folder", "index")
STATUSES = ("unread", "reading", "read", "abandoned")


class QueryError(ValueError):
    """The query cannot be understood; the message is meant for the user."""


# ------------------------------------------------------------------ parser ----

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<near>NEAR\(\s*(?P<near_body>[^)]*)\))
      | (?P<neg_filter>-)?(?P<field>author|tag|title|status|format|year|lang|rating|folder|index):
            (?:"(?P<fq>[^"]*)"|(?P<fv>[^\s()]+))
      | (?P<lparen>\()
      | (?P<rparen>\))
      | (?P<neg>-)?"(?P<phrase>[^"]*)"(?P<pstar>\*)?
      | (?P<negw>-)?(?P<word>[^\s()"]+)
    )""",
    re.X,
)


@dataclass
class Filter:
    field: str
    value: str
    negated: bool = False


@dataclass
class ParsedQuery:
    match: str | None  # FTS5 MATCH expression, None when the query is filters only
    filters: list[Filter] = field(default_factory=list)
    words: list[str] = field(default_factory=list)  # the plain words/phrases, as typed
    explicit: bool = False  # uses quotes, operators, prefix* or NEAR: the user wants exact matching

    @property
    def text(self) -> str:
        """The query as natural language, for the embedding model."""
        return " ".join(self.words)


def _quote(term: str, prefix: bool = False) -> str | None:
    """A user term as an FTS5 string, or None if it holds nothing searchable."""
    if not any(c.isalnum() for c in term):
        return None
    return '"' + term.replace('"', '""') + '"' + ("*" if prefix else "")


def _word(word: str) -> str | None:
    prefix = word.endswith("*")
    return _quote(word.rstrip("*"), prefix)


def _near(body: str) -> str:
    distance = 10
    m = re.search(r",\s*(\d+)\s*$", body)
    if m:
        distance = int(m.group(1))
        body = body[:m.start()]
    terms = [t for t in (_quote(p or w) for p, w in re.findall(r'"([^"]*)"|([^\s",]+)', body)) if t]
    if len(terms) < 2:
        raise QueryError("NEAR needs at least two words, e.g. NEAR(war peace, 10)")
    return f"NEAR({' '.join(terms)}, {distance})"


def _tokenize(query: str) -> tuple[list[tuple[str, str]], list[Filter], list[str], bool]:
    tokens: list[tuple[str, str]] = []
    filters: list[Filter] = []
    words: list[str] = []
    explicit = False
    pos = 0
    query = query.replace("“", '"').replace("”", '"').replace("„", '"')
    while pos < len(query):
        m = _TOKEN.match(query, pos)
        if not m or m.end() == pos:
            if query[pos:].strip() == "":
                break
            if query[pos:].lstrip()[0] == '"':  # unbalanced quote: treat the rest as a phrase
                query = query + '"'
                continue
            raise QueryError(f"cannot read the query near: {query[pos:pos + 20]!r}")
        pos = m.end()
        if m["near"]:
            tokens.append(("term", _near(m["near_body"])))
            explicit = True
        elif m["field"]:
            value = m["fq"] if m["fq"] is not None else m["fv"]
            filters.append(Filter(m["field"], value, bool(m["neg_filter"])))
        elif m["lparen"]:
            tokens.append(("(", "("))
            explicit = True
        elif m["rparen"]:
            tokens.append((")", ")"))
        elif m["phrase"] is not None:
            term = _quote(m["phrase"], bool(m["pstar"]))
            explicit = True
            if term:
                tokens.append(("not_term" if m["neg"] else "term", term))
                if not m["neg"]:
                    words.append(m["phrase"])
        else:
            word = m["word"]
            if word in ("AND", "OR", "NOT") and not m["negw"]:
                tokens.append((word, word))
                explicit = True
            else:
                term = _word(word)
                explicit = explicit or bool(m["negw"]) or word.endswith("*")
                if term:
                    tokens.append(("not_term" if m["negw"] else "term", term))
                    if not m["negw"]:
                        words.append(word.rstrip("*"))
    return tokens, filters, words, explicit


class _Parser:
    """Recursive descent: or := and (OR and)* ; and := unit+ ; unit := [NOT] term | (or)."""

    def __init__(self, tokens: list[tuple[str, str]]):
        self.tokens, self.i = tokens, 0

    def peek(self) -> str | None:
        return self.tokens[self.i][0] if self.i < len(self.tokens) else None

    def parse_or(self) -> str | None:
        branches = [b for b in [self.parse_and()] if b]
        while self.peek() == "OR":
            self.i += 1
            branch = self.parse_and()
            if branch:
                branches.append(branch)
        if not branches:
            return None
        return branches[0] if len(branches) == 1 else "(" + " OR ".join(branches) + ")"

    def parse_and(self) -> str | None:
        positive: list[str] = []
        negative: list[str] = []
        seen_any = False
        while self.peek() not in (None, "OR", ")"):
            kind, value = self.tokens[self.i]
            self.i += 1
            seen_any = True
            if kind == "AND":
                continue
            negated = False
            if kind == "NOT":
                negated = True
                if self.peek() is None:
                    raise QueryError("NOT must be followed by a word")
                kind, value = self.tokens[self.i]
                self.i += 1
            if kind == "(":
                value = self.parse_or()
                if self.peek() != ")":
                    raise QueryError("missing closing parenthesis")
                self.i += 1
                if value is None:
                    continue
            elif kind == "not_term":
                negated = True
            elif kind != "term":
                raise QueryError(f"unexpected {value!r} in the query")
            (negative if negated else positive).append(value)
        if not positive:
            if negative or seen_any:
                raise QueryError("a query needs at least one word that is not excluded")
            return None
        expr = positive[0] if len(positive) == 1 else "(" + " AND ".join(positive) + ")"
        if negative:
            expr = f"({expr} NOT ({' OR '.join(negative)}))"
        return expr


def parse_query(query: str) -> ParsedQuery:
    tokens, filters, words, explicit = _tokenize(query)
    parser = _Parser(tokens)
    match = parser.parse_or()
    if parser.peek() is not None:
        raise QueryError("unbalanced parenthesis in the query")
    for f in filters:
        if f.field == "status" and f.value.lower() not in STATUSES:
            raise QueryError(f"status: must be one of {', '.join(STATUSES)}")
        if f.field == "year" and not re.fullmatch(r"(>=|<=|>|<|=)?\d{3,4}|\d{3,4}\.\.\d{3,4}", f.value):
            raise QueryError("year: expects e.g. year:1999, year:>2000 or year:1990..2000")
        if f.field == "rating" and not re.fullmatch(r"(>=|<=|>|<|=)?[1-5]|none", f.value):
            raise QueryError("rating: expects e.g. rating:5, rating:>=4 or rating:none")
    return ParsedQuery(match, filters, words, explicit)


# ----------------------------------------------------------------- filters ----


def _like(value: str) -> str:
    escaped = fold(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def filter_sql(filters: list[Filter]) -> tuple[str, list]:
    """SQL conditions on books (alias b), ANDed together."""
    clauses, params = [], []
    for f in filters:
        if f.field == "author":
            sql = ("EXISTS (SELECT 1 FROM book_authors ba JOIN authors a ON a.id=ba.author_id"
                   " WHERE ba.book_id=b.id AND fold(a.name) LIKE ? ESCAPE '\\')")
            args = [_like(f.value)]
        elif f.field == "tag":
            sql = ("EXISTS (SELECT 1 FROM book_tags bt JOIN tags t ON t.id=bt.tag_id"
                   " WHERE bt.book_id=b.id AND (fold(t.name)=? OR fold(t.name) LIKE ? ESCAPE '\\'))")
            args = [fold(f.value), _like(f.value)[1:-1] + "/%"]
        elif f.field == "title":
            sql, args = "fold(b.title) LIKE ? ESCAPE '\\'", [_like(f.value)]
        elif f.field == "status":
            sql, args = "b.status=?", [f.value.lower()]
        elif f.field == "format":
            sql, args = "b.format=?", [f.value.lower().lstrip(".")]
        elif f.field == "lang":
            sql, args = "b.language=?", [f.value.lower()]
        elif f.field == "rating":
            if f.value == "none":
                sql, args = "b.rating IS NULL", []
            else:
                m = re.fullmatch(r"(>=|<=|>|<|=)?(\d)", f.value)
                sql, args = f"b.rating {m.group(1) or '='} ?", [int(m.group(2))]
        elif f.field == "index":
            sql, args = "b.index_status=?", [f.value.lower()]
        elif f.field == "folder":
            sql = ("EXISTS (SELECT 1 FROM files fl WHERE fl.book_id=b.id AND fold(fl.path) LIKE ? ESCAPE '\\')")
            args = [_like(f.value)]
        else:  # year
            if ".." in f.value:
                low, high = f.value.split("..")
                sql, args = "b.year BETWEEN ? AND ?", [int(low), int(high)]
            else:
                m = re.fullmatch(r"(>=|<=|>|<|=)?(\d+)", f.value)
                sql, args = f"b.year {m.group(1) or '='} ?", [int(m.group(2))]
        clauses.append(f"NOT COALESCE({sql}, 0)" if f.negated else sql)
        params += args
    return "".join(f" AND {c}" for c in clauses), params


# ----------------------------------------------------------------- results ----

MODES = ("hybrid", "keyword", "semantic")
RRF_K = 60
POOL = 200  # candidates taken from each of keyword and semantic search


@dataclass
class Hit:
    chunk_id: int
    book_id: int
    title: str
    authors: list[str]
    format: str
    page: int | None
    chapter: str | None
    position: float  # 0..1 through the book
    snippet: str  # matched words wrapped in HL_OPEN / HL_CLOSE
    score: float
    path: str | None
    read_status: str = "unread"
    matched: str = "keyword"  # keyword | semantic | both


@dataclass
class BookHit:
    book_id: int
    title: str
    authors: list[str]
    format: str
    path: str | None
    read_status: str
    matches: int  # matching passages in this book
    score: float
    passages: list[Hit] = field(default_factory=list)


@dataclass
class SearchResult:
    query: str
    mode: str = "keyword"
    hits: list[Hit] = field(default_factory=list)
    books: list[BookHit] = field(default_factory=list)
    total_passages: int = 0  # exact keyword matches (0 for a purely semantic search)
    total_books: int = 0
    not_embedded: int = 0  # books that semantic search cannot see yet
    book_ids: list[int] = field(default_factory=list)  # every book with a hit, for facet counts

    def to_json(self) -> str:
        text = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        return text.replace(HL_OPEN, "<mark>").replace(HL_CLOSE, "</mark>")


@dataclass
class _Candidate:
    chunk_id: int
    book_id: int
    char_start: int
    page_start: int | None
    chapter: str | None
    locs: str | None
    plain: str
    spans: list[tuple[int, int]]
    score: float = 0.0
    keyword: bool = False
    semantic: bool = False
    loose: bool = False  # matched only some of the query's words


def _split_marked(marked: str) -> tuple[str, list[tuple[int, int]]]:
    plain: list[str] = []
    spans: list[tuple[int, int]] = []
    pos, start = 0, None
    for part in re.split(f"([{HL_OPEN}{HL_CLOSE}])", marked):
        if part == HL_OPEN:
            start = pos
        elif part == HL_CLOSE:
            if start is not None:
                spans.append((start, pos))
            start = None
        else:
            plain.append(part)
            pos += len(part)
    return "".join(plain), spans


_WORD = re.compile(r"\w+")


def _word_spans(text: str, words: list[str]) -> list[tuple[int, int]]:
    """Where the query's own words occur in a passage found by meaning."""
    wanted = {fold(w) for phrase in words for w in _WORD.findall(phrase) if len(w) > 2}
    if not wanted:
        return []
    return [m.span() for m in _WORD.finditer(text) if fold(m.group()) in wanted]


def make_snippet(plain: str, spans: list[tuple[int, int]], width: int = 300) -> str:
    """A window of text around the first match, with every match in it marked."""
    first = spans[0][0] if spans else 0
    start = max(0, first - width // 3)
    end = min(len(plain), start + width)
    start = max(0, end - width)
    if start > 0:
        space = plain.find(" ", start, first)
        start = space + 1 if space != -1 else start
    if end < len(plain):
        space = plain.rfind(" ", max(first, start), end)
        end = space if space > start else end
    out, cursor = [], start
    for s, e in spans:
        if e <= start or s >= end:
            continue
        s, e = max(s, start), min(e, end)
        out += [plain[cursor:s], HL_OPEN, plain[s:e], HL_CLOSE]
        cursor = e
    out.append(plain[cursor:end])
    text = " ".join("".join(out).split())
    return ("…" if start > 0 else "") + text + ("…" if end < len(plain) else "")


def _book_info(conn: sqlite3.Connection, book_ids: list[int]) -> dict[int, dict]:
    info: dict[int, dict] = {}
    for i in range(0, len(book_ids), 900):
        part = book_ids[i:i + 900]
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            f"SELECT id, title, format, total_chars, status,"
            f" (SELECT path FROM files f WHERE f.book_id=books.id ORDER BY f.id LIMIT 1) AS path"
            f" FROM books WHERE id IN ({marks})", part,
        ):
            info[r["id"]] = {**dict(r), "authors": []}
        for r in conn.execute(
            f"SELECT ba.book_id, a.name FROM book_authors ba JOIN authors a ON a.id=ba.author_id"
            f" WHERE ba.book_id IN ({marks}) ORDER BY ba.book_id, ba.position", part,
        ):
            info[r["book_id"]]["authors"].append(r["name"])
    return info


def _keyword_candidates(conn, match: str, where: str, params: list, limit: int) -> list[_Candidate]:
    rows = conn.execute(
        "SELECT c.id, c.book_id, c.char_start, c.page_start, c.chapter, c.locs,"
        f" highlight(chunks_fts, 0, '{HL_OPEN}', '{HL_CLOSE}') AS marked"
        " FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid JOIN books b ON b.id=c.book_id"
        f" WHERE chunks_fts MATCH ? AND b.deleted_at IS NULL{where}"
        " ORDER BY chunks_fts.rank LIMIT ?",
        [match, *params, limit],
    ).fetchall()
    out = []
    for r in rows:
        plain, spans = _split_marked(r["marked"])
        out.append(_Candidate(r["id"], r["book_id"], r["char_start"], r["page_start"], r["chapter"],
                              r["locs"], plain, spans, keyword=True))
    return out


def _rare_words(conn, words: list[str]) -> list[str]:
    """The query's words minus the library's own stop-words (those in over 3% of all passages)."""
    terms = list(dict.fromkeys(w for phrase in words for w in _WORD.findall(phrase)))[:16]
    total = conn.execute("SELECT coalesce(sum(n_chunks), 0) FROM books WHERE deleted_at IS NULL").fetchone()[0]
    ceiling = max(50, total * 0.03)
    rare = []
    for term in terms:
        df = conn.execute("SELECT doc FROM chunks_vocab WHERE term=?", (fold(term),)).fetchone()
        if df is None or df[0] <= ceiling:
            rare.append(term)
    return rare


def _loose_match(rare: list[str], n_words: int) -> str | None:
    """OR of the query's rarer words: recall for natural-language queries, without stop-words."""
    terms = [t for t in (_quote(term) for term in rare) if t]
    return " OR ".join(terms) if terms and n_words >= 2 else None


def _semantic_candidates(conn, semantic, text: str, where: str, params: list, limit: int,
                         words: list[str]) -> list[_Candidate]:
    allowed = None
    fetch = limit
    if where:
        ids = [r[0] for r in conn.execute(
            f"SELECT b.id FROM books b WHERE b.deleted_at IS NULL AND b.embedded=1{where}", params)]
        if len(ids) <= 3000:
            allowed = ids
        else:  # too many to push down: over-fetch and filter afterwards
            keep, fetch = set(ids), limit * 5
    found = semantic.query(text, fetch, allowed)
    rows = _chunk_rows(conn, found)
    if where and allowed is None:
        rows = [r for r in rows if r["book_id"] in keep]
    return [
        _Candidate(r["id"], r["book_id"], r["char_start"], r["page_start"], r["chapter"], r["locs"],
                   r["text"], _word_spans(r["text"], words), semantic=True)
        for r in rows[:limit]
    ]


def _chunk_rows(conn, found: list[tuple[int, float]]) -> list[sqlite3.Row]:
    """Chunk rows for vector-search results, in the same order; vanished chunks are dropped."""
    if not found:
        return []
    order = {cid: n for n, (cid, _sim) in enumerate(found)}
    rows = []
    ids = list(order)
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        rows += conn.execute(
            "SELECT c.id, c.book_id, c.char_start, c.page_start, c.chapter, c.locs, c.text"
            " FROM chunks c JOIN books b ON b.id=c.book_id"
            f" WHERE b.deleted_at IS NULL AND c.id IN ({','.join('?' * len(part))})", part,
        ).fetchall()
    rows.sort(key=lambda r: order[r["id"]])
    return rows


def similar_hits(conn: sqlite3.Connection, found: list[tuple[int, float]], limit: int = 20,
                 exclude_book: int | None = None) -> list[Hit]:
    """Turn "more like this" vector results into displayable passages."""
    scores = dict(found)
    candidates = [
        _Candidate(r["id"], r["book_id"], r["char_start"], r["page_start"], r["chapter"], r["locs"],
                   r["text"], [], score=scores[r["id"]], semantic=True)
        for r in _chunk_rows(conn, found) if r["book_id"] != exclude_book
    ]
    return _to_hits(conn, candidates, limit) if candidates else []


LOOSE_WEIGHT = 0.35  # a passage holding only some of the words is weaker evidence than one holding all


def _fuse(keyword: list[_Candidate], semantic: list[_Candidate]) -> list[_Candidate]:
    """Reciprocal Rank Fusion of the two ranked lists."""
    merged: dict[int, _Candidate] = {}
    for ranked in (keyword, semantic):
        for rank, cand in enumerate(ranked, start=1):
            kept = merged.setdefault(cand.chunk_id, cand)
            kept.score += (LOOSE_WEIGHT if cand.loose else 1.0) / (RRF_K + rank)
            kept.keyword = kept.keyword or cand.keyword
            kept.semantic = kept.semantic or cand.semantic
            if cand.keyword and not kept.spans:
                kept.spans = cand.spans
    return sorted(merged.values(), key=lambda c: -c.score)


def _to_hits(conn, candidates: list[_Candidate], limit: int, info: dict[int, dict] | None = None) -> list[Hit]:
    info = info or _book_info(conn, list({c.book_id for c in candidates}))
    hits: list[Hit] = []
    seen: set[tuple[int, int]] = set()
    for c in candidates:
        offset = c.spans[0][0] if c.spans else 0
        # Overlapping chunks contain the same passage twice: keep the better-ranked one.
        key = (c.book_id, c.char_start + offset)
        if key in seen:
            continue
        seen.add(key)
        page, chapter = c.page_start, c.chapter
        if c.locs:  # the chunk spans pages or chapters: locate the match itself
            for rel, loc_page, loc_chapter in json.loads(c.locs):
                if rel <= offset:
                    page, chapter = loc_page, loc_chapter
        book = info[c.book_id]
        total = book["total_chars"] or 0
        hits.append(Hit(
            chunk_id=c.chunk_id, book_id=c.book_id, title=book["title"], authors=book["authors"],
            format=book["format"], page=page, chapter=chapter,
            position=round((c.char_start + offset) / total, 4) if total else 0.0,
            snippet=make_snippet(c.plain, c.spans), score=round(c.score, 5), path=book["path"],
            read_status=book["status"],
            matched="both" if c.keyword and c.semantic else "keyword" if c.keyword else "semantic",
        ))
        if len(hits) >= limit:
            break
    return hits


def effective_mode(parsed: ParsedQuery, mode: str, have_semantic: bool) -> str:
    """Hybrid falls back to keyword for exact syntax or when nothing is embedded yet."""
    if mode not in MODES:
        raise QueryError(f"mode must be one of {', '.join(MODES)}")
    if mode == "hybrid" and (parsed.explicit or not have_semantic or not parsed.text):
        return "keyword"
    if mode == "semantic" and not parsed.text:
        raise QueryError("semantic search needs some words to search for")
    return mode


def search(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    group_by_book: bool = False,
    book_id: int | None = None,
    snippets_per_book: int = 3,
    mode: str = "keyword",
    semantic=None,  # vectors.Semantic, needed for hybrid and semantic modes
    extra_filters: list[Filter] | None = None,  # facet selections from the UI
    offset: int = 0,
) -> SearchResult:
    parsed = parse_query(query)
    parsed.filters = parsed.filters + list(extra_filters or [])
    where, params = filter_sql(parsed.filters)
    if book_id is not None:
        where += " AND b.id=?"
        params.append(book_id)
    mode = effective_mode(parsed, mode, semantic is not None)
    if mode == "semantic" and semantic is None:
        raise QueryError("semantic search is not available: nothing has been embedded yet")
    result = SearchResult(query=query, mode=mode)

    if parsed.match is None:
        if not parsed.filters and book_id is None:
            raise QueryError("empty query")
        # Filters only: list the matching books.
        result.book_ids = [r[0] for r in conn.execute(
            f"SELECT b.id FROM books b WHERE b.deleted_at IS NULL{where}", params)]
        rows = conn.execute(
            f"SELECT b.id FROM books b WHERE b.deleted_at IS NULL{where}"
            " ORDER BY fold(b.title) LIMIT ? OFFSET ?", [*params, limit, offset],
        ).fetchall()
        info = _book_info(conn, [r["id"] for r in rows])
        result.books = [
            BookHit(i, b["title"], b["authors"], b["format"], b["path"], b["status"], 0, 0.0)
            for i, b in ((r["id"], info[r["id"]]) for r in rows)
        ]
        result.total_books = conn.execute(
            f"SELECT count(*) FROM books b WHERE b.deleted_at IS NULL{where}", params
        ).fetchone()[0]
        return result

    limit += offset  # paging: rank the first offset+limit, return the last `limit`
    pool = max(POOL, limit * 2 + 10)
    if group_by_book:
        pool = max(pool, 2000 if mode == "keyword" else 400)
    per_book: dict[int, int] = {}
    keyword: list[_Candidate] = []
    semantic_hits: list[_Candidate] = []
    rare = _rare_words(conn, parsed.words) if mode != "keyword" else []
    try:
        if mode in ("keyword", "hybrid"):
            counts = conn.execute(
                "SELECT c.book_id, count(*) AS n FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid"
                f" JOIN books b ON b.id=c.book_id WHERE chunks_fts MATCH ? AND b.deleted_at IS NULL{where}"
                " GROUP BY c.book_id", [parsed.match, *params],
            ).fetchall()
            per_book = {r["book_id"]: r["n"] for r in counts}
            result.total_passages = sum(per_book.values())
            result.total_books = len(per_book)
            if per_book:
                keyword = _keyword_candidates(conn, parsed.match, where, params, pool)
            if mode == "hybrid" and len(keyword) < pool:
                loose = _loose_match(rare, len(parsed.words))
                if loose:
                    have = {c.chunk_id for c in keyword}
                    extra = [c for c in _keyword_candidates(conn, loose, where, params, pool)
                             if c.chunk_id not in have][: pool - len(keyword)]
                    for c in extra:
                        c.loose = True
                    keyword += extra
    except sqlite3.OperationalError as exc:
        raise QueryError(f"the query could not be run: {exc}") from exc
    if mode in ("semantic", "hybrid"):
        semantic_hits = _semantic_candidates(conn, semantic, parsed.text, where, params, pool, rare)
        result.not_embedded = conn.execute(
            "SELECT count(*) FROM books WHERE embedded=0 AND n_chunks>0 AND deleted_at IS NULL"
        ).fetchone()[0]

    candidates = _fuse(keyword, semantic_hits)
    if not candidates:
        return result
    result.book_ids = list(dict.fromkeys([*per_book, *(c.book_id for c in candidates)]))
    if not result.total_passages:  # no passage holds every word: these are matches by meaning
        result.total_books = len(result.book_ids)

    if not group_by_book:
        result.hits = _to_hits(conn, candidates, limit)[offset:]
        return result

    # Books view: rank books by their best passage, show the best few of each.
    by_book: dict[int, list[_Candidate]] = {}
    for c in candidates:
        by_book.setdefault(c.book_id, []).append(c)
    top = list(by_book.items())[offset:limit]
    info = _book_info(conn, [bid for bid, _ in top])
    for bid, book_candidates in top:
        passages = _to_hits(conn, book_candidates[: snippets_per_book * 2 + 2], snippets_per_book, info)
        first = passages[0]
        result.books.append(BookHit(
            bid, first.title, first.authors, first.format, first.path, first.read_status,
            per_book.get(bid) or len(book_candidates), first.score, passages,
        ))
    return result
