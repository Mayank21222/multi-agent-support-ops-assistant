"""Optional semantic long-term memory backed by ChromaDB + Ollama embeddings.

Disabled by default. The SQLite memory remains the source of truth; Chroma is
an optional semantic index. If it is enabled but unavailable, startup fails
loudly rather than silently degrading.
"""

from __future__ import annotations

from typing import Any

import httpx

from .observability import get_logger

logger = get_logger(__name__)


class OllamaEmbeddingFunction:
    def __init__(self, base_url: str, model: str = "nomic-embed-text"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._client = httpx.Client(timeout=30)

    def __call__(self, input: list[str]) -> list[list[float]]:  # noqa: A002
        vectors = []
        for text in input:
            response = self._client.post(
                f"{self.base_url}/api/embeddings",
                json={"model": self.model, "prompt": text},
            )
            response.raise_for_status()
            vectors.append(response.json()["embedding"])
        return vectors


class ChromaSemanticMemory:
    def __init__(self, path: str, collection_name: str, ollama_base_url: str):
        try:
            import chromadb
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "ENABLE_CHROMA=true but chromadb is not installed. "
                'Run: pip install -e ".[memory]"'
            ) from exc
        try:
            self.client = chromadb.PersistentClient(path=path)
            self.collection = self.client.get_or_create_collection(
                name=collection_name,
                embedding_function=OllamaEmbeddingFunction(ollama_base_url),
                metadata={"hnsw:space": "cosine"},
            )
        except Exception as exc:  # pragma: no cover - requires optional stack
            raise RuntimeError(f"Could not initialise ChromaDB semantic memory: {exc}") from exc

    def upsert(
        self, *, fact_id: int, user_id: str, case_id: str | None, key: str, value: str
    ) -> None:
        self.collection.upsert(
            ids=[f"fact_{fact_id}"],
            documents=[f"{key}: {value}"],
            metadatas=[{"fact_id": fact_id, "user_id": user_id, "scope": case_id or ""}],
        )

    def search(
        self, *, user_id: str, query: str, case_id: str | None, limit: int = 5
    ) -> list[int]:
        where: dict[str, Any]
        if case_id:
            where = {
                "$and": [
                    {"user_id": user_id},
                    {"scope": {"$in": [case_id, ""]}},
                ]
            }
        else:
            where = {"$and": [{"user_id": user_id}, {"scope": ""}]}
        result = self.collection.query(query_texts=[query], n_results=limit, where=where)
        ids = result.get("ids", [[]])[0]
        fact_ids = []
        for item in ids:
            try:
                fact_ids.append(int(str(item).removeprefix("fact_")))
            except ValueError:
                continue
        return fact_ids

    def delete_user(self, user_id: str, case_id: str | None = None) -> None:
        if case_id is None:
            where: dict[str, Any] = {"user_id": user_id}
        else:
            where = {"$and": [{"user_id": user_id}, {"scope": case_id}]}
        self.collection.delete(where=where)
