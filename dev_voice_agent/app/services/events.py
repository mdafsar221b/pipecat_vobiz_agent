"""Non-blocking asynchronous call event manager with backpressure and deduplication."""

from __future__ import annotations

import asyncio
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, Literal

from loguru import logger
from pydantic import BaseModel, Field

from app.db.models import (
    CallRecord,
    CallUsageAndCostRecord,
    LeadToolEventRecord,
    RecordingMetadata,
    TranscriptTurnRecord,
)
from app.db.repository import CallRepositoryProtocol

CallEventType = Literal[
    "call_start",
    "call_end",
    "transcript",
    "tool_result",
    "recording_ready",
    "cost_update",
]

EventHandler = Callable[["CallEvent"], Awaitable[None]]


class CallEvent(BaseModel):
    """Structured call lifecycle event dispatched off the real-time audio path."""

    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_type: CallEventType
    call_id: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CallEventManager:
    """Asynchronous bounded-queue event dispatcher that never blocks the audio pipeline."""

    def __init__(
        self,
        *,
        maxsize: int = 500,
        max_dedup_ids: int = 2048,
    ) -> None:
        self._queue: asyncio.Queue[CallEvent] = asyncio.Queue(maxsize=maxsize)
        self._max_dedup_ids = max_dedup_ids
        self._seen_event_ids: OrderedDict[str, None] = OrderedDict()
        self._handlers: dict[CallEventType, list[EventHandler]] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False

        self.enqueued_count = 0
        self.processed_count = 0
        self.duplicate_count = 0
        self.dropped_count = 0
        self.handler_error_count = 0

    def register_handler(self, event_type: CallEventType, handler: EventHandler) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    def _is_duplicate(self, event_id: str) -> bool:
        if event_id in self._seen_event_ids:
            return True
        self._seen_event_ids[event_id] = None
        while len(self._seen_event_ids) > self._max_dedup_ids:
            self._seen_event_ids.popitem(last=False)
        return False

    def enqueue(self, event: CallEvent) -> Literal["queued", "duplicate", "dropped_backpressure"]:
        """Enqueue an event synchronously without blocking the real-time audio loop."""
        if self._is_duplicate(event.event_id):
            self.duplicate_count += 1
            return "duplicate"
        try:
            self._queue.put_nowait(event)
            self.enqueued_count += 1
            return "queued"
        except asyncio.QueueFull:
            self.dropped_count += 1
            logger.warning(
                f"CallEventManager queue full (maxsize={self._queue.maxsize}); "
                f"dropped {event.event_type} for call {event.call_id}"
            )
            return "dropped_backpressure"

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._worker_loop())

    async def drain(self, timeout_sec: float = 2.0) -> None:
        """Wait for queued events to finish processing up to ``timeout_sec``."""
        if self._queue.empty():
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            logger.warning("CallEventManager drain timed out with pending events")

    async def stop(self, *, drain_timeout_sec: float = 2.0) -> None:
        self._running = False
        if self._worker_task is not None:
            await self.drain(timeout_sec=drain_timeout_sec)
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None

    async def _dispatch_event(self, event: CallEvent) -> None:
        handlers = self._handlers.get(event.event_type, [])
        for handler in handlers:
            try:
                await handler(event)
            except Exception as exc:
                self.handler_error_count += 1
                logger.error(
                    f"CallEventManager handler error on {event.event_type} ({event.call_id}): {exc}"
                )
        self.processed_count += 1

    async def _worker_loop(self) -> None:
        while self._running or not self._queue.empty():
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            try:
                await self._dispatch_event(event)
            finally:
                self._queue.task_done()


def wire_repository_handlers(
    manager: CallEventManager,
    repository: CallRepositoryProtocol,
) -> None:
    """Register standard non-blocking handlers writing call events to the dev repository."""

    async def _on_call_start(ev: CallEvent) -> None:
        rec = CallRecord(
            call_id=ev.call_id,
            direction=ev.payload.get("direction", "inbound"),
            caller_phone=ev.payload.get("caller_phone", ""),
            callee_phone=ev.payload.get("callee_phone", ""),
            status="in_progress",
            preferred_language=ev.payload.get("preferred_language", "hi"),
            metadata=ev.payload.get("metadata", {}),
        )
        await repository.upsert_call(rec)

    async def _on_call_end(ev: CallEvent) -> None:
        existing = await repository.get_call(ev.call_id)
        if existing is None:
            existing = CallRecord(call_id=ev.call_id)
        existing.status = ev.payload.get("status", "completed")
        existing.disposition = ev.payload.get("disposition", existing.disposition)
        existing.lead_id = ev.payload.get("lead_id", existing.lead_id)
        existing.lead_successful = bool(ev.payload.get("lead_successful", existing.lead_successful))
        existing.duration_seconds = float(ev.payload.get("duration_seconds", existing.duration_seconds))
        if ev.payload.get("preferred_language"):
            existing.preferred_language = str(ev.payload["preferred_language"])
        if isinstance(ev.payload.get("call_summary"), dict):
            summary_payload = dict(ev.payload["call_summary"])
            existing.metadata["call_summary"] = summary_payload
            existing.metadata["lead_temperature"] = summary_payload.get("lead_temperature")
            existing.metadata["primary_intent"] = summary_payload.get("primary_intent")
            existing.metadata["sales_escalation"] = summary_payload.get("sales_escalation")
        if isinstance(ev.payload.get("latency_metrics"), dict):
            existing.metadata["latency_metrics"] = dict(ev.payload["latency_metrics"])
        existing.ended_at = ev.timestamp
        await repository.upsert_call(existing)

    async def _on_transcript(ev: CallEvent) -> None:
        turn = TranscriptTurnRecord(
            turn_id=ev.event_id,
            role=ev.payload.get("role", "caller"),
            text=str(ev.payload.get("text", "")),
            language=str(ev.payload.get("language", "hi")),
            timestamp=ev.timestamp,
        )
        await repository.append_transcript_turn(ev.call_id, turn)

    async def _on_tool_result(ev: CallEvent) -> None:
        rec = LeadToolEventRecord(
            event_id=ev.event_id,
            call_id=ev.call_id,
            event_type=ev.event_type,
            tool_name=str(ev.payload.get("tool_name", "unknown")),
            ok=bool(ev.payload.get("ok", True)),
            payload=dict(ev.payload.get("result", {})),
            created_at=ev.timestamp,
        )
        await repository.record_tool_event(rec)

    async def _on_recording_ready(ev: CallEvent) -> None:
        meta = RecordingMetadata.model_validate(ev.payload)
        await repository.save_recording_metadata(meta)

    async def _on_cost_update(ev: CallEvent) -> None:
        usage = CallUsageAndCostRecord.model_validate(ev.payload)
        await repository.save_usage_cost(usage)

    manager.register_handler("call_start", _on_call_start)
    manager.register_handler("call_end", _on_call_end)
    manager.register_handler("transcript", _on_transcript)
    manager.register_handler("tool_result", _on_tool_result)
    manager.register_handler("recording_ready", _on_recording_ready)
    manager.register_handler("cost_update", _on_cost_update)
