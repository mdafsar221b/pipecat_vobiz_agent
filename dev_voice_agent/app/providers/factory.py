"""Configuration-based provider factory for modular STT, TTS, LLM, Telephony, and CRM selection."""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings, get_settings
from app.providers.base import (
    CRMProvider,
    LLMProvider,
    STTProvider,
    TTSProvider,
    TelephonyProvider,
)
from app.providers.crm_api import CRMAPIProvider
from app.providers.gemini_llm import GeminiLLMProvider
from app.providers.local_knowledge_crm import LocalKnowledgeCRMProvider
from app.providers.sarvam_llm import SarvamLLMProvider
from app.providers.sarvam_stt import SarvamSTTProvider
from app.providers.sarvam_tts import SarvamTTSProvider
from app.providers.vobiz_telephony import VobizTelephonyProvider


@dataclass(frozen=True)
class ProviderRegistry:
    """Bundled provider adapters constructed from application configuration."""

    stt: STTProvider
    tts: TTSProvider
    llm: LLMProvider
    telephony: TelephonyProvider
    crm: CRMProvider


def create_stt_provider(settings: Settings) -> STTProvider:
    if settings.STT_PROVIDER == "sarvam":
        return SarvamSTTProvider(settings)
    raise ValueError(f"Unsupported STT_PROVIDER: {settings.STT_PROVIDER}")


def create_tts_provider(settings: Settings) -> TTSProvider:
    if settings.TTS_PROVIDER == "sarvam":
        return SarvamTTSProvider(settings, pace=settings.SARVAM_TTS_PACE)
    raise ValueError(f"Unsupported TTS_PROVIDER: {settings.TTS_PROVIDER}")


def create_llm_provider(settings: Settings) -> LLMProvider:
    if settings.LLM_PROVIDER == "sarvam":
        return SarvamLLMProvider(settings)
    if settings.LLM_PROVIDER == "gemini":
        return GeminiLLMProvider(settings)
    raise ValueError(f"Unsupported LLM_PROVIDER: {settings.LLM_PROVIDER}")


def create_telephony_provider(settings: Settings) -> TelephonyProvider:
    if settings.TELEPHONY_PROVIDER == "vobiz":
        return VobizTelephonyProvider(settings)
    raise ValueError(f"Unsupported TELEPHONY_PROVIDER: {settings.TELEPHONY_PROVIDER}")


def create_crm_provider(settings: Settings) -> CRMProvider:
    if settings.CRM_PROVIDER == "api":
        return CRMAPIProvider(settings)
    if settings.CRM_PROVIDER == "local":
        return LocalKnowledgeCRMProvider(settings)
    raise ValueError(f"Unsupported CRM_PROVIDER: {settings.CRM_PROVIDER}")


def build_provider_registry(settings: Settings | None = None) -> ProviderRegistry:
    """Instantiate all configured providers without hardcoding vendor choices in callers."""
    cfg = settings or get_settings()
    return ProviderRegistry(
        stt=create_stt_provider(cfg),
        tts=create_tts_provider(cfg),
        llm=create_llm_provider(cfg),
        telephony=create_telephony_provider(cfg),
        crm=create_crm_provider(cfg),
    )
