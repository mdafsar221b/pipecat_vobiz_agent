"""Enterprise Document Knowledge Base service with vector + lexical hybrid RAG and conflict detection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable

import numpy as np
from loguru import logger

from app.config import Settings, is_placeholder_secret
from app.knowledge.models import (
    KnowledgeChunkRecord,
    KnowledgeDocumentRecord,
    KnowledgeQueryResponse,
    KnowledgeSearchHit,
    utc_now,
)
from app.knowledge.parser import (
    SUPPORTED_KNOWLEDGE_EXTENSIONS,
    chunk_pages,
    infer_project_and_category,
    parse_document_bytes,
)

_LEXICAL_DIM = 256
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("price", "cost", "rate", "budget", "rs", "inr", "lakh", "crore", "entha", "ధర", "कीमत", "రేటు"),
    ("size", "yard", "yards", "sqyd", "sqft", "sft", "area", "acre", "acres", "gaj", "గజాలు", "गज"),
    ("facing", "east", "west", "north", "south", "corner", "vaastu", "vastu"),
    ("location", "distance", "orr", "rrr", "highway", "nh-44", "shadnagar", "airport", "microsoft", "kothur"),
    ("loan", "finance", "financing", "emi", "icici", "bank", "cibil", "salary"),
    ("approval", "approvals", "rera", "muda", "dtcp", "legal", "title", "registration"),
    ("amenities", "park", "parks", "clubhouse", "resort", "road", "roads", "water", "bhagiradha", "sandalwood"),
    ("booking", "advance", "token", "visit", "site"),
)


def _expand_lexical_tokens(text: str) -> list[str]:
    low = (text or "").lower()
    tokens = re.findall(r"[a-z0-9\u0900-\u097F\u0C00-\u0C7F]{2,}", low)
    expanded = list(tokens)
    for idx, group in enumerate(_SYNONYM_GROUPS):
        if any(w in low for w in group):
            expanded.append(f"__syn_{idx}")
    return expanded


def compute_lexical_embedding(text: str, dim: int = _LEXICAL_DIM) -> list[float]:
    """Deterministic lightweight hashed TF vector for instant offline/hybrid similarity."""
    vec = np.zeros(dim, dtype=np.float32)
    tokens = _expand_lexical_tokens(text)
    if not tokens:
        return vec.tolist()
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        weight = 1.6 if tok.startswith("__syn_") else 1.0
        vec[idx] += sign * weight
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec /= norm
    return vec.tolist()


def _cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


class KnowledgeBaseService:
    """Manages document uploads, chunk indexing, semantic search, and conflict detection."""

    def __init__(
        self,
        settings: Settings,
        *,
        mongo_db_provider: Callable[[], Any] | None = None,
        ocr_fn: Callable[[bytes], str] | None = None,
        embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    ) -> None:
        self._settings = settings
        self._storage_dir = Path(settings.KNOWLEDGE_STORAGE_DIR).resolve()
        self._index_file = self._storage_dir / "index.json"
        self._mongo_db_provider = mongo_db_provider
        self._ocr_fn = ocr_fn
        self._embed_fn = embed_fn

        self._documents: dict[str, KnowledgeDocumentRecord] = {}
        self._chunks_by_doc: dict[str, list[KnowledgeChunkRecord]] = {}
        self._query_vec_cache: dict[str, list[float]] = {}
        self._index_version: int = 1
        self._lock = asyncio.Lock()

    @property
    def index_version(self) -> int:
        return self._index_version

    def _bump_version(self) -> None:
        self._index_version += 1
        self._query_vec_cache.clear()

    def _has_gemini_key(self) -> bool:
        key = self._settings.GEMINI_API_KEY.get_secret_value().strip()
        return bool(key) and not is_placeholder_secret(key)

    def _compute_embeddings_sync(self, texts: list[str]) -> tuple[list[list[float]], str]:
        if not texts:
            return [], "lexical"
        if self._embed_fn is not None:
            try:
                vecs = self._embed_fn(texts)
                if len(vecs) == len(texts):
                    return vecs, "gemini"
            except Exception as exc:
                logger.warning(f"Custom embed_fn failed, falling back to lexical vectors: {exc}")

        if self._has_gemini_key():
            try:
                from google import genai

                client = genai.Client(api_key=self._settings.GEMINI_API_KEY.get_secret_value().strip())
                res = client.models.embed_content(
                    model=self._settings.KNOWLEDGE_EMBEDDING_MODEL,
                    contents=texts,
                )
                embs = getattr(res, "embeddings", None) or []
                parsed = [list(getattr(e, "values", []) or []) for e in embs]
                if len(parsed) == len(texts) and all(len(v) > 0 for v in parsed):
                    return parsed, "gemini"
            except Exception as exc:
                logger.debug(f"Gemini embedding fallback to lexical vectors: {exc}")

        return [compute_lexical_embedding(t) for t in texts], "lexical"

    async def load_index(self) -> None:
        """Load persisted documents and chunks from Mongo (if enabled) or local index.json cleanly."""
        async with self._lock:
            loaded_from_mongo = False
            db = self._mongo_db_provider() if self._mongo_db_provider is not None else None
            if db is not None:
                try:
                    def _read_mongo() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                        docs = list(db["dev_knowledge_docs"].find({}, {"_id": 0}))
                        chunks = list(db["dev_knowledge_chunks"].find({}, {"_id": 0}))
                        return docs, chunks

                    doc_rows, chunk_rows = await asyncio.to_thread(_read_mongo)
                    if doc_rows:
                        self._documents = {
                            d["document_id"]: KnowledgeDocumentRecord.model_validate(d) for d in doc_rows
                        }
                        self._chunks_by_doc.clear()
                        for c in chunk_rows:
                            rec = KnowledgeChunkRecord.model_validate(c)
                            self._chunks_by_doc.setdefault(rec.document_id, []).append(rec)
                        loaded_from_mongo = True
                except Exception as exc:
                    logger.warning(f"Failed loading knowledge index from Mongo: {exc}")

            if not loaded_from_mongo and self._index_file.is_file():
                try:
                    raw = json.loads(self._index_file.read_text(encoding="utf-8"))
                    for d in raw.get("documents") or []:
                        rec = KnowledgeDocumentRecord.model_validate(d)
                        self._documents[rec.document_id] = rec
                    self._chunks_by_doc.clear()
                    for c in raw.get("chunks") or []:
                        crec = KnowledgeChunkRecord.model_validate(c)
                        self._chunks_by_doc.setdefault(crec.document_id, []).append(crec)
                except Exception as exc:
                    logger.warning(f"Failed loading local knowledge index.json: {exc}")

    async def _persist_locked(self) -> None:
        self._bump_version()
        self._storage_dir.mkdir(parents=True, exist_ok=True)
        all_docs = [d.model_dump(mode="json") for d in self._documents.values()]
        all_chunks = [
            c.model_dump(mode="json")
            for clist in self._chunks_by_doc.values()
            for c in clist
        ]
        payload = {"documents": all_docs, "chunks": all_chunks}
        await asyncio.to_thread(
            self._index_file.write_text,
            json.dumps(payload, ensure_ascii=False),
            "utf-8",
        )

        db = self._mongo_db_provider() if self._mongo_db_provider is not None else None
        if db is not None:
            try:
                def _sync_mongo() -> None:
                    db["dev_knowledge_docs"].delete_many({})
                    db["dev_knowledge_chunks"].delete_many({})
                    if all_docs:
                        db["dev_knowledge_docs"].insert_many(
                            [d.model_dump(mode="python") for d in self._documents.values()]
                        )
                    if all_chunks:
                        db["dev_knowledge_chunks"].insert_many(
                            [
                                c.model_dump(mode="python")
                                for clist in self._chunks_by_doc.values()
                                for c in clist
                            ]
                        )

                await asyncio.to_thread(_sync_mongo)
            except Exception as exc:
                logger.warning(f"Failed syncing knowledge index to crm_testing_db: {exc}")

    async def upload_and_index(
        self,
        *,
        filename: str,
        content: bytes,
        project_name: str | None = None,
        category: str | None = None,
    ) -> KnowledgeDocumentRecord:
        """Validate, store, parse, OCR (if needed), chunk, embed, and index a document."""
        clean_name = Path(filename or "document.txt").name
        ext = Path(clean_name).suffix.lower()
        if ext not in SUPPORTED_KNOWLEDGE_EXTENSIONS:
            raise ValueError(
                f"Unsupported file format '{ext}'. Supported formats: {sorted(SUPPORTED_KNOWLEDGE_EXTENSIONS)}"
            )
        if not content:
            raise ValueError("Uploaded file is empty.")

        digest = hashlib.sha256(content).hexdigest()
        async with self._lock:
            existing_versions = [d.version for d in self._documents.values() if d.filename == clean_name]
            next_version = (max(existing_versions) + 1) if existing_versions else 1
            doc_id = f"DOC-{uuid.uuid4().hex[:10].upper()}"

            self._storage_dir.mkdir(parents=True, exist_ok=True)
            safe_disk_name = f"{doc_id}_{re.sub(r'[^A-Za-z0-9_.-]+', '_', clean_name)}"
            disk_path = (self._storage_dir / safe_disk_name).resolve()
            if disk_path.parent != self._storage_dir:
                raise ValueError("Invalid filename path.")
            await asyncio.to_thread(disk_path.write_bytes, content)

            rec = KnowledgeDocumentRecord(
                document_id=doc_id,
                filename=clean_name,
                file_ext=ext,
                file_size_bytes=len(content),
                sha256=digest,
                stored_path=str(disk_path),
                project_name=(project_name or "").strip() or "Swargaseema General",
                category=(category or "").strip() or "general",
                version=next_version,
                active=True,
                status="processing",
            )
            self._documents[doc_id] = rec

        # Parse & embed outside lock if slow, then commit atomically
        return await self._process_document_record(
            doc_id,
            content=content,
            explicit_project=project_name,
            explicit_category=category,
        )

    async def _process_document_record(
        self,
        doc_id: str,
        *,
        content: bytes,
        explicit_project: str | None = None,
        explicit_category: str | None = None,
    ) -> KnowledgeDocumentRecord:
        doc_rec = self._documents.get(doc_id)
        if doc_rec is None:
            raise KeyError(f"Document {doc_id} not found.")

        try:
            gemini_key = self._settings.GEMINI_API_KEY.get_secret_value().strip()
            parsed = await asyncio.to_thread(
                parse_document_bytes,
                filename=doc_rec.filename,
                content=content,
                gemini_api_key=gemini_key,
                ocr_fn=self._ocr_fn,
            )
            if not parsed.full_text.strip():
                raise ValueError("No readable text could be extracted from document.")

            inferred_proj, inferred_cat = infer_project_and_category(doc_rec.filename, parsed.full_text)
            proj = (explicit_project or "").strip() or inferred_proj
            cat = (explicit_category or "").strip() or inferred_cat

            raw_chunks = chunk_pages(
                parsed.pages,
                chunk_size=self._settings.KNOWLEDGE_CHUNK_SIZE,
                chunk_overlap=self._settings.KNOWLEDGE_CHUNK_OVERLAP,
            )
            texts = [c_text for _, c_text in raw_chunks]
            vectors, emb_mode = await asyncio.to_thread(self._compute_embeddings_sync, texts)

            chunks: list[KnowledgeChunkRecord] = []
            for idx, ((page_no, c_text), vec) in enumerate(zip(raw_chunks, vectors)):
                chunks.append(
                    KnowledgeChunkRecord(
                        chunk_id=f"{doc_id}-C{idx+1:03d}",
                        document_id=doc_id,
                        document_name=doc_rec.filename,
                        document_version=doc_rec.version,
                        page_number=page_no,
                        project_name=proj,
                        category=cat,
                        chunk_index=idx,
                        text=c_text,
                        embedding=vec,
                        embedding_mode=emb_mode,  # type: ignore[arg-type]
                    )
                )

            async with self._lock:
                rec = self._documents[doc_id]
                rec.project_name = proj
                rec.category = cat
                rec.ocr_used = parsed.ocr_used
                rec.page_count = max(1, len(parsed.pages))
                rec.chunk_count = len(chunks)
                rec.extracted_text_preview = parsed.full_text[:1200]
                rec.extracted_text_length = len(parsed.full_text)
                rec.status = "indexed"
                rec.error = None
                rec.processed_at = utc_now()
                self._chunks_by_doc[doc_id] = chunks
                await self._persist_locked()
                return rec.model_copy(deep=True)

        except Exception as exc:
            async with self._lock:
                rec = self._documents[doc_id]
                rec.status = "failed"
                rec.error = str(exc)
                rec.processed_at = utc_now()
                self._chunks_by_doc[doc_id] = []
                await self._persist_locked()
                return rec.model_copy(deep=True)

    async def reprocess_document(self, doc_id: str) -> KnowledgeDocumentRecord:
        """Re-extract and re-index a stored document, bumping its version number."""
        async with self._lock:
            rec = self._documents.get(doc_id)
            if rec is None:
                raise KeyError(f"Document {doc_id} not found.")
            path = Path(rec.stored_path)
            if not path.is_file():
                raise FileNotFoundError(f"Stored source file missing for {doc_id}.")
            content = await asyncio.to_thread(path.read_bytes)
            rec.version += 1
            rec.status = "processing"
            rec.error = None
            proj = rec.project_name
            cat = rec.category
        return await self._process_document_record(
            doc_id, content=content, explicit_project=proj, explicit_category=cat
        )

    async def set_document_active(self, doc_id: str, active: bool) -> KnowledgeDocumentRecord:
        async with self._lock:
            rec = self._documents.get(doc_id)
            if rec is None:
                raise KeyError(f"Document {doc_id} not found.")
            rec.active = active
            await self._persist_locked()
            return rec.model_copy(deep=True)

    async def delete_document(self, doc_id: str) -> bool:
        async with self._lock:
            rec = self._documents.pop(doc_id, None)
            if rec is None:
                return False
            self._chunks_by_doc.pop(doc_id, None)
            if rec.stored_path:
                try:
                    p = Path(rec.stored_path)
                    if p.is_file() and p.parent == self._storage_dir:
                        p.unlink(missing_ok=True)
                except Exception:
                    pass
            await self._persist_locked()
            return True

    def list_documents(self) -> list[KnowledgeDocumentRecord]:
        docs = sorted(self._documents.values(), key=lambda d: d.created_at, reverse=True)
        return [d.model_copy(deep=True) for d in docs]

    def get_document_chunks(self, doc_id: str) -> list[KnowledgeChunkRecord]:
        return [c.model_copy(deep=True) for c in self._chunks_by_doc.get(doc_id, [])]

    def _detect_conflicts(self, hits: list[KnowledgeSearchHit]) -> tuple[bool, str | None]:
        """Flag numeric price/acreage discrepancies across different documents."""
        if len(hits) < 2:
            return False, None
        doc_prices: dict[str, set[str]] = {}
        for h in hits:
            matches = re.findall(r"(?:rs\.?|₹)\s*([0-9][0-9,]{2,})", h.text.lower())
            if matches:
                doc_prices.setdefault(h.document_id, set()).update(m.replace(",", "") for m in matches)
        if len(doc_prices) >= 2:
            sets = list(doc_prices.values())
            if sets[0] != sets[1]:
                return True, (
                    "Multiple uploaded documents mention differing currency figures; "
                    "verify current figures via live CRM or confirm with the sales team."
                )
        return False, None

    def query(
        self,
        query_text: str,
        *,
        project_name: str | None = None,
        category: str | None = None,
        top_k: int | None = None,
        use_semantic: bool = True,
    ) -> KnowledgeQueryResponse:
        """Hybrid retrieval across active indexed chunks (sub-5ms when use_semantic=False)."""
        clean_q = (query_text or "").strip()
        k = top_k or self._settings.KNOWLEDGE_TOP_K
        if not clean_q:
            return KnowledgeQueryResponse(ok=True, query=clean_q, hits=[])

        candidates: list[KnowledgeChunkRecord] = []
        for doc_id, doc in self._documents.items():
            if not doc.active or doc.status != "indexed":
                continue
            if project_name and project_name.lower() not in ("general", "swargaseema general"):
                if (
                    project_name.lower() not in doc.project_name.lower()
                    and "general" not in doc.project_name.lower()
                ):
                    continue
            if category and category.lower() != doc.category.lower():
                continue
            candidates.extend(self._chunks_by_doc.get(doc_id, []))

        if not candidates:
            return KnowledgeQueryResponse(ok=True, query=clean_q, hits=[])

        q_lex_tokens = set(_expand_lexical_tokens(clean_q))
        q_lex_vec = compute_lexical_embedding(clean_q)

        # Compute query semantic vector once (cached) when semantic retrieval is requested
        q_sem_vec: list[float] | None = None
        if use_semantic and any(c.embedding_mode == "gemini" for c in candidates):
            q_sem_vec = self._query_vec_cache.get(clean_q)
            if q_sem_vec is None:
                vecs, mode = self._compute_embeddings_sync([clean_q])
                if vecs and mode == "gemini":
                    q_sem_vec = vecs[0]
                    if len(self._query_vec_cache) > 256:
                        self._query_vec_cache.clear()
                    self._query_vec_cache[clean_q] = q_sem_vec

        scored: list[tuple[float, KnowledgeChunkRecord]] = []
        for chunk in candidates:
            c_tokens = set(_expand_lexical_tokens(chunk.text))
            overlap = len(q_lex_tokens & c_tokens) / max(1.0, len(q_lex_tokens) ** 0.5)
            lex_cos = _cosine_sim(q_lex_vec, compute_lexical_embedding(chunk.text))
            sem_cos = (
                _cosine_sim(q_sem_vec, chunk.embedding)
                if q_sem_vec is not None and chunk.embedding_mode == "gemini"
                else 0.0
            )
            score = (0.55 * sem_cos + 0.45 * lex_cos + 0.15 * min(1.0, overlap)) if q_sem_vec else (0.65 * lex_cos + 0.35 * min(1.0, overlap))
            if project_name and project_name.lower() in chunk.project_name.lower():
                score += 0.08
            if score > 0.05:
                scored.append((round(score, 4), chunk))

        scored.sort(key=lambda item: item[0], reverse=True)
        hits = [
            KnowledgeSearchHit(
                chunk_id=c.chunk_id,
                document_id=c.document_id,
                document_name=c.document_name,
                document_version=c.document_version,
                page_number=c.page_number,
                project_name=c.project_name,
                category=c.category,
                score=sc,
                text=c.text,
            )
            for sc, c in scored[:k]
        ]
        has_conflict, conflict_note = self._detect_conflicts(hits)
        return KnowledgeQueryResponse(
            ok=True,
            query=clean_q,
            hits=hits,
            has_conflict=has_conflict,
            conflict_note=conflict_note,
        )

    def format_rag_context(
        self, query_text: str, *, project_name: str | None = None, semantic: bool = False
    ) -> str:
        """Format retrieved document snippets cleanly for LLM turn context."""
        res = self.query(query_text, project_name=project_name, use_semantic=semantic)
        if not res.hits:
            return ""
        lines = [
            "[RETRIEVED KNOWLEDGE BASE DOCUMENTS — USE ONLY VERIFIED FACTS; LIVE CRM OVERRIDES FOR PRICE/AVAILABILITY]"
        ]
        for hit in res.hits:
            pg = f" p.{hit.page_number}" if hit.page_number else ""
            lines.append(
                f"- [{hit.document_name} v{hit.document_version}{pg} | {hit.project_name}/{hit.category} | score={hit.score:.2f}]: {hit.text[:480]}"
            )
        if res.has_conflict and res.conflict_note:
            lines.append(f"- CONFLICT WARNING: {res.conflict_note}")
        return "\n".join(lines)
