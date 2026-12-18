"""Embedding model on the GPU (FP16), with a CPU fallback. Offline after the first download."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from .config import Config


def _local_snapshot(models_dir: Path, model_name: str) -> bool:
    """True once the weights themselves are on disk (an interrupted download leaves only config files)."""
    snapshots = models_dir / ("models--" + model_name.replace("/", "--")) / "snapshots"
    if not snapshots.is_dir():
        return False
    return any(f.exists() for pattern in ("*/*.safetensors", "*/pytorch_model.bin") for f in snapshots.glob(pattern))


class Embedder:
    def __init__(self, cfg: Config):
        cfg.models_dir.mkdir(parents=True, exist_ok=True)
        # Once the weights are on disk, never touch the network again.
        if _local_snapshot(cfg.models_dir, cfg.embedding_model):
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

        import torch
        from sentence_transformers import SentenceTransformer

        device = cfg.device
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        self.device = device
        self.model_name = cfg.embedding_model
        self._lock = threading.Lock()  # one forward pass at a time (indexing and searching share the model)
        self.batch_size = cfg.embed_batch_size if device == "cuda" else min(cfg.embed_batch_size, 8)
        self.token_budget = cfg.embed_token_budget
        self.model = SentenceTransformer(
            cfg.embedding_model,
            device=device,
            cache_folder=str(cfg.models_dir),
            model_kwargs={"dtype": torch.float16} if device == "cuda" else {},
            processor_kwargs={"padding_side": "left"},
        )
        self.model.max_seq_length = cfg.embed_max_tokens
        self.dim = self.model.get_sentence_embedding_dimension()
        self._query_prompt = "query" if "query" in (self.model.prompts or {}) else None

    def encode_docs(self, texts: list[str]):
        """float16 array (n, dim), L2-normalised, in the order of `texts`.

        Batches are built from texts of equal token length under a token budget:
        padding is what makes naive batching slow (measured 1.7x wasted work), and
        this model runs fastest on small batches.
        """
        import numpy as np
        import torch

        if not texts:
            return np.zeros((0, self.dim), dtype="float16")
        tokenizer = self.model.tokenizer
        lengths = [
            len(ids) for ids in tokenizer(
                texts, truncation=True, max_length=self.model.max_seq_length, add_special_tokens=True
            )["input_ids"]
        ]
        order = sorted(range(len(texts)), key=lengths.__getitem__)
        out = np.empty((len(texts), self.dim), dtype="float16")
        start = 0
        with torch.inference_mode():
            while start < len(order):
                end = start + 1
                # `order` is ascending, so the batch's padded size is count x the last length.
                while (end < len(order) and end - start < self.batch_size
                       and (end - start + 1) * lengths[order[end]] <= self.token_budget):
                    end += 1
                batch = order[start:end]
                features = self.model.tokenize([texts[i] for i in batch])
                features = {k: v.to(self.device) for k, v in features.items() if hasattr(v, "to")}
                with self._lock:  # per batch, so a search never waits long behind indexing
                    vectors = self.model(features)["sentence_embedding"]
                vectors = torch.nn.functional.normalize(vectors.float(), dim=-1)
                out[batch] = vectors.to(torch.float16).cpu().numpy()
                start = end
        return out

    def encode_query(self, query: str):
        with self._lock:
            vector = self.model.encode(
                [query], prompt_name=self._query_prompt, normalize_embeddings=True,
                convert_to_numpy=True, show_progress_bar=False,
            )[0]
        return vector.astype("float32", copy=False)
