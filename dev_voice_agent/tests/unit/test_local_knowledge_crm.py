"""Unit tests for Swargaseema YAML knowledge base, LocalKnowledgeCRMProvider, and live tool wiring."""

from __future__ import annotations

from app.config import Settings
from app.conversation.state import CallState
from app.providers.factory import create_crm_provider
from app.providers.gemini_llm import GeminiLLMProvider
from app.providers.local_knowledge_crm import LocalKnowledgeCRMProvider
from app.tools.crm_tools import CRMToolkit


async def test_local_knowledge_crm_provider_search_details_and_bookings() -> None:
    cfg = Settings(_env_file=None, CRM_PROVIDER="local")
    provider = create_crm_provider(cfg)
    assert isinstance(provider, LocalKnowledgeCRMProvider)

    state = CallState(call_id="call-kb-1", caller_phone="+919876543210")
    events: list[tuple[str, dict]] = []
    toolkit = CRMToolkit(
        settings=cfg,
        state=state,
        crm_provider=provider,
        on_tool_event=lambda name, res: events.append((name, res)),
    )

    search_res = await toolkit.search_properties({"location": "Shadnagar"})
    assert search_res["ok"] is True
    assert search_res["total"] >= 1
    assert any("Shadnagar" in p["location"] for p in search_res["properties"])

    pid = search_res["properties"][0]["property_id"]
    details_res = await toolkit.get_property_details({"property_id": pid})
    assert details_res["ok"] is True
    assert details_res["property"]["property_id"] == pid
    assert len(details_res["amenities"]) >= 1

    lead1 = await toolkit.create_lead(
        {
            "name": "Ramesh",
            "phone": "9876543210",
            "location": "Shadnagar",
            "interest_level": "hot",
        }
    )
    assert lead1["ok"] is True
    assert lead1["lead_id"].startswith("DEV-LEAD-")

    lead2 = await toolkit.create_lead({"phone": "+919876543210", "location": "Shadnagar"})
    assert lead2["deduplicated"] is True
    assert lead2["lead_id"] == lead1["lead_id"]

    cb = await toolkit.schedule_callback({"phone": "+919876543210", "preferred_time": "2026-12-20 11:00"})
    assert cb["ok"] is True
    assert cb["callback_id"].startswith("DEV-CB-")

    sv = await toolkit.schedule_site_visit({"phone": "+919876543210", "preferred_date": "2026-12-21"})
    assert sv["ok"] is True
    assert sv["site_visit_id"].startswith("DEV-SV-")


async def test_pipecat_tools_schema_invokes_tool_event_callback() -> None:
    cfg = Settings(_env_file=None, CRM_PROVIDER="local")
    provider = LocalKnowledgeCRMProvider(cfg)
    state = CallState(call_id="call-kb-2", caller_phone="+919876543210")
    recorded_events: list[tuple[str, bool]] = []

    toolkit = CRMToolkit(
        settings=cfg,
        state=state,
        crm_provider=provider,
        on_tool_event=lambda name, res: recorded_events.append((name, bool(res.get("ok")))),
    )
    schema = toolkit.pipecat_tools_schema()
    search_fn = next(t for t in schema.standard_tools if t.name == "search_properties")

    captured: list[dict] = []

    class _FakeParams:
        arguments = {"location": "Shadnagar"}

        async def result_callback(self, payload):
            captured.append(payload)

    await search_fn._handler(_FakeParams())
    assert captured and captured[0]["ok"] is True
    assert recorded_events == [("search_properties", True)]


def test_gemini_pipecat_service_configures_zero_thinking_budget() -> None:
    cfg = Settings(
        _env_file=None,
        LLM_PROVIDER="gemini",
        GEMINI_API_KEY="mock_gemini_key",
        GEMINI_MODEL="gemini-2.5-flash",
        GEMINI_THINKING_BUDGET=0,
    )
    service = GeminiLLMProvider(cfg).build_pipecat_service(system_instruction="Be concise.")
    assert service._settings.thinking.thinking_budget == 0

    cfg3 = Settings(
        _env_file=None,
        LLM_PROVIDER="gemini",
        GEMINI_API_KEY="mock_gemini_key",
        GEMINI_MODEL="gemini-3.5-flash-lite",
    )
    svc3 = GeminiLLMProvider(cfg3).build_pipecat_service(system_instruction="Be concise.")
    assert svc3._settings.thinking.thinking_level == "minimal"
