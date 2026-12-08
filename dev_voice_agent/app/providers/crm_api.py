"""Configurable REST CRM API provider (zero assumptions about undocumented live routes)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx
from loguru import logger

from app.config import Settings, is_placeholder_secret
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
    SalesEscalationRequest,
    SalesEscalationResponse,
    SiteVisitAvailabilityRequest,
    SiteVisitAvailabilityResponse,
    SiteVisitScheduleRequest,
    SiteVisitScheduleResponse,
)


class CRMAPIError(RuntimeError):
    """Raised when the external CRM REST API returns an error or is unreachable."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class CRMContractConfig:
    """Configurable HTTP endpoint paths matching the external CRM REST service."""

    search_properties_path: str = "/properties/search"
    property_details_path_template: str = "/properties/{property_id}"
    search_plots_path: str = "/plots/search"
    plot_details_path_template: str = "/plots/{plot_id}"
    find_lead_path: str = "/leads/lookup"
    lead_history_path_template: str = "/leads/{lead_id}/history"
    create_lead_path: str = "/leads"
    update_lead_path_template: str = "/leads/{lead_id}"
    schedule_callback_path: str = "/callbacks"
    site_visit_availability_path: str = "/site-visits/availability"
    schedule_site_visit_path: str = "/site-visits"
    confirm_site_visit_path_template: str = "/site-visits/{site_visit_id}/confirm"
    update_site_visit_path_template: str = "/site-visits/{site_visit_id}"
    sales_escalation_path: str = "/escalations"


