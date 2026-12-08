"""Unit tests for isolated development configuration and environment validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings, is_placeholder_secret


def _make_settings(**overrides) -> Settings:
    """Create Settings without reading any local .env file."""
    return Settings(_env_file=None, **overrides)


def test_default_dev_settings_are_isolated() -> None:
    settings = _make_settings()
    assert settings.APP_ENV == "development"
    assert settings.PORT == 8001
    assert settings.MONGODB_DATABASE == "crm_testing_db"
    assert settings.S3_BUCKET == "swargaseema-call-recording"
    assert settings.AWS_REGION == "ap-south-1"
    assert settings.STT_PROVIDER == "sarvam"
    assert settings.TTS_PROVIDER == "sarvam"
    assert settings.SARVAM_STT_MODEL == "saaras:v4"
    assert settings.SARVAM_TTS_MODEL == "bulbul:v4-flash"


@pytest.mark.parametrize(
    "forbidden_db",
    [
        "production",
        "prod",
        "realestate",
        "realestate_prod",
        "vobiz_agent_db",
        "rag-bot_test",
        "swargaseema_prod_db",
    ],
)
def test_forbidden_production_databases_are_rejected(forbidden_db: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(MONGODB_DATABASE=forbidden_db)


def test_dev_and_test_database_names_allowed() -> None:
    assert _make_settings(MONGODB_DATABASE="crm_testing_db").MONGODB_DATABASE == "crm_testing_db"
    assert _make_settings(MONGODB_DATABASE="crm_dev_db").MONGODB_DATABASE == "crm_dev_db"


def test_live_audio_to_audio_gemini_model_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _make_settings(GEMINI_MODEL="gemini-3.1-flash-live-preview")


def test_port_8000_is_rejected_for_isolation() -> None:
    with pytest.raises(ValidationError):
        _make_settings(PORT=8000)


def test_vobiz_audio_format_validation() -> None:
    mulaw = _make_settings(
        VOBIZ_STREAM_ENCODING="audio/x-mulaw",
        VOBIZ_STREAM_SAMPLE_RATE=8000,
        VOBIZ_OUTPUT_SAMPLE_RATE=8000,
    )
    assert mulaw.VOBIZ_STREAM_ENCODING == "audio/x-mulaw"

    l16_24k_out = _make_settings(
        VOBIZ_STREAM_ENCODING="audio/x-l16",
        VOBIZ_STREAM_SAMPLE_RATE=16000,
        VOBIZ_OUTPUT_SAMPLE_RATE=24000,
    )
    assert l16_24k_out.VOBIZ_OUTPUT_SAMPLE_RATE == 24000

    with pytest.raises(ValidationError):
        _make_settings(
            VOBIZ_STREAM_ENCODING="audio/x-mulaw",
            VOBIZ_STREAM_SAMPLE_RATE=16000,
            VOBIZ_OUTPUT_SAMPLE_RATE=8000,
        )


def test_language_speaker_resolution() -> None:
    settings = _make_settings(
        SARVAM_TTS_SPEAKER="default_speaker",
        SARVAM_TTS_SPEAKER_HI="hi_speaker",
        SARVAM_TTS_SPEAKER_TE="te_speaker",
        SARVAM_TTS_SPEAKER_EN="en_speaker",
    )
    assert settings.get_tts_speaker("hi-IN") == "hi_speaker"
    assert settings.get_tts_speaker("te-IN") == "te_speaker"
    assert settings.get_tts_speaker("en-IN") == "en_speaker"
    assert settings.get_tts_speaker("unknown") == "hi_speaker"


def test_placeholder_detection_and_runtime_requirements() -> None:
    assert is_placeholder_secret("")
    assert is_placeholder_secret("your_sarvam_api_key")
    assert is_placeholder_secret("replace_with_token")
    assert not is_placeholder_secret("sk_test_mock_123456")

    incomplete = _make_settings(
        VOBIZ_AUTH_ID="your_vobiz_auth_id",
        SARVAM_API_KEY="your_sarvam_api_key",
    )
    missing = incomplete.validate_runtime_requirements()
    assert "VOBIZ_AUTH_ID" in missing
    assert "SARVAM_API_KEY" in missing
    assert "CRM_API_TOKEN" in missing

    complete = _make_settings(
        VOBIZ_AUTH_ID="MA_TEST_123",
        VOBIZ_AUTH_TOKEN="tok_test_123",
        VOBIZ_PHONE_NUMBER="+919876543210",
        SARVAM_API_KEY="sarvam_test_key",
        SARVAM_TTS_SPEAKER="test_speaker",
        CRM_API_TOKEN="crm_test_token",
        RECORDING_ENABLED=False,
    )
    assert complete.validate_runtime_requirements() == []


def test_pricing_and_crm_contract_configs() -> None:
    settings = _make_settings(PRICE_STT_PER_MIN=0.45, CRM_TIMEOUT_SEC=12.0)
    pricing = settings.pricing_config()
    crm_cfg = settings.crm_contract_config()
    assert pricing.stt_per_min == 0.45
    assert pricing.currency == "INR"
    assert crm_cfg.timeout_sec == 12.0
    assert crm_cfg.search_properties_path == "/properties/search"
