"""Per-turn real-time voice latency instrumentation and p50/p95/p99 aggregation."""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field


def compute_percentile(values: list[float], pct: float) -> float:
    """Compute linear nearest-rank percentile in milliseconds."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


class TurnLatencyTrace(BaseModel):
    """Exact timestamps and computed latencies for a single conversational turn."""

    turn_index: int
    caller_speech_end_ts: float | None = None
    vad_speech_end_ts: float | None = None
    stt_final_ts: float | None = None
    stt_provider_proc_ms: float | None = None
    rag_start_ts: float | None = None
    rag_end_ts: float | None = None
    rag_cache_hit: bool = False
    rag_speculative_hit: bool = False
    crm_start_ts: float | None = None
    crm_end_ts: float | None = None
    crm_tool_name: str | None = None
    early_ack_ms: float | None = None
    early_ack_text: str | None = None
    llm_start_ts: float | None = None
    llm_first_token_ts: float | None = None
    first_sentence_ready_ts: float | None = None
    tts_first_audio_ts: float | None = None
    first_audio_delivered_ts: float | None = None
    interrupted_ts: float | None = None
    turn_complete_ts: float | None = None

    def metrics_ms(self) -> dict[str, Any]:
        """Compute exact millisecond deltas separating provider latency from internal overhead."""
        speech_end = self.caller_speech_end_ts or self.vad_speech_end_ts or self.stt_final_ts
        stt_final_ms = (
            round((self.stt_final_ts - speech_end) * 1000.0, 2)
            if self.stt_final_ts and speech_end and self.stt_final_ts >= speech_end
            else None
        )
        rag_ms = (
            round((self.rag_end_ts - self.rag_start_ts) * 1000.0, 2)
            if self.rag_end_ts and self.rag_start_ts and self.rag_end_ts >= self.rag_start_ts
            else 0.0
        )
        crm_ms = (
            round((self.crm_end_ts - self.crm_start_ts) * 1000.0, 2)
            if self.crm_end_ts and self.crm_start_ts and self.crm_end_ts >= self.crm_start_ts
            else None
        )
        gemini_ttft_ms = (
            round((self.llm_first_token_ts - self.llm_start_ts) * 1000.0, 2)
            if self.llm_first_token_ts and self.llm_start_ts and self.llm_first_token_ts >= self.llm_start_ts
            else None
        )
        first_sentence_ms = (
            round((self.first_sentence_ready_ts - self.llm_start_ts) * 1000.0, 2)
            if self.first_sentence_ready_ts and self.llm_start_ts and self.first_sentence_ready_ts >= self.llm_start_ts
            else None
        )
        tts_ttfa_ms = (
            round((self.tts_first_audio_ts - (self.first_sentence_ready_ts or self.llm_first_token_ts)) * 1000.0, 2)
            if self.tts_first_audio_ts and (self.first_sentence_ready_ts or self.llm_first_token_ts)
            and self.tts_first_audio_ts >= (self.first_sentence_ready_ts or self.llm_first_token_ts or 0.0)
            else None
        )
        first_out = self.first_audio_delivered_ts or self.tts_first_audio_ts
        ttfab_ms = (
            round((first_out - speech_end) * 1000.0, 2)
            if first_out and speech_end and first_out >= speech_end
            else None
        )
        provider_sum = sum(
            v for v in (stt_final_ms, gemini_ttft_ms, tts_ttfa_ms, crm_ms) if v is not None
        )
        internal_app_ms = (
            round(max(0.0, ttfab_ms - provider_sum), 2)
            if ttfab_ms is not None
            else None
        )
        return {
            "turn_index": self.turn_index,
            "stt_finalization_ms": stt_final_ms,
            "stt_provider_proc_ms": self.stt_provider_proc_ms,
            "rag_ms": rag_ms,
            "rag_cache_hit": self.rag_cache_hit,
            "rag_speculative_hit": self.rag_speculative_hit,
            "crm_ms": crm_ms,
            "crm_tool_name": self.crm_tool_name,
            "early_ack_ms": self.early_ack_ms,
            "early_ack_text": self.early_ack_text,
            "gemini_ttft_ms": gemini_ttft_ms,
            "first_sentence_ms": first_sentence_ms,
            "tts_ttfa_ms": tts_ttfa_ms,
            "internal_app_ms": internal_app_ms,
            "ttfab_ms": ttfab_ms,
            "interrupted": self.interrupted_ts is not None,
        }


class CallLatencyTracker:
    """Isolated per-call turn latency recorder producing exact turn & call percentiles."""

    def __init__(self, call_id: str) -> None:
        self.call_id = call_id
        self.turns: list[TurnLatencyTrace] = []
        self._active_turn: TurnLatencyTrace | None = None
        self._last_vad_end_ts: float | None = None
        self._pending_stt_final_ts: float | None = None
        self._pending_stt_proc_ms: float | None = None

    def mark_vad_speech_end(self, ts: float | None = None) -> None:
        self._last_vad_end_ts = ts or time.perf_counter()

    def mark_stt_final(self, stt_final_ts: float | None = None, proc_ms: float | None = None) -> None:
        self._pending_stt_final_ts = stt_final_ts or time.perf_counter()
        self._pending_stt_proc_ms = proc_ms

    def begin_turn(self, *, stt_final_ts: float | None = None) -> TurnLatencyTrace:
        now = stt_final_ts or self._pending_stt_final_ts or time.perf_counter()
        trace = TurnLatencyTrace(
            turn_index=len(self.turns) + 1,
            caller_speech_end_ts=self._last_vad_end_ts or now,
            vad_speech_end_ts=self._last_vad_end_ts,
            stt_final_ts=now,
            stt_provider_proc_ms=self._pending_stt_proc_ms,
        )
        self._last_vad_end_ts = None
        self._pending_stt_final_ts = None
        self._pending_stt_proc_ms = None
        self._active_turn = trace
        self.turns.append(trace)
        return trace

    def mark_early_ack(self, phrase: str, ts: float | None = None) -> None:
        if self._active_turn is not None:
            anchor = self._active_turn.caller_speech_end_ts or self._active_turn.stt_final_ts
            now = ts or time.perf_counter()
            if anchor and now >= anchor:
                self._active_turn.early_ack_ms = round((now - anchor) * 1000.0, 2)
            self._active_turn.early_ack_text = phrase

    @property
    def current(self) -> TurnLatencyTrace | None:
        return self._active_turn

    def mark_rag(
        self,
        *,
        start_ts: float,
        end_ts: float,
        cache_hit: bool = False,
        speculative_hit: bool = False,
    ) -> None:
        if self._active_turn is not None:
            self._active_turn.rag_start_ts = start_ts
            self._active_turn.rag_end_ts = end_ts
            self._active_turn.rag_cache_hit = cache_hit
            self._active_turn.rag_speculative_hit = speculative_hit

    def mark_crm(self, tool_name: str, *, start_ts: float, end_ts: float) -> None:
        if self._active_turn is not None:
            self._active_turn.crm_tool_name = tool_name
            self._active_turn.crm_start_ts = start_ts
            self._active_turn.crm_end_ts = end_ts

    def mark_llm_start(self, ts: float | None = None) -> None:
        if self._active_turn is not None and self._active_turn.llm_start_ts is None:
            self._active_turn.llm_start_ts = ts or time.perf_counter()

    def mark_llm_first_token(self, ts: float | None = None) -> None:
        if self._active_turn is not None and self._active_turn.llm_first_token_ts is None:
            self._active_turn.llm_first_token_ts = ts or time.perf_counter()

    def mark_first_sentence_ready(self, ts: float | None = None) -> None:
        if self._active_turn is not None and self._active_turn.first_sentence_ready_ts is None:
            self._active_turn.first_sentence_ready_ts = ts or time.perf_counter()

    def mark_tts_first_audio(self, ts: float | None = None) -> None:
        if self._active_turn is not None and self._active_turn.tts_first_audio_ts is None:
            self._active_turn.tts_first_audio_ts = ts or time.perf_counter()

    def mark_first_audio_delivered(self, ts: float | None = None) -> None:
        if self._active_turn is not None and self._active_turn.first_audio_delivered_ts is None:
            self._active_turn.first_audio_delivered_ts = ts or time.perf_counter()

    def mark_interrupted(self, ts: float | None = None) -> None:
        if self._active_turn is not None:
            self._active_turn.interrupted_ts = ts or time.perf_counter()

    def mark_turn_complete(self, ts: float | None = None) -> None:
        if self._active_turn is not None:
            self._active_turn.turn_complete_ts = ts or time.perf_counter()

    def summarize(self) -> dict[str, Any]:
        """Return per-turn latencies plus exact p50/p95/p99 aggregates for this call."""
        per_turn = [t.metrics_ms() for t in self.turns]
        return {
            "call_id": self.call_id,
            "turn_count": len(per_turn),
            "turns": per_turn,
            "percentiles": aggregate_turn_percentiles(per_turn),
        }


def aggregate_turn_percentiles(turn_metrics: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Aggregate p50/p95/p99 across all measured latency dimensions."""
    keys = (
        "stt_finalization_ms",
        "stt_provider_proc_ms",
        "rag_ms",
        "crm_ms",
        "gemini_ttft_ms",
        "first_sentence_ms",
        "tts_ttfa_ms",
        "internal_app_ms",
        "ttfab_ms",
    )
    out: dict[str, dict[str, float]] = {}
    for k in keys:
        vals = [float(t[k]) for t in turn_metrics if t.get(k) is not None]
        if vals:
            out[k] = {
                "count": float(len(vals)),
                "p50": compute_percentile(vals, 50),
                "p95": compute_percentile(vals, 95),
                "p99": compute_percentile(vals, 99),
            }
    return out
