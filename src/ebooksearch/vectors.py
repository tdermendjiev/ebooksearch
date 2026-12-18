"""Vector store (LanceDB, embedded, on disk). Rebuildable from library.db at any time."""

from __future__ import annotations

import shutil
import sqlite3
import time
from typing import Callable

from .config import Config

TABLE = "chunks"
ANN_MIN_ROWS = 200_000  # below this an exact scan is fast enough and needs no index


class VectorStore:
    def __init__(self, cfg: Config, conn: sqlite3.Connection, model_name: str, dim: int):
        import lancedb
        import pyarrow as pa

        self.conn = conn
        self.dim = dim
        # The model and its dimension are stored with the index; a different
        # model means re-embedding (never re-parsing).
        stored = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('embedding_model', 'embedding_dim')"))
        if stored and (stored.get("embedding_model"), stored.get("embedding_dim")) != (model_name, str(dim)):
            shutil.rmtree(cfg.vectors_dir, ignore_errors=True)
            conn.execute("UPDATE books SET embedded=0")
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('embedding_model', ?)", (model_name,))
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('embedding_dim', ?)", (str(dim),))
        conn.commit()

        cfg.vectors_dir.mkdir(parents=True, exist_ok=True)
        self.db = lancedb.connect(str(cfg.vectors_dir))
        self.schema = pa.schema([
            pa.field("chunk_id", pa.int64()),
            pa.field("book_id", pa.int64()),
            pa.field("vector", pa.list_(pa.float16(), dim)),
        ])
        try:
            self.table = self.db.open_table(TABLE)
        except Exception:
            self.table = self.db.create_table(TABLE, schema=self.schema)
            conn.execute("UPDATE books SET embedded=0")  # the store was wiped: everything is pending
            conn.commit()

    def count(self) -> int:
        return self.table.count_rows()

    def delete_books(self, book_ids: list[int]) -> None:
        for i in range(0, len(book_ids), 500):
            ids = ",".join(str(int(b)) for b in book_ids[i:i + 500])
            self.table.delete(f"book_id IN ({ids})")

    def add(self, chunk_ids: list[int], book_ids: list[int], vectors) -> None:
        import pyarrow as pa

        flat = pa.array(vectors.reshape(-1), type=pa.float16())
        batch = pa.table(
            [pa.array(chunk_ids, pa.int64()), pa.array(book_ids, pa.int64()),
             pa.FixedSizeListArray.from_arrays(flat, self.dim)],
            schema=self.schema,
        )
        self.table.add(batch)

    def optimize(self) -> None:
        """Compact fragments; build or refresh the ANN index once the table is large."""
        from datetime import timedelta

        try:
            # Compaction rewrites the data files; drop the superseded copies right away
            # (LanceDB keeps old versions for a week by default, doubling the size on disk).
            self.table.optimize(cleanup_older_than=timedelta(seconds=0), delete_unverified=True)
        except Exception:
            try:
                self.table.optimize()
            except Exception:
                pass
        rows = self.count()
        if rows < ANN_MIN_ROWS:
            return
        has_index = any("vector" in (getattr(i, "columns", None) or []) for i in self.table.list_indices())
        if not has_index:
            self.table.create_index(
                metric="cosine", index_type="IVF_PQ", vector_column_name="vector",
                num_partitions=max(64, int(rows ** 0.5)), num_sub_vectors=self.dim // 8,
            )

    def search(self, vector, k: int, book_ids: list[int] | None = None) -> list[tuple[int, float]]:
        """[(chunk_id, cosine similarity)], best first."""
        if self.count() == 0:
            return []
        query = self.table.search(vector, vector_column_name="vector").metric("cosine").limit(k)
        if book_ids is not None:
            if not book_ids:
                return []
            query = query.where(f"book_id IN ({','.join(str(int(b)) for b in book_ids)})", prefilter=True)
        try:
            query = query.nprobes(32).refine_factor(4)
        except Exception:
            pass
        rows = query.select(["chunk_id", "_distance"]).to_arrow()
        return [
            (cid, 1.0 - dist)
            for cid, dist in zip(rows["chunk_id"].to_pylist(), rows["_distance"].to_pylist())
        ]


    def vectors(self, where: str):
        """float32 array of the stored vectors matching a filter, e.g. "book_id = 7"."""
        import numpy as np

        column = self.table.search().where(where).select(["vector"]).limit(200_000).to_arrow()["vector"]
        if len(column) == 0:
            return np.zeros((0, self.dim), dtype="float32")
        flat = column.combine_chunks().flatten().to_numpy(zero_copy_only=False)
        return flat.reshape(-1, self.dim).astype("float32")


