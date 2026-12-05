"""Hybrid retrieval: BM25 (exact words) + dense embeddings (meaning), fused with Reciprocal Rank Fusion.

Why both: BM25 finds "markup" and "3.5%" exactly but misses paraphrases; embeddings match
"shop I have never been to" to dispute policy but can blur numbers and product names.
RRF combines the two rankings without having to calibrate their very different score scales.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from .schemas import Chunk

STOPWORDS = set(
    "a an the and or of to in on for is are was were be been i my me you your we our it this that "
    "with at by from as can could would should do does did have has had if what why how when which "
    "will any all there their they them not no so up about please".split()
)


def tokenize(text: str) -> list[str]:
    """Lower-case word tokens, stopwords removed, plural 's' stripped (fees -> fee)."""
    out = []
    for tok in re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text.lower()):
        if tok in STOPWORDS:
            continue
        if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
            tok = tok[:-1]
        out.append(tok)
    return out


class BM25:
    """Okapi BM25, written out so every line can be explained.

    score(q, d) = sum over query terms t of
        idf(t) * tf(t,d) * (k1 + 1) / (tf(t,d) + k1 * (1 - b + b * len(d) / avg_len))
    """

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.avg_len = sum(self.lens) / max(len(docs), 1)
        n = len(docs)
        df = Counter(t for d in docs for t in set(d))
        # +1 inside the log keeps idf positive even for very common terms
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> np.ndarray:
        out = np.zeros(len(self.tfs))
        for i, tf in enumerate(self.tfs):
            norm = self.k1 * (1 - self.b + self.b * self.lens[i] / self.avg_len)
            for t in query:
                if t in tf:
                    out[i] += self.idf[t] * tf[t] * (self.k1 + 1) / (tf[t] + norm)
        return out


class Embedder(Protocol):
    name: str
    def embed_documents(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


class FastEmbedEmbedder:
    """Local BGE-small (384-d) through fastembed/ONNX: no API calls, deterministic, cached on disk."""

    def __init__(self, cache_dir: Path, model: str = "BAAI/bge-small-en-v1.5"):
        from fastembed import TextEmbedding
        self.name = model
        self._model = TextEmbedding(model, cache_dir=str(cache_dir / "fastembed"))

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.array(list(self._model.embed(texts)), dtype=np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        # query_embed adds BGE's "Represent this sentence for searching relevant passages:" prefix
        return np.array(list(self._model.query_embed([text]))[0], dtype=np.float32)


class HashingEmbedder:
    """No-download fallback (CI, offline): hashed word + character-trigram counts.
    Not semantic; it only keeps the pipeline shape intact when no model is available."""

    name = "hashing-512"

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(512, dtype=np.float32)
        toks = tokenize(text)
        grams = toks + [t[i:i + 3] for t in toks for i in range(max(len(t) - 2, 1))]
        for g in grams:
            v[int(hashlib.md5(g.encode()).hexdigest(), 16) % 512] += 1.0
        n = np.linalg.norm(v)
        return v / n if n else v

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.stack([self._vec(t) for t in texts])

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


def make_embedder(kind: str, cache_dir: Path) -> Embedder:
    if kind == "fastembed":
        try:
            return FastEmbedEmbedder(cache_dir)
        except Exception as exc:  # missing package or no network for the first download
            print(f"[retrieval] fastembed unavailable ({type(exc).__name__}); using hashing embedder")
    return HashingEmbedder()


@dataclass
class Hit:
    chunk: Chunk
    rrf: float
    bm25_rank: int | None
    dense_rank: int | None
    dense_score: float


def chunk_search_text(c: Chunk) -> str:
    return f"{c.title}. {c.section}. {c.text}"


class HybridRetriever:
    RRF_K = 60  # standard constant from the RRF paper; dampens the gap between rank 1 and rank 2

    def __init__(self, chunks: list[Chunk], embedder: Embedder, cache_dir: Path | None = None,
                 cache_size: int = 256):
        self.chunks = chunks  # only citable chunks are ever indexed
        texts = [chunk_search_text(c) for c in chunks]
        self.bm25 = BM25([tokenize(t) for t in texts])
        self.embedder = embedder
        self.doc_vectors = self._load_or_embed(texts, cache_dir)
        self._cache: OrderedDict[tuple[str, int], list[Hit]] = OrderedDict()
        self._cache_size = cache_size

    def _load_or_embed(self, texts: list[str], cache_dir: Path | None) -> np.ndarray:
        """Corpus vectors are computed once and cached on disk, keyed by model + corpus content."""
        key = hashlib.sha256((self.embedder.name + "\x00".join(texts)).encode()).hexdigest()[:16]
        path = cache_dir / f"vectors-{key}.npy" if cache_dir else None
        if path and path.exists():
            return np.load(path)
        vecs = self.embedder.embed_documents(texts)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            np.save(path, vecs)
        return vecs

    def search(self, query: str, k: int = 6) -> list[Hit]:
        cache_key = (" ".join(query.lower().split()), k)
        if cache_key in self._cache:  # LRU: repeated questions skip both retrievers
            self._cache.move_to_end(cache_key)
            return self._cache[cache_key]

        bm25_scores = self.bm25.scores(tokenize(query))
        dense_scores = self.doc_vectors @ self.embedder.embed_query(query)  # cosine (vectors are unit length)

        bm25_order = [i for i in np.argsort(-bm25_scores) if bm25_scores[i] > 0]
        dense_order = list(np.argsort(-dense_scores))
        bm25_rank = {i: r for r, i in enumerate(bm25_order, start=1)}
        dense_rank = {i: r for r, i in enumerate(dense_order, start=1)}

        fused = {}
        for i in range(len(self.chunks)):
            s = 0.0
            if i in bm25_rank:
                s += 1.0 / (self.RRF_K + bm25_rank[i])
            s += 1.0 / (self.RRF_K + dense_rank[i])
            fused[i] = s
        top = sorted(fused, key=fused.get, reverse=True)[:k]
        hits = [Hit(self.chunks[i], fused[i], bm25_rank.get(i), dense_rank[i], float(dense_scores[i]))
                for i in top]

        self._cache[cache_key] = hits
        if len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return hits
