"""Mocked unit tests for CRMAPIProvider using httpx.MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from app.config import Settings
from app.providers.crm_api import CRMAPIError, CRMAPIProvider
from app.providers.crm_contracts import (
    CallbackScheduleRequest,
    LeadCreateRequest,
    LeadUpdateRequest,
    PropertySearchQuery,
    SAMPLE_CRM_CONTRACT_EXAMPLES,
    SiteVisitScheduleRequest,
)


def _dev_settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        CRM_API_BASE_URL="http://127.0.0.1:8090/api/v1",
        CRM_API_TOKEN="mock_crm_bearer_token",
        **overrides,
    )


async def test_crm_api_provider_all_operations_mocked() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer mock_crm_bearer_token"
        calls.append((request.method, request.url.path, request.headers.get("Idempotency-Key")))

        if request.url.path == "/api/v1/properties/search":
            return httpx.Response(200, json=SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"])
        if request.url.path == "/api/v1/properties/PROP-SHAD-001":
            prop = SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"]["properties"][0]
            return httpx.Response(
                200,
                json={"ok": True, "property": prop, "amenities": ["Clubhouse"], "brochure_available": True},
            )
        if request.url.path == "/api/v1/leads" and request.method == "POST":
            body = json.loads(request.content.decode())
            assert body["call_id"] == "call-123"
            return httpx.Response(201, json=SAMPLE_CRM_CONTRACT_EXAMPLES["create_lead"]["response"])
        if request.url.path == "/api/v1/leads/LEAD-001" and request.method == "PATCH":
            return httpx.Response(200, json={"ok": True, "lead_id": "LEAD-001", "deduplicated": False})
        if request.url.path == "/api/v1/callbacks":
            return httpx.Response(201, json=SAMPLE_CRM_CONTRACT_EXAMPLES["schedule_callback"]["response"])
        if request.url.path == "/api/v1/site-visits":
            return httpx.Response(201, json=SAMPLE_CRM_CONTRACT_EXAMPLES["schedule_site_visit"]["response"])
        return httpx.Response(404, json={"detail": "Not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        crm = CRMAPIProvider(_dev_settings(), http_client=client)

        search = await crm.search_properties(PropertySearchQuery(location="Shadnagar"))
        assert search.total == 1
        assert search.properties[0].property_id == "PROP-SHAD-001"

        details = await crm.get_property_details("PROP-SHAD-001")
        assert details.property is not None
        assert details.brochure_available is True

        lead = await crm.create_lead(LeadCreateRequest(phone="+919876543210", call_id="call-123"))
        assert lead.lead_id == "LEAD-001"

        updated = await crm.update_lead("LEAD-001", LeadUpdateRequest(interest_level="hot"))
        assert updated.ok is True

        cb = await crm.schedule_callback(
            CallbackScheduleRequest(call_id="call-123", phone="+919876543210", preferred_time="Tomorrow 11:00 AM")
        )
        assert cb.callback_id == "CB-001"

        sv = await crm.schedule_site_visit(
            SiteVisitScheduleRequest(
                call_id="call-123",
                phone="+919876543210",
                customer_name="Ramesh",
                preferred_date="Sunday 10:30 AM",
            )
        )
        assert sv.site_visit_id == "SV-001"

    assert any(path == "/api/v1/leads" and idem == "lead-call-123" for _, path, idem in calls)
    assert any(path == "/api/v1/callbacks" and idem == "cb-call-123" for _, path, idem in calls)
    assert any(path == "/api/v1/site-visits" and idem == "sv-call-123" for _, path, idem in calls)


async def test_crm_api_retries_on_5xx_and_raises_on_4xx() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if request.url.path.endswith("/properties/search") and attempts["count"] == 1:
            return httpx.Response(503, json={"error": "temporary"})
        if request.url.path.endswith("/properties/search"):
            return httpx.Response(200, json={"ok": True, "total": 0, "properties": []})
        return httpx.Response(400, json={"error": "bad_request"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        crm = CRMAPIProvider(_dev_settings(CRM_MAX_RETRIES=1), http_client=client)
        res = await crm.search_properties(PropertySearchQuery(location="Shadnagar"))
        assert res.ok is True
        assert attempts["count"] == 2

        with pytest.raises(CRMAPIError) as exc_info:
            await crm.get_property_details("UNKNOWN")
        assert exc_info.value.status_code == 400
