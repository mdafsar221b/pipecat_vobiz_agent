"""Isolated development-only FastAPI endpoints for calls, transcripts, recordings, and usage."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.db.repository import CallRepositoryProtocol, InMemoryCallRepository
from app.knowledge.service import KnowledgeBaseService
from app.security import verify_call_ownership, verify_dev_bearer_token
from app.services.cost_tracker import CostTracker
from app.services.latency import aggregate_turn_percentiles
from app.services.recording import S3RecordingWorker

_SAFE_RECORDING_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{3,128}$")


def _resolve_local_recording_path(settings: Settings, call_id: str) -> Path | None:
    if not _SAFE_RECORDING_ID_RE.match(call_id):
        return None
    rec_dir = Path(settings.LOCAL_RECORDINGS_DIR).resolve()
    target = (rec_dir / f"{call_id}.wav").resolve()
    if target.parent != rec_dir or not target.is_file():
        return None
    return target


class ToggleKnowledgeDocBody(BaseModel):
    active: bool


def register_dev_routes(
    app: FastAPI,
    *,
    settings: Settings,
    repository: CallRepositoryProtocol,
    cost_tracker: CostTracker,
    recording_worker: S3RecordingWorker,
    active_calls_provider: Callable[[], int] | None = None,
    knowledge_service: KnowledgeBaseService | None = None,
) -> None:
    """Register health and development-only call/recording/usage endpoints on ``app``."""
    router = APIRouter()

    def _auth_guard(request: Request) -> str:
        return verify_dev_bearer_token(request, settings)

    @router.get("/health")
    async def health() -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "healthy",
            "environment": settings.APP_ENV,
            "database": settings.MONGODB_DATABASE,
            "mongodb_enabled": settings.MONGODB_ENABLED,
            "mongodb_connected": bool(getattr(repository, "is_connected", False)),
            "s3_enabled": recording_worker.is_enabled(),
            "local_recording_enabled": settings.LOCAL_RECORDING_ENABLED,
        }
        if active_calls_provider is not None:
            payload["active_calls_count"] = active_calls_provider()
        return payload

    @router.get("/api/calls", dependencies=[Depends(_auth_guard)])
    async def list_calls(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        calls = await repository.list_calls(limit=limit)
        return {
            "ok": True,
            "total": len(calls),
            "calls": [c.model_dump(mode="json") for c in calls],
        }

    @router.get("/api/calls/{call_id}", dependencies=[Depends(_auth_guard)])
    async def get_call_detail(call_id: str, request: Request) -> dict[str, Any]:
        call = await repository.get_call(call_id)
        if call is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call not found")
        verify_call_ownership(call, request)
        usage = await repository.get_usage_cost(call_id)
        tool_events = await repository.list_tool_events(call_id)
        return {
            "ok": True,
            "call": call.model_dump(mode="json"),
            "usage": usage.model_dump(mode="json") if usage else None,
            "tool_events": [e.model_dump(mode="json") for e in tool_events],
        }

    @router.get("/api/calls/{call_id}/transcript", dependencies=[Depends(_auth_guard)])
    async def get_call_transcript(call_id: str, request: Request) -> dict[str, Any]:
        call = await repository.get_call(call_id)
        if call is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call not found")
        verify_call_ownership(call, request)
        transcript = await repository.get_transcript(call_id)
        return {
            "ok": True,
            "call_id": call_id,
            "turns": [t.model_dump(mode="json") for t in (transcript.turns if transcript else [])],
        }

    @router.get("/api/calls/{call_id}/recording", dependencies=[Depends(_auth_guard)])
    async def get_call_recording(
        call_id: str,
        request: Request,
        include_presigned_url: bool = Query(default=False),
    ) -> dict[str, Any]:
        call = await repository.get_call(call_id)
        if call is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call not found")
        verify_call_ownership(call, request)
        meta = await repository.get_recording_metadata(call_id)
        if meta is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording metadata not found")

        presigned_url: str | None = None
        if include_presigned_url:
            if meta.upload_status != "uploaded":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Recording is not uploaded (status={meta.upload_status}).",
                )
            try:
                presigned_url = await recording_worker.generate_presigned_url(
                    meta.object_key,
                    authorized=True,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=str(exc),
                ) from exc

        local_path = _resolve_local_recording_path(settings, call_id)
        return {
            "ok": True,
            "recording": meta.model_dump(mode="json"),
            "local_audio_available": local_path is not None,
            "presigned_url": presigned_url,
            "presigned_ttl_seconds": settings.S3_PRESIGNED_URL_TTL_SEC if presigned_url else None,
        }

    @router.get("/api/calls/{call_id}/recording/audio", dependencies=[Depends(_auth_guard)])
    async def get_local_recording_audio(call_id: str, request: Request) -> Response:
        call = await repository.get_call(call_id)
        if call is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call not found")
        verify_call_ownership(call, request)
        local_path = _resolve_local_recording_path(settings, call_id)
        if local_path is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Local recording WAV not found")
        return Response(
            content=local_path.read_bytes(),
            media_type="audio/wav",
            headers={"Content-Disposition": f'inline; filename="{call_id}.wav"'},
        )

    @router.get("/api/usage/summary", dependencies=[Depends(_auth_guard)])
    async def get_usage_summary() -> dict[str, Any]:
        summary = await cost_tracker.get_usage_summary()
        return {"ok": True, "summary": summary.model_dump(mode="json")}

    # --- Enterprise Knowledge Base Endpoints (Isolated Dev Console) ---

    def _require_kb() -> KnowledgeBaseService:
        if knowledge_service is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="KnowledgeBaseService is not initialized.",
            )
        return knowledge_service

    @router.get("/api/knowledge/documents", dependencies=[Depends(_auth_guard)])
    async def list_knowledge_documents() -> dict[str, Any]:
        kb = _require_kb()
        docs = kb.list_documents()
        return {
            "ok": True,
            "total": len(docs),
            "documents": [d.model_dump(mode="json") for d in docs],
        }

    @router.post("/api/knowledge/upload", dependencies=[Depends(_auth_guard)])
    async def upload_knowledge_document(
        file: UploadFile = File(...),
        project_name: str = Form(default=""),
        category: str = Form(default=""),
    ) -> dict[str, Any]:
        kb = _require_kb()
        raw = await file.read()
        if len(raw) > 20 * 1024 * 1024:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="File exceeds 20 MB dev upload limit.",
            )
        try:
            doc = await kb.upload_and_index(
                filename=file.filename or "document.txt",
                content=raw,
                project_name=project_name.strip() or None,
                category=category.strip() or None,
            )
            return {"ok": True, "document": doc.model_dump(mode="json")}
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/api/knowledge/documents/{document_id}", dependencies=[Depends(_auth_guard)])
    async def get_knowledge_document_detail(document_id: str) -> dict[str, Any]:
        kb = _require_kb()
        doc = next((d for d in kb.list_documents() if d.document_id == document_id), None)
        if doc is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
        chunks = kb.get_document_chunks(document_id)
        return {
            "ok": True,
            "document": doc.model_dump(mode="json"),
            "chunks": [
                c.model_dump(mode="json", exclude={"embedding"}) for c in chunks
            ],
        }

    @router.post("/api/knowledge/documents/{document_id}/reprocess", dependencies=[Depends(_auth_guard)])
    async def reprocess_knowledge_document(document_id: str) -> dict[str, Any]:
        kb = _require_kb()
        try:
            doc = await kb.reprocess_document(document_id)
            return {"ok": True, "document": doc.model_dump(mode="json")}
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @router.post("/api/knowledge/documents/{document_id}/toggle", dependencies=[Depends(_auth_guard)])
    async def toggle_knowledge_document(document_id: str, body: ToggleKnowledgeDocBody) -> dict[str, Any]:
        kb = _require_kb()
        try:
            doc = await kb.set_document_active(document_id, body.active)
            return {"ok": True, "document": doc.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @router.delete("/api/knowledge/documents/{document_id}", dependencies=[Depends(_auth_guard)])
    async def delete_knowledge_document(document_id: str) -> dict[str, Any]:
        kb = _require_kb()
        deleted = await kb.delete_document(document_id)
        if not deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
        return {"ok": True, "deleted": True, "document_id": document_id}

    @router.get("/api/knowledge/search", dependencies=[Depends(_auth_guard)])
    async def search_knowledge_documents(
        q: str = Query(..., min_length=1, max_length=300),
        project_name: str | None = Query(default=None),
        category: str | None = Query(default=None),
        top_k: int = Query(default=5, ge=1, le=12),
    ) -> dict[str, Any]:
        kb = _require_kb()
        res = kb.query(q, project_name=project_name, category=category, top_k=top_k, use_semantic=True)
        return res.model_dump(mode="json")

    @router.get("/api/latency/summary", dependencies=[Depends(_auth_guard)])
    async def latency_summary() -> dict[str, Any]:
        calls = await repository.list_calls(limit=100)
        all_turns: list[dict[str, Any]] = []
        recent_calls: list[dict[str, Any]] = []
        rag_hits = 0
        speculative_hits = 0
        for c in calls:
            lm = c.metadata.get("latency_metrics") if isinstance(c.metadata, dict) else None
            if not isinstance(lm, dict):
                continue
            turns = lm.get("turns") or []
            if isinstance(turns, list):
                for t in turns:
                    if isinstance(t, dict):
                        all_turns.append(t)
                        if t.get("rag_cache_hit"):
                            rag_hits += 1
                        if t.get("rag_speculative_hit"):
                            speculative_hits += 1
            pcts = lm.get("percentiles") or {}
            recent_calls.append(
                {
                    "call_id": c.call_id,
                    "turn_count": lm.get("turn_count", len(turns) if isinstance(turns, list) else 0),
                    "ttfab_p50_ms": (pcts.get("ttfab_ms") or {}).get("p50"),
                    "ttfab_p95_ms": (pcts.get("ttfab_ms") or {}).get("p95"),
                    "gemini_ttft_p50_ms": (pcts.get("gemini_ttft_ms") or {}).get("p50"),
                    "tts_ttfa_p50_ms": (pcts.get("tts_ttfa_ms") or {}).get("p50"),
                    "rag_p50_ms": (pcts.get("rag_ms") or {}).get("p50"),
                }
            )
        turn_total = len(all_turns)
        return {
            "ok": True,
            "calls_with_latency": len(recent_calls),
            "total_turns": turn_total,
            "percentiles": aggregate_turn_percentiles(all_turns),
            "rag_cache_hit_rate": round(rag_hits / turn_total, 3) if turn_total else 0.0,
            "rag_speculative_hit_rate": round(speculative_hits / turn_total, 3) if turn_total else 0.0,
            "recent_calls": recent_calls[:20],
        }

    app.include_router(router)


def create_dev_app(
    *,
    settings: Settings | None = None,
    repository: CallRepositoryProtocol | None = None,
    cost_tracker: CostTracker | None = None,
    recording_worker: S3RecordingWorker | None = None,
    knowledge_service: KnowledgeBaseService | None = None,
) -> FastAPI:
    """Build an isolated development FastAPI app (never auto-connects to MongoDB/S3)."""
    cfg = settings or get_settings()
    repo: CallRepositoryProtocol = repository or InMemoryCallRepository()
    tracker = cost_tracker or CostTracker(cfg, repository=repo)
    rec_worker = recording_worker or S3RecordingWorker(cfg, repository=repo)
    kb_svc = knowledge_service or KnowledgeBaseService(cfg)

    app = FastAPI(
        title="Swargaseema Voice AI - Isolated Development API",
        version="0.1.0",
    )
    app.state.knowledge_service = kb_svc
    register_dev_routes(
        app,
        settings=cfg,
        repository=repo,
        cost_tracker=tracker,
        recording_worker=rec_worker,
        knowledge_service=kb_svc,
    )
    return app
