"""Long-term memory facade.

SQLite is authoritative. ChromaDB is an optional semantic index used only when
explicitly enabled. Scopes:
  * scope="" (Python ``None``) = user-level facts, visible across cases.
  * scope=<case_id>            = case facts, visible only for that case.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .config import Settings
from .db import Database
from .schemas import FactCandidate, MemoryFact
from .observability import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from .semantic import ChromaSemanticMemory

logger = get_logger(__name__)


class MemoryService:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self.semantic: "ChromaSemanticMemory | None" = None
        if settings.enable_chroma:
            from .semantic import ChromaSemanticMemory

            self.semantic = ChromaSemanticMemory(
                path=str(settings.chroma_dir),
                collection_name=settings.chroma_collection,
                ollama_base_url=settings.ollama_base_url,
            )

    def remember(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str = "general",
        source_task_id: str | None = None,
    ) -> MemoryFact:
        fact = self.db.remember(
            user_id,
            key,
            value,
            case_id=case_id,
            category=category,
            source_task_id=source_task_id,
        )
        if self.semantic:
            self.semantic.upsert(
                fact_id=fact.fact_id,
                user_id=user_id,
                case_id=case_id,
                key=key,
                value=value,
            )
        return fact

    def remember_candidate(
        self,
        user_id: str,
        candidate: FactCandidate,
        *,
        case_id: str | None,
        source_task_id: str,
    ) -> MemoryFact:
        scope_case = case_id if candidate.scope == "case" else None
        return self.remember(
            user_id,
            candidate.key,
            candidate.value,
            case_id=scope_case,
            category=candidate.category,
            source_task_id=source_task_id,
        )

    def recall(
        self,
        user_id: str,
        *,
        query: str | None = None,
        case_id: str | None = None,
        include_global: bool = True,
        all_scopes: bool = False,
        limit: int = 30,
    ) -> list[MemoryFact]:
        facts = self.db.recall(
            user_id,
            query=query,
            case_id=case_id,
            include_global=include_global,
            all_scopes=all_scopes,
            limit=limit,
        )
        if query and self.semantic:
            try:
                semantic_ids = self.semantic.search(
                    user_id=user_id, query=query, case_id=case_id, limit=5
                )
            except Exception as exc:  # noqa: BLE001
                # Semantic search is an optional accelerator; the keyword result
                # remains valid. Log instead of silently claiming success.
                logger.warning(
                    "Semantic memory search failed: %s", exc,
                    extra={"event": "semantic_memory_error"},
                )
                semantic_ids = []
            if semantic_ids:
                seen = {fact.fact_id for fact in facts}
                extras = [
                    fact
                    for fact in self.db.recall(user_id, all_scopes=True, limit=200)
                    if fact.fact_id in semantic_ids and fact.fact_id not in seen
                ]
                facts = extras + facts
        return facts

    def update_memory(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str | None = None,
    ) -> MemoryFact | None:
        fact = self.db.update_memory(user_id, key, value, case_id=case_id, category=category)
        if fact and self.semantic:
            self.semantic.upsert(
                fact_id=fact.fact_id,
                user_id=user_id,
                case_id=fact.case_id,
                key=fact.key,
                value=fact.value,
            )
        return fact

    def clear_or_delete_case_memory(self, user_id: str, case_id: str | None = None) -> int:
        removed = self.db.clear_memory(user_id, case_id)
        if self.semantic:
            self.semantic.delete_user(user_id, case_id)
        return removed