class EmbedStats:
    def __init__(self, total_books: int, total_chunks: int):
        self.total_books, self.total_chunks = total_books, total_chunks
        self.books = self.chunks = 0
        self.seconds = 0.0
        self.interrupted = False


def embed_pending(
    conn: sqlite3.Connection,
    store: VectorStore,
    embedder,
    progress: Callable[[EmbedStats], None] | None = None,
    group_chunks: int = 4096,
    should_stop: Callable[[], bool] | None = None,
) -> EmbedStats:
    """Embed every book whose chunks are not in the vector store yet. Resumable."""
    # Vectors of books that were removed from the library.
    gone = [r[0] for r in conn.execute("SELECT id FROM books WHERE embedded=1 AND (deleted_at IS NOT NULL OR n_chunks=0)")]
    if gone:
        store.delete_books(gone)
        conn.executemany("UPDATE books SET embedded=0 WHERE id=?", [(b,) for b in gone])
        conn.commit()

    pending = conn.execute(
        "SELECT id, n_chunks FROM books WHERE embedded=0 AND n_chunks>0 AND deleted_at IS NULL ORDER BY id"
    ).fetchall()
    stats = EmbedStats(len(pending), sum(r["n_chunks"] for r in pending))
    if not pending:
        return stats
    started = time.monotonic()

    def flush(book_ids: list[int]) -> None:
        marks = ",".join("?" * len(book_ids))
        rows = conn.execute(
            f"SELECT id, book_id, text FROM chunks WHERE book_id IN ({marks})", book_ids
        ).fetchall()
        # Similar lengths per batch = little padding = much faster.
        rows.sort(key=lambda r: len(r["text"]))
        vectors = embedder.encode_docs([r["text"] for r in rows])
        store.delete_books(book_ids)  # leftovers of an interrupted or outdated run
        store.add([r["id"] for r in rows], [r["book_id"] for r in rows], vectors)
        conn.executemany("UPDATE books SET embedded=1 WHERE id=?", [(b,) for b in book_ids])
        conn.commit()
        stats.books += len(book_ids)
        stats.chunks += len(rows)
        stats.seconds = time.monotonic() - started
        if progress:
            progress(stats)

    try:
        group, size = [], 0
        for row in pending:
            if should_stop and should_stop():
                raise KeyboardInterrupt
            group.append(row["id"])
            size += row["n_chunks"]
            if size >= group_chunks:
                flush(group)
                group, size = [], 0
        if group:
            flush(group)
    except KeyboardInterrupt:
        stats.interrupted = True
    stats.seconds = time.monotonic() - started
    store.optimize()
    return stats


class Semantic:
    """The embedding model plus the vector store: everything semantic search needs."""

    def __init__(self, cfg: Config, conn: sqlite3.Connection):
        from .embedder import Embedder

        self.embedder = Embedder(cfg)
        self.store = VectorStore(cfg, conn, self.embedder.model_name, self.embedder.dim)

    def query(self, text: str, k: int, book_ids: list[int] | None = None) -> list[tuple[int, float]]:
        return self.store.search(self.embedder.encode_query(text), k, book_ids)

    def like_chunk(self, chunk_id: int, k: int) -> list[tuple[int, float]]:
        """Passages closest in meaning to a given passage (itself excluded)."""
        vectors = self.store.vectors(f"chunk_id = {int(chunk_id)}")
        if len(vectors) == 0:
            return []
        return [(cid, sim) for cid, sim in self.store.search(vectors[0], k + 1) if cid != chunk_id][:k]

    def like_book(self, book_id: int, k: int) -> list[tuple[int, float]]:
        """Passages of other books closest to this book's mean vector."""
        import numpy as np

        vectors = self.store.vectors(f"book_id = {int(book_id)}")
        if len(vectors) == 0:
            return []
        mean = vectors.mean(axis=0)
        mean /= np.linalg.norm(mean) or 1.0
        return self.store.search(mean, k)


def has_vectors(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM books WHERE embedded=1 LIMIT 1").fetchone() is not None
