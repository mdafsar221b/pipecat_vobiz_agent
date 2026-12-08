"""Application configuration and strict environment validation for the isolated dev voice agent."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent

# Known production database names that must NEVER be targeted by the development agent
FORBIDDEN_PRODUCTION_DATABASES = frozenset(
    {
        "production",
        "prod",
        "realestate",
        "realestate_prod",
        "swargaseema_prod",
        "vobiz_agent_db",
        "rag-bot_test",
    }
)

# Valid Vobiz audio formats verified against pipecat-vobiz 0.1.1
VOBIZ_SUPPORTED_INBOUND_FORMATS: frozenset[tuple[str, int]] = frozenset(
    {
        ("audio/x-mulaw", 8000),
        ("audio/x-l16", 8000),
        ("audio/x-l16", 16000),
    }
)

VOBIZ_SUPPORTED_OUTBOUND_FORMATS: frozenset[tuple[str, int]] = (
    VOBIZ_SUPPORTED_INBOUND_FORMATS | frozenset({("audio/x-l16", 24000)})
)

_PLACEHOLDER_PREFIXES = (
    "your_",
    "replace_with_",
    "changeme",
    "example",
)


def is_placeholder_secret(value: str | None) -> bool:
    """Return True if a secret value is empty or still set to a template placeholder."""
    if not value:
        return True
    normalized = value.strip().lower()
    if not normalized:
        return True
    return any(normalized.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


class PricingConfig(BaseModel):
    """Configurable per-unit provider pricing used by cost tracking."""

    currency: str = Field(default="INR")
    telephony_per_min: float = Field(default=0.50, ge=0.0)
    stt_per_min: float = Field(default=0.50, ge=0.0)
    tts_per_10k_chars: float = Field(default=15.00, ge=0.0)
    sarvam_llm_input_per_1m_tokens: float = Field(default=20.00, ge=0.0)
    sarvam_llm_output_per_1m_tokens: float = Field(default=60.00, ge=0.0)
    gemini_llm_input_per_1m_tokens: float = Field(default=12.50, ge=0.0)
    gemini_llm_output_per_1m_tokens: float = Field(default=50.00, ge=0.0)
    recording_per_gb_month: float = Field(default=2.00, ge=0.0)


class CRMContractConfig(BaseModel):
    """Configurable REST route paths for CRMAPIProvider (never hardcoded to guessed prod routes)."""

    search_properties_path: str = Field(default="/properties/search")
    get_property_details_path: str = Field(default="/properties/{property_id}")
    create_lead_path: str = Field(default="/leads")
    update_lead_path: str = Field(default="/leads/{lead_id}")
    schedule_callback_path: str = Field(default="/callbacks")
    schedule_site_visit_path: str = Field(default="/site-visits")
    timeout_sec: float = Field(default=10.0, gt=0.0, le=60.0)
    max_retries: int = Field(default=2, ge=0, le=5)


class Settings(BaseSettings):
    """Validated runtime settings for the isolated development voice agent."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Runtime & Isolation ---
    APP_ENV: Literal["development", "testing"] = "development"
    HOST: str = "127.0.0.1"
    PORT: int = Field(default=8001, ge=1024, le=65535)
    PUBLIC_URL: str = "https://dev-voice.example.com"
    API_BEARER_TOKEN: SecretStr = SecretStr("")
    CORS_ALLOW_ORIGINS: list[str] = Field(
        default_factory=lambda: ["http://127.0.0.1:5173", "http://localhost:5173"]
    )

    # --- Provider Selection ---
    TELEPHONY_PROVIDER: Literal["vobiz"] = "vobiz"
    STT_PROVIDER: Literal["sarvam"] = "sarvam"
    TTS_PROVIDER: Literal["sarvam"] = "sarvam"
    LLM_PROVIDER: Literal["sarvam", "gemini"] = "sarvam"
    CRM_PROVIDER: Literal["api", "local"] = "api"
    CRM_KNOWLEDGE_PATH: str = str(BASE_DIR / "app" / "prompts" / "swargaseema_knowledge.yaml")

    # --- Vobiz Telephony ---
    VOBIZ_AUTH_ID: str = ""
    VOBIZ_AUTH_TOKEN: SecretStr = SecretStr("")
    VOBIZ_PHONE_NUMBER: str = ""
    VOBIZ_API_BASE_URL: str = "https://api.vobiz.ai/api/v1"
    VOBIZ_WEBHOOK_VALIDATE_SIGNATURE: bool = True
    VOBIZ_STREAM_ENCODING: Literal["audio/x-mulaw", "audio/x-l16"] = "audio/x-l16"
    VOBIZ_STREAM_SAMPLE_RATE: int = 16000
    VOBIZ_OUTPUT_SAMPLE_RATE: int = 16000
    VOBIZ_TRANSFER_NUMBER: str = ""

    # --- Sarvam STT / TTS / LLM ---
    SARVAM_API_KEY: SecretStr = SecretStr("")
    SARVAM_STT_MODEL: str = "saaras:v4"
    SARVAM_STT_MODE: Literal["transcribe", "translate", "verbatim", "translit", "codemix"] = "codemix"
    SARVAM_STT_LANGUAGE: str = "unknown"

    SARVAM_TTS_MODEL: str = "bulbul:v4-flash"
    SARVAM_TTS_LANGUAGE: str = "hi-IN"
    SARVAM_TTS_SPEAKER: str = ""
    SARVAM_TTS_SPEAKER_HI: str = ""
    SARVAM_TTS_SPEAKER_TE: str = ""
    SARVAM_TTS_SPEAKER_EN: str = ""
    SARVAM_TTS_SAMPLE_RATE: int = 24000

    SARVAM_LLM_MODEL: str = "sarvam-105b"

    # --- Gemini Text LLM ---
    GEMINI_API_KEY: SecretStr = SecretStr("")
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_THINKING_BUDGET: int = Field(default=0, ge=-1, le=24576)

    # --- CRM API (Mocked / Configurable REST Contract) ---
    CRM_API_BASE_URL: str = "http://127.0.0.1:8090/api/v1"
    CRM_API_TOKEN: SecretStr = SecretStr("")
    CRM_TIMEOUT_SEC: float = Field(default=10.0, gt=0.0, le=60.0)
    CRM_MAX_RETRIES: int = Field(default=2, ge=0, le=5)

    # --- Development MongoDB (disabled by default; never auto-connect) ---
    MONGODB_ENABLED: bool = False
    MONGODB_URI: SecretStr = SecretStr("")
    MONGODB_DATABASE: str = "crm_testing_db"

    # --- Private S3 Recording (disabled by default) ---
    AWS_ACCESS_KEY_ID: SecretStr = SecretStr("")
    AWS_SECRET_ACCESS_KEY: SecretStr = SecretStr("")
    AWS_REGION: str = "ap-south-1"
    S3_BUCKET: str = "swargaseema-call-recording"
    S3_SSE_ALGORITHM: Literal["AES256", "aws:kms"] = "AES256"
    S3_ENABLED: bool = False
    S3_RETENTION_DAYS: int = Field(default=30, ge=1, le=3650)
    S3_PRESIGNED_URL_TTL_SEC: int = Field(default=300, ge=30, le=900)
    S3_MAX_RETRIES: int = Field(default=2, ge=0, le=5)
    RECORDING_ENABLED: bool = False
    LOCAL_RECORDING_ENABLED: bool = False
    LOCAL_RECORDINGS_DIR: str = str(BASE_DIR / "recordings")

    # --- Call Controls & Event Queue ---
    CALL_MAX_DURATION: int = Field(default=900, ge=30, le=3600)
    CALL_INACTIVITY_TIMEOUT_SEC: float = Field(default=15.0, ge=5.0, le=120.0)
    VAD_STOP_SECS: float = Field(default=0.35, ge=0.15, le=2.0)
    SARVAM_TTS_PACE: float = Field(default=1.05, ge=0.5, le=2.0)
    CONTEXT_MAX_TURNS: int = Field(default=12, ge=4, le=40)
    EVENT_QUEUE_MAXSIZE: int = Field(default=500, ge=10, le=10000)

    # --- Inbound Greeting & Language Defaults (Configurable via .env) ---
    DEFAULT_LANGUAGE: Literal["te", "hi", "en", "mixed"] = "te"
    DEFAULT_TTS_LANGUAGE: str = "te-IN"
    GREETING_ENABLED: bool = True
    GREETING_LANGUAGE: Literal["te", "hi", "en", "mixed"] = "te"
    GREETING_TEXT: str = (
        "నమస్తే అండి! స్వర్గసీమకు స్వాగతం. నేను అనన్యను. మీకు మా ప్రాజెక్టుల గురించి ఏ వివరాలు కావాలి అండి?"
    )
    GREETING_VOICE: str = ""
    GREETING_WAIT_FOR_LLM: bool = False
    GREETING_PLAY_IMMEDIATELY: bool = True
    ACTIVE_GREETING_CAMPAIGN: str = ""
    VIBHAVA_GREETING_TEXT: str = (
        "నమస్తే అండి! మీరు స్వర్గసీమ విభవ ప్రాజెక్ట్‌కు కాల్ చేశారు. నేను అనన్యను. "
        "మీకు ఓపెన్ ప్లాట్స్ వివరాలు కావాలా, లేక తోట బంగ్లా వివరాలు కావాలా?"
    )
    GENERAL_GREETING_TEXT: str = (
        "నమస్తే అండి! స్వర్గసీమకు స్వాగతం. నేను అనన్యను. మీకు మా ప్రాజెక్టుల గురించి ఏ వివరాలు కావాలి అండి?"
    )
    THOTA_BANGLA_GREETING_TEXT: str = (
        "నమస్తే అండి! మీరు స్వర్గసీమ తోట బంగ్లా ఫార్మ్ హౌస్ ప్రాజెక్ట్‌కు కాల్ చేశారు. నేను అనన్యను. మీకు వివరాలు చెప్పమంటారా అండి?"
    )

    # --- Enterprise Document Knowledge Base & RAG ---
    KNOWLEDGE_STORAGE_DIR: str = str(BASE_DIR / "knowledge_docs")
    KNOWLEDGE_CHUNK_SIZE: int = Field(default=650, ge=150, le=3000)
    KNOWLEDGE_CHUNK_OVERLAP: int = Field(default=100, ge=0, le=500)
    KNOWLEDGE_TOP_K: int = Field(default=4, ge=1, le=12)
    KNOWLEDGE_EMBEDDING_MODEL: str = "text-embedding-004"

    # --- Ultra-Low-Latency Streaming & Turn Optimization ---
    VOICE_STREAMING_ENABLED: bool = True
    SARVAM_STT_STREAM_TYPE: Literal["fast", "accurate", "default"] = "fast"
    SARVAM_STT_ENDPOINTING: Literal["vad", "silero", "hybrid"] = "vad"
    SARVAM_STT_SILENCE_DURATION_MS: int = Field(default=400, ge=200, le=2000)
    SARVAM_STT_MIN_SPEECH_DURATION_MS: int = Field(default=200, ge=80, le=1500)
    SARVAM_STT_PARTIAL_TRANSCRIPTS: bool = True

    SARVAM_TTS_PERSISTENT_WS: bool = True
    SARVAM_TTS_MIN_BUFFER_SIZE: int = Field(default=30, ge=30, le=150)
    SARVAM_TTS_MAX_CHUNK_LENGTH: int = Field(default=120, ge=50, le=300)

    GEMINI_STREAMING_ENABLED: bool = True

    SLOW_CRM_ACK_ENABLED: bool = True
    SLOW_CRM_ACK_DELAY_SEC: float = Field(default=0.45, ge=0.2, le=3.0)

    RAG_SPECULATIVE_PREFETCH: bool = True
    RAG_TOP_K: int = Field(default=4, ge=1, le=12)
    RAG_CACHE_ENABLED: bool = True
    RAG_MIN_RELEVANCE_SCORE: float = Field(default=0.12, ge=0.0, le=1.0)

    VOICE_LATENCY_METRICS: bool = True

    # --- Pricing Configuration ---
    COST_CURRENCY: str = "INR"
    PRICE_TELEPHONY_PER_MIN: float = Field(default=0.50, ge=0.0)
    PRICE_STT_PER_MIN: float = Field(default=0.50, ge=0.0)
    PRICE_TTS_PER_10K_CHARS: float = Field(default=15.00, ge=0.0)
    PRICE_SARVAM_LLM_INPUT_PER_1M_TOKENS: float = Field(default=20.00, ge=0.0)
    PRICE_SARVAM_LLM_OUTPUT_PER_1M_TOKENS: float = Field(default=60.00, ge=0.0)
    PRICE_GEMINI_LLM_INPUT_PER_1M_TOKENS: float = Field(default=12.50, ge=0.0)
    PRICE_GEMINI_LLM_OUTPUT_PER_1M_TOKENS: float = Field(default=50.00, ge=0.0)
    PRICE_RECORDING_PER_GB_MONTH: float = Field(default=2.00, ge=0.0)

    @field_validator("MONGODB_DATABASE")
    @classmethod
    def validate_dev_database_only(cls, value: str) -> str:
        """Enforce isolation so development never connects to a production MongoDB database."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("MONGODB_DATABASE cannot be empty.")
        lowered = cleaned.lower()
        if lowered in FORBIDDEN_PRODUCTION_DATABASES or (
            "prod" in lowered and "test" not in lowered and "dev" not in lowered
        ):
            raise ValueError(
                f"Refusing potentially unsafe production MongoDB database '{cleaned}'. "
                "Development agent must target 'crm_testing_db' or an isolated test/dev database."
            )
        return cleaned

    @field_validator("GEMINI_MODEL")
    @classmethod
    def validate_text_only_gemini_model(cls, value: str) -> str:
        """Prevent accidental selection of expensive audio-to-audio live models."""
        cleaned = value.strip()
        if "live" in cleaned.lower():
            raise ValueError(
                f"GEMINI_MODEL '{cleaned}' appears to be an audio-to-audio live model. "
                "Use a low-cost text-only model (e.g., 'gemini-2.5-flash')."
            )
        return cleaned

    @field_validator("PUBLIC_URL", "CRM_API_BASE_URL", "VOBIZ_API_BASE_URL")
    @classmethod
    def strip_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @model_validator(mode="after")
    def validate_audio_and_port_isolation(self) -> "Settings":
        inbound_pair = (self.VOBIZ_STREAM_ENCODING, self.VOBIZ_STREAM_SAMPLE_RATE)
        if inbound_pair not in VOBIZ_SUPPORTED_INBOUND_FORMATS:
            raise ValueError(
                f"Unsupported Vobiz inbound audio pair {inbound_pair}. "
                f"Supported: {sorted(VOBIZ_SUPPORTED_INBOUND_FORMATS)}"
            )
        outbound_pair = (self.VOBIZ_STREAM_ENCODING, self.VOBIZ_OUTPUT_SAMPLE_RATE)
        if outbound_pair not in VOBIZ_SUPPORTED_OUTBOUND_FORMATS:
            raise ValueError(
                f"Unsupported Vobiz outbound audio pair {outbound_pair}. "
                f"Supported: {sorted(VOBIZ_SUPPORTED_OUTBOUND_FORMATS)}"
            )
        if self.PORT == 8000:
            raise ValueError(
                "PORT=8000 is reserved for the existing application. "
                "Use an isolated development port (e.g., 8001)."
            )
        if self.SARVAM_TTS_SAMPLE_RATE not in (8000, 16000, 22050, 24000):
            raise ValueError("SARVAM_TTS_SAMPLE_RATE must be one of 8000, 16000, 22050, 24000.")
        return self

    def resolved_rag_top_k(self) -> int:
        """Reconcile RAG_TOP_K and KNOWLEDGE_TOP_K cleanly without conflict."""
        return self.RAG_TOP_K if self.RAG_TOP_K != 4 else self.KNOWLEDGE_TOP_K

    def pricing_config(self) -> PricingConfig:
        """Return structured pricing config built from env values."""
        return PricingConfig(
            currency=self.COST_CURRENCY,
            telephony_per_min=self.PRICE_TELEPHONY_PER_MIN,
            stt_per_min=self.PRICE_STT_PER_MIN,
            tts_per_10k_chars=self.PRICE_TTS_PER_10K_CHARS,
            sarvam_llm_input_per_1m_tokens=self.PRICE_SARVAM_LLM_INPUT_PER_1M_TOKENS,
            sarvam_llm_output_per_1m_tokens=self.PRICE_SARVAM_LLM_OUTPUT_PER_1M_TOKENS,
            gemini_llm_input_per_1m_tokens=self.PRICE_GEMINI_LLM_INPUT_PER_1M_TOKENS,
            gemini_llm_output_per_1m_tokens=self.PRICE_GEMINI_LLM_OUTPUT_PER_1M_TOKENS,
            recording_per_gb_month=self.PRICE_RECORDING_PER_GB_MONTH,
        )

    def crm_contract_config(self) -> CRMContractConfig:
        """Return configurable CRM REST contract parameters."""
        return CRMContractConfig(
            timeout_sec=self.CRM_TIMEOUT_SEC,
            max_retries=self.CRM_MAX_RETRIES,
        )

    def get_tts_speaker(self, language: str = "te-IN") -> str:
        """Select the configured TTS speaker for Telugu, Hindi, or English."""
        lang = (language or "").strip().lower()
        if lang.startswith("te"):
            return self.SARVAM_TTS_SPEAKER_TE or self.GREETING_VOICE or self.SARVAM_TTS_SPEAKER
        if lang.startswith("en"):
            return self.SARVAM_TTS_SPEAKER_EN or self.SARVAM_TTS_SPEAKER
        return self.SARVAM_TTS_SPEAKER_HI or self.SARVAM_TTS_SPEAKER

    def resolve_greeting(self, campaign: str | None = None) -> tuple[bool, str, str, str]:
        """Resolve (enabled, lang_code, tts_lang_code, greeting_text) from .env with safe fallback."""
        if not self.GREETING_ENABLED:
            return False, self.DEFAULT_LANGUAGE, self.DEFAULT_TTS_LANGUAGE, ""

        camp = (campaign or self.ACTIVE_GREETING_CAMPAIGN or "").strip().lower()
        campaign_map = {
            "vibhava": self.VIBHAVA_GREETING_TEXT.strip(),
            "general": self.GENERAL_GREETING_TEXT.strip(),
            "thota_bangla": self.THOTA_BANGLA_GREETING_TEXT.strip(),
            "thota-bangla": self.THOTA_BANGLA_GREETING_TEXT.strip(),
        }
        chosen_text = campaign_map.get(camp, "") or self.GREETING_TEXT.strip()
        if not chosen_text:
            chosen_text = (
                "నమస్తే అండి! స్వర్గసీమకు స్వాగతం. నేను అనన్యను. మీకు మా ప్రాజెక్టుల గురించి ఏ వివరాలు కావాలి అండి?"
            )
        lang = (self.GREETING_LANGUAGE or self.DEFAULT_LANGUAGE or "te").strip().lower()
        tts_lang = self.DEFAULT_TTS_LANGUAGE.strip() or ("te-IN" if lang == "te" else "hi-IN")
        return True, lang, tts_lang, chosen_text

    def validate_runtime_requirements(self) -> list[str]:
        """Return a list of missing or placeholder credentials required for live API calls.

        Unit tests can run without live keys; live startup checks call this method to
        report clearly which keys/placeholders still need to be configured.
        """
        missing: list[str] = []

        if is_placeholder_secret(self.VOBIZ_AUTH_ID):
            missing.append("VOBIZ_AUTH_ID")
        if is_placeholder_secret(self.VOBIZ_AUTH_TOKEN.get_secret_value()):
            missing.append("VOBIZ_AUTH_TOKEN")
        if not self.VOBIZ_PHONE_NUMBER or self.VOBIZ_PHONE_NUMBER.endswith("0000000000"):
            missing.append("VOBIZ_PHONE_NUMBER")

        if self.STT_PROVIDER == "sarvam" or self.TTS_PROVIDER == "sarvam" or self.LLM_PROVIDER == "sarvam":
            if is_placeholder_secret(self.SARVAM_API_KEY.get_secret_value()):
                missing.append("SARVAM_API_KEY")

        if self.TTS_PROVIDER == "sarvam" and is_placeholder_secret(self.get_tts_speaker(self.SARVAM_TTS_LANGUAGE)):
            missing.append("SARVAM_TTS_SPEAKER")

        if self.LLM_PROVIDER == "gemini":
            if is_placeholder_secret(self.GEMINI_API_KEY.get_secret_value()):
                missing.append("GEMINI_API_KEY")

        if is_placeholder_secret(self.CRM_API_TOKEN.get_secret_value()):
            missing.append("CRM_API_TOKEN")

        if self.MONGODB_ENABLED and is_placeholder_secret(self.MONGODB_URI.get_secret_value()):
            missing.append("MONGODB_URI")

        if self.S3_ENABLED:
            if is_placeholder_secret(self.AWS_ACCESS_KEY_ID.get_secret_value()):
                missing.append("AWS_ACCESS_KEY_ID")
            if is_placeholder_secret(self.AWS_SECRET_ACCESS_KEY.get_secret_value()):
                missing.append("AWS_SECRET_ACCESS_KEY")

        return missing


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
