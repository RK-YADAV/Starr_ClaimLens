from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from copilot.foundry import AzureOpenAIClient

# Unicode-aware tokenization covering Latin (English) and Devanagari (Hindi).
TOKEN_RE = re.compile(r"[A-Za-z0-9\u0900-\u097F]+")
HEADING_RE = re.compile(
    r"^\s*((?:section|clause|chapter)\s+[\w.-]+(?:\s+.{2,100})?|"
    r"\d+(?:\.\d+){0,4}\s+.{2,100})\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PolicyChunk:
    document: str
    chunk_index: int
    text: str
    section_id: str = ""
    page_number: int | None = None

    @property
    def raw_text(self) -> str:
        return self.text

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["raw_text"] = self.text
        return data


class EmbeddingClient(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]:
        ...


def _tokenize(text: str) -> list[str]:
    return [tok.casefold() for tok in TOKEN_RE.findall(text)]


def _estimated_tokens(text: str) -> int:
    # Conservative word-based estimate; the configured chunks stay far below
    # the embedding endpoint's hard 8,191-token input limit.
    return sum(max(1, math.ceil(len(token) / 3)) for token in text.split())


def chunk_text(
    document: str,
    text: str,
    chunk_size: int = 600,
    overlap: int = 100,
) -> list[PolicyChunk]:
    """Compatibility helper for plain text; size and overlap are character counts."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    chunks: list[PolicyChunk] = []
    step = max(1, chunk_size - overlap)
    for index, start in enumerate(range(0, len(cleaned), step)):
        segment = cleaned[start : start + chunk_size]
        chunks.append(PolicyChunk(document, index, segment))
    return chunks


def chunk_policy_pages(
    document: str,
    pages: list[tuple[int, str]],
    *,
    max_tokens: int = 600,
    min_tokens: int = 300,
) -> list[PolicyChunk]:
    """Chunk extracted policy pages at headings while binding section/page citations."""
    if not 300 <= max_tokens <= 800:
        raise ValueError("max_tokens must be between 300 and 800")
    if not 1 <= min_tokens <= max_tokens:
        raise ValueError("min_tokens must be between 1 and max_tokens")

    sections: list[tuple[str, int, str]] = []
    current_section = ""
    for page_number, page_text in pages:
        for raw_line in page_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            heading = HEADING_RE.match(line)
            if heading:
                current_section = heading.group(1).strip()
            section = current_section or f"page-{page_number}"
            sections.append((section, page_number, line))

    grouped: dict[str, list[tuple[int, str]]] = {}
    section_order: list[str] = []
    for section, page_number, line in sections:
        if section not in grouped:
            grouped[section] = []
            section_order.append(section)
        grouped[section].append((page_number, line))

    chunks: list[PolicyChunk] = []
    for section in section_order:
        pending: list[tuple[int, str]] = []

        def flush() -> None:
            nonlocal pending
            if not pending:
                return
            raw_text = "\n".join(text for _page, text in pending)
            chunks.append(
                PolicyChunk(
                    document=document,
                    chunk_index=len(chunks),
                    text=raw_text,
                    section_id=section,
                    page_number=pending[0][0],
                )
            )
            pending = []

        for page_number, line in grouped[section]:
            fragment: list[str] = []
            for word in line.split():
                candidate = " ".join((*fragment, word))
                existing = "\n".join(text for _page, text in pending)
                if pending and _estimated_tokens(
                    "\n".join(part for part in (existing, candidate) if part)
                ) > max_tokens:
                    if fragment:
                        pending.append((page_number, " ".join(fragment)))
                    flush()
                    fragment = []
                    candidate = word
                if _estimated_tokens(candidate) > max_tokens:
                    if fragment:
                        pending.append((page_number, " ".join(fragment)))
                        fragment = []
                    flush()
                    word_limit = max_tokens * 3
                    for offset in range(0, len(word), word_limit):
                        pending.append((page_number, word[offset : offset + word_limit]))
                        flush()
                else:
                    fragment.append(word)
            if fragment:
                pending.append((page_number, " ".join(fragment)))

        flush()

        # Avoid a very small trailing chunk when combining it stays in budget.
        section_chunks = [chunk for chunk in chunks if chunk.section_id == section]
        if len(section_chunks) > 1:
            tail = section_chunks[-1]
            prior = section_chunks[-2]
            if (
                _estimated_tokens(tail.text) < min_tokens
                and _estimated_tokens(f"{prior.text}\n{tail.text}") <= max_tokens
            ):
                merged = PolicyChunk(
                    document=document,
                    chunk_index=prior.chunk_index,
                    text=f"{prior.text}\n{tail.text}",
                    section_id=section,
                    page_number=prior.page_number,
                )
                chunks[chunks.index(prior)] = merged
                chunks.remove(tail)
                chunks = [
                    PolicyChunk(
                        document=chunk.document,
                        chunk_index=index,
                        text=chunk.text,
                        section_id=chunk.section_id,
                        page_number=chunk.page_number,
                    )
                    for index, chunk in enumerate(chunks)
                ]
    return chunks


def chunk_policy_pdf(
    path: Path,
    *,
    max_tokens: int = 600,
    min_tokens: int = 300,
) -> list[PolicyChunk]:
    """Extract a policy PDF locally and return citation-preserving section chunks."""
    import pypdfium2 as pdfium  # type: ignore[import-not-found]

    pdf = pdfium.PdfDocument(str(path))
    pages: list[tuple[int, str]] = []
    try:
        for index in range(len(pdf)):
            page = pdf[index]
            text_page = page.get_textpage()
            try:
                text = text_page.get_text_range() or ""
            finally:
                close = getattr(text_page, "close", None)
                if close:
                    close()
            pages.append((index + 1, text))
    finally:
        close = getattr(pdf, "close", None)
        if close:
            close()
    return chunk_policy_pages(
        path.name,
        pages,
        max_tokens=max_tokens,
        min_tokens=min_tokens,
    )


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise ValueError("embedding dimensions do not match")
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


class PolicyRetriever:
    """Hybrid TF-IDF and optional Foundry vector retrieval with exact citations."""

    def __init__(
        self,
        chunks: list[PolicyChunk] | None = None,
        embedding_client: EmbeddingClient | None = None,
    ) -> None:
        self.chunks: list[PolicyChunk] = []
        self._vectors: list[Counter[str]] = []
        self._idf: dict[str, float] = {}
        self._embedding_client = embedding_client
        self._chunk_embeddings: list[list[float]] = []
        if self._embedding_client is None:
            foundry = AzureOpenAIClient.from_environment()
            if foundry:
                if foundry.embedding_deployment != "text-embedding-3-small":
                    raise ValueError(
                        "AZURE_OPENAI_EMBEDDING_DEPLOYMENT must be "
                        "text-embedding-3-small"
                    )
                self._embedding_client = foundry
        if chunks:
            self.index(chunks)

    @classmethod
    def from_pdf(
        cls,
        path: Path,
        *,
        embedding_client: EmbeddingClient | None = None,
        max_tokens: int = 600,
    ) -> PolicyRetriever:
        return cls(
            chunk_policy_pdf(path, max_tokens=max_tokens),
            embedding_client=embedding_client,
        )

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
        self._chunk_embeddings = []
        if self._embedding_client is not None and self.chunks:
            self._chunk_embeddings = [
                vector
                for start in range(0, len(self.chunks), 32)
                for vector in self._embedding_client.embed(
                    [chunk.text for chunk in self.chunks[start : start + 32]]
                )
            ]
            if len(self._chunk_embeddings) != len(self.chunks):
                raise ValueError("embedding client returned an incomplete index")

    def search(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        if not self.chunks or not query.strip() or top_k <= 0:
            return []
        q_vec = Counter(_tokenize(query))
        if not q_vec:
            return []

        def tfidf_score(doc_vec: Counter[str]) -> float:
            common = set(q_vec) & set(doc_vec)
            if not common:
                return 0.0
            numerator = sum(
                q_vec[term] * doc_vec[term] * (self._idf.get(term, 1.0) ** 2)
                for term in common
            )
            q_norm = math.sqrt(
                sum(
                    (count * self._idf.get(term, 1.0)) ** 2
                    for term, count in q_vec.items()
                )
            )
            d_norm = math.sqrt(
                sum(
                    (count * self._idf.get(term, 1.0)) ** 2
                    for term, count in doc_vec.items()
                )
            )
            return numerator / (q_norm * d_norm) if q_norm and d_norm else 0.0

        tfidf_scores = [tfidf_score(vector) for vector in self._vectors]
        semantic_scores: list[float] = [0.0] * len(self.chunks)
        if self._embedding_client is not None and self._chunk_embeddings:
            query_embedding = self._embedding_client.embed([query])
            if len(query_embedding) != 1:
                raise ValueError("embedding client returned an incomplete query vector")
            semantic_scores = [
                max(0.0, _cosine_similarity(query_embedding[0], vector))
                for vector in self._chunk_embeddings
            ]

        ranked = []
        for index, chunk in enumerate(self.chunks):
            if self._chunk_embeddings:
                score = 0.5 * tfidf_scores[index] + 0.5 * semantic_scores[index]
            else:
                score = tfidf_scores[index]
            if score > 0.0:
                ranked.append((score, chunk))
        ranked.sort(key=lambda pair: (-pair[0], pair[1].chunk_index))
        return [
            {
                "document": chunk.document,
                "chunk_index": chunk.chunk_index,
                "section_id": chunk.section_id,
                "page_number": chunk.page_number,
                "raw_text": chunk.text,
                "score": round(score, 4),
                "text": chunk.text,
            }
            for score, chunk in ranked[:top_k]
        ]
