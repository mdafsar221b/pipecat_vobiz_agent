"""Validated enterprise CRM and call-control tools for Ananya.

All project, plot, customer/lead, callback, site-visit, and escalation
operations go strictly through ``CRMProvider``. Direct database queries or
unverified confirmations are strictly disallowed.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from loguru import logger
from pydantic import BaseModel, Field, ValidationError

from app.compat import ensure_pipecat_windows_compat
from app.config import Settings, is_placeholder_secret
from app.conversation.state import (
    BookingConfirmation,
    CallState,
    normalize_facing,
    normalize_indian_phone,
    parse_budget_inr,
    parse_plot_size_sq_yards,
    validate_date_preference,
)
from app.providers.base import CRMProvider, TelephonyProvider, ToolHandler
from app.providers.crm_api import CRMAPIError
from app.providers.crm_contracts import (
    CallbackScheduleRequest,
    LeadCreateRequest,
    LeadUpdateRequest,
    PlotSearchQuery,
    PropertySearchQuery,
    SalesEscalationRequest,
    SiteVisitAvailabilityRequest,
    SiteVisitScheduleRequest,
)


class SearchPropertiesArgs(BaseModel):
    location: str | None = Field(default=None, max_length=120)
    property_type: str | None = Field(default=None, max_length=60)
    project_name: str | None = Field(default=None, max_length=120)
    budget: str | int | None = Field(default=None)
    plot_size: str | int | None = Field(default=None)
    purpose: Literal["investment", "personal_use", "both"] | None = None
    limit: int = Field(default=5, ge=1, le=10)


class GetPropertyDetailsArgs(BaseModel):
    property_id: str = Field(min_length=1, max_length=80)


class SearchAvailablePlotsArgs(BaseModel):
    project_name: str | None = Field(default="Vibhava", max_length=120)
    plot_size: str | int | None = Field(default=None)
    facing: str | None = Field(default=None, max_length=40)
    budget: str | int | None = Field(default=None)
    limit: int = Field(default=5, ge=1, le=10)


class GetPlotDetailsArgs(BaseModel):
    plot_id: str = Field(min_length=1, max_length=80)


class FindExistingLeadArgs(BaseModel):
    phone: str | None = Field(default=None, max_length=25)


class GetLeadHistoryArgs(BaseModel):
    lead_id: str | None = Field(default=None, max_length=80)


class CreateLeadArgs(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=25)
    preferred_language: Literal["hi", "te", "en", "mixed"] | None = None
    preferred_project: str | None = Field(default=None, max_length=120)
    property_type: str | None = Field(default=None, max_length=60)
    location: str | None = Field(default=None, max_length=120)
    budget: str | None = Field(default=None, max_length=60)
    plot_size: str | None = Field(default=None, max_length=60)
    preferred_facing: str | None = Field(default=None, max_length=40)
    payment_preference: str | None = Field(default=None, max_length=60)
    financing_interest: bool | None = None
    purpose: Literal["investment", "personal_use", "both", "unknown"] | None = None
    purchase_timeline: str | None = Field(default=None, max_length=80)
    buying_timeline: str | None = Field(default=None, max_length=80)
    current_location: str | None = Field(default=None, max_length=120)
    decision_makers: str | None = Field(default=None, max_length=120)
    interest_level: Literal["hot", "warm", "cold", "not_interested", "unqualified", "unknown"] = "warm"


class UpdateLeadArgs(BaseModel):
    lead_id: str | None = Field(default=None, max_length=80)
    name: str | None = Field(default=None, max_length=120)
    preferred_language: Literal["hi", "te", "en", "mixed"] | None = None
    preferred_project: str | None = Field(default=None, max_length=120)
    property_type: str | None = Field(default=None, max_length=60)
    location: str | None = Field(default=None, max_length=120)
    budget: str | None = Field(default=None, max_length=60)
    plot_size: str | None = Field(default=None, max_length=60)
    preferred_facing: str | None = Field(default=None, max_length=40)
    payment_preference: str | None = Field(default=None, max_length=60)
    financing_interest: bool | None = None
    purpose: Literal["investment", "personal_use", "both", "unknown"] | None = None
    purchase_timeline: str | None = Field(default=None, max_length=80)
    buying_timeline: str | None = Field(default=None, max_length=80)
    current_location: str | None = Field(default=None, max_length=120)
    decision_makers: str | None = Field(default=None, max_length=120)
    interest_level: Literal["hot", "warm", "cold", "not_interested", "unqualified", "unknown"] | None = None
    notes: str | None = Field(default=None, max_length=300)


class ScheduleCallbackArgs(BaseModel):
    preferred_time: str = Field(min_length=2, max_length=120)
    customer_name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=25)
    property_id: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=300)


class CheckSiteVisitAvailabilityArgs(BaseModel):
    project_name: str | None = Field(default="Vibhava", max_length=120)
    preferred_date: str = Field(min_length=2, max_length=80)
    preferred_time: str | None = Field(default=None, max_length=60)


class ScheduleSiteVisitArgs(BaseModel):
    preferred_date: str = Field(min_length=2, max_length=80)
    preferred_time: str | None = Field(default=None, max_length=60)
    customer_name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=25)
    property_id: str | None = Field(default=None, max_length=80)
    project_name: str | None = Field(default=None, max_length=120)
    visitor_count: int = Field(default=1, ge=1, le=20)
    pickup_required: bool = False
    notes: str | None = Field(default=None, max_length=300)


class TransferToAgentArgs(BaseModel):
    reason: str = Field(default="Customer requested human sales executive", max_length=200)
    target_number: str | None = Field(default=None, max_length=25)


class CreateSalesEscalationArgs(BaseModel):
    reason: str = Field(min_length=3, max_length=300)
    priority: Literal["normal", "high", "urgent"] = "high"
    customer_name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=25)
    notes: str | None = Field(default=None, max_length=300)


class SearchKnowledgeBaseArgs(BaseModel):
    query: str = Field(min_length=2, max_length=240)
    project_name: str | None = Field(default=None, max_length=120)
    category: str | None = Field(default=None, max_length=60)
    top_k: int = Field(default=4, ge=1, le=8)


class SearchByPlotSizeArgs(BaseModel):
    plot_size: str | int
    project_name: str | None = Field(default="Vibhava", max_length=120)
    facing: str | None = Field(default=None, max_length=40)


class SearchByFacingArgs(BaseModel):
    facing: str = Field(min_length=2, max_length=40)
    project_name: str | None = Field(default="Vibhava", max_length=120)
    plot_size: str | int | None = None


class SearchByBudgetArgs(BaseModel):
    budget: str | int
    project_name: str | None = Field(default=None, max_length=120)
    location: str | None = Field(default=None, max_length=120)


class SearchByLocationArgs(BaseModel):
    location: str = Field(min_length=2, max_length=120)
    property_type: str | None = Field(default=None, max_length=60)


class EndCallArgs(BaseModel):
    disposition: Literal[
        "interested",
        "not_interested",
        "callback_scheduled",
        "site_visit_requested",
        "wrong_number",
        "opted_out",
        "dropped",
        "unavailable",
    ]
    reason: str = Field(default="Call concluded", max_length=240)


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")[:40] or "default"


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "search_properties",
        "description": "Search verified Swargaseema ventures/properties (Vibhava, Thota Bangla, Ameya) by location, type, budget, or plot size.",
        "parameters": SearchPropertiesArgs.model_json_schema(),
    },
    {
        "name": "get_property_details",
        "description": "Retrieve verified venture/project specifications by property_id or project name (e.g. VIBHAVA-PLOTS-001).",
        "parameters": GetPropertyDetailsArgs.model_json_schema(),
    },
    {
        "name": "search_available_plots",
        "description": "Query live CRM plot inventory by size, facing, and budget. Never guess plots if live inventory returns unavailable.",
        "parameters": SearchAvailablePlotsArgs.model_json_schema(),
    },
    {
        "name": "get_plot_details",
        "description": "Fetch live details for an individual plot unit by plot_id.",
        "parameters": GetPlotDetailsArgs.model_json_schema(),
    },
    {
        "name": "find_existing_lead",
        "description": "Look up whether the caller phone number already exists in CRM as a returning customer or prior lead.",
        "parameters": FindExistingLeadArgs.model_json_schema(),
    },
    {
        "name": "get_lead_history",
        "description": "Retrieve prior interaction history for an existing lead_id.",
        "parameters": GetLeadHistoryArgs.model_json_schema(),
    },
    {
        "name": "create_lead",
        "description": "Create a qualified CRM lead for the caller once requirements or contact details are confirmed (deduplicated per call).",
        "parameters": CreateLeadArgs.model_json_schema(),
    },
    {
        "name": "update_lead",
        "description": "Update an existing CRM lead with newly confirmed caller requirements or qualification notes.",
        "parameters": UpdateLeadArgs.model_json_schema(),
    },
    {
        "name": "schedule_callback",
        "description": "Schedule a priority callback from a Swargaseema sales executive at the caller's preferred time.",
        "parameters": ScheduleCallbackArgs.model_json_schema(),
    },
    {
        "name": "check_site_visit_availability",
        "description": "Check live site visit slot availability before submitting a site visit request.",
        "parameters": CheckSiteVisitAvailabilityArgs.model_json_schema(),
    },
    {
        "name": "schedule_site_visit",
        "description": "Submit a Vibhava site visit request after collecting name, phone, preferred date/time, visitor count, and pickup preference.",
        "parameters": ScheduleSiteVisitArgs.model_json_schema(),
    },
    {
        "name": "transfer_to_agent",
        "description": "Attempt live handoff/transfer to a human sales executive, falling back cleanly to callback if transfer is unavailable.",
        "parameters": TransferToAgentArgs.model_json_schema(),
    },
    {
        "name": "create_sales_escalation",
        "description": "Log a complaint, complex legal/pricing dispute, or urgent human follow-up escalation in CRM.",
        "parameters": CreateSalesEscalationArgs.model_json_schema(),
    },
    {
        "name": "search_knowledge_base",
        "description": "Search uploaded Swargaseema PDF/DOCX/CSV/XLSX knowledge documents for verified project specs, facilities, financing, distances, and policies.",
        "parameters": SearchKnowledgeBaseArgs.model_json_schema(),
    },
    {
        "name": "search_projects",
        "description": "Search Swargaseema projects (Vibhava, Thota Bangla, Ameya) by criteria.",
        "parameters": SearchPropertiesArgs.model_json_schema(),
    },
    {
        "name": "get_project_details",
        "description": "Get detailed approved project specifications by project name or property_id.",
        "parameters": GetPropertyDetailsArgs.model_json_schema(),
    },
    {
        "name": "get_plot_price",
        "description": "Check live CRM price per sq yard and total plot price for a specific plot_id.",
        "parameters": GetPlotDetailsArgs.model_json_schema(),
    },
    {
        "name": "get_plot_availability",
        "description": "Check live CRM booking/availability status for a plot_id or plot criteria.",
        "parameters": SearchAvailablePlotsArgs.model_json_schema(),
    },
    {
        "name": "search_by_plot_size",
        "description": "Search CRM inventory and projects matching a caller's preferred plot size (e.g. 200, 300 sq yards).",
        "parameters": SearchByPlotSizeArgs.model_json_schema(),
    },
    {
        "name": "search_by_facing",
        "description": "Search CRM plot inventory matching a preferred facing (East, North, West, South, Corner).",
        "parameters": SearchByFacingArgs.model_json_schema(),
    },
    {
        "name": "search_by_budget",
        "description": "Search CRM plots and Swargaseema options within the caller's budget.",
        "parameters": SearchByBudgetArgs.model_json_schema(),
    },
    {
        "name": "search_by_location",
        "description": "Search Swargaseema properties and projects by location (e.g. Shadnagar, RRR, NH-44).",
        "parameters": SearchByLocationArgs.model_json_schema(),
    },
    {
        "name": "end_call",
        "description": "Conclude the call after speaking a polite closing line and recording final disposition.",
        "parameters": EndCallArgs.model_json_schema(),
    },
]


SLOW_CRM_ACKNOWLEDGEMENTS: dict[str, str] = {
    "te": "సరే అండి, ఒకసారి చెక్ చేస్తాను.",
    "hi": "जी सर, एक बार चेक करती हूँ।",
    "en": "Sure, let me check that for you.",
    "mixed": "Sure, ek second check karti hoon.",
}

SLOW_CRM_ACKNOWLEDGEMENTS_BY_OP: dict[str, dict[str, str]] = {
    "inventory": {
        "te": "సరే అండి, లైవ్ ప్లాట్ వివరాలు ఇప్పుడే చెక్ చేస్తున్నాను.",
        "hi": "जी सर, लाइव प्लॉट विवरण अभी चेक करती हूँ।",
        "en": "Sure, checking live plot availability right now.",
        "mixed": "Sure, ek second live inventory check karti hoon.",
    },
    "site_visit": {
        "te": "ఒక నిమిషం అండి, సైట్ విజిట్ స్లాట్స్ చెక్ చేస్తున్నాను.",
        "hi": "एक मिनट सर, साइट विज़िट स्लॉट चेक करती हूँ।",
        "en": "One moment, checking available site visit slots.",
        "mixed": "Ek minute, site visit slots check karti hoon.",
    },
    "callback": {
        "te": "ఒక నిమిషం అండి, మీ కాల్‌బ్యాక్ రిక్వెస్ట్ సేవ్ చేస్తున్నాను.",
        "hi": "एक मिनट सर, आपकी कॉलबैक रिक्वेस्ट सेव करती हूँ।",
        "en": "One moment, saving your callback request.",
        "mixed": "Ek minute, callback request save karti hoon.",
    },
    "lead": {
        "te": "సరే అండి, మీ వివరాలు ఒకసారి చెక్ చేస్తున్నాను.",
        "hi": "जी सर, आपकी डिटेल्स एक बार चेक करती हूँ।",
        "en": "One second, checking your details.",
        "mixed": "Ek second, aapki details check karti hoon.",
    },
}

_OP_ACK_CATEGORY: dict[str, str] = {
    "search_available_plots": "inventory",
    "get_plot_details": "inventory",
    "search_properties": "inventory",
    "check_site_visit_availability": "site_visit",
    "schedule_site_visit": "site_visit",
    "schedule_callback": "callback",
    "find_existing_lead": "lead",
}

COMPACT_VOICE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "search_properties",
        "search_available_plots",
        "find_existing_lead",
        "create_lead",
        "update_lead",
        "schedule_callback",
        "check_site_visit_availability",
        "schedule_site_visit",
        "search_knowledge_base",
        "create_sales_escalation",
        "transfer_to_agent",
        "end_call",
    }
)

_ACK_ELIGIBLE_OPERATIONS = frozenset(_OP_ACK_CATEGORY.keys())


class CRMToolkit:
    """Validated tool router bound cleanly to a single active ``CallState``."""

    def __init__(
        self,
        *,
        settings: Settings,
        state: CallState,
        crm_provider: CRMProvider | None = None,
        telephony_provider: TelephonyProvider | None = None,
        knowledge_service: Any | None = None,
        latency_tracker: Any | None = None,
        on_slow_crm_ack: Callable[[str], Awaitable[None]] | None = None,
        on_end_call: Callable[[str, str], Awaitable[None]] | None = None,
        on_tool_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._settings = settings
        self._state = state
        self._crm = crm_provider
        self._telephony = telephony_provider
        self._kb = knowledge_service
        self._latency_tracker = latency_tracker
        self._on_slow_crm_ack = on_slow_crm_ack
        self._on_end_call = on_end_call
        self._on_tool_event = on_tool_event
        self._idempotent_cache: dict[str, dict[str, Any]] = {}

    def _is_crm_configured(self) -> bool:
        if self._crm is None:
            return False
        if self._crm.__class__.__name__ == "CRMAPIProvider":
            token = self._settings.CRM_API_TOKEN.get_secret_value().strip()
            return bool(self._settings.CRM_API_BASE_URL.strip()) and not is_placeholder_secret(token)
        return True

    def _unavailable_response(self, tool_name: str) -> dict[str, Any]:
        self._state.record_tool_action(tool_name, False, {"crm_unavailable": True})
        return {
            "ok": False,
            "unavailable": True,
            "crm_unavailable": True,
            "error": (
                f"{tool_name} failed because the live CRM API is not configured. "
                "Do not fabricate data; offer a sales callback."
            ),
        }

    def _record_outcome(self, tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
        self._state.record_tool_action(
            tool_name,
            bool(result.get("ok")),
            {k: v for k, v in result.items() if k in {"lead_id", "callback_id", "site_visit_id", "escalation_id", "status", "found"}},
        )
        return result

    async def _call_crm_with_timeout(self, coro: Awaitable[Any], operation: str) -> Any:
        timeout_sec = max(1.0, float(self._settings.CRM_TIMEOUT_SEC))
        start_ts = time.perf_counter()
        ack_task: asyncio.Task[None] | None = None
        if (
            self._settings.SLOW_CRM_ACK_ENABLED
            and self._on_slow_crm_ack is not None
            and operation in _ACK_ELIGIBLE_OPERATIONS
            and self._crm is not None
            and self._crm.__class__.__name__ == "CRMAPIProvider"
        ):
            cat = _OP_ACK_CATEGORY.get(operation, "inventory")
            cat_map = SLOW_CRM_ACKNOWLEDGEMENTS_BY_OP.get(cat, SLOW_CRM_ACKNOWLEDGEMENTS)
            ack_msg = cat_map.get(self._state.preferred_language, cat_map.get("en", SLOW_CRM_ACKNOWLEDGEMENTS["en"]))
            delay_sec = max(0.2, float(self._settings.SLOW_CRM_ACK_DELAY_SEC))

            async def _delayed_ack() -> None:
                try:
                    await asyncio.sleep(delay_sec)
                    assert self._on_slow_crm_ack is not None
                    if self._latency_tracker is not None:
                        self._latency_tracker.mark_early_ack(ack_msg)
                    await self._on_slow_crm_ack(ack_msg)
                except asyncio.CancelledError:
                    return
                except Exception:
                    return

            ack_task = asyncio.create_task(_delayed_ack())

        try:
            return await asyncio.wait_for(coro, timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            raise CRMAPIError(f"CRM {operation} timed out after {timeout_sec}s", status_code=504) from exc
        finally:
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
            end_ts = time.perf_counter()
            if self._latency_tracker is not None:
                try:
                    self._latency_tracker.mark_crm(operation, start_ts=start_ts, end_ts=end_ts)
                except Exception:
                    pass

    async def search_properties(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchPropertiesArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        if not self._is_crm_configured():
            return self._unavailable_response("search_properties")

        max_budget = parse_budget_inr(args.budget) if args.budget is not None else self._state.budget_inr
        min_size = parse_plot_size_sq_yards(args.plot_size) if args.plot_size is not None else self._state.plot_size_sq_yards

        query = PropertySearchQuery(
            location=args.location or self._state.location,
            property_type=args.property_type or self._state.property_type,
            project_name=args.project_name or self._state.preferred_project,
            max_budget_inr=max_budget,
            min_size_sq_yards=min_size,
            purpose=args.purpose,
            limit=args.limit,
        )
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(self._crm.search_properties(query), "search_properties")
            props = [p.model_dump() for p in res.properties]
            self._state.property_search_results = props
            return self._record_outcome("search_properties", {"ok": True, "total": res.total, "properties": props})
        except CRMAPIError as exc:
            return self._record_outcome("search_properties", {"ok": False, "error": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            logger.error(f"Unexpected search_properties error: {exc}")
            return self._record_outcome("search_properties", {"ok": False, "error": "Failed to search properties."})

    async def search_projects(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.search_properties(raw_args)

    async def get_property_details(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = GetPropertyDetailsArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        if not self._is_crm_configured():
            return self._unavailable_response("get_property_details")

        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.get_property_details(args.property_id), "get_property_details"
            )
            if not res.ok or res.property is None:
                return self._record_outcome(
                    "get_property_details",
                    {"ok": False, "not_found": True, "error": "Verified property details unavailable."},
                )
            self._state.selected_property_id = res.property.property_id
            return self._record_outcome(
                "get_property_details",
                {
                    "ok": True,
                    "property": res.property.model_dump(),
                    "amenities": res.amenities,
                    "possession_timeline": res.possession_timeline,
                    "brochure_available": res.brochure_available,
                    "extra": res.extra,
                },
            )
        except CRMAPIError as exc:
            return self._record_outcome("get_property_details", {"ok": False, "error": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            logger.error(f"Unexpected get_property_details error: {exc}")
            return self._record_outcome("get_property_details", {"ok": False, "error": "Failed to fetch property details."})

    async def get_project_details(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.get_property_details(raw_args)

    async def search_available_plots(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchAvailablePlotsArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        if not self._is_crm_configured():
            return self._unavailable_response("search_available_plots")

        size_sq = parse_plot_size_sq_yards(args.plot_size) if args.plot_size is not None else self._state.plot_size_sq_yards
        facing = normalize_facing(args.facing) or self._state.preferred_facing
        max_budget = parse_budget_inr(args.budget) if args.budget is not None else self._state.budget_inr

        query = PlotSearchQuery(
            project_name=args.project_name or self._state.preferred_project or "Vibhava",
            size_sq_yards=size_sq,
            facing=facing,
            max_budget_inr=max_budget,
            limit=args.limit,
        )
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.search_available_plots(query), "search_available_plots"
            )
            return self._record_outcome("search_available_plots", res.model_dump())
        except CRMAPIError as exc:
            return self._record_outcome("search_available_plots", {"ok": False, "live_inventory_verified": False, "status": "unavailable", "error": str(exc)})
        except Exception as exc:
            logger.error(f"Unexpected search_available_plots error: {exc}")
            return self._record_outcome("search_available_plots", {"ok": False, "live_inventory_verified": False, "status": "unavailable", "error": "Plot search failed."})

    async def get_plot_details(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = GetPlotDetailsArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        if not self._is_crm_configured():
            return self._unavailable_response("get_plot_details")
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(self._crm.get_plot_details(args.plot_id), "get_plot_details")
            return self._record_outcome("get_plot_details", res.model_dump())
        except Exception as exc:
            return self._record_outcome("get_plot_details", {"ok": False, "status": "unavailable", "error": str(exc)})

    async def get_plot_price(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.get_plot_details(raw_args)

    async def get_plot_availability(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.search_available_plots(raw_args)

    async def search_by_plot_size(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchByPlotSizeArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        plot_res = await self.search_available_plots(
            {"project_name": args.project_name, "plot_size": args.plot_size, "facing": args.facing}
        )
        if plot_res.get("ok") and plot_res.get("plots"):
            return plot_res
        proj_res = await self.search_properties({"project_name": args.project_name, "plot_size": args.plot_size})
        return {
            "ok": False,
            "live_inventory_verified": False,
            "status": "unavailable",
            "plots": [],
            "projects_reference": proj_res.get("properties", []),
            "message": plot_res.get("message") or "Live unit inventory unavailable; offer a sales callback.",
        }

    async def search_by_facing(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchByFacingArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        return await self.search_available_plots(
            {"project_name": args.project_name, "facing": args.facing, "plot_size": args.plot_size}
        )

    async def search_by_budget(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchByBudgetArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        return await self.search_properties(
            {"budget": args.budget, "project_name": args.project_name, "location": args.location}
        )

    async def search_by_location(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchByLocationArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        return await self.search_properties({"location": args.location, "property_type": args.property_type})

    async def search_knowledge_base(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = SearchKnowledgeBaseArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        if self._kb is None:
            return self._record_outcome(
                "search_knowledge_base",
                {
                    "ok": False,
                    "hits": [],
                    "fallback_message": "క్షమించండి అండి, ఆ వివరాలను ఒకసారి మా టీమ్‌తో చెక్ చేసి మీకు తెలియజేస్తాను.",
                },
            )
        res = self._kb.query(
            args.query,
            project_name=args.project_name or self._state.preferred_project,
            category=args.category,
            top_k=args.top_k,
            use_semantic=True,
        )
        out = res.model_dump()
        if not res.hits:
            out["fallback_message"] = "క్షమించండి అండి, ఆ వివరాలను ఒకసారి మా టీమ్‌తో చెక్ చేసి మీకు తెలియజేస్తాను."
        return self._record_outcome("search_knowledge_base", out)

    async def find_existing_lead(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = FindExistingLeadArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        phone = normalize_indian_phone(args.phone or self._state.phone or self._state.caller_phone)
        if not phone:
            return {"ok": False, "validation_error": "Valid customer phone number is required."}
        if not self._is_crm_configured():
            return self._unavailable_response("find_existing_lead")
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(self._crm.find_existing_lead(phone), "find_existing_lead")
            if res.found and res.lead_id:
                self._state.lead_id = res.lead_id
                self._state.customer_id = res.customer_id
                self._state.is_existing_customer = True
                self._state.lead_qualification_status = "existing"
            return self._record_outcome("find_existing_lead", res.model_dump())
        except Exception as exc:
            return self._record_outcome("find_existing_lead", {"ok": False, "error": str(exc)})

    async def get_lead_history(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = GetLeadHistoryArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        lead_id = (args.lead_id or self._state.lead_id or "").strip()
        if not lead_id:
            return {"ok": False, "validation_error": "lead_id is required."}
        if not self._is_crm_configured():
            return self._unavailable_response("get_lead_history")
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(self._crm.get_lead_history(lead_id), "get_lead_history")
            return self._record_outcome("get_lead_history", res.model_dump())
        except Exception as exc:
            return self._record_outcome("get_lead_history", {"ok": False, "error": str(exc)})

    async def create_lead(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = CreateLeadArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        if not self._is_crm_configured():
            return self._unavailable_response("create_lead")

        phone = normalize_indian_phone(args.phone or self._state.phone or self._state.caller_phone)
        if not phone:
            return {"ok": False, "validation_error": "Valid customer phone number is required before creating a lead."}

        if args.name:
            self._state.set_field("name", args.name, status="confirmed")
        self._state.set_field("phone", phone, status="confirmed")
        for field_name in (
            "preferred_project",
            "property_type",
            "location",
            "budget",
            "plot_size",
            "preferred_facing",
            "payment_preference",
            "financing_interest",
            "purpose",
            "purchase_timeline",
            "buying_timeline",
            "current_location",
            "decision_makers",
        ):
            val = getattr(args, field_name)
            if val is not None:
                self._state.set_field(field_name, val, status="known")

        if self._state.lead_id:
            update_res = await self.update_lead(
                {
                    "lead_id": self._state.lead_id,
                    "name": args.name or self._state.name,
                    "preferred_language": args.preferred_language or self._state.preferred_language,
                    "preferred_project": self._state.preferred_project,
                    "property_type": self._state.property_type,
                    "location": self._state.location,
                    "budget": self._state.budget,
                    "plot_size": self._state.plot_size,
                    "preferred_facing": self._state.preferred_facing,
                    "payment_preference": self._state.payment_preference,
                    "financing_interest": self._state.financing_interest,
                    "purpose": self._state.purpose,
                    "buying_timeline": self._state.buying_timeline or self._state.purchase_timeline,
                    "interest_level": args.interest_level,
                }
            )
            if update_res.get("ok"):
                update_res["deduplicated"] = True
            return update_res

        idem_key = f"lead-{self._state.call_id}"
        if idem_key in self._idempotent_cache:
            return {**self._idempotent_cache[idem_key], "deduplicated": True}

        temp = self._state.compute_lead_temperature()
        req = LeadCreateRequest(
            name=self._state.name,
            phone=phone,
            preferred_language=args.preferred_language or self._state.preferred_language,
            preferred_project=self._state.preferred_project,
            property_type=self._state.property_type,
            location=self._state.location,
            budget=self._state.budget,
            plot_size=self._state.plot_size,
            preferred_facing=self._state.preferred_facing,
            payment_preference=self._state.payment_preference,
            financing_interest=self._state.financing_interest,
            purpose=self._state.purpose or "unknown",
            purchase_timeline=self._state.purchase_timeline,
            buying_timeline=self._state.buying_timeline,
            current_location=self._state.current_location,
            decision_makers=self._state.decision_makers,
            interest_level=args.interest_level,
            lead_temperature=temp,
            primary_intent=self._state.current_intent,
            callback_request=self._state.callback_preference,
            site_visit_request=self._state.site_visit_preference,
            call_id=self._state.call_id,
            call_source="inbound_ai" if self._state.call_direction == "inbound" else "outbound_ai",
        )

        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.create_lead(req, idempotency_key=idem_key), "create_lead"
            )
            if res.ok and res.lead_id:
                self._state.lead_id = res.lead_id
                self._state.lead_qualification_status = "qualified"
                self._state.call_status = "qualified"
            out = {"ok": res.ok, "lead_id": res.lead_id, "deduplicated": res.deduplicated}
            if res.ok:
                self._idempotent_cache[idem_key] = out
            return self._record_outcome("create_lead", out)
        except CRMAPIError as exc:
            return self._record_outcome("create_lead", {"ok": False, "error": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            logger.error(f"Unexpected create_lead error: {exc}")
            return self._record_outcome("create_lead", {"ok": False, "error": "Failed to create lead."})

    async def update_lead(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = UpdateLeadArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        if not self._is_crm_configured():
            return self._unavailable_response("update_lead")

        target_lead_id = (args.lead_id or self._state.lead_id or "").strip()
        if not target_lead_id:
            return {"ok": False, "validation_error": "lead_id is required when no lead exists for this call."}

        for field_name in (
            "name",
            "preferred_project",
            "property_type",
            "location",
            "budget",
            "plot_size",
            "preferred_facing",
            "payment_preference",
            "financing_interest",
            "purpose",
            "purchase_timeline",
            "buying_timeline",
            "current_location",
            "decision_makers",
        ):
            val = getattr(args, field_name)
            if val is not None:
                self._state.set_field(field_name, val, status="known")

        req = LeadUpdateRequest(
            name=args.name,
            preferred_language=args.preferred_language,
            preferred_project=args.preferred_project,
            property_type=args.property_type,
            location=args.location,
            budget=args.budget,
            plot_size=args.plot_size,
            preferred_facing=args.preferred_facing,
            payment_preference=args.payment_preference,
            financing_interest=args.financing_interest,
            purpose=args.purpose,
            purchase_timeline=args.purchase_timeline,
            buying_timeline=args.buying_timeline,
            current_location=args.current_location,
            decision_makers=args.decision_makers,
            interest_level=args.interest_level,
            lead_temperature=self._state.compute_lead_temperature(),
            primary_intent=self._state.current_intent,
            notes=args.notes,
        )
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.update_lead(target_lead_id, req), "update_lead"
            )
            return self._record_outcome(
                "update_lead",
                {"ok": res.ok, "lead_id": res.lead_id, "deduplicated": res.deduplicated},
            )
        except CRMAPIError as exc:
            return self._record_outcome("update_lead", {"ok": False, "error": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            logger.error(f"Unexpected update_lead error: {exc}")
            return self._record_outcome("update_lead", {"ok": False, "error": "Failed to update lead."})

    async def schedule_callback(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = ScheduleCallbackArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        valid_date, date_msg = validate_date_preference(args.preferred_time)
        if not valid_date:
            return {"ok": False, "validation_error": date_msg}

        phone = normalize_indian_phone(args.phone or self._state.phone or self._state.caller_phone)
        if not phone:
            return {"ok": False, "validation_error": "Valid customer phone number is required to schedule a callback."}

        if not self._is_crm_configured():
            return self._unavailable_response("schedule_callback")

        idem_key = f"cb-{self._state.call_id}-{_slug(args.preferred_time)}"
        if idem_key in self._idempotent_cache:
            return {**self._idempotent_cache[idem_key], "deduplicated": True}

        if args.customer_name:
            self._state.set_field("name", args.customer_name, status="confirmed")
        self._state.set_field("phone", phone, status="confirmed")
        self._state.callback_requested = True

        req = CallbackScheduleRequest(
            call_id=self._state.call_id,
            phone=phone,
            customer_name=self._state.name,
            preferred_time=date_msg,
            preferred_language=self._state.preferred_language,
            lead_id=self._state.lead_id,
            property_id=args.property_id or self._state.selected_property_id,
            notes=args.notes,
        )
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.schedule_callback(req, idempotency_key=idem_key), "schedule_callback"
            )
            if not res.ok:
                return self._record_outcome("schedule_callback", {"ok": False, "error": "CRM rejected callback booking."})
            self._state.set_field("callback_preference", res.scheduled_for, status="confirmed")
            self._state.callback_booking = BookingConfirmation(
                booking_id=res.callback_id,
                scheduled_for=res.scheduled_for,
                status=res.status,
                confirmed=True,
                pending_confirmation=(res.status != "scheduled"),
            )
            self._state.call_status = "callback_scheduled"
            out = {
                "ok": True,
                "callback_id": res.callback_id,
                "scheduled_for": res.scheduled_for,
                "status": res.status,
                "deduplicated": False,
            }
            self._idempotent_cache[idem_key] = out
            return self._record_outcome("schedule_callback", out)
        except CRMAPIError as exc:
            return self._record_outcome("schedule_callback", {"ok": False, "error": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            logger.error(f"Unexpected schedule_callback error: {exc}")
            return self._record_outcome("schedule_callback", {"ok": False, "error": "Failed to schedule callback."})

    async def create_callback_request(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.schedule_callback(raw_args)

    async def check_site_visit_availability(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = CheckSiteVisitAvailabilityArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}
        valid_date, date_msg = validate_date_preference(args.preferred_date)
        if not valid_date:
            return {"ok": False, "validation_error": date_msg}
        if not self._is_crm_configured():
            return self._unavailable_response("check_site_visit_availability")
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.check_site_visit_availability(
                    SiteVisitAvailabilityRequest(
                        project_name=args.project_name or "Vibhava",
                        preferred_date=date_msg,
                        preferred_time=args.preferred_time,
                    )
                ),
                "check_site_visit_availability",
            )
            return self._record_outcome("check_site_visit_availability", res.model_dump())
        except Exception as exc:
            return self._record_outcome("check_site_visit_availability", {"ok": False, "available": False, "status": "unavailable", "error": str(exc)})

    async def schedule_site_visit(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = ScheduleSiteVisitArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        valid_date, date_msg = validate_date_preference(args.preferred_date)
        if not valid_date:
            return {"ok": False, "validation_error": date_msg}

        cust_name = (args.customer_name or self._state.name or "").strip()
        if not cust_name:
            return {"ok": False, "validation_error": "Customer name is required before scheduling a site visit."}

        phone = normalize_indian_phone(args.phone or self._state.phone or self._state.caller_phone)
        if not phone:
            return {"ok": False, "validation_error": "Valid phone number is required before scheduling a site visit."}

        if not self._is_crm_configured():
            return self._unavailable_response("schedule_site_visit")

        idem_key = f"sv-{self._state.call_id}-{_slug(args.preferred_date)}-{_slug(args.property_id or 'any')}"
        if idem_key in self._idempotent_cache:
            return {**self._idempotent_cache[idem_key], "deduplicated": True}

        self._state.set_field("name", cust_name, status="confirmed")
        self._state.set_field("phone", phone, status="confirmed")
        self._state.set_field("visit_interest", True, status="confirmed")
        self._state.set_field("requested_visit_date", date_msg, status="confirmed")
        if args.preferred_time:
            self._state.set_field("requested_visit_time", args.preferred_time, status="confirmed")
        self._state.set_field("visitor_count", args.visitor_count, status="confirmed")
        self._state.set_field("pickup_requirement", args.pickup_required, status="confirmed")

        req = SiteVisitScheduleRequest(
            call_id=self._state.call_id,
            phone=phone,
            customer_name=cust_name,
            property_id=args.property_id or self._state.selected_property_id,
            project_name=args.project_name or self._state.preferred_project or "Vibhava",
            preferred_date=date_msg,
            preferred_time=args.preferred_time,
            visitor_count=args.visitor_count,
            pickup_required=args.pickup_required,
            lead_id=self._state.lead_id,
            notes=args.notes,
        )
        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.schedule_site_visit(req, idempotency_key=idem_key), "schedule_site_visit"
            )
            if not res.ok:
                return self._record_outcome("schedule_site_visit", {"ok": False, "error": "CRM rejected site visit request."})
            is_pending = res.status in ("requested", "pending", "pending_confirmation")
            self._state.set_field("site_visit_preference", res.scheduled_date, status="confirmed")
            self._state.site_visit_booking = BookingConfirmation(
                booking_id=res.site_visit_id,
                scheduled_for=res.scheduled_date,
                status=res.status,
                confirmed=True,
                pending_confirmation=is_pending,
            )
            self._state.call_status = "site_visit_requested"
            out = {
                "ok": True,
                "site_visit_id": res.site_visit_id,
                "scheduled_date": res.scheduled_date,
                "status": res.status,
                "pending_confirmation": is_pending,
                "deduplicated": False,
            }
            self._idempotent_cache[idem_key] = out
            return self._record_outcome("schedule_site_visit", out)
        except CRMAPIError as exc:
            return self._record_outcome("schedule_site_visit", {"ok": False, "error": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            logger.error(f"Unexpected schedule_site_visit error: {exc}")
            return self._record_outcome("schedule_site_visit", {"ok": False, "error": "Failed to schedule site visit."})

    async def create_site_visit_request(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.schedule_site_visit(raw_args)

    async def create_sales_escalation(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = CreateSalesEscalationArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        self._state.sales_escalation_requested = True
        self._state.escalation_reason = args.reason
        if not self._is_crm_configured():
            return self._unavailable_response("create_sales_escalation")

        phone = normalize_indian_phone(args.phone or self._state.phone or self._state.caller_phone)
        idem_key = f"esc-{self._state.call_id}-{_slug(args.reason)}"
        if idem_key in self._idempotent_cache:
            return {**self._idempotent_cache[idem_key], "deduplicated": True}

        try:
            assert self._crm is not None
            res = await self._call_crm_with_timeout(
                self._crm.create_sales_escalation(
                    SalesEscalationRequest(
                        call_id=self._state.call_id,
                        phone=phone,
                        customer_name=args.customer_name or self._state.name,
                        lead_id=self._state.lead_id,
                        reason=args.reason,
                        priority=args.priority,
                        notes=args.notes,
                    ),
                    idempotency_key=idem_key,
                ),
                "create_sales_escalation",
            )
            out = res.model_dump()
            out["deduplicated"] = False
            if res.ok:
                self._idempotent_cache[idem_key] = out
            return self._record_outcome("create_sales_escalation", out)
        except Exception as exc:
            return self._record_outcome("create_sales_escalation", {"ok": False, "error": str(exc)})

    async def transfer_to_agent(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = TransferToAgentArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        self._state.transfer_requested = True
        self._state.sales_escalation_requested = True
        self._state.escalation_reason = args.reason
        self._state.call_status = "transfer_requested"
        target = normalize_indian_phone(args.target_number or self._settings.VOBIZ_TRANSFER_NUMBER)

        if self._telephony is None or not target:
            return self._record_outcome(
                "transfer_to_agent",
                {
                    "ok": False,
                    "transfer_disabled": True,
                    "fallback_action": "schedule_callback",
                    "reason": args.reason,
                    "message": "Live transfer is unavailable; offer a priority callback from a human sales executive.",
                },
            )

        try:
            res = await self._telephony.transfer_call(self._state.call_id, target)
            return self._record_outcome(
                "transfer_to_agent",
                {
                    "ok": res.ok,
                    "call_id": res.call_id,
                    "status": res.status,
                    "target_number": target,
                },
            )
        except NotImplementedError as exc:
            return self._record_outcome(
                "transfer_to_agent",
                {
                    "ok": False,
                    "transfer_disabled": True,
                    "fallback_action": "schedule_callback",
                    "error": str(exc),
                },
            )
        except Exception as exc:
            logger.error(f"transfer_to_agent error: {exc}")
            return self._record_outcome(
                "transfer_to_agent",
                {
                    "ok": False,
                    "fallback_action": "schedule_callback",
                    "error": str(exc),
                },
            )

    async def request_human_handoff(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        return await self.transfer_to_agent(raw_args)

    async def end_call(self, raw_args: dict[str, Any]) -> dict[str, Any]:
        try:
            args = EndCallArgs.model_validate(raw_args)
        except ValidationError as exc:
            return {"ok": False, "validation_error": str(exc)}

        self._state.end_call_requested = True
        self._state.disposition = args.disposition
        self._state.call_outcome = args.disposition
        self._state.end_reason = args.reason
        if args.disposition == "opted_out":
            self._state.opt_out_requested = True
            self._state.lead_qualification_status = "opted_out"
            self._state.call_status = "opted_out"
        else:
            self._state.call_status = "ended"

        if self._on_end_call is not None:
            await self._on_end_call(args.disposition, args.reason)

        return self._record_outcome(
            "end_call",
            {
                "ok": True,
                "disposition": args.disposition,
                "reason": args.reason,
            },
        )

    def tool_handlers(self) -> dict[str, ToolHandler]:
        """Return mapping compatible with ``LLMProvider.execute_tool_calls``."""
        return {
            "search_properties": self.search_properties,
            "search_projects": self.search_projects,
            "get_property_details": self.get_property_details,
            "get_project_details": self.get_project_details,
            "search_available_plots": self.search_available_plots,
            "get_plot_details": self.get_plot_details,
            "get_plot_price": self.get_plot_price,
            "get_plot_availability": self.get_plot_availability,
            "search_by_plot_size": self.search_by_plot_size,
            "search_by_facing": self.search_by_facing,
            "search_by_budget": self.search_by_budget,
            "search_by_location": self.search_by_location,
            "search_knowledge_base": self.search_knowledge_base,
            "find_existing_lead": self.find_existing_lead,
            "get_lead_history": self.get_lead_history,
            "create_lead": self.create_lead,
            "update_lead": self.update_lead,
            "schedule_callback": self.schedule_callback,
            "create_callback_request": self.create_callback_request,
            "check_site_visit_availability": self.check_site_visit_availability,
            "schedule_site_visit": self.schedule_site_visit,
            "create_site_visit_request": self.create_site_visit_request,
            "transfer_to_agent": self.transfer_to_agent,
            "request_human_handoff": self.request_human_handoff,
            "create_sales_escalation": self.create_sales_escalation,
            "end_call": self.end_call,
        }

    def openai_tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI/Sarvam-compatible tool definitions."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": spec["parameters"],
                },
            }
            for spec in TOOL_SPECS
        ]

    def pipecat_tools_schema(self, *, compact: bool = False) -> Any:
        """Build Pipecat 1.17.0 ``ToolsSchema`` (compact=True prunes redundant schemas for lower TTFT)."""
        ensure_pipecat_windows_compat()
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
        from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
        from pipecat.services.llm_service import FunctionCallParams

        handlers = self.tool_handlers()
        schemas: list[FunctionSchema] = []

        for spec in TOOL_SPECS:
            tool_name = spec["name"]
            if compact and tool_name not in COMPACT_VOICE_TOOL_NAMES:
                continue
            params_schema = spec["parameters"]
            props = params_schema.get("properties", {})
            required = params_schema.get("required", [])
            handler_fn = handlers[tool_name]
            desc = spec["description"][:85] if compact else spec["description"]

            def _make_pipecat_handler(name: str, fn: ToolHandler):
                async def _wrapped(params: FunctionCallParams) -> None:
                    result = await fn(dict(params.arguments or {}))
                    if self._on_tool_event is not None:
                        try:
                            self._on_tool_event(name, result)
                        except Exception as exc:
                            logger.warning(f"Tool event hook error for {name}: {exc}")
                    await params.result_callback(result)

                return _wrapped

            schemas.append(
                FunctionSchema(
                    name=tool_name,
                    description=desc,
                    properties=props,
                    required=required,
                    handler=_make_pipecat_handler(tool_name, handler_fn),
                )
            )

        return ToolsSchema(standard_tools=schemas)
