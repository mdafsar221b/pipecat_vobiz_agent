"""Speculative RAG prefetcher tied strictly to partial/final transcripts inside one call."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass

from app.config import Settings
from app.knowledge.models import KnowledgeQueryResponse
from app.knowledge.service import KnowledgeBaseService


def _infer_filter_hints(text: str, default_project: str | None = None) -> tuple[str | None, str | None]:
    low = (text or "").lower()
    proj = default_project
    if "thota" in low or "bangla" in low:
        proj = "Thota Bangla"
    elif "ameya" in low:
        proj = "Ameya"
    elif "vibhava" in low or "విభవ" in low or "विभवा" in low:
        proj = "Vibhava"

    cat: str | None = None
    if any(k in low for k in ("price", "cost", "rate", "budget", "entha", "రేటు", "ధర", "कीमत")):
        cat = "pricing"
    elif any(k in low for k in ("loan", "emi", "icici", "rera", "muda", "approval", "cibil", "లోన్")):
        cat = "approvals"
    elif any(k in low for k in ("park", "clubhouse", "resort", "amenit", "road", "water", "sandalwood")):
        cat = "amenities"
    elif any(k in low for k in ("construction", "sft", "slab", "pankullu", "bangla")):
        cat = "construction"
    return proj, cat


def _meaningful_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9\u0900-\u097F\u0C00-\u0C7F]{3,}", (text or "").lower())
        if tok not in {"kya", "hai", "andi", "naku", "details", "cheppandi", "batao", "about", "what", "tell"}
    }


@dataclass
class _PrefetchEntry:
    query_text: str
    tokens: set[str]
    project_name: str | None
    category: str | None
    kb_version: int
    result: KnowledgeQueryResponse
    completed_at: float


class SpeculativeRAGPrefetcher:
    """Asynchronously prefetches static knowledge on STT partial transcripts and validates on final."""

    def __init__(
        self,
        settings: Settings,
        knowledge_service: KnowledgeBaseService,
        *,
        ttl_seconds: float = 45.0,
    ) -> None:
        self._settings = settings
        self._kb = knowledge_service
        self._ttl_seconds = ttl_seconds
        self._inflight_task: asyncio.Task[KnowledgeQueryResponse] | None = None
        self._latest_partial_text: str = ""
        self._last_prefetch: _PrefetchEntry | None = None
        self._static_cache: dict[tuple[str, str | None, str | None, int], tuple[float, KnowledgeQueryResponse]] = {}

    def invalidate_cache(self) -> None:
        self._static_cache.clear()
        self._last_prefetch = None

    def _run_filtered_query(
        self, query_text: str, project_name: str | None, category: str | None
    ) -> KnowledgeQueryResponse:
        kb_ver = self._kb.index_version
        norm_q = " ".join(_meaningful_tokens(query_text))
        cache_key = (norm_q, project_name, category, kb_ver)

        if self._settings.RAG_CACHE_ENABLED and norm_q:
            cached = self._static_cache.get(cache_key)
            if cached is not None:
                ts, cached_res = cached
                if (time.monotonic() - ts) <= self._ttl_seconds:
                    return cached_res

        min_score = self._settings.RAG_MIN_RELEVANCE_SCORE
        top_k = self._settings.resolved_rag_top_k()
        res = self._kb.query(
            query_text,
            project_name=project_name,
            category=category,
            top_k=top_k,
            use_semantic=False,
        )
        # If category filter was overly narrow and returned empty, retry with project-only filter
        if not res.hits and category is not None:
            res = self._kb.query(
                query_text,
                project_name=project_name,
                category=None,
                top_k=top_k,
                use_semantic=False,
            )

        res.hits = [h for h in res.hits if h.score >= min_score][:top_k]
        if self._settings.RAG_CACHE_ENABLED and norm_q:
            if len(self._static_cache) > 128:
                self._static_cache.clear()
            self._static_cache[cache_key] = (time.monotonic(), res)
        return res

    def on_partial_transcript(
        self,
        partial_text: str,
        *,
        preferred_project: str | None = None,
    ) -> None:
        """Schedule speculative async RAG retrieval on STT interim/partial text, cancelling stale tasks."""
        if not self._settings.RAG_SPECULATIVE_PREFETCH:
            return
        cleaned = (partial_text or "").strip()
        if len(cleaned) < 6 or cleaned == self._latest_partial_text:
            return
        self._latest_partial_text = cleaned

        if self._inflight_task is not None and not self._inflight_task.done():
            self._inflight_task.cancel()

        proj, cat = _infer_filter_hints(cleaned, preferred_project)
        tokens = _meaningful_tokens(cleaned)

        async def _prefetch() -> KnowledgeQueryResponse:
            res = await asyncio.to_thread(self._run_filtered_query, cleaned, proj, cat)
            self._last_prefetch = _PrefetchEntry(
                query_text=cleaned,
                tokens=tokens,
                project_name=proj,
                category=cat,
                kb_version=self._kb.index_version,
                result=res,
                completed_at=time.monotonic(),
            )
            return res

        self._inflight_task = asyncio.create_task(_prefetch())

    async def resolve_for_final(
        self,
        final_text: str,
        *,
        preferred_project: str | None = None,
    ) -> tuple[KnowledgeQueryResponse, bool, bool]:
        """Validate final transcript and return (response, cache_hit, speculative_hit)."""
        cleaned = (final_text or "").strip()
        if not cleaned:
            return KnowledgeQueryResponse(ok=True, query="", hits=[]), False, False

        # Await brief in-flight prefetch if matching
        if self._inflight_task is not None and not self._inflight_task.done():
            try:
                await asyncio.wait_for(self._inflight_task, timeout=0.05)
            except asyncio.TimeoutError:
                self._inflight_task.cancel()
            except asyncio.CancelledError:
                pass

        proj, cat = _infer_filter_hints(cleaned, preferred_project)
        final_tokens = _meaningful_tokens(cleaned)

        # Reuse prefetched result ONLY if index version matches, TTL valid, and tokens/project align
        pref = self._last_prefetch
        if (
            pref is not None
            and pref.kb_version == self._kb.index_version
            and (time.monotonic() - pref.completed_at) <= 10.0
            and pref.project_name == proj
        ):
            overlap = len(pref.tokens & final_tokens)
            if pref.tokens and overlap >= max(1, min(len(pref.tokens), len(final_tokens)) // 2):
                self._last_prefetch = None
                return pref.result, True, True

        # Cancel any lingering task and run fresh fast filtered lookup
        if self._inflight_task is not None and not self._inflight_task.done():
            self._inflight_task.cancel()
        self._last_prefetch = None

        kb_ver = self._kb.index_version
        norm_q = " ".join(final_tokens)
        cache_key = (norm_q, proj, cat, kb_ver)
        was_cached = self._settings.RAG_CACHE_ENABLED and cache_key in self._static_cache

        res = self._run_filtered_query(cleaned, proj, cat)
        return res, was_cached, False

    def format_context(self, res: KnowledgeQueryResponse) -> str:
        """Render small relevant RAG context window preserving citation metadata."""
        if not res.hits:
            return ""
        lines = [
            "[RETRIEVED KNOWLEDGE BASE — STATIC SPECS ONLY; LIVE CRM REQUIRED FOR AVAILABILITY/PRICE]"
        ]
        for hit in res.hits:
            pg = f" p.{hit.page_number}" if hit.page_number else ""
            lines.append(
                f"- [{hit.document_name} v{hit.document_version}{pg} | {hit.project_name}/{hit.category}]: {hit.text[:400]}"
            )
        if res.has_conflict and res.conflict_note:
            lines.append(f"- CONFLICT WARNING: {res.conflict_note}")
        return "\n".join(lines)

    async def close(self) -> None:
        if self._inflight_task is not None and not self._inflight_task.done():
            self._inflight_task.cancel()
            await asyncio.gather(self._inflight_task, return_exceptions=True)
            self._inflight_task = None
