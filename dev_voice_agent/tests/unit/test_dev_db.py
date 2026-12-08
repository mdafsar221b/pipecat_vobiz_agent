"""Mocked unit tests for development database validation and disabled-by-default behavior."""

from __future__ import annotations

from typing import Any

import pytest

from app.config import Settings
from app.db.models import (
    CallRecord,
    CallUsageAndCostRecord,
    LeadToolEventRecord,
    RecordingMetadata,
    TranscriptTurnRecord,
)
from app.db.repository import DevMongoRepository, InMemoryCallRepository


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    def update_one(self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False) -> None:
        key, val = next(iter(filt.items()))
        existing = next((d for d in self.docs if d.get(key) == val), None)
        if existing is None and upsert:
            existing = dict(update.get("$setOnInsert", {}))
            existing[key] = val
            self.docs.append(existing)
        if existing is not None:
            for k, v in update.get("$set", {}).items():
                existing[k] = v
            for k, v in update.get("$push", {}).items():
                existing.setdefault(k, []).append(v)

    def find_one(self, filt: dict[str, Any], projection: dict[str, Any] | None = None) -> dict[str, Any] | None:
        key, val = next(iter(filt.items()))
        for d in self.docs:
            if d.get(key) == val:
                return dict(d)
        return None

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if not filt:
            return [dict(d) for d in self.docs]
        key, val = next(iter(filt.items()))
        return [dict(d) for d in self.docs if d.get(key) == val]


class _FakeDatabase:
    def __init__(self) -> None:
        self._cols: dict[str, _FakeCollection] = {}

    def __getitem__(self, name: str) -> _FakeCollection:
        return self._cols.setdefault(name, _FakeCollection())


class _FakeMongoClient:
    def __init__(self, uri: str, **kwargs: Any) -> None:
        self.uri = uri
        self.closed = False
        self._dbs: dict[str, _FakeDatabase] = {}

    def __getitem__(self, name: str) -> _FakeDatabase:
        return self._dbs.setdefault(name, _FakeDatabase())

    def close(self) -> None:
        self.closed = True


def _settings(**overrides) -> Settings:
    defaults = {
        "MONGODB_ENABLED": False,
        "MONGODB_URI": "",
        "MONGODB_DATABASE": "crm_testing_db",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def test_dev_mongo_repo_disabled_by_default_and_strict_db_validation() -> None:
    # Rejects any DB name other than crm_testing_db
    with pytest.raises(ValueError, match="crm_testing_db"):
        DevMongoRepository(_settings(MONGODB_DATABASE="crm_dev_db"))

    # Does NOT connect on init
    repo = DevMongoRepository(_settings())
    assert repo.is_connected is False

    # Refuses connect when MONGODB_ENABLED is False
    with pytest.raises(RuntimeError, match="MONGODB_ENABLED"):
        await repo.connect()

    # Refuses connect without explicit non-placeholder URI
    repo_no_uri = DevMongoRepository(_settings(MONGODB_ENABLED=True, MONGODB_URI="your_dev_mongodb_uri"))
    with pytest.raises(ValueError, match="MONGODB_URI"):
        await repo_no_uri.connect()


async def test_dev_mongo_repo_with_mocked_client() -> None:
    created_clients: list[_FakeMongoClient] = []

    def _factory(uri: str, **kwargs: Any) -> _FakeMongoClient:
        c = _FakeMongoClient(uri, **kwargs)
        created_clients.append(c)
        return c

    repo = DevMongoRepository(
        _settings(MONGODB_ENABLED=True, MONGODB_URI="mongodb://127.0.0.1:27017"),
        client_factory=_factory,
    )
    assert repo.is_connected is False
    await repo.connect()
    assert repo.is_connected is True
    assert len(created_clients) == 1

    await repo.upsert_call(CallRecord(call_id="c-1", caller_phone="+919876543210", status="in_progress"))
    loaded = await repo.get_call("c-1")
    assert loaded is not None and loaded.caller_phone == "+919876543210"

    await repo.append_transcript_turn("c-1", TranscriptTurnRecord(turn_id="t-1", role="caller", text="नमस्ते"))
    tr = await repo.get_transcript("c-1")
    assert tr is not None and len(tr.turns) == 1

    await repo.record_tool_event(LeadToolEventRecord(event_id="e-1", call_id="c-1", tool_name="create_lead"))
    assert len(await repo.list_tool_events("c-1")) == 1

    await repo.save_recording_metadata(RecordingMetadata(call_id="c-1", object_key="dev-recordings/c-1.wav"))
    assert (await repo.get_recording_metadata("c-1")) is not None

    await repo.save_usage_cost(CallUsageAndCostRecord(call_id="c-1", tts_characters=120))
    assert len(await repo.list_usage_costs()) == 1

    await repo.close()
    assert created_clients[0].closed is True


async def test_in_memory_repository_dedup_and_isolation() -> None:
    repo = InMemoryCallRepository()
    await repo.upsert_call(CallRecord(call_id="mem-1", status="initiated"))
    await repo.record_tool_event(LeadToolEventRecord(event_id="dup-1", call_id="mem-1", tool_name="search_properties"))
    await repo.record_tool_event(LeadToolEventRecord(event_id="dup-1", call_id="mem-1", tool_name="search_properties"))
    events = await repo.list_tool_events("mem-1")
    assert len(events) == 1
