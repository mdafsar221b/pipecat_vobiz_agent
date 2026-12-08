"""Configurable per-call and aggregate cost estimation tracker."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.config import PricingConfig, Settings
from app.db.models import (
    CallUsageAndCostRecord,
    ConfirmedBillingRecord,
    EstimatedCostBreakdown,
    utc_now,
)
from app.db.repository import CallRepositoryProtocol


class UsageSummaryReport(BaseModel):
    """Aggregate usage and estimated cost report across development calls."""

    currency: str = "INR"
    total_calls: int = 0
    successful_leads: int = 0
    total_telephony_minutes: float = 0.0
    total_stt_minutes: float = 0.0
    total_tts_characters: int = 0
    total_llm_input_tokens: int = 0
    total_llm_output_tokens: int = 0
    total_estimated_cost: float = 0.0
    average_cost_per_minute: float = 0.0
    cost_per_successful_lead: float | None = None
    pricing_note: str = (
        "All costs are estimates calculated from configurable development pricing; "
        "confirmed vendor billing must be reconciled separately."
    )


class CostTracker:
    """Computes configurable estimated call costs without hardcoding guaranteed provider rates."""

    def __init__(
        self,
        settings: Settings,
        *,
        pricing: PricingConfig | None = None,
        repository: CallRepositoryProtocol | None = None,
    ) -> None:
        self._settings = settings
        self._pricing = pricing or settings.pricing_config()
        self._repository = repository
        self._records: dict[str, CallUsageAndCostRecord] = {}

    def calculate_estimate(
        self,
        *,
        llm_provider: str = "sarvam",
        telephony_duration_seconds: float = 0.0,
        stt_audio_duration_seconds: float = 0.0,
        tts_characters: int = 0,
        llm_input_tokens: int = 0,
        llm_output_tokens: int = 0,
        recording_bytes: int = 0,
    ) -> EstimatedCostBreakdown:
        tel_min = max(0.0, telephony_duration_seconds) / 60.0
        stt_min = max(0.0, stt_audio_duration_seconds) / 60.0
        tts_units = max(0, tts_characters) / 10_000.0
        in_millions = max(0, llm_input_tokens) / 1_000_000.0
        out_millions = max(0, llm_output_tokens) / 1_000_000.0
        gb_stored = max(0, recording_bytes) / float(1024**3)

        tel_cost = tel_min * self._pricing.telephony_per_min
        stt_cost = stt_min * self._pricing.stt_per_min
        tts_cost = tts_units * self._pricing.tts_per_10k_chars

        if llm_provider.strip().lower() == "gemini":
            llm_in_cost = in_millions * self._pricing.gemini_llm_input_per_1m_tokens
            llm_out_cost = out_millions * self._pricing.gemini_llm_output_per_1m_tokens
        else:
            llm_in_cost = in_millions * self._pricing.sarvam_llm_input_per_1m_tokens
            llm_out_cost = out_millions * self._pricing.sarvam_llm_output_per_1m_tokens

        rec_cost = gb_stored * self._pricing.recording_per_gb_month
        total = tel_cost + stt_cost + tts_cost + llm_in_cost + llm_out_cost + rec_cost
        per_min = (total / tel_min) if tel_min > 0 else 0.0

        return EstimatedCostBreakdown(
            currency=self._pricing.currency,
            telephony_cost=round(tel_cost, 6),
            stt_cost=round(stt_cost, 6),
            tts_cost=round(tts_cost, 6),
            llm_input_cost=round(llm_in_cost, 6),
            llm_output_cost=round(llm_out_cost, 6),
            recording_storage_cost=round(rec_cost, 6),
            total_estimated_cost=round(total, 6),
            cost_per_minute=round(per_min, 6),
        )

    async def record_call_usage(
        self,
        call_id: str,
        *,
        llm_provider: str | None = None,
        telephony_duration_seconds: float = 0.0,
        stt_audio_duration_seconds: float = 0.0,
        tts_characters: int = 0,
        llm_input_tokens: int = 0,
        llm_output_tokens: int = 0,
        recording_bytes: int = 0,
        lead_successful: bool = False,
    ) -> CallUsageAndCostRecord:
        provider = llm_provider or self._settings.LLM_PROVIDER
        estimate = self.calculate_estimate(
            llm_provider=provider,
            telephony_duration_seconds=telephony_duration_seconds,
            stt_audio_duration_seconds=stt_audio_duration_seconds,
            tts_characters=tts_characters,
            llm_input_tokens=llm_input_tokens,
            llm_output_tokens=llm_output_tokens,
            recording_bytes=recording_bytes,
        )
        record = CallUsageAndCostRecord(
            call_id=call_id,
            llm_provider=provider,
            telephony_duration_seconds=max(0.0, telephony_duration_seconds),
            stt_audio_duration_seconds=max(0.0, stt_audio_duration_seconds),
            tts_characters=max(0, tts_characters),
            llm_input_tokens=max(0, llm_input_tokens),
            llm_output_tokens=max(0, llm_output_tokens),
            recording_bytes=max(0, recording_bytes),
            lead_successful=lead_successful,
            estimated=estimate,
            confirmed_billing=ConfirmedBillingRecord(currency=self._pricing.currency),
            updated_at=utc_now(),
        )
        self._records[call_id] = record
        if self._repository is not None:
            await self._repository.save_usage_cost(record)
        return record

    async def get_usage_summary(self) -> UsageSummaryReport:
        records = (
            await self._repository.list_usage_costs()
            if self._repository is not None
            else list(self._records.values())
        )
        if not records:
            return UsageSummaryReport(currency=self._pricing.currency)

        total_tel_sec = sum(r.telephony_duration_seconds for r in records)
        total_stt_sec = sum(r.stt_audio_duration_seconds for r in records)
        total_tts_chars = sum(r.tts_characters for r in records)
        total_in = sum(r.llm_input_tokens for r in records)
        total_out = sum(r.llm_output_tokens for r in records)
        total_cost = sum(r.estimated.total_estimated_cost for r in records)
        leads = sum(1 for r in records if r.lead_successful)

        tel_min = total_tel_sec / 60.0
        avg_per_min = (total_cost / tel_min) if tel_min > 0 else 0.0
        cost_per_lead = round(total_cost / leads, 6) if leads > 0 else None

        return UsageSummaryReport(
            currency=self._pricing.currency,
            total_calls=len(records),
            successful_leads=leads,
            total_telephony_minutes=round(tel_min, 3),
            total_stt_minutes=round(total_stt_sec / 60.0, 3),
            total_tts_characters=total_tts_chars,
            total_llm_input_tokens=total_in,
            total_llm_output_tokens=total_out,
            total_estimated_cost=round(total_cost, 6),
            average_cost_per_minute=round(avg_per_min, 6),
            cost_per_successful_lead=cost_per_lead,
        )
