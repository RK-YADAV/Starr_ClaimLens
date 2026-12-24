from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any

# Unicode-aware tokenization covering Latin (English) and Devanagari (Hindi).
TOKEN_RE = re.compile(r"[A-Za-z0-9\u0900-\u097F]+")


@dataclass(frozen=True)
class PolicyChunk:
    document: str
    chunk_index: int
    text: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _tokenize(text: str) -> list[str]:
    return [tok.casefold() for tok in TOKEN_RE.findall(text)]


def chunk_text(
    document: str,
    text: str,
    chunk_size: int = 600,
    overlap: int = 100,
) -> list[PolicyChunk]:
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    chunks: list[PolicyChunk] = []
    start = 0
    idx = 0
    step = max(1, chunk_size - overlap)
    while start < len(cleaned):
        segment = cleaned[start : start + chunk_size]
        chunks.append(PolicyChunk(document=document, chunk_index=idx, text=segment))
        idx += 1
        start += step
    return chunks


class PolicyRetriever:
    """Offline TF-IDF cosine-similarity retriever for English & Hindi policy clauses."""

    def __init__(self, chunks: list[PolicyChunk] | None = None) -> None:
        self.chunks: list[PolicyChunk] = []
        self._vectors: list[Counter[str]] = []
        self._idf: dict[str, float] = {}
        if chunks:
            self.index(chunks)

    def index(self, chunks: list[PolicyChunk]) -> None:
        self.chunks = list(chunks)
        token_lists = [_tokenize(chunk.text) for chunk in self.chunks]
        self._vectors = [Counter(tokens) for tokens in token_lists]
        doc_count = len(self.chunks)
        df: Counter[str] = Counter()
        for vec in self._vectors:
            for term in vec:
                df[term] += 1
        self._idf = {
            term: math.log((1 + doc_count) / (1 + count)) + 1.0
            for term, count in df.items()
        }

    def search(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        if not self.chunks or not query.strip():
            return []
        q_vec = Counter(_tokenize(query))
        if not q_vec:
            return []

        def _score(doc_vec: Counter[str]) -> float:
            common = set(q_vec) & set(doc_vec)
            if not common:
                return 0.0
            num = sum(q_vec[t] * doc_vec[t] * (self._idf.get(t, 1.0) ** 2) for t in common)
            q_norm = math.sqrt(sum((v * self._idf.get(t, 1.0)) ** 2 for t, v in q_vec.items()))
            d_norm = math.sqrt(sum((v * self._idf.get(t, 1.0)) ** 2 for t, v in doc_vec.items()))
            if q_norm == 0.0 or d_norm == 0.0:
                return 0.0
            return num / (q_norm * d_norm)

        ranked = sorted(
            (
                (score, chunk)
                for chunk, vec in zip(self.chunks, self._vectors)
                if (score := _score(vec)) > 0.0
            ),
            key=lambda pair: pair[0],
            reverse=True,
        )
        return [
            {
                "document": chunk.document,
                "chunk_index": chunk.chunk_index,
                "score": round(score, 4),
                "text": chunk.text,
            }
            for score, chunk in ranked[:top_k]
        ]
