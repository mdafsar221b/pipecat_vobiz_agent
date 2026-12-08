"""Per-call isolated session context and lifecycle manager."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from loguru import logger

from app.audio.converter import DualTrackCallRecorder
from app.config import Settings
from app.conversation.manager import ConversationManager
from app.conversation.state import CallState
from app.knowledge.speculative import SpeculativeRAGPrefetcher
from app.providers.base import CRMProvider, TelephonyProvider
from app.services.latency import CallLatencyTracker
from app.tools.crm_tools import CRMToolkit


@dataclass
class CallSessionContext:
    """Strictly isolated per-call state, conversation manager, toolkit, and stop signal."""

    call_id: str
    direction: Literal["inbound", "outbound"]
    caller_phone: str
    state: CallState
    conversation_manager: ConversationManager
    toolkit: CRMToolkit
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    recording_pcm: bytearray = field(default_factory=bytearray)
    local_recorder: DualTrackCallRecorder | None = None
    started_at: float = field(default_factory=time.monotonic)
    active: bool = True
    ended_emitted: bool = False
    delayed_stop_task: asyncio.Task[None] | None = None
    latency_tracker: CallLatencyTracker | None = None
    rag_prefetcher: SpeculativeRAGPrefetcher | None = None
    slow_ack_sender: Callable[[str], Any] | None = None


class CallSessionManager:
    """Manages active per-call sessions without cross-call data leakage."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._sessions: dict[str, CallSessionContext] = {}
        self._metadata_by_call: dict[str, dict[str, str]] = {}

    def register_call_metadata(
        self,
        call_id: str,
        *,
        direction: Literal["inbound", "outbound"] = "inbound",
        caller_phone: str = "",
        callee_phone: str = "",
    ) -> None:
        self._metadata_by_call[call_id] = {
            "direction": direction,
            "caller_phone": caller_phone,
            "callee_phone": callee_phone,
        }

    def get_call_metadata(self, call_id: str) -> dict[str, str]:
        return dict(self._metadata_by_call.get(call_id, {}))

    def create_session(
        self,
        call_id: str,
        *,
        direction: Literal["inbound", "outbound"] | None = None,
        caller_phone: str | None = None,
        crm_provider: CRMProvider | None = None,
        telephony_provider: TelephonyProvider | None = None,
        knowledge_service: Any | None = None,
        on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> CallSessionContext:
        if call_id in self._sessions and self._sessions[call_id].active:
            raise ValueError(f"Active session already exists for call_id '{call_id}'.")

        meta = self._metadata_by_call.get(call_id, {})
        resolved_dir: Literal["inbound", "outbound"] = direction or (
            "outbound" if meta.get("direction") == "outbound" else "inbound"
        )
        resolved_phone = caller_phone if caller_phone is not None else meta.get("caller_phone", "")

        state = CallState(
            call_id=call_id,
            caller_phone=resolved_phone,
            call_direction=resolved_dir,
            preferred_language=self._settings.DEFAULT_LANGUAGE,
            active_tts_language=self._settings.DEFAULT_TTS_LANGUAGE,
            max_history_turns=self._settings.CONTEXT_MAX_TURNS,
        )
        conv_mgr = ConversationManager(state)
        stop_ev = asyncio.Event()
        holder: dict[str, Any] = {"ctx": None}

        async def _on_end_call(disposition: str, reason: str) -> None:
            ctx_ref = holder.get("ctx")
            if ctx_ref is not None and ctx_ref.delayed_stop_task is not None and not ctx_ref.delayed_stop_task.done():
                return

            async def _delayed_hangup() -> None:
                try:
                    # Allow LLM goodbye response + TTS playback to finish before closing transport
                    await asyncio.sleep(4.0)
                    if telephony_provider is not None:
                        try:
                            await telephony_provider.hangup_call(call_id)
                        except Exception as exc:
                            logger.debug(f"Telephony hangup after end_call skipped for {call_id}: {exc}")
                finally:
                    stop_ev.set()

            task = asyncio.create_task(_delayed_hangup())
            if ctx_ref is not None:
                ctx_ref.delayed_stop_task = task

        latency_tracker = CallLatencyTracker(call_id)
        rag_prefetcher = (
            SpeculativeRAGPrefetcher(self._settings, knowledge_service)
            if knowledge_service is not None
            else None
        )

        async def _slow_ack(msg: str) -> None:
            ctx_ref = holder.get("ctx")
            if ctx_ref is not None and ctx_ref.slow_ack_sender is not None:
                await ctx_ref.slow_ack_sender(msg)

        toolkit = CRMToolkit(
            settings=self._settings,
            state=state,
            crm_provider=crm_provider,
            telephony_provider=telephony_provider,
            knowledge_service=knowledge_service,
            latency_tracker=latency_tracker,
            on_slow_crm_ack=_slow_ack,
            on_end_call=_on_end_call,
            on_tool_event=on_tool_event,
        )
        local_rec = (
            DualTrackCallRecorder(sample_rate=self._settings.VOBIZ_STREAM_SAMPLE_RATE)
            if (self._settings.LOCAL_RECORDING_ENABLED or self._settings.RECORDING_ENABLED)
            else None
        )
        ctx = CallSessionContext(
            call_id=call_id,
            direction=resolved_dir,
            caller_phone=resolved_phone,
            state=state,
            conversation_manager=conv_mgr,
            toolkit=toolkit,
            stop_event=stop_ev,
            local_recorder=local_rec,
            latency_tracker=latency_tracker,
            rag_prefetcher=rag_prefetcher,
        )
        holder["ctx"] = ctx
        self._sessions[call_id] = ctx
        return ctx

    def get_session(self, call_id: str) -> CallSessionContext | None:
        return self._sessions.get(call_id)

    def terminate_session(self, call_id: str) -> bool:
        ctx = self._sessions.get(call_id)
        if ctx is None:
            return False
        ctx.active = False
        if ctx.delayed_stop_task is not None and not ctx.delayed_stop_task.done():
            ctx.delayed_stop_task.cancel()
        ctx.stop_event.set()
        return True

    def close_session(self, call_id: str) -> CallSessionContext | None:
        ctx = self._sessions.pop(call_id, None)
        self._metadata_by_call.pop(call_id, None)
        if ctx is not None:
            ctx.active = False
            if ctx.delayed_stop_task is not None and not ctx.delayed_stop_task.done():
                ctx.delayed_stop_task.cancel()
            if ctx.rag_prefetcher is not None and ctx.rag_prefetcher._inflight_task is not None:
                ctx.rag_prefetcher._inflight_task.cancel()
            ctx.stop_event.set()
            ctx.recording_pcm.clear()
            if ctx.local_recorder is not None:
                ctx.local_recorder.clear()
        return ctx

    async def shutdown_all(self) -> None:
        for call_id in list(self._sessions.keys()):
            self.terminate_session(call_id)
        self._sessions.clear()
        self._metadata_by_call.clear()

    def active_count(self) -> int:
        return sum(1 for ctx in self._sessions.values() if ctx.active)

    def active_call_ids(self) -> list[str]:
        return [cid for cid, ctx in self._sessions.items() if ctx.active]
