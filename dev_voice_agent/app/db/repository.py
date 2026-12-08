"""Development-only persistence repositories (InMemory for tests, crm_testing_db for dev)."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Protocol

from loguru import logger

from app.config import Settings, is_placeholder_secret
from app.db.models import (
    CallRecord,
    CallTranscriptDocument,
    CallUsageAndCostRecord,
    LeadToolEventRecord,
    RecordingMetadata,
    TranscriptTurnRecord,
    utc_now,
)

ALLOWED_DEV_DATABASE = "crm_testing_db"


class CallRepositoryProtocol(Protocol):
    """Async repository contract shared by InMemoryCallRepository and DevMongoRepository."""

    async def upsert_call(self, record: CallRecord) -> None: ...
    async def get_call(self, call_id: str) -> CallRecord | None: ...
    async def list_calls(self, limit: int = 50) -> list[CallRecord]: ...
    async def append_transcript_turn(self, call_id: str, turn: TranscriptTurnRecord) -> None: ...
    async def get_transcript(self, call_id: str) -> CallTranscriptDocument | None: ...
    async def record_tool_event(self, event: LeadToolEventRecord) -> None: ...
    async def list_tool_events(self, call_id: str) -> list[LeadToolEventRecord]: ...
    async def save_recording_metadata(self, meta: RecordingMetadata) -> None: ...
    async def get_recording_metadata(self, call_id: str) -> RecordingMetadata | None: ...
    async def save_usage_cost(self, usage: CallUsageAndCostRecord) -> None: ...
    async def get_usage_cost(self, call_id: str) -> CallUsageAndCostRecord | None: ...
    async def list_usage_costs(self) -> list[CallUsageAndCostRecord]: ...


class InMemoryCallRepository:
    """Thread/async-safe in-memory repository used in unit tests and offline dev."""

    def __init__(self) -> None:
        self._calls: dict[str, CallRecord] = {}
        self._transcripts: dict[str, CallTranscriptDocument] = {}
        self._tool_events: dict[str, list[LeadToolEventRecord]] = {}
        self._recordings: dict[str, RecordingMetadata] = {}
        self._usage: dict[str, CallUsageAndCostRecord] = {}

    async def upsert_call(self, record: CallRecord) -> None:
        self._calls[record.call_id] = record.model_copy(deep=True)

    async def get_call(self, call_id: str) -> CallRecord | None:
        rec = self._calls.get(call_id)
        return rec.model_copy(deep=True) if rec else None

    async def list_calls(self, limit: int = 50) -> list[CallRecord]:
        items = sorted(self._calls.values(), key=lambda c: c.started_at, reverse=True)
        return [c.model_copy(deep=True) for c in items[: max(1, limit)]]

    async def append_transcript_turn(self, call_id: str, turn: TranscriptTurnRecord) -> None:
        doc = self._transcripts.setdefault(call_id, CallTranscriptDocument(call_id=call_id))
        doc.turns.append(turn.model_copy(deep=True))
        doc.updated_at = utc_now()

    async def get_transcript(self, call_id: str) -> CallTranscriptDocument | None:
        doc = self._transcripts.get(call_id)
        return doc.model_copy(deep=True) if doc else None

    async def record_tool_event(self, event: LeadToolEventRecord) -> None:
        bucket = self._tool_events.setdefault(event.call_id, [])
        if any(e.event_id == event.event_id for e in bucket):
            return
        bucket.append(event.model_copy(deep=True))

    async def list_tool_events(self, call_id: str) -> list[LeadToolEventRecord]:
        return [e.model_copy(deep=True) for e in self._tool_events.get(call_id, [])]

    async def save_recording_metadata(self, meta: RecordingMetadata) -> None:
        self._recordings[meta.call_id] = meta.model_copy(deep=True)

    async def get_recording_metadata(self, call_id: str) -> RecordingMetadata | None:
        meta = self._recordings.get(call_id)
        return meta.model_copy(deep=True) if meta else None

    async def save_usage_cost(self, usage: CallUsageAndCostRecord) -> None:
        self._usage[usage.call_id] = usage.model_copy(deep=True)

    async def get_usage_cost(self, call_id: str) -> CallUsageAndCostRecord | None:
        u = self._usage.get(call_id)
        return u.model_copy(deep=True) if u else None

    async def list_usage_costs(self) -> list[CallUsageAndCostRecord]:
        return [u.model_copy(deep=True) for u in self._usage.values()]


class DevMongoRepository:
    """Development-only MongoDB repository locked exclusively to ``crm_testing_db``.

    Never connects automatically during import or initialization. Callers must
    explicitly enable ``MONGODB_ENABLED=true``, supply a non-placeholder
    ``MONGODB_URI``, and invoke ``await repo.connect()``.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._settings = settings
        self._db_name = settings.MONGODB_DATABASE.strip()
        if self._db_name != ALLOWED_DEV_DATABASE:
            raise ValueError(
                f"DevMongoRepository only permits database '{ALLOWED_DEV_DATABASE}', got '{self._db_name}'."
            )
        self._client_factory = client_factory
        self._client: Any = None
        self._db: Any = None

    @property
    def is_connected(self) -> bool:
        return self._db is not None

    async def connect(self) -> None:
        """Validate development settings and open MongoDB connection explicitly."""
        if not self._settings.MONGODB_ENABLED:
            raise RuntimeError("MONGODB_ENABLED is false; refusing automatic MongoDB connection.")

        uri = self._settings.MONGODB_URI.get_secret_value().strip()
        if is_placeholder_secret(uri):
            raise ValueError("Explicit development MONGODB_URI is required before connecting.")
        if self._db_name != ALLOWED_DEV_DATABASE:
            raise ValueError(f"Refusing non-development database '{self._db_name}'.")

        def _open() -> tuple[Any, Any]:
            if self._client_factory is not None:
                client = self._client_factory(uri, serverSelectionTimeoutMS=5000)
            else:
                from pymongo import MongoClient

                client = MongoClient(uri, serverSelectionTimeoutMS=5000)
            db = client[self._db_name]
            return client, db

        self._client, self._db = await asyncio.to_thread(_open)
        logger.info(f"Connected DevMongoRepository to isolated database '{self._db_name}'")

    async def close(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            self._db = None
            await asyncio.to_thread(client.close)

    def _require_db(self) -> Any:
        if self._db is None:
            raise RuntimeError("DevMongoRepository is not connected. Call connect() first.")
        return self._db

    async def upsert_call(self, record: CallRecord) -> None:
        db = self._require_db()
        payload = record.model_dump(mode="python")
        await asyncio.to_thread(
            db["dev_calls"].update_one,
            {"call_id": record.call_id},
            {"$set": payload},
            upsert=True,
        )

    async def get_call(self, call_id: str) -> CallRecord | None:
        db = self._require_db()
        doc = await asyncio.to_thread(db["dev_calls"].find_one, {"call_id": call_id}, {"_id": 0})
        return CallRecord.model_validate(doc) if doc else None

    async def list_calls(self, limit: int = 50) -> list[CallRecord]:
        db = self._require_db()

        def _query() -> list[dict[str, Any]]:
            return list(
                db["dev_calls"]
                .find({}, {"_id": 0})
                .sort("started_at", -1)
                .limit(max(1, limit))
            )

        docs = await asyncio.to_thread(_query)
        return [CallRecord.model_validate(d) for d in docs]

    async def append_transcript_turn(self, call_id: str, turn: TranscriptTurnRecord) -> None:
        db = self._require_db()
        await asyncio.to_thread(
            db["dev_transcripts"].update_one,
            {"call_id": call_id},
            {
                "$push": {"turns": turn.model_dump(mode="python")},
                "$set": {"updated_at": utc_now()},
                "$setOnInsert": {"call_id": call_id},
            },
            upsert=True,
        )

    async def get_transcript(self, call_id: str) -> CallTranscriptDocument | None:
        db = self._require_db()
        doc = await asyncio.to_thread(db["dev_transcripts"].find_one, {"call_id": call_id}, {"_id": 0})
        return CallTranscriptDocument.model_validate(doc) if doc else None

    async def record_tool_event(self, event: LeadToolEventRecord) -> None:
        db = self._require_db()
        await asyncio.to_thread(
            db["dev_tool_events"].update_one,
            {"event_id": event.event_id},
            {"$setOnInsert": event.model_dump(mode="python")},
            upsert=True,
        )

    async def list_tool_events(self, call_id: str) -> list[LeadToolEventRecord]:
        db = self._require_db()

        def _query() -> list[dict[str, Any]]:
            return list(db["dev_tool_events"].find({"call_id": call_id}, {"_id": 0}))

        docs = await asyncio.to_thread(_query)
        return [LeadToolEventRecord.model_validate(d) for d in docs]

    async def save_recording_metadata(self, meta: RecordingMetadata) -> None:
        db = self._require_db()
        await asyncio.to_thread(
            db["dev_recordings"].update_one,
            {"call_id": meta.call_id},
            {"$set": meta.model_dump(mode="python")},
            upsert=True,
        )

    async def get_recording_metadata(self, call_id: str) -> RecordingMetadata | None:
        db = self._require_db()
        doc = await asyncio.to_thread(db["dev_recordings"].find_one, {"call_id": call_id}, {"_id": 0})
        return RecordingMetadata.model_validate(doc) if doc else None

    async def save_usage_cost(self, usage: CallUsageAndCostRecord) -> None:
        db = self._require_db()
        await asyncio.to_thread(
            db["dev_usage_costs"].update_one,
            {"call_id": usage.call_id},
            {"$set": usage.model_dump(mode="python")},
            upsert=True,
        )

    async def get_usage_cost(self, call_id: str) -> CallUsageAndCostRecord | None:
        db = self._require_db()
        doc = await asyncio.to_thread(db["dev_usage_costs"].find_one, {"call_id": call_id}, {"_id": 0})
        return CallUsageAndCostRecord.model_validate(doc) if doc else None

    async def list_usage_costs(self) -> list[CallUsageAndCostRecord]:
        db = self._require_db()

        def _query() -> list[dict[str, Any]]:
            return list(db["dev_usage_costs"].find({}, {"_id": 0}))

        docs = await asyncio.to_thread(_query)
        return [CallUsageAndCostRecord.model_validate(d) for d in docs]
