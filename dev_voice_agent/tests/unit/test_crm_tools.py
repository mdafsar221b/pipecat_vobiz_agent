"""Mocked unit tests for validated CRM backend tools and idempotency."""

from __future__ import annotations

import asyncio
import json

import httpx

from app.config import Settings
from app.conversation.state import CallState
from app.providers.crm_api import CRMAPIProvider
from app.providers.crm_contracts import SAMPLE_CRM_CONTRACT_EXAMPLES
from app.providers.vobiz_telephony import VobizTelephonyProvider
from app.tools.crm_tools import CRMToolkit


def _settings(**overrides) -> Settings:
    defaults = {
        "CRM_API_BASE_URL": "http://127.0.0.1:8090/api/v1",
        "CRM_API_TOKEN": "mock_crm_token",
        "CRM_TIMEOUT_SEC": 2.0,
        "CRM_MAX_RETRIES": 0,
        "VOBIZ_AUTH_ID": "MA_TEST",
        "VOBIZ_AUTH_TOKEN": "mock_vobiz_token",
        "VOBIZ_TRANSFER_NUMBER": "+919876543211",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def test_crm_tools_success_and_idempotent_deduplication() -> None:
    post_counts = {"leads": 0, "callbacks": 0, "site_visits": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/properties/search":
            return httpx.Response(200, json=SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"])
        if request.url.path == "/api/v1/properties/PROP-SHAD-001":
            prop = SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"]["properties"][0]
            return httpx.Response(200, json={"ok": True, "property": prop, "amenities": ["Clubhouse"]})
        if request.url.path == "/api/v1/leads" and request.method == "POST":
            post_counts["leads"] += 1
            return httpx.Response(201, json={"ok": True, "lead_id": "LEAD-001", "deduplicated": False})
        if request.url.path == "/api/v1/leads/LEAD-001" and request.method == "PATCH":
            return httpx.Response(200, json={"ok": True, "lead_id": "LEAD-001", "deduplicated": False})
        if request.url.path == "/api/v1/callbacks":
            post_counts["callbacks"] += 1
            return httpx.Response(201, json=SAMPLE_CRM_CONTRACT_EXAMPLES["schedule_callback"]["response"])
        if request.url.path == "/api/v1/site-visits":
            post_counts["site_visits"] += 1
            return httpx.Response(201, json=SAMPLE_CRM_CONTRACT_EXAMPLES["schedule_site_visit"]["response"])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cfg = _settings()
        state = CallState(call_id="call-tool-1", caller_phone="+919876543210")
        crm = CRMAPIProvider(cfg, http_client=client)
        toolkit = CRMToolkit(settings=cfg, state=state, crm_provider=crm)

        s_res = await toolkit.search_properties({"location": "Shadnagar", "budget": "25 lakhs"})
        assert s_res["ok"] is True
        assert len(state.property_search_results) == 1

        d_res = await toolkit.get_property_details({"property_id": "PROP-SHAD-001"})
        assert d_res["ok"] is True
        assert state.selected_property_id == "PROP-SHAD-001"

        l1 = await toolkit.create_lead({"name": "Ramesh", "location": "Shadnagar"})
        l2 = await toolkit.create_lead({"name": "Ramesh", "budget": "30 lakhs"})
        assert l1["ok"] is True and l1["lead_id"] == "LEAD-001"
        assert l2["ok"] is True and l2["deduplicated"] is True
        assert post_counts["leads"] == 1  # Never created a duplicate lead!

        cb1 = await toolkit.schedule_callback({"preferred_time": "Tomorrow 11:00 AM"})
        cb2 = await toolkit.schedule_callback({"preferred_time": "Tomorrow 11:00 AM"})
        assert cb1["ok"] is True and cb1["deduplicated"] is False
        assert cb2["ok"] is True and cb2["deduplicated"] is True
        assert post_counts["callbacks"] == 1
        assert state.callback_booking is not None and state.callback_booking.confirmed is True

        sv1 = await toolkit.schedule_site_visit(
            {"preferred_date": "2026-12-20", "customer_name": "Ramesh", "property_id": "PROP-SHAD-001"}
        )
        sv2 = await toolkit.schedule_site_visit(
            {"preferred_date": "2026-12-20", "customer_name": "Ramesh", "property_id": "PROP-SHAD-001"}
        )
        assert sv1["ok"] is True
        assert sv2["ok"] is True and sv2["deduplicated"] is True
        assert post_counts["site_visits"] == 1
        assert state.site_visit_booking is not None and state.site_visit_booking.confirmed is True


async def test_crm_tools_booking_never_confirmed_on_failure_or_timeout() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "server_error"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
        cfg = _settings()
        state = CallState(call_id="call-fail-1", caller_phone="+919876543210", name="Priya")
        crm = CRMAPIProvider(cfg, http_client=client)
        toolkit = CRMToolkit(settings=cfg, state=state, crm_provider=crm)

        cb_fail = await toolkit.schedule_callback({"preferred_time": "Tomorrow 5 PM"})
        assert cb_fail["ok"] is False
        assert state.callback_booking is None

        sv_fail = await toolkit.schedule_site_visit({"preferred_date": "2026-12-22"})
        assert sv_fail["ok"] is False
        assert state.site_visit_booking is None

    # Timeout test
    class SlowCRM(CRMAPIProvider):
        async def search_properties(self, query):
            await asyncio.sleep(0.3)
            return await super().search_properties(query)

    cfg_fast = _settings(CRM_TIMEOUT_SEC=0.05)
    state_t = CallState(call_id="call-timeout-1")
    toolkit_t = CRMToolkit(settings=cfg_fast, state=state_t, crm_provider=SlowCRM(cfg_fast))
    timeout_res = await toolkit_t.search_properties({"location": "Shadnagar"})
    assert timeout_res["ok"] is False
    assert timeout_res["status_code"] == 504


async def test_crm_tools_validation_unconfigured_and_missing_property() -> None:
    # Unconfigured CRM returns safe unavailable response
    unconf_cfg = _settings(CRM_API_TOKEN="your_crm_token_placeholder")
    state = CallState(call_id="call-unconf")
    toolkit_unconf = CRMToolkit(settings=unconf_cfg, state=state, crm_provider=None)
    res_unconf = await toolkit_unconf.search_properties({"location": "Shadnagar"})
    assert res_unconf["ok"] is False
    assert res_unconf["unavailable"] is True

    # Validation failures & missing property
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "property": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cfg = _settings()
        state2 = CallState(call_id="call-val")
        toolkit = CRMToolkit(settings=cfg, state=state2, crm_provider=CRMAPIProvider(cfg, http_client=client))

        bad_lead = await toolkit.create_lead({"phone": "123"})
        assert bad_lead["ok"] is False
        assert "validation_error" in bad_lead

        bad_sv = await toolkit.schedule_site_visit({"preferred_date": "2020-01-01", "customer_name": "Test"})
        assert bad_sv["ok"] is False
        assert "validation_error" in bad_sv

        not_found = await toolkit.get_property_details({"property_id": "PROP-UNKNOWN"})
        assert not_found["ok"] is False
        assert not_found["not_found"] is True


async def test_transfer_disabled_fallback_end_call_and_pipecat_tools_schema() -> None:
    cfg = _settings()
    state = CallState(call_id="call-handoff", caller_phone="+919876543210")
    telephony = VobizTelephonyProvider(cfg)
    ended_calls: list[tuple[str, str]] = []

    async def _on_end(disp: str, reason: str) -> None:
        ended_calls.append((disp, reason))

    toolkit = CRMToolkit(
        settings=cfg,
        state=state,
        telephony_provider=telephony,
        on_end_call=_on_end,
    )

    tr = await toolkit.transfer_to_agent({"reason": "Caller wants senior executive"})
    assert tr["ok"] is False
    assert tr["transfer_disabled"] is True
    assert tr["fallback_action"] == "schedule_callback"
    assert state.transfer_requested is True

    ec = await toolkit.end_call({"disposition": "opted_out", "reason": "Caller requested opt-out"})
    assert ec["ok"] is True
    assert state.opt_out_requested is True
    assert state.end_call_requested is True
    assert ended_calls == [("opted_out", "Caller requested opt-out")]

    from app.tools.crm_tools import TOOL_SPECS

    tools_schema = toolkit.pipecat_tools_schema()
    tool_names = {t.name for t in tools_schema.standard_tools}
    assert len(tools_schema.standard_tools) == len(TOOL_SPECS)
    assert {
        "search_properties",
        "search_projects",
        "get_property_details",
        "get_project_details",
        "search_available_plots",
        "get_plot_price",
        "get_plot_availability",
        "search_by_plot_size",
        "search_by_facing",
        "search_by_budget",
        "search_by_location",
        "search_knowledge_base",
        "find_existing_lead",
        "create_lead",
        "update_lead",
        "schedule_callback",
        "check_site_visit_availability",
        "schedule_site_visit",
        "transfer_to_agent",
        "create_sales_escalation",
        "end_call",
    } <= tool_names