class CRMAPIProvider(CRMProvider):
    """Async REST CRM provider with strict timeouts, retries, and idempotency keys."""

    def __init__(
        self,
        settings: Settings,
        *,
        contract: CRMContractConfig | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._base_url = settings.CRM_API_BASE_URL.strip().rstrip("/")
        self._token = settings.CRM_API_TOKEN.get_secret_value().strip()
        self._contract = contract or CRMContractConfig()
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(timeout=self._settings.CRM_TIMEOUT_SEC)
        return self._owned_client

    def _ensure_configured(self) -> None:
        if not self._base_url or is_placeholder_secret(self._token):
            raise CRMAPIError(
                "CRM_API_BASE_URL or CRM_API_TOKEN is not configured; refusing unverified CRM call.",
                status_code=503,
            )

    def _headers(self, *, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_configured()
        url = f"{self._base_url}/{path.lstrip('/')}"
        client = self._get_client()
        max_attempts = 1 + max(0, int(self._settings.CRM_MAX_RETRIES))

        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                resp = await client.request(
                    method,
                    url,
                    json=json_body,
                    params=params,
                    headers=self._headers(idempotency_key=idempotency_key),
                    timeout=self._settings.CRM_TIMEOUT_SEC,
                )
                if resp.status_code >= 500:
                    raise CRMAPIError(f"CRM server error HTTP {resp.status_code}", status_code=resp.status_code)
                if resp.status_code >= 400:
                    raise CRMAPIError(f"CRM rejected request HTTP {resp.status_code}", status_code=resp.status_code)
                return resp.json() if resp.content else {}
            except (httpx.TimeoutException, httpx.TransportError, CRMAPIError) as exc:
                last_exc = exc
                status_code = exc.status_code if isinstance(exc, CRMAPIError) else None
                if status_code is not None and 400 <= status_code < 500:
                    raise
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(0.25 * (attempt + 1))
                    continue
                if isinstance(exc, CRMAPIError):
                    raise
                raise CRMAPIError(f"CRM network/timeout error: {exc}", status_code=504) from exc

        raise CRMAPIError(f"CRM request failed: {last_exc}")

    async def search_properties(self, query: PropertySearchQuery) -> PropertySearchResponse:
        data = await self._request_json(
            "POST",
            self._contract.search_properties_path,
            json_body=query.model_dump(exclude_none=True),
        )
        return PropertySearchResponse.model_validate(data)

    async def get_property_details(self, property_id: str) -> PropertyDetailsResponse:
        path = self._contract.property_details_path_template.format(property_id=property_id)
        data = await self._request_json("GET", path)
        return PropertyDetailsResponse.model_validate(data)

    async def search_available_plots(self, query: PlotSearchQuery) -> PlotSearchResponse:
        try:
            data = await self._request_json(
                "POST",
                self._contract.search_plots_path,
                json_body=query.model_dump(exclude_none=True),
            )
            parsed = PlotSearchResponse.model_validate(data)
            parsed.live_inventory_verified = True
            return parsed
        except CRMAPIError as exc:
            if exc.status_code in (404, 501):
                return PlotSearchResponse(
                    ok=False,
                    live_inventory_verified=False,
                    status="unavailable",
                    plots=[],
                    message="CRM plot-level inventory endpoint unavailable.",
                )
            raise

    async def get_plot_details(self, plot_id: str) -> PlotDetailsResponse:
        path = self._contract.plot_details_path_template.format(plot_id=plot_id)
        try:
            data = await self._request_json("GET", path)
            parsed = PlotDetailsResponse.model_validate(data)
            parsed.live_inventory_verified = True
            return parsed
        except CRMAPIError as exc:
            if exc.status_code in (404, 501):
                return PlotDetailsResponse(
                    ok=False,
                    live_inventory_verified=False,
                    status="unavailable",
                    message="CRM plot detail endpoint unavailable.",
                )
            raise

    async def find_existing_lead(self, phone: str) -> LeadLookupResponse:
        try:
            data = await self._request_json("GET", self._contract.find_lead_path, params={"phone": phone})
            return LeadLookupResponse.model_validate(data)
        except CRMAPIError as exc:
            if exc.status_code in (404, 501):
                return LeadLookupResponse(ok=True, found=False, message="No existing lead found.")
            raise

    async def get_lead_history(self, lead_id: str) -> LeadLookupResponse:
        path = self._contract.lead_history_path_template.format(lead_id=lead_id)
        try:
            data = await self._request_json("GET", path)
            return LeadLookupResponse.model_validate(data)
        except CRMAPIError as exc:
            if exc.status_code in (404, 501):
                return LeadLookupResponse(ok=True, found=False, lead_id=lead_id, history=[])
            raise

    async def create_lead(
        self,
        lead: LeadCreateRequest,
        *,
        idempotency_key: str | None = None,
    ) -> LeadResponse:
        key = idempotency_key or f"lead-{lead.call_id}"
        data = await self._request_json(
            "POST",
            self._contract.create_lead_path,
            json_body=lead.model_dump(mode="json", exclude_none=True),
            idempotency_key=key,
        )
        return LeadResponse.model_validate(data)

    async def update_lead(
        self,
        lead_id: str,
        updates: LeadUpdateRequest,
    ) -> LeadResponse:
        path = self._contract.update_lead_path_template.format(lead_id=lead_id)
        data = await self._request_json(
            "PATCH",
            path,
            json_body=updates.model_dump(mode="json", exclude_none=True),
        )
        return LeadResponse.model_validate(data)

    async def schedule_callback(
        self,
        request: CallbackScheduleRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CallbackScheduleResponse:
        key = idempotency_key or f"cb-{request.call_id}"
        data = await self._request_json(
            "POST",
            self._contract.schedule_callback_path,
            json_body=request.model_dump(mode="json", exclude_none=True),
            idempotency_key=key,
        )
        return CallbackScheduleResponse.model_validate(data)

    async def check_site_visit_availability(
        self, request: SiteVisitAvailabilityRequest
    ) -> SiteVisitAvailabilityResponse:
        try:
            data = await self._request_json(
                "POST",
                self._contract.site_visit_availability_path,
                json_body=request.model_dump(mode="json", exclude_none=True),
            )
            return SiteVisitAvailabilityResponse.model_validate(data)
        except CRMAPIError as exc:
            if exc.status_code in (404, 501):
                return SiteVisitAvailabilityResponse(
                    ok=True,
                    available=False,
                    status="pending_confirmation",
                    message="Live calendar availability unavailable; request can be submitted for coordinator confirmation.",
                )
            raise

    async def schedule_site_visit(
        self,
        request: SiteVisitScheduleRequest,
        *,
        idempotency_key: str | None = None,
    ) -> SiteVisitScheduleResponse:
        key = idempotency_key or f"sv-{request.call_id}"
        data = await self._request_json(
            "POST",
            self._contract.schedule_site_visit_path,
            json_body=request.model_dump(mode="json", exclude_none=True),
            idempotency_key=key,
        )
        return SiteVisitScheduleResponse.model_validate(data)

    async def confirm_site_visit(
        self, site_visit_id: str, *, notes: str | None = None
    ) -> SiteVisitScheduleResponse:
        path = self._contract.confirm_site_visit_path_template.format(site_visit_id=site_visit_id)
        data = await self._request_json("POST", path, json_body={"notes": notes} if notes else {})
        return SiteVisitScheduleResponse.model_validate(data)

    async def update_site_visit_request(
        self, site_visit_id: str, updates: dict[str, Any]
    ) -> SiteVisitScheduleResponse:
        path = self._contract.update_site_visit_path_template.format(site_visit_id=site_visit_id)
        data = await self._request_json("PATCH", path, json_body=updates)
        return SiteVisitScheduleResponse.model_validate(data)

    async def create_sales_escalation(
        self,
        request: SalesEscalationRequest,
        *,
        idempotency_key: str | None = None,
    ) -> SalesEscalationResponse:
        key = idempotency_key or f"esc-{request.call_id}"
        data = await self._request_json(
            "POST",
            self._contract.sales_escalation_path,
            json_body=request.model_dump(mode="json", exclude_none=True),
            idempotency_key=key,
        )
        return SalesEscalationResponse.model_validate(data)

    async def close(self) -> None:
        if self._owned_client is not None:
            try:
                await self._owned_client.aclose()
            except Exception as exc:
                logger.debug(f"CRM client close warning: {exc}")
            finally:
                self._owned_client = None
