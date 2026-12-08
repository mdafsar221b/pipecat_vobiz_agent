"""Isolated FastAPI application factory and Vobiz voice/WebSocket lifecycle endpoints."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import BaseModel, Field

from app.compat import ensure_pipecat_windows_compat

ensure_pipecat_windows_compat()

from app.api.dev_routes import register_dev_routes
from app.audio.converter import wrap_wav
from app.config import Settings, get_settings, is_placeholder_secret
from app.db.models import RecordingMetadata, utc_now
from app.db.repository import CallRepositoryProtocol, DevMongoRepository, InMemoryCallRepository
from app.knowledge.service import KnowledgeBaseService
from app.pipeline.voice_pipeline import PipelineSessionConfig, PipelineSessionResult, VoicePipelineRunner
from app.prompts.ananya_prompt import (
    load_ananya_prompt_config,
    render_ananya_prompt,
    render_compact_voice_prompt,
)
from app.providers.base import CRMProvider, TelephonyProvider
from app.providers.factory import create_crm_provider
from app.providers.vobiz_contracts import VobizAnswerWebhookPayload
from app.providers.vobiz_telephony import VobizTelephonyProvider, verify_vobiz_signature
from app.security import SlidingWindowRateLimiter, verify_dev_bearer_token
from app.services.cost_tracker import CostTracker
from app.services.events import CallEvent, CallEventManager, wire_repository_handlers
from app.services.recording import S3RecordingWorker
from app.session_manager import CallSessionContext, CallSessionManager

_SAFE_CALL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{3,128}$")


def mask_phone(phone: str | None) -> str:
    """Mask phone numbers before logging so full numbers are never logged."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 4:
        return "***"
    return f"***{digits[-4:]}"


def _is_valid_call_id(call_id: str | None) -> bool:
    return bool(call_id and _SAFE_CALL_ID_RE.match(call_id.strip()))


def _resolve_ws_stream_url(settings: Settings, call_id: str) -> str:
    """Build WebSocket URL for Vobiz ``<Stream>``, enforcing ``wss://`` outside local testing."""
    pub = settings.PUBLIC_URL.strip().rstrip("/")
    if not pub:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PUBLIC_URL is not configured.",
        )

    is_local_test = (
        settings.APP_ENV == "testing"
        or pub.startswith("http://127.0.0.1")
        or pub.startswith("http://localhost")
        or pub.startswith("http://test")
    )

    if pub.startswith("https://"):
        ws_base = "wss://" + pub[len("https://") :]
    elif pub.startswith("wss://"):
        ws_base = pub
    elif is_local_test and pub.startswith("http://"):
        ws_base = "ws://" + pub[len("http://") :]
    elif is_local_test and pub.startswith("ws://"):
        ws_base = pub
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PUBLIC_URL must use https:// (wss://) outside local test mode.",
        )
    # Never embed API keys, tokens, or credentials in the WebSocket URL
    return f"{ws_base}/api/voice/stream/{call_id}"


async def _parse_webhook_params(request: Request) -> dict[str, Any]:
    params: dict[str, Any] = dict(request.query_params)
    if request.method == "POST":
        body = (await request.body()).decode(errors="replace")
        content_type = request.headers.get("content-type", "").lower()
        if "json" in content_type:
            try:
                parsed = json.loads(body or "{}")
                if isinstance(parsed, dict):
                    params.update(parsed)
            except json.JSONDecodeError:
                pass
        else:
            params.update(dict(parse_qsl(body)))
    return params


class OutboundDialRequest(BaseModel):
    to_number: str = Field(min_length=7, max_length=25)
    from_number: str | None = Field(default=None, max_length=25)


class TransferCallRequest(BaseModel):
    call_id: str = Field(min_length=3, max_length=128)
    target_number: str = Field(min_length=7, max_length=25)


PipelineRunnerFactory = Callable[[CallSessionContext], VoicePipelineRunner]


