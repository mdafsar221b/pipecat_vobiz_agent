"""Documented, configurable REST contracts and sample schemas for CRMAPIProvider."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


class PropertySearchQuery(BaseModel):
    """Input criteria for ``CRMProvider.search_properties`` / ``search_projects``."""

    location: str | None = Field(default=None, description="Preferred corridor/area, e.g. Shadnagar")
    property_type: str | None = Field(default=None, description="e.g. open_plot, thota_bangla, house")
    project_name: str | None = Field(default=None, description="e.g. Vibhava, Ameya")
    min_budget_inr: int | None = Field(default=None, ge=0)
    max_budget_inr: int | None = Field(default=None, ge=0)
    min_size_sq_yards: int | None = Field(default=None, ge=0)
    max_size_sq_yards: int | None = Field(default=None, ge=0)
    purpose: Literal["investment", "personal_use", "both"] | None = None
    limit: int = Field(default=5, ge=1, le=20)


class PropertySummary(BaseModel):
    """Verified property/project record returned by CRM API or approved KB."""

    property_id: str
    project_name: str
    property_type: str
    location: str
    city: str = "Hyderabad"
    price_per_sq_yard_inr: int | None = None
    starting_price_inr: int | None = None
    available_sizes_sq_yards: list[int] = Field(default_factory=list)
    approvals: list[str] = Field(default_factory=list)
    rera_id: str | None = None
    availability_status: str = "available"
    highlights: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class PropertySearchResponse(BaseModel):
    """Response envelope from CRM property search endpoint."""

    ok: bool = True
    total: int = 0
    properties: list[PropertySummary] = Field(default_factory=list)


class PropertyDetailsResponse(BaseModel):
    """Detailed property record returned by ``get_property_details`` / ``get_project_details``."""

    ok: bool = True
    property: PropertySummary | None = None
    amenities: list[str] = Field(default_factory=list)
    possession_timeline: str | None = None
    brochure_available: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class PlotSearchQuery(BaseModel):
    """Criteria for plot-level inventory search."""

    project_name: str | None = "Vibhava"
    size_sq_yards: int | None = Field(default=None, ge=50, le=50000)
    facing: str | None = None
    min_budget_inr: int | None = Field(default=None, ge=0)
    max_budget_inr: int | None = Field(default=None, ge=0)
    limit: int = Field(default=5, ge=1, le=20)


class PlotSummary(BaseModel):
    """Individual plot unit record from live CRM inventory."""

    plot_id: str
    project_name: str
    plot_number: str
    size_sq_yards: int
    facing: str | None = None
    price_per_sq_yard_inr: int | None = None
    total_price_inr: int | None = None
    availability_status: str = "available"
    notes: str | None = None


class PlotSearchResponse(BaseModel):
    """Response envelope for live plot inventory lookups."""

    ok: bool = True
    live_inventory_verified: bool = False
    status: str = "available"
    total: int = 0
    plots: list[PlotSummary] = Field(default_factory=list)
    message: str | None = None


class PlotDetailsResponse(BaseModel):
    """Detailed single-plot record."""

    ok: bool = True
    live_inventory_verified: bool = False
    status: str = "available"
    plot: PlotSummary | None = None
    message: str | None = None


class LeadCreateRequest(BaseModel):
    """Lead creation payload matching required lead fields."""

    name: str | None = None
    phone: str = Field(min_length=7, max_length=20)
    preferred_language: Literal["hi", "te", "en", "mixed"] = "hi"
    preferred_project: str | None = None
    property_type: str | None = None
    location: str | None = None
    budget: str | None = None
    plot_size: str | None = None
    preferred_facing: str | None = None
    payment_preference: str | None = None
    financing_interest: bool | None = None
    purpose: Literal["investment", "personal_use", "both", "unknown"] = "unknown"
    purchase_timeline: str | None = None
    buying_timeline: str | None = None
    current_location: str | None = None
    decision_makers: str | None = None
    interest_level: Literal["hot", "warm", "cold", "not_interested", "unqualified", "unknown"] = "unknown"
    lead_temperature: Literal["hot", "warm", "cold", "unqualified", "unknown"] = "unknown"
    primary_intent: str | None = None
    callback_request: str | None = None
    site_visit_request: str | None = None
    call_id: str
    call_source: Literal["inbound_ai", "outbound_ai"] = "inbound_ai"
    call_summary: dict[str, Any] | None = None
    created_timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class LeadUpdateRequest(BaseModel):
    """Partial update payload for an existing CRM lead."""

    name: str | None = None
    preferred_language: Literal["hi", "te", "en", "mixed"] | None = None
    preferred_project: str | None = None
    property_type: str | None = None
    location: str | None = None
    budget: str | None = None
    plot_size: str | None = None
    preferred_facing: str | None = None
    payment_preference: str | None = None
    financing_interest: bool | None = None
    purpose: Literal["investment", "personal_use", "both", "unknown"] | None = None
    purchase_timeline: str | None = None
    buying_timeline: str | None = None
    current_location: str | None = None
    decision_makers: str | None = None
    interest_level: Literal["hot", "warm", "cold", "not_interested", "unqualified", "unknown"] | None = None
    lead_temperature: Literal["hot", "warm", "cold", "unqualified", "unknown"] | None = None
    primary_intent: str | None = None
    callback_request: str | None = None
    site_visit_request: str | None = None
    notes: str | None = None
    call_summary: dict[str, Any] | None = None


class LeadResponse(BaseModel):
    """Response envelope returned by CRM lead create/update endpoints."""

    ok: bool = True
    lead_id: str
    deduplicated: bool = False
    lead: dict[str, Any] = Field(default_factory=dict)


class LeadLookupResponse(BaseModel):
    """Response envelope for searching an existing customer/lead by phone or ID."""

    ok: bool = True
    found: bool = False
    lead_id: str | None = None
    customer_id: str | None = None
    lead: dict[str, Any] = Field(default_factory=dict)
    history: list[dict[str, Any]] = Field(default_factory=list)
    message: str | None = None


class CallbackScheduleRequest(BaseModel):
    """Payload for scheduling a human sales executive callback."""

    call_id: str
    phone: str = Field(min_length=7, max_length=20)
    customer_name: str | None = None
    preferred_time: str = Field(min_length=2, max_length=120)
    preferred_language: Literal["hi", "te", "en", "mixed"] = "hi"
    lead_id: str | None = None
    property_id: str | None = None
    notes: str | None = None


class CallbackScheduleResponse(BaseModel):
    """Response from CRM callback scheduling endpoint."""

    ok: bool = True
    callback_id: str
    scheduled_for: str
    status: str = "scheduled"


class SiteVisitAvailabilityRequest(BaseModel):
    """Payload for checking site-visit calendar availability."""

    project_name: str | None = "Vibhava"
    preferred_date: str
    preferred_time: str | None = None


class SiteVisitAvailabilityResponse(BaseModel):
    """Response from CRM site-visit slot availability check."""

    ok: bool = True
    available: bool = False
    status: str = "pending_confirmation"
    slots: list[str] = Field(default_factory=list)
    message: str | None = None


class SiteVisitScheduleRequest(BaseModel):
    """Payload for scheduling a customer site visit."""

    call_id: str
    phone: str = Field(min_length=7, max_length=20)
    customer_name: str = Field(min_length=1, max_length=120)
    property_id: str | None = None
    project_name: str | None = None
    preferred_date: str = Field(min_length=2, max_length=80)
    preferred_time: str | None = None
    visitor_count: int = Field(default=1, ge=1, le=20)
    pickup_required: bool = False
    lead_id: str | None = None
    notes: str | None = None


class SiteVisitScheduleResponse(BaseModel):
    """Response from CRM site visit scheduling endpoint."""

    ok: bool = True
    site_visit_id: str
    scheduled_date: str
    status: str = "requested"


class SalesEscalationRequest(BaseModel):
    """Payload for logging a complaint, complex enquiry, or human sales escalation."""

    call_id: str
    phone: str | None = None
    customer_name: str | None = None
    lead_id: str | None = None
    reason: str = Field(min_length=3, max_length=300)
    priority: Literal["normal", "high", "urgent"] = "high"
    notes: str | None = None


class SalesEscalationResponse(BaseModel):
    """Response envelope for sales escalation ticket creation."""

    ok: bool = True
    escalation_id: str
    status: str = "pending_executive_assignment"
    assigned_to: str | None = None
    message: str | None = None


# Sample mocked responses aligned with the CRM REST contract
SAMPLE_CRM_CONTRACT_EXAMPLES: dict[str, Any] = {
    "search_properties": {
        "method": "POST",
        "path": "/properties/search",
        "request": {
            "location": "Shadnagar",
            "property_type": "open_plot",
            "max_budget_inr": 2500000,
            "limit": 3,
        },
        "response": {
            "ok": True,
            "total": 1,
            "properties": [
                {
                    "property_id": "PROP-SHAD-001",
                    "project_name": "Swargaseema Sandalwood Meadows",
                    "property_type": "open_plot",
                    "location": "Shadnagar, Bangalore Highway",
                    "city": "Hyderabad",
                    "price_per_sq_yard_inr": 12500,
                    "starting_price_inr": 1875000,
                    "available_sizes_sq_yards": [150, 200, 250],
                    "approvals": ["DTCP", "RERA"],
                    "rera_id": "P02400000000",
                    "availability_status": "available",
                    "highlights": ["Gated layout", "24x7 security", "Highway frontage"],
                }
            ],
        },
    },
    "create_lead": {
        "method": "POST",
        "path": "/leads",
        "headers": {"Idempotency-Key": "lead-call-123"},
        "response": {"ok": True, "lead_id": "LEAD-001", "deduplicated": False},
    },
    "schedule_callback": {
        "method": "POST",
        "path": "/callbacks",
        "headers": {"Idempotency-Key": "cb-call-123"},
        "response": {
            "ok": True,
            "callback_id": "CB-001",
            "scheduled_for": "Tomorrow 11:00 AM",
            "status": "scheduled",
        },
    },
    "schedule_site_visit": {
        "method": "POST",
        "path": "/site-visits",
        "headers": {"Idempotency-Key": "sv-call-123"},
        "response": {
            "ok": True,
            "site_visit_id": "SV-001",
            "scheduled_date": "Sunday 10:30 AM",
            "status": "requested",
        },
    },
}
