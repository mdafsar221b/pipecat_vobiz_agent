"""Local Vibhava knowledge-backed CRM provider for dev testing (strictly no fabricated plot inventory)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import yaml

from app.providers.base import CRMProvider
from app.providers.crm_contracts import (
    CallbackScheduleRequest,
    CallbackScheduleResponse,
    LeadCreateRequest,
    LeadLookupResponse,
    LeadResponse,
    LeadUpdateRequest,
    PlotDetailsResponse,
    PlotSearchQuery,
    PlotSearchResponse,
    PropertyDetailsResponse,
    PropertySearchQuery,
    PropertySearchResponse,
    PropertySummary,
    SalesEscalationRequest,
    SalesEscalationResponse,
    SiteVisitAvailabilityRequest,
    SiteVisitAvailabilityResponse,
    SiteVisitScheduleRequest,
    SiteVisitScheduleResponse,
)

DEFAULT_KB_PATH = Path(__file__).resolve().parent.parent / "prompts" / "swargaseema_knowledge.yaml"


class LocalKnowledgeCRMProvider(CRMProvider):
    """Serves approved Vibhava project specs from YAML and persists dev leads/requests in memory.

    Never fabricates live plot inventory numbers or confirmed site-visit calendar bookings.
    """

    def __init__(
        self,
        settings_or_path: Any = None,
        *,
        knowledge_path: str | Path | None = None,
    ) -> None:
        resolved_path = knowledge_path
        if resolved_path is None and isinstance(settings_or_path, (str, Path)):
            resolved_path = settings_or_path
        kb_file = Path(resolved_path) if resolved_path else DEFAULT_KB_PATH
        raw = yaml.safe_load(kb_file.read_text(encoding="utf-8")) or {}
        self._projects: list[dict[str, Any]] = list(raw.get("projects") or [])
        self._leads: dict[str, dict[str, Any]] = {}
        self._phone_to_lead_id: dict[str, str] = {}
        self._callbacks: dict[str, dict[str, Any]] = {}
        self._site_visits: dict[str, dict[str, Any]] = {}
        self._escalations: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, Any] = {}

    def _to_summary(self, item: dict[str, Any]) -> PropertySummary:
        return PropertySummary(
            property_id=str(item["property_id"]),
            project_name=str(item["project_name"]),
            property_type=str(item["property_type"]),
            location=str(item["location"]),
            city=str(item.get("city") or "Hyderabad"),
            price_per_sq_yard_inr=item.get("price_per_sq_yard_inr"),
            starting_price_inr=item.get("starting_price_inr"),
            available_sizes_sq_yards=list(item.get("available_sizes_sq_yards") or []),
            approvals=list(item.get("approvals") or []),
            rera_id=item.get("rera_id"),
            availability_status=str(item.get("availability_status") or "check_crm_for_live_units"),
            highlights=list(item.get("highlights") or []),
            extra={k: v for k, v in item.items() if k not in {"property_id", "project_name", "property_type", "location", "city", "price_per_sq_yard_inr", "starting_price_inr", "available_sizes_sq_yards", "approvals", "rera_id", "availability_status", "highlights"}},
        )

    async def search_properties(self, query: PropertySearchQuery) -> PropertySearchResponse:
        loc_q = (query.location or "").strip().lower()
        type_q = (query.property_type or "").strip().lower()
        proj_q = (query.project_name or "").strip().lower()

        matches: list[PropertySummary] = []
        for item in self._projects:
            haystack = f"{item.get('location', '')} {item.get('project_name', '')} {item.get('venture_code', '')}".lower()
            if proj_q and proj_q not in haystack:
                continue
            if loc_q and loc_q not in haystack and "hyderabad" not in loc_q:
                continue
            if type_q and type_q != "all" and type_q not in str(item.get("property_type", "")).lower():
                continue
            if query.max_budget_inr is not None and item.get("starting_price_inr") is not None:
                if int(item["starting_price_inr"]) > query.max_budget_inr:
                    continue
            if query.min_size_sq_yards is not None and item.get("available_sizes_sq_yards"):
                if not any(int(s) >= query.min_size_sq_yards for s in item["available_sizes_sq_yards"]):
                    continue
            matches.append(self._to_summary(item))

        if not matches:
            matches = [self._to_summary(p) for p in self._projects]

        limited = matches[: query.limit]
        return PropertySearchResponse(ok=True, total=len(limited), properties=limited)

    async def get_property_details(self, property_id: str) -> PropertyDetailsResponse:
        pid = property_id.strip().lower()
        for item in self._projects:
            if (
                str(item.get("property_id", "")).lower() == pid
                or pid in str(item.get("project_name", "")).lower()
                or pid == str(item.get("venture_code", "")).lower()
            ):
                return PropertyDetailsResponse(
                    ok=True,
                    property=self._to_summary(item),
                    amenities=list(item.get("amenities") or []),
                    possession_timeline=item.get("possession_timeline"),
                    brochure_available=bool(item.get("brochure_available", False)),
                    extra={
                        "pricing_note": item.get("pricing_note"),
                        "total_acres": item.get("total_acres"),
                        "total_plots": item.get("total_plots"),
                    },
                )
        return PropertyDetailsResponse(ok=False, property=None)

    async def search_available_plots(self, query: PlotSearchQuery) -> PlotSearchResponse:
        # Strict guardrail: never fabricate live plot numbers or unit-level availability.
        return PlotSearchResponse(
            ok=False,
            live_inventory_verified=False,
            status="unavailable",
            total=0,
            plots=[],
            message=(
                "Live unit-by-unit plot availability and exact plot pricing require live CRM connection. "
                "Approved Vibhava reference plot sizes range from 166.66 to 500 sq yards; offer a senior sales callback."
            ),
        )

    async def get_plot_details(self, plot_id: str) -> PlotDetailsResponse:
        return PlotDetailsResponse(
            ok=False,
            live_inventory_verified=False,
            status="unavailable",
            plot=None,
            message="Live individual plot record is unavailable in local dev mode; verify with sales coordinator.",
        )

    async def find_existing_lead(self, phone: str) -> LeadLookupResponse:
        lid = self._phone_to_lead_id.get(phone.strip())
        if not lid or lid not in self._leads:
            return LeadLookupResponse(ok=True, found=False, message="No prior dev lead found for this phone number.")
        lead_doc = dict(self._leads[lid])
        return LeadLookupResponse(
            ok=True,
            found=True,
            lead_id=lid,
            customer_id=lead_doc.get("customer_id"),
            lead=lead_doc,
            history=list(lead_doc.get("_history") or []),
        )

    async def get_lead_history(self, lead_id: str) -> LeadLookupResponse:
        lead_doc = self._leads.get(lead_id)
        if not lead_doc:
            return LeadLookupResponse(ok=True, found=False, lead_id=lead_id, history=[])
        return LeadLookupResponse(
            ok=True,
            found=True,
            lead_id=lead_id,
            lead=dict(lead_doc),
            history=list(lead_doc.get("_history") or []),
        )

    async def create_lead(
        self,
        lead: LeadCreateRequest,
        *,
        idempotency_key: str | None = None,
    ) -> LeadResponse:
        if idempotency_key and idempotency_key in self._idempotency:
            prev = self._idempotency[idempotency_key]
            return LeadResponse(ok=True, lead_id=prev["lead_id"], deduplicated=True, lead=prev)

        existing_lid = self._phone_to_lead_id.get(lead.phone)
        if existing_lid and existing_lid in self._leads:
            self._leads[existing_lid].update(lead.model_dump(mode="json", exclude_none=True))
            return LeadResponse(
                ok=True,
                lead_id=existing_lid,
                deduplicated=True,
                lead=self._leads[existing_lid],
            )

        lead_id = f"DEV-LEAD-{uuid.uuid4().hex[:8].upper()}"
        record = lead.model_dump(mode="json")
        record["lead_id"] = lead_id
        record["customer_id"] = f"CUST-{uuid.uuid4().hex[:6].upper()}"
        record["_history"] = [{"event": "lead_created", "call_id": lead.call_id}]
        self._leads[lead_id] = record
        self._phone_to_lead_id[lead.phone] = lead_id
        if idempotency_key:
            self._idempotency[idempotency_key] = record
        return LeadResponse(ok=True, lead_id=lead_id, deduplicated=False, lead=record)

    async def update_lead(
        self,
        lead_id: str,
        updates: LeadUpdateRequest,
    ) -> LeadResponse:
        existing = self._leads.setdefault(lead_id, {"lead_id": lead_id, "_history": []})
        patch = updates.model_dump(mode="json", exclude_none=True)
        existing.update(patch)
        existing.setdefault("_history", []).append({"event": "lead_updated", "fields": list(patch.keys())})
        return LeadResponse(ok=True, lead_id=lead_id, deduplicated=False, lead=existing)

    async def schedule_callback(
        self,
        request: CallbackScheduleRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CallbackScheduleResponse:
        if idempotency_key and idempotency_key in self._idempotency:
            prev = self._idempotency[idempotency_key]
            return CallbackScheduleResponse(**prev)
        cb_id = f"DEV-CB-{uuid.uuid4().hex[:8].upper()}"
        payload = {
            "ok": True,
            "callback_id": cb_id,
            "scheduled_for": request.preferred_time,
            "status": "scheduled",
        }
        self._callbacks[cb_id] = payload
        if idempotency_key:
            self._idempotency[idempotency_key] = payload
        return CallbackScheduleResponse(**payload)

    async def check_site_visit_availability(
        self, request: SiteVisitAvailabilityRequest
    ) -> SiteVisitAvailabilityResponse:
        return SiteVisitAvailabilityResponse(
            ok=True,
            available=False,
            status="pending_confirmation",
            slots=[],
            message=(
                f"Live calendar confirmation for {request.preferred_date} is handled by our site coordinator; "
                "submit site visit request as pending_confirmation."
            ),
        )

    async def schedule_site_visit(
        self,
        request: SiteVisitScheduleRequest,
        *,
        idempotency_key: str | None = None,
    ) -> SiteVisitScheduleResponse:
        if idempotency_key and idempotency_key in self._idempotency:
            prev = self._idempotency[idempotency_key]
            return SiteVisitScheduleResponse(**prev)
        sv_id = f"DEV-SV-{uuid.uuid4().hex[:8].upper()}"
        when = (
            f"{request.preferred_date} {request.preferred_time}".strip()
            if request.preferred_time
            else request.preferred_date
        )
        payload = {
            "ok": True,
            "site_visit_id": sv_id,
            "scheduled_date": when,
            "status": "pending_confirmation",
        }
        self._site_visits[sv_id] = payload
        if idempotency_key:
            self._idempotency[idempotency_key] = payload
        return SiteVisitScheduleResponse(**payload)

    async def confirm_site_visit(
        self, site_visit_id: str, *, notes: str | None = None
    ) -> SiteVisitScheduleResponse:
        # Refuse fabricated live confirmations in local offline provider
        return SiteVisitScheduleResponse(
            ok=False,
            site_visit_id=site_visit_id,
            scheduled_date="",
            status="pending_confirmation",
        )

    async def update_site_visit_request(
        self, site_visit_id: str, updates: dict[str, Any]
    ) -> SiteVisitScheduleResponse:
        existing = self._site_visits.get(site_visit_id)
        if not existing:
            return SiteVisitScheduleResponse(
                ok=False,
                site_visit_id=site_visit_id,
                scheduled_date="",
                status="not_found",
            )
        new_when = str(updates.get("preferred_date") or existing["scheduled_date"])
        existing["scheduled_date"] = new_when
        return SiteVisitScheduleResponse(
            ok=True,
            site_visit_id=site_visit_id,
            scheduled_date=new_when,
            status="pending_confirmation",
        )

    async def create_sales_escalation(
        self,
        request: SalesEscalationRequest,
        *,
        idempotency_key: str | None = None,
    ) -> SalesEscalationResponse:
        if idempotency_key and idempotency_key in self._idempotency:
            prev = self._idempotency[idempotency_key]
            return SalesEscalationResponse(**prev)
        esc_id = f"DEV-ESC-{uuid.uuid4().hex[:8].upper()}"
        payload = {
            "ok": True,
            "escalation_id": esc_id,
            "status": "pending_executive_assignment",
            "assigned_to": None,
            "message": "Escalation logged cleanly for Swargaseema senior sales team.",
        }
        self._escalations[esc_id] = payload
        if idempotency_key:
            self._idempotency[idempotency_key] = payload
        return SalesEscalationResponse(**payload)