def create_app(
    *,
    settings: Settings | None = None,
    repository: CallRepositoryProtocol | None = None,
    telephony_provider: TelephonyProvider | None = None,
    crm_provider: CRMProvider | None = None,
    event_manager: CallEventManager | None = None,
    recording_worker: S3RecordingWorker | None = None,
    cost_tracker: CostTracker | None = None,
    pipeline_runner_factory: PipelineRunnerFactory | None = None,
    auto_start_workers: bool = False,
) -> FastAPI:
    """Explicit isolated FastAPI application factory (side-effect-free on import).

    Never connects automatically to MongoDB, S3, CRM, Vobiz, or LLM providers during
    module import or startup unless explicitly enabled in development configuration.
    """
    cfg = settings or get_settings()

    if repository is not None:
        repo: CallRepositoryProtocol = repository
    elif cfg.MONGODB_ENABLED:
        repo = DevMongoRepository(cfg)
    else:
        repo = InMemoryCallRepository()

    ev_mgr = event_manager or CallEventManager(maxsize=cfg.EVENT_QUEUE_MAXSIZE)
    wire_repository_handlers(ev_mgr, repo)

    rec_worker = recording_worker or S3RecordingWorker(
        cfg,
        repository=repo,
        event_manager=ev_mgr,
    )
    tracker = cost_tracker or CostTracker(cfg, repository=repo)
    tel_provider = telephony_provider or VobizTelephonyProvider(cfg)
    active_crm = crm_provider or create_crm_provider(cfg)
    session_mgr = CallSessionManager(cfg)
    kb_svc = KnowledgeBaseService(cfg, mongo_db_provider=lambda: getattr(repo, "_db", None))

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        if auto_start_workers:
            if isinstance(repo, DevMongoRepository) and not repo.is_connected:
                await repo.connect()
            await kb_svc.load_index()
            await ev_mgr.start()
            if rec_worker.is_enabled() and cfg.RECORDING_ENABLED:
                await rec_worker.start()
        yield
        await session_mgr.shutdown_all()
        await ev_mgr.stop(drain_timeout_sec=2.0)
        await rec_worker.stop()
        if isinstance(repo, DevMongoRepository) and repo.is_connected:
            await repo.close()

    app = FastAPI(
        title="Swargaseema Low-Cost Real Estate AI Voice Agent (Isolated Dev)",
        version="0.1.0",
        lifespan=lifespan,
    )
    if cfg.CORS_ALLOW_ORIGINS:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.CORS_ALLOW_ORIGINS,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Operator"],
        )

    # Expose internal state container for test inspection without leaking secrets via HTTP
    rate_limiter = SlidingWindowRateLimiter(max_requests=300, window_seconds=60.0)
    app.state.settings = cfg
    app.state.repository = repo
    app.state.event_manager = ev_mgr
    app.state.recording_worker = rec_worker
    app.state.cost_tracker = tracker
    app.state.session_manager = session_mgr
    app.state.knowledge_service = kb_svc
    app.state.rate_limiter = rate_limiter

    register_dev_routes(
        app,
        settings=cfg,
        repository=repo,
        cost_tracker=tracker,
        recording_worker=rec_worker,
        active_calls_provider=session_mgr.active_count,
        knowledge_service=kb_svc,
    )

    def _auth_guard(request: Request) -> str:
        client_host = (request.client.host if request.client else "") or "unknown"
        if not rate_limiter.check(client_host):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please retry shortly.",
            )
        return verify_dev_bearer_token(request, cfg)

    def _verify_webhook_auth(request: Request) -> None:
        if not cfg.VOBIZ_WEBHOOK_VALIDATE_SIGNATURE:
            logger.warning(
                "VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=false (local-testing-only mode; NOT production-safe)"
            )
            return
        auth_token = cfg.VOBIZ_AUTH_TOKEN.get_secret_value()
        if is_placeholder_secret(auth_token):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Webhook signature verification requires VOBIZ_AUTH_TOKEN.",
            )
        headers_dict = dict(request.headers)
        candidate_urls: list[str] = []
        raw_url = str(request.url).split("?", 1)[0]
        candidate_urls.append(raw_url)

        fwd_proto = (headers_dict.get("x-forwarded-proto") or "").split(",")[0].strip()
        fwd_host = (
            headers_dict.get("x-forwarded-host") or headers_dict.get("host") or ""
        ).split(",")[0].strip()
        if fwd_proto and fwd_host:
            candidate_urls.append(f"{fwd_proto}://{fwd_host}{request.url.path}")

        pub = cfg.PUBLIC_URL.strip().rstrip("/")
        if pub:
            candidate_urls.append(f"{pub}{request.url.path}")

        seen: set[str] = set()
        ok = False
        for candidate in candidate_urls:
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            if verify_vobiz_signature(
                auth_token=auth_token,
                base_url=candidate,
                headers=headers_dict,
            ):
                ok = True
                break

        if not ok:
            sig_headers = [k for k in headers_dict if "vobiz" in k.lower()]
            logger.warning(
                f"Vobiz signature verification failed for path={request.url.path}; "
                f"candidates={list(seen)} headers_present={sig_headers}"
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Vobiz webhook signature.",
            )

    @app.api_route("/api/voice/inbound", methods=["GET", "POST"])
    async def vobiz_inbound_answer(request: Request) -> Response:
        _verify_webhook_auth(request)
        params = await _parse_webhook_params(request)
        payload = VobizAnswerWebhookPayload.from_vobiz_params(params)

        if not _is_valid_call_id(payload.call_uuid):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"ok": False, "error": "Missing or invalid CallUUID."},
            )

        ws_url = _resolve_ws_stream_url(cfg, payload.call_uuid)
        pub = cfg.PUBLIC_URL.strip().rstrip("/")
        status_cb = f"{pub}/api/voice/callback"
        rec_cb = f"{pub}/api/voice/callback"

        caller = payload.from_number if payload.direction == "inbound" else payload.to_number
        callee = payload.to_number if payload.direction == "inbound" else payload.from_number
        session_mgr.register_call_metadata(
            payload.call_uuid,
            direction=payload.direction,
            caller_phone=caller,
            callee_phone=callee,
        )

        ev_mgr.enqueue(
            CallEvent(
                event_id=f"start-{payload.call_uuid}",
                event_type="call_start",
                call_id=payload.call_uuid,
                payload={
                    "direction": payload.direction,
                    "caller_phone": caller,
                    "callee_phone": callee,
                    "preferred_language": "hi",
                },
            )
        )
        logger.info(
            f"Vobiz answer handled for call_id={payload.call_uuid} dir={payload.direction} "
            f"caller={mask_phone(caller)}"
        )

        xml_str = await tel_provider.answer_call(
            payload.call_uuid,
            ws_url,
            content_type=f"{cfg.VOBIZ_STREAM_ENCODING};rate={cfg.VOBIZ_STREAM_SAMPLE_RATE}",
            status_callback_url=status_cb,
            record_session=cfg.RECORDING_ENABLED,
            recording_callback_url=rec_cb if cfg.RECORDING_ENABLED else "",
            max_duration_seconds=cfg.CALL_MAX_DURATION,
        )
        return Response(content=xml_str, media_type="application/xml")

    @app.post("/api/voice/outbound", dependencies=[Depends(_auth_guard)])
    async def initiate_outbound_call(body: OutboundDialRequest) -> JSONResponse:
        pub = cfg.PUBLIC_URL.strip().rstrip("/")
        if not pub:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="PUBLIC_URL must be configured before initiating outbound calls.",
            )
        if not isinstance(tel_provider, VobizTelephonyProvider):
            raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Outbound dial unavailable")

        result = await tel_provider.place_outbound_call(
            to_number=body.to_number,
            answer_url=f"{pub}/api/voice/inbound",
            hangup_url=f"{pub}/api/voice/hangup",
            from_number=body.from_number,
        )
        if not result.ok:
            return JSONResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content={"ok": False, "status": result.status, "error": result.error or "Carrier error"},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"ok": True, "call_id": result.call_id, "status": result.status},
        )

    @app.api_route("/api/voice/callback", methods=["GET", "POST"])
    async def vobiz_status_callback(request: Request) -> dict[str, Any]:
        _verify_webhook_auth(request)
        params = await _parse_webhook_params(request)
        payload = VobizAnswerWebhookPayload.from_vobiz_params(params)
        if not _is_valid_call_id(payload.call_uuid):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing or invalid CallUUID.")
        logger.info(f"Vobiz callback for call_id={payload.call_uuid} status={payload.call_status}")
        return {"ok": True, "call_id": payload.call_uuid, "status": payload.call_status}

    @app.post("/api/voice/hangup")
    async def vobiz_hangup_webhook(request: Request) -> dict[str, Any]:
        _verify_webhook_auth(request)
        params = await _parse_webhook_params(request)
        payload = VobizAnswerWebhookPayload.from_vobiz_params(params)
        if not _is_valid_call_id(payload.call_uuid):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing or invalid CallUUID.")

        session_mgr.terminate_session(payload.call_uuid)
        ev_mgr.enqueue(
            CallEvent(
                event_id=f"end-{payload.call_uuid}",
                event_type="call_end",
                call_id=payload.call_uuid,
                payload={
                    "status": "hung_up",
                    "duration_seconds": float(payload.duration or 0),
                },
            )
        )
        logger.info(
            f"Vobiz hangup handled for call_id={payload.call_uuid} cause={payload.hangup_cause or 'NORMAL'}"
        )
        return {"ok": True, "call_id": payload.call_uuid, "status": "hung_up"}

    @app.post("/api/voice/transfer", dependencies=[Depends(_auth_guard)])
    async def transfer_call_endpoint(body: TransferCallRequest) -> JSONResponse:
        if not _is_valid_call_id(body.call_id):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid call_id.")
        try:
            res = await tel_provider.transfer_call(body.call_id, body.target_number)
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"ok": res.ok, "call_id": res.call_id, "status": res.status},
            )
        except NotImplementedError as exc:
            return JSONResponse(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                content={"ok": False, "status": "not_implemented", "detail": str(exc)},
            )

    @app.get("/api/voice/status", dependencies=[Depends(_auth_guard)])
    async def get_voice_status() -> dict[str, Any]:
        return {
            "ok": True,
            "environment": cfg.APP_ENV,
            "port": cfg.PORT,
            "active_calls_count": session_mgr.active_count(),
            "active_call_ids": session_mgr.active_call_ids(),
            "webhook_signature_validation": cfg.VOBIZ_WEBHOOK_VALIDATE_SIGNATURE,
            "recording_enabled": cfg.RECORDING_ENABLED,
            "local_recording_enabled": cfg.LOCAL_RECORDING_ENABLED,
            "s3_enabled": rec_worker.is_enabled(),
            "mongodb_enabled": cfg.MONGODB_ENABLED,
            "mongodb_connected": bool(getattr(repo, "is_connected", False)),
            "database": cfg.MONGODB_DATABASE,
            "providers": {
                "telephony": cfg.TELEPHONY_PROVIDER,
                "stt": cfg.STT_PROVIDER,
                "tts": cfg.TTS_PROVIDER,
                "llm": cfg.LLM_PROVIDER,
                "crm": cfg.CRM_PROVIDER,
            },
            "event_queue": {
                "enqueued": ev_mgr.enqueued_count,
                "processed": ev_mgr.processed_count,
                "duplicates": ev_mgr.duplicate_count,
                "dropped": ev_mgr.dropped_count,
                "handler_errors": ev_mgr.handler_error_count,
            },
        }

    @app.websocket("/api/voice/stream/{call_id}")
    async def voice_stream_websocket(websocket: WebSocket, call_id: str) -> None:
        if not _is_valid_call_id(call_id):
            await websocket.close(code=1008, reason="Invalid call_id")
            return

        if session_mgr.get_session(call_id) is not None:
            await websocket.close(code=1008, reason="Duplicate active session")
            return

        await websocket.accept()

        def _on_tool_event(tool_name: str, tool_result: dict[str, Any]) -> None:
            ev_mgr.enqueue(
                CallEvent(
                    event_type="tool_result",
                    call_id=call_id,
                    payload={
                        "tool_name": tool_name,
                        "ok": bool(tool_result.get("ok", True)),
                        "result": tool_result,
                    },
                )
            )

        ctx = session_mgr.create_session(
            call_id,
            crm_provider=active_crm,
            telephony_provider=tel_provider,
            knowledge_service=kb_svc,
            on_tool_event=_on_tool_event,
        )

        ev_mgr.enqueue(
            CallEvent(
                event_id=f"start-{call_id}",
                event_type="call_start",
                call_id=call_id,
                payload={
                    "direction": ctx.direction,
                    "caller_phone": ctx.caller_phone,
                    "preferred_language": ctx.state.preferred_language,
                },
            )
        )

        def _on_inbound(pcm: bytes, sr: int) -> None:
            if not pcm:
                return
            if cfg.RECORDING_ENABLED and rec_worker.is_enabled():
                ctx.recording_pcm.extend(pcm)
            if ctx.local_recorder is not None:
                ctx.local_recorder.append_inbound(pcm, sr)

        def _on_outbound(pcm: bytes, sr: int) -> None:
            if not pcm:
                return
            if ctx.local_recorder is not None:
                ctx.local_recorder.append_outbound(pcm, sr)

        last_rag_context = ""

        def _on_turn(role: str, text: str) -> None:
            nonlocal last_rag_context
            if role == "caller":
                ctx.conversation_manager.ingest_caller_utterance(text)
                if ctx.rag_prefetcher is None:
                    last_rag_context = kb_svc.format_rag_context(
                        text,
                        project_name=ctx.state.preferred_project,
                        semantic=False,
                    )
            else:
                ctx.conversation_manager.record_agent_utterance(text)
            ev_mgr.enqueue(
                CallEvent(
                    event_type="transcript",
                    call_id=call_id,
                    payload={
                        "role": role,
                        "text": text,
                        "language": ctx.state.preferred_language,
                    },
                )
            )

        def _live_guidance() -> str:
            block = ctx.conversation_manager.format_live_state_block()
            if last_rag_context:
                return f"{block}\n\n{last_rag_context}"
            return block

        async def _on_user_turn_async(text: str) -> str | None:
            nonlocal last_rag_context
            rag_start = time.perf_counter()
            if ctx.rag_prefetcher is not None:
                rag_res, cache_hit, spec_hit = await ctx.rag_prefetcher.resolve_for_final(
                    text,
                    preferred_project=ctx.state.preferred_project,
                )
                last_rag_context = ctx.rag_prefetcher.format_context(rag_res)
                if ctx.latency_tracker is not None:
                    ctx.latency_tracker.mark_rag(
                        start_ts=rag_start,
                        end_ts=time.perf_counter(),
                        cache_hit=cache_hit,
                        speculative_hit=spec_hit,
                    )
            else:
                last_rag_context = kb_svc.format_rag_context(
                    text,
                    project_name=ctx.state.preferred_project,
                    semantic=False,
                )
                if ctx.latency_tracker is not None:
                    ctx.latency_tracker.mark_rag(
                        start_ts=rag_start,
                        end_ts=time.perf_counter(),
                        cache_hit=False,
                        speculative_hit=False,
                    )
            return _live_guidance()

        def _on_vad_speech_end(ts: float) -> None:
            if ctx.latency_tracker is not None:
                ctx.latency_tracker.mark_vad_speech_end(ts)

        def _on_partial_transcript(partial_text: str) -> None:
            if ctx.rag_prefetcher is not None:
                ctx.rag_prefetcher.on_partial_transcript(
                    partial_text,
                    preferred_project=ctx.state.preferred_project,
                )

        def _on_worker_ready(send_fn: Callable[[str], Any]) -> None:
            ctx.slow_ack_sender = send_fn

        def _on_error(err: str) -> None:
            logger.error(f"Pipeline error for call_id={call_id}: {err}")
            if not ctx.state.disposition:
                ctx.state.disposition = "provider_error"

        prompt_cfg = load_ananya_prompt_config()
        system_prompt = (
            render_compact_voice_prompt(call_direction=ctx.direction)
            if cfg.VOICE_STREAMING_ENABLED
            else render_ananya_prompt(call_direction=ctx.direction)
        )
        greeting_on, _greet_lang, greet_tts_lang, env_greeting = cfg.resolve_greeting()
        opening_greeting = (
            (env_greeting if greeting_on else "")
            if ctx.direction == "inbound"
            else prompt_cfg.get_greeting(ctx.state.preferred_language)
        )
        session_cfg = PipelineSessionConfig(
            call_id=call_id,
            encoding=cfg.VOBIZ_STREAM_ENCODING,
            in_sample_rate=cfg.VOBIZ_STREAM_SAMPLE_RATE,
            out_sample_rate=cfg.VOBIZ_OUTPUT_SAMPLE_RATE,
            tts_sample_rate=cfg.SARVAM_TTS_SAMPLE_RATE,
            initial_tts_language=greet_tts_lang if ctx.direction == "inbound" else ctx.state.active_tts_language,
            greeting_text=opening_greeting,
            system_instruction=system_prompt,
            max_duration_seconds=cfg.CALL_MAX_DURATION,
            inactivity_timeout_seconds=cfg.CALL_INACTIVITY_TIMEOUT_SEC,
            use_vad=False if pipeline_runner_factory is not None else True,
            auto_hang_up=False,
            end_on_error=True,
            fallback_error_text=prompt_cfg.get_fallback("service_error", ctx.state.preferred_language),
        )

        if pipeline_runner_factory is not None:
            runner = pipeline_runner_factory(ctx)
            # Wire callbacks if caller did not bind custom ones
            if runner._on_inbound_audio is None:
                runner._on_inbound_audio = _on_inbound
            if runner._on_outbound_audio is None:
                runner._on_outbound_audio = _on_outbound
            if runner._on_turn is None:
                runner._on_turn = _on_turn
            if runner._on_error is None:
                runner._on_error = _on_error
            if getattr(runner, "_state_guidance_provider", None) is None:
                runner._state_guidance_provider = _live_guidance
            if getattr(runner, "_tts_language_provider", None) is None:
                runner._tts_language_provider = lambda: ctx.state.active_tts_language
        else:
            runner = VoicePipelineRunner(
                cfg,
                on_inbound_audio=_on_inbound,
                on_outbound_audio=_on_outbound,
                on_turn=_on_turn,
                on_error=_on_error,
                state_guidance_provider=_live_guidance,
                tts_language_provider=lambda: ctx.state.active_tts_language,
                on_user_turn_async=_on_user_turn_async,
                on_vad_speech_end=_on_vad_speech_end,
                on_partial_transcript=_on_partial_transcript,
                on_stt_metrics=(
                    (lambda ts, proc_ms: ctx.latency_tracker.mark_stt_final(ts, proc_ms) if ctx.latency_tracker else None)
                ),
                latency_tracker=ctx.latency_tracker if cfg.VOICE_LATENCY_METRICS else None,
                on_worker_ready=_on_worker_ready,
            )

        session_result: PipelineSessionResult | None = None
        tools_schema = (
            ctx.toolkit.pipecat_tools_schema(compact=cfg.VOICE_STREAMING_ENABLED)
            if pipeline_runner_factory is None
            else None
        )
        try:
            session_result = await runner.run(
                websocket,
                session_cfg,
                stop_event=ctx.stop_event,
                tools_schema=tools_schema,
            )
        except WebSocketDisconnect:
            logger.info(f"WebSocket disconnected for call_id={call_id}")
        except asyncio.CancelledError:
            logger.info(f"WebSocket task cancelled for call_id={call_id}")
        except Exception as exc:
            logger.error(f"Unhandled WebSocket error for call_id={call_id}: {exc}")
        finally:
            dur = session_result.duration_seconds if session_result else 0.0
            tts_chars = sum(len(t["text"]) for t in (session_result.turns if session_result else []) if t["role"] == "agent")
            lead_ok = bool(ctx.state.lead_id)

            if cfg.RECORDING_ENABLED and rec_worker.is_enabled() and len(ctx.recording_pcm) > 0:
                wav_bytes = wrap_wav(bytes(ctx.recording_pcm), sample_rate=cfg.VOBIZ_STREAM_SAMPLE_RATE)
                rec_worker.enqueue_upload(call_id, wav_bytes, duration_seconds=dur)

            if cfg.LOCAL_RECORDING_ENABLED and ctx.local_recorder is not None and ctx.local_recorder.has_audio:
                local_wav = ctx.local_recorder.to_wav_bytes()
                if local_wav:
                    rec_dir = Path(cfg.LOCAL_RECORDINGS_DIR).resolve()
                    rec_path = (rec_dir / f"{call_id}.wav").resolve()
                    if rec_path.parent == rec_dir:
                        def _write_local() -> None:
                            rec_dir.mkdir(parents=True, exist_ok=True)
                            rec_path.write_bytes(local_wav)

                        await asyncio.to_thread(_write_local)
                        local_meta = RecordingMetadata(
                            call_id=call_id,
                            bucket="local-dev",
                            object_key=f"{call_id}.wav",
                            region="local",
                            retention_days=cfg.S3_RETENTION_DAYS,
                            upload_status="local_saved",
                            size_bytes=len(local_wav),
                            duration_seconds=dur,
                            uploaded_at=utc_now(),
                        )
                        await repo.save_recording_metadata(local_meta)
                        ev_mgr.enqueue(
                            CallEvent(
                                event_id=f"rec-local-{call_id}",
                                event_type="recording_ready",
                                call_id=call_id,
                                payload=local_meta.model_dump(mode="python"),
                            )
                        )

            call_summary = ctx.state.build_structured_summary()
            if ctx.state.lead_id:
                try:
                    await asyncio.wait_for(
                        ctx.toolkit.update_lead(
                            {
                                "lead_id": ctx.state.lead_id,
                                "interest_level": (
                                    ctx.state.lead_temperature
                                    if ctx.state.lead_temperature in ("hot", "warm", "cold", "unqualified")
                                    else None
                                ),
                                "notes": call_summary["summary"][:290],
                            }
                        ),
                        timeout=1.5,
                    )
                except Exception as exc:
                    logger.debug(f"Final lead summary sync skipped for call_id={call_id}: {exc}")

            usage_rec = await tracker.record_call_usage(
                call_id,
                telephony_duration_seconds=dur,
                stt_audio_duration_seconds=dur if (session_result and session_result.inbound_audio_bytes > 0) else 0.0,
                tts_characters=tts_chars,
                lead_successful=lead_ok,
            )

            ev_mgr.enqueue(
                CallEvent(
                    event_id=f"cost-{call_id}",
                    event_type="cost_update",
                    call_id=call_id,
                    payload=usage_rec.model_dump(mode="python"),
                )
            )
            latency_summary = (
                ctx.latency_tracker.summarize()
                if (cfg.VOICE_LATENCY_METRICS and ctx.latency_tracker is not None)
                else None
            )
            ev_mgr.enqueue(
                CallEvent(
                    event_id=f"end-{call_id}",
                    event_type="call_end",
                    call_id=call_id,
                    payload={
                        "status": "completed",
                        "disposition": ctx.state.disposition or (session_result.ended_reason if session_result else "completed"),
                        "lead_id": ctx.state.lead_id,
                        "lead_successful": lead_ok,
                        "duration_seconds": dur,
                        "preferred_language": ctx.state.preferred_language,
                        "call_summary": call_summary,
                        **({"latency_metrics": latency_summary} if latency_summary is not None else {}),
                    },
                )
            )
            session_mgr.close_session(call_id)
            try:
                if websocket.client_state.name == "CONNECTED":
                    await websocket.close(code=1000)
            except Exception:
                pass

    return app


def create_dev_server_app() -> FastAPI:
    """Development ASGI entrypoint with background event/recording workers enabled when configured."""
    return create_app(auto_start_workers=True)
