"""Unit tests for low-latency streaming, speculative RAG, slow-CRM acks, and latency telemetry."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
import httpx

from app.api.dev_routes import create_dev_app
from app.config import Settings
from app.db.models import CallRecord
from app.db.repository import InMemoryCallRepository
from app.knowledge.service import KnowledgeBaseService
from app.knowledge.speculative import SpeculativeRAGPrefetcher
from app.pipeline.voice_pipeline import _TTSTextSanitizerAndLanguageRouter
from app.prompts.ananya_prompt import render_compact_voice_prompt
from app.providers.crm_api import CRMAPIProvider
from app.providers.crm_contracts import SAMPLE_CRM_CONTRACT_EXAMPLES
from app.services.latency import CallLatencyTracker, aggregate_turn_percentiles
from app.session_manager import CallSessionManager


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = {
        "APP_ENV": "testing",
        "API_BEARER_TOKEN": "test-latency-token-12345",
        "CRM_API_BASE_URL": "http://127.0.0.1:8090/api/v1",
        "CRM_API_TOKEN": "mock-crm-token-12345",
        "CRM_TIMEOUT_SEC": 2.0,
        "CRM_MAX_RETRIES": 0,
        "KNOWLEDGE_STORAGE_DIR": str(tmp_path / "kb"),
        "LOCAL_RECORDINGS_DIR": str(tmp_path / "recs"),
        "VOICE_STREAMING_ENABLED": True,
        "RAG_SPECULATIVE_PREFETCH": True,
        "RAG_CACHE_ENABLED": True,
        "RAG_TOP_K": 3,
        "RAG_MIN_RELEVANCE_SCORE": 0.05,
        "VOICE_LATENCY_METRICS": True,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.mark.asyncio
async def test_speculative_rag_prefetch_reuse_cancel_mismatch_and_invalidation(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    kb = KnowledgeBaseService(cfg)
    doc = await kb.upload_and_index(
        filename="vibhava_specs.txt",
        content=(
            b"Vibhava Sandalwood Farms is located near Shadnagar in Hyderabad.\n"
            b"Vibhava base plot price starts around Rs 14999 per square yard.\n"
            b"MUDA and RERA approvals apply to eligible phases."
        ),
        project_name="Vibhava",
        category="pricing",
    )
    prefetcher = SpeculativeRAGPrefetcher(cfg, kb)

    # 1. Partial transcript triggers prefetch and reuses cleanly on matching final
    prefetcher.on_partial_transcript("Vibhava plot price Shadnagar", preferred_project="Vibhava")
    await asyncio.sleep(0.05)
    res, cache_hit, spec_hit = await prefetcher.resolve_for_final(
        "Vibhava plot price Shadnagar entha?",
        preferred_project="Vibhava",
    )
    assert spec_hit is True
    assert cache_hit is True
    assert len(res.hits) >= 1
    assert "Vibhava" in prefetcher.format_context(res)

    # 2. Rapid partials cancel outdated prefetch task
    prefetcher.on_partial_transcript("Vibhava park clubhouse", preferred_project="Vibhava")
    first_task = prefetcher._inflight_task
    prefetcher.on_partial_transcript("Vibhava Shadnagar approvals MUDA RERA", preferred_project="Vibhava")
    await asyncio.sleep(0.05)
    assert first_task is not None and (first_task.cancelled() or first_task.done())

    # 3. Mismatched final transcript does NOT falsely claim speculative hit
    res_mismatch, _ch, spec_mismatch = await prefetcher.resolve_for_final(
        "Thota Bangla farmhouse sft details",
        preferred_project=None,
    )
    assert spec_mismatch is False

    # 4. Knowledge invalidation bumps version so stale cache is bypassed
    ver_before = kb.index_version
    await kb.delete_document(doc.document_id)
    assert kb.index_version > ver_before
    prefetcher.invalidate_cache()
    res_after, _ch2, spec_after = await prefetcher.resolve_for_final(
        "Vibhava plot price Shadnagar",
        preferred_project="Vibhava",
    )
    assert spec_after is False
    assert res_after.hits == []
    await prefetcher.close()


@pytest.mark.asyncio
async def test_no_dynamic_crm_inventory_caching(tmp_path: Path) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        payload = dict(SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"])
        payload["total"] = calls["count"]
        return httpx.Response(200, json=payload)

    cfg = _make_settings(tmp_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        crm = CRMAPIProvider(cfg, http_client=client)
        mgr = CallSessionManager(cfg)
        ctx = mgr.create_session("call-crm-nocache", crm_provider=crm)
        r1 = await ctx.toolkit.search_properties({"location": "Shadnagar"})
        r2 = await ctx.toolkit.search_properties({"location": "Shadnagar"})
        assert calls["count"] == 2
        assert r1["ok"] is True
        assert r2["ok"] is True
        mgr.close_session("call-crm-nocache")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tts_sentence_buffer_clause_flush_barge_in_and_language_switch(tmp_path: Path) -> None:
    from pipecat.frames.frames import (
        InterruptionFrame,
        LLMFullResponseEndFrame,
        LLMTextFrame,
        TTSUpdateSettingsFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    cfg = _make_settings(tmp_path)
    tracker = CallLatencyTracker("call-tts-buf")
    tracker.begin_turn()
    tracker.mark_llm_start()

    router = _TTSTextSanitizerAndLanguageRouter(
        cfg,
        initial_language="te-IN",
        enable_sentence_buffer=True,
        latency_tracker=tracker,
    )
    emitted: list[Any] = []

    async def _capture_push(frame: Any, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
        emitted.append(frame)

    router.push_frame = _capture_push  # type: ignore[method-assign]

    # Short tokens before sentence/clause >= 18 chars stay buffered (avoids tiny fragments)
    await router.process_frame(LLMTextFrame("నమస్తే "), FrameDirection.DOWNSTREAM)
    assert [f for f in emitted if isinstance(f, LLMTextFrame)] == []

    # Clause comma reaching >= 18 chars flushes immediately
    await router.process_frame(LLMTextFrame("అండి, ఇది విభవ గురించి, తర్వాత "), FrameDirection.DOWNSTREAM)
    flushed = [f for f in emitted if isinstance(f, LLMTextFrame)]
    assert len(flushed) == 1
    assert flushed[0].text == "నమస్తే అండి, ఇది విభవ గురించి,"
    assert tracker.current is not None and tracker.current.first_sentence_ready_ts is not None

    # Interruption clears remaining buffer cleanly without emitting duplicate trailing text
    await router.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
    assert router._buf == ""
    assert any(isinstance(f, InterruptionFrame) for f in emitted)

    # Switch to Hindi text triggers TTSUpdateSettingsFrame(hi-IN) synchronously before LLMTextFrame
    emitted.clear()
    await router.process_frame(LLMTextFrame("जी सर, आज का रेट बताती हूँ।"), FrameDirection.DOWNSTREAM)
    await router.process_frame(LLMFullResponseEndFrame(), FrameDirection.DOWNSTREAM)
    upd = [f for f in emitted if isinstance(f, TTSUpdateSettingsFrame)]
    txt = [f for f in emitted if isinstance(f, LLMTextFrame)]
    assert len(upd) == 1
    assert str(upd[0].settings["language"]).endswith("hi-IN")
    assert len(txt) == 1


@pytest.mark.asyncio
async def test_slow_crm_ack_fires_only_when_slow_and_cancels_when_fast(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    mgr = CallSessionManager(cfg)

    def make_transport(delay_sec: float) -> httpx.AsyncBaseTransport:
        class _DelayedTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                await asyncio.sleep(delay_sec)
                return httpx.Response(
                    200,
                    json=SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"],
                )

        return _DelayedTransport()

    # Fast CRM (<0.45s): zero slow acknowledgement
    acks_fast: list[str] = []
    client_fast = httpx.AsyncClient(transport=make_transport(0.02))
    try:
        ctx_fast = mgr.create_session("call-crm-fast", crm_provider=CRMAPIProvider(cfg, http_client=client_fast))

        async def _cap_fast(msg: str) -> None:
            acks_fast.append(msg)

        ctx_fast.slow_ack_sender = _cap_fast
        await ctx_fast.toolkit.search_properties({"location": "Shadnagar"})
        await asyncio.sleep(0.05)
        assert acks_fast == []
        mgr.close_session("call-crm-fast")
    finally:
        await client_fast.aclose()

    # Slow CRM (>0.45s): sends language-appropriate slow ack
    acks_slow: list[str] = []
    client_slow = httpx.AsyncClient(transport=make_transport(0.65))
    try:
        ctx_slow = mgr.create_session("call-crm-slow", crm_provider=CRMAPIProvider(cfg, http_client=client_slow))
        ctx_slow.state.preferred_language = "te"

        async def _cap_slow(msg: str) -> None:
            acks_slow.append(msg)

        ctx_slow.slow_ack_sender = _cap_slow
        await ctx_slow.toolkit.search_properties({"location": "Shadnagar"})
        assert len(acks_slow) == 1
        assert "చెక్" in acks_slow[0]
        mgr.close_session("call-crm-slow")
    finally:
        await client_slow.aclose()


@pytest.mark.asyncio
async def test_latency_tracker_isolation_percentiles_and_api_summary(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    repo = InMemoryCallRepository()

    t1 = CallLatencyTracker("call-a")
    base = time.perf_counter()
    t1.mark_vad_speech_end(base)
    t1.begin_turn(stt_final_ts=base + 0.10)
    t1.mark_rag(start_ts=base + 0.10, end_ts=base + 0.101, cache_hit=True, speculative_hit=True)
    t1.mark_llm_start(base + 0.102)
    t1.mark_llm_first_token(base + 0.452)
    t1.mark_first_sentence_ready(base + 0.482)
    t1.mark_tts_first_audio(base + 0.782)
    t1.mark_first_audio_delivered(base + 0.785)
    s1 = t1.summarize()

    assert s1["turn_count"] == 1
    m1 = s1["turns"][0]
    assert abs(m1["stt_finalization_ms"] - 100.0) < 0.2
    assert abs(m1["gemini_ttft_ms"] - 350.0) < 0.2
    assert abs(m1["tts_ttfa_ms"] - 300.0) < 0.2
    assert abs(m1["ttfab_ms"] - 785.0) < 0.2
    assert m1["rag_speculative_hit"] is True

    # Isolated second call must not mix turns
    t2 = CallLatencyTracker("call-b")
    t2.mark_vad_speech_end(base + 5.0)
    t2.begin_turn(stt_final_ts=base + 5.15)
    t2.mark_llm_start(base + 5.15)
    t2.mark_llm_first_token(base + 5.65)
    t2.mark_first_sentence_ready(base + 5.70)
    t2.mark_tts_first_audio(base + 6.00)
    s2 = t2.summarize()
    assert len(s2["turns"]) == 1
    assert s2["turns"][0]["ttfab_ms"] == 1000.0

    await repo.upsert_call(CallRecord(call_id="call-a", metadata={"latency_metrics": s1}))
    await repo.upsert_call(CallRecord(call_id="call-b", metadata={"latency_metrics": s2}))

    pct = aggregate_turn_percentiles(s1["turns"] + s2["turns"])
    assert pct["ttfab_ms"]["p50"] == 785.0
    assert pct["ttfab_ms"]["p95"] == 1000.0
    assert pct["ttfab_ms"]["p99"] == 1000.0

    app = create_dev_app(settings=cfg, repository=repo)
    client = TestClient(app)
    resp = client.get(
        "/api/latency/summary",
        headers={"Authorization": f"Bearer {cfg.API_BEARER_TOKEN.get_secret_value()}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["calls_with_latency"] == 2
    assert body["total_turns"] == 2
    assert body["rag_cache_hit_rate"] == 0.5
    assert body["rag_speculative_hit_rate"] == 0.5


def test_compact_voice_prompt_is_concise_and_preserves_critical_rules() -> None:
    compact = render_compact_voice_prompt(call_direction="inbound")
    assert len(compact.split()) < 450
    assert "Ananya" in compact
    assert "Vibhava" in compact
    assert "Telugu" in compact
    assert "TRUTH & TOOLS PRIORITY" in compact
    assert "PERSONALITY & VOICE" in compact


def test_compact_tools_schema_tts_token_mode_and_stt_metrics(tmp_path: Path) -> None:
    from pipecat.services.tts_service import TextAggregationMode

    from app.conversation.state import CallState
    from app.providers.sarvam_tts import SarvamTTSProvider
    from app.tools.crm_tools import COMPACT_VOICE_TOOL_NAMES, CRMToolkit, TOOL_SPECS

    cfg = _make_settings(tmp_path)
    tk = CRMToolkit(settings=cfg, state=CallState(call_id="call-compact-tools"))
    full_schema = tk.pipecat_tools_schema(compact=False)
    compact_schema = tk.pipecat_tools_schema(compact=True)
    assert len(full_schema.standard_tools) == len(TOOL_SPECS)
    assert len(compact_schema.standard_tools) == len(COMPACT_VOICE_TOOL_NAMES)

    tts_svc = SarvamTTSProvider(cfg).build_pipecat_service(language="te-IN")
    assert tts_svc._text_aggregation_mode == TextAggregationMode.TOKEN
    assert tts_svc._settings.min_buffer_size == 30

    tracker = CallLatencyTracker("call-stt-proc")
    t0 = time.perf_counter()
    tracker.mark_vad_speech_end(t0)
    tracker.mark_stt_final(t0 + 0.16, proc_ms=138.4)
    tracker.begin_turn()
    tracker.mark_early_ack("సరే అండి, లైవ్ ప్లాట్ వివరాలు ఇప్పుడే చెక్ చేస్తున్నాను.", t0 + 0.45)
    summary = tracker.summarize()
    turn = summary["turns"][0]
    assert abs(turn["stt_finalization_ms"] - 160.0) < 0.5
    assert turn["stt_provider_proc_ms"] == 138.4
    assert abs(turn["early_ack_ms"] - 450.0) < 0.5


@pytest.mark.asyncio
async def test_slow_crm_ack_can_be_disabled(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path, SLOW_CRM_ACK_ENABLED=False, SLOW_CRM_ACK_DELAY_SEC=0.2)
    mgr = CallSessionManager(cfg)

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.35)
            return httpx.Response(200, json=SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"])

    acks: list[str] = []
    client = httpx.AsyncClient(transport=_SlowTransport())
    try:
        ctx = mgr.create_session("call-ack-off", crm_provider=CRMAPIProvider(cfg, http_client=client))

        async def _cap(msg: str) -> None:
            acks.append(msg)

        ctx.slow_ack_sender = _cap
        await ctx.toolkit.search_properties({"location": "Shadnagar"})
        assert acks == []
        mgr.close_session("call-ack-off")
    finally:
        await client.aclose()
