"""Long-term memory facade.

SQLite is authoritative. ChromaDB is an optional semantic index used only when
explicitly enabled. Scopes:
  * scope="" (Python ``None``) = user-level facts, visible across cases.
  * scope=<case_id>            = case facts, visible only for that case.

Semantic search is an accelerator, never a dependency: a Chroma/Ollama error
must not fail a task or lose a fact that SQLite already accepted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .config import Settings
from .db import Database
from .observability import get_logger
from .schemas import FactCandidate, MemoryFact
from .utils import iso_after_days, utcnow_iso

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

    def _expiry(self) -> str | None:
        if self.settings.memory_ttl_days <= 0:
            return None
        return iso_after_days(utcnow_iso(), self.settings.memory_ttl_days)

    def _semantic_upsert(self, fact: MemoryFact) -> None:
        if not self.semantic:
            return
        try:
            self.semantic.upsert(
                fact_id=fact.fact_id,
                user_id=fact.user_id,
                case_id=fact.case_id,
                key=fact.key,
                value=fact.value,
            )
        except Exception as exc:  # noqa: BLE001 - optional index must not break writes
            logger.warning(
                "Semantic memory upsert failed: %s", exc,
                extra={"event": "semantic_memory_error"},
            )

    def remember(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str = "general",
        confidence: float = 1.0,
        source_task_id: str | None = None,
    ) -> MemoryFact:
        fact = self.db.remember(
            user_id,
            key,
            value,
            case_id=case_id,
            category=category,
            confidence=confidence,
            source_task_id=source_task_id,
            expires_at=self._expiry(),
            max_facts=self.settings.memory_max_facts_per_user,
        )
        self._semantic_upsert(fact)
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
            confidence=candidate.confidence,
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
                    user_id=user_id, query=query, case_id=case_id, limit=8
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
                # Query only the ids we actually matched, rather than a capped
                # 200-row user scan that can silently miss older facts.
                extras = [
                    fact
                    for fact in self.db.get_facts_by_ids(user_id, semantic_ids)
                    if fact.fact_id not in seen
                ]
                facts = (extras + facts)[: max(limit, len(extras) + len(facts))]
        return facts

    def update_memory(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
    ) -> MemoryFact | None:
        fact = self.db.update_memory(
            user_id,
            key,
            value,
            case_id=case_id,
            category=category,
            confidence=confidence,
            expires_at=self._expiry(),
        )
        if fact:
            self._semantic_upsert(fact)
        return fact

    def clear_or_delete_case_memory(self, user_id: str, case_id: str | None = None) -> int:
        removed = self.db.clear_memory(user_id, case_id)
        if self.semantic:
            try:
                self.semantic.delete_user(user_id, case_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Semantic memory delete failed: %s", exc,
                    extra={"event": "semantic_memory_error"},
                )
        return removed

    def history(self, user_id: str, key: str | None = None) -> list[dict[str, Any]]:
        return self.db.memory_history(user_id, key=key)

    def stats(self, user_id: str) -> dict[str, Any]:
        return {
            "user_id": user_id,
            "facts": self.db.memory_count(user_id),
            "max_facts": self.settings.memory_max_facts_per_user,
            "ttl_days": self.settings.memory_ttl_days,
            "semantic_enabled": self.semantic is not None,
        }
