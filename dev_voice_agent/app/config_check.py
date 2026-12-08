"""Safe development-only configuration audit CLI (no network calls, no secret exposure).

Usage:
    python -m app.config_check
    python -m app.config_check --env-file .env.example
    python -m app.config_check --strict --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError

from app.config import (
    FORBIDDEN_PRODUCTION_DATABASES,
    Settings,
    is_placeholder_secret,
)
from app.db.repository import ALLOWED_DEV_DATABASE

_COMMON_SENSITIVE_FIELDS = (
    "API_BEARER_TOKEN",
    "VOBIZ_AUTH_ID",
    "VOBIZ_AUTH_TOKEN",
    "VOBIZ_PHONE_NUMBER",
    "SARVAM_API_KEY",
    "GEMINI_API_KEY",
    "CRM_API_TOKEN",
    "MONGODB_URI",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


def mask_credential_status(value: str | None, *, is_phone: bool = False) -> str:
    """Return a strictly non-secret status string without exposing credential contents."""
    raw = (value or "").strip()
    if not raw:
        return "[MISSING]"
    if is_phone:
        if raw.endswith("0000000000"):
            return "[PLACEHOLDER]"
        digits = "".join(ch for ch in raw if ch.isdigit())
        tail = digits[-4:] if len(digits) >= 4 else "****"
        return f"[CONFIGURED ***{tail}]"
    if is_placeholder_secret(raw):
        return "[PLACEHOLDER]"
    if "://" in raw:
        scheme = raw.split("://", 1)[0].lower()
        return f"[CONFIGURED scheme={scheme} len={len(raw)}]"
    return f"[CONFIGURED len={len(raw)}]"


def _sanitize_url_no_userinfo(raw_url: str) -> tuple[bool, bool, str, list[str]]:
    """Validate URL syntax without making network requests.

    Returns:
        ``(is_valid, has_userinfo, safe_display_url, notes)``
    """
    notes: list[str] = []
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return False, False, "", ["URL is empty"]
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https", "ws", "wss"):
        return False, False, cleaned, [f"Unsupported URL scheme '{parsed.scheme or 'none'}'"]
    if not parsed.netloc or not parsed.hostname:
        return False, False, cleaned, ["URL is missing hostname"]
    has_userinfo = bool(parsed.username or parsed.password)
    if has_userinfo:
        notes.append("URL contains embedded credentials/userinfo; remove username:password from URL.")
    safe_netloc = parsed.hostname
    if parsed.port is not None:
        safe_netloc = f"{safe_netloc}:{parsed.port}"
    safe_url = f"{parsed.scheme}://{safe_netloc}{parsed.path}"
    return True, has_userinfo, safe_url.rstrip("/"), notes


def _derive_ws_preview(public_url: str) -> tuple[str | None, bool]:
    cleaned = (public_url or "").strip().rstrip("/")
    if not cleaned:
        return None, False
    valid, _, safe_public, _ = _sanitize_url_no_userinfo(cleaned)
    if not valid:
        return None, False
    if safe_public.startswith("https://"):
        return "wss://" + safe_public[len("https://") :] + "/api/voice/stream/{call_id}", True
    if safe_public.startswith("wss://"):
        return safe_public + "/api/voice/stream/{call_id}", True
    if safe_public.startswith("http://"):
        return "ws://" + safe_public[len("http://") :] + "/api/voice/stream/{call_id}", False
    if safe_public.startswith("ws://"):
        return safe_public + "/api/voice/stream/{call_id}", False
    return None, False


class ConfigAuditResult(BaseModel):
    """Structured safe configuration audit report (no secret values included)."""

    schema_valid: bool
    schema_errors: list[str] = Field(default_factory=list)
    environment: str = "unknown"
    port: int | None = None
    port_isolated: bool = False
    public_url_valid: bool = False
    ws_url_preview: str | None = None
    ws_url_secure: bool = False
    urls_status: dict[str, dict[str, Any]] = Field(default_factory=dict)
    feature_flags: dict[str, Any] = Field(default_factory=dict)
    mongodb_allowlist_status: dict[str, Any] = Field(default_factory=dict)
    credentials_status: dict[str, str] = Field(default_factory=dict)
    missing_or_placeholder_required: list[str] = Field(default_factory=list)
    unsafe_combinations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    ready_for_local_mocked_dev: bool = False
    ready_for_live_dev_calls: bool = False


def audit_settings(settings: Settings) -> ConfigAuditResult:
    """Audit a validated ``Settings`` instance without network calls or secret leaks."""
    urls_status: dict[str, dict[str, Any]] = {}
    unsafe: list[str] = []
    warnings: list[str] = []

    for field_name in ("PUBLIC_URL", "CRM_API_BASE_URL", "VOBIZ_API_BASE_URL"):
        raw = getattr(settings, field_name)
        valid, has_userinfo, safe_url, notes = _sanitize_url_no_userinfo(raw)
        urls_status[field_name] = {
            "valid": valid,
            "url": safe_url if not has_userinfo else "[REDACTED_USERINFO]",
            "notes": notes,
        }
        if not valid:
            unsafe.append(f"Invalid {field_name}: {'; '.join(notes)}")
        if has_userinfo:
            unsafe.append(f"{field_name} embeds credentials in URL userinfo.")

    ws_preview, ws_secure = _derive_ws_preview(settings.PUBLIC_URL)
    pub_valid = urls_status["PUBLIC_URL"]["valid"]
    if not ws_secure:
        if settings.APP_ENV == "development":
            unsafe.append(
                "PUBLIC_URL does not resolve to a secure wss:// WebSocket URL in development mode."
            )
        else:
            warnings.append("WebSocket URL is ws:// (acceptable for local testing only, not live Vobiz).")

    if not settings.VOBIZ_WEBHOOK_VALIDATE_SIGNATURE:
        if settings.APP_ENV == "development":
            unsafe.append("VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=false is unsafe outside APP_ENV=testing.")
        else:
            warnings.append("VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=false (local mocked testing only).")

    if settings.RECORDING_ENABLED and not settings.S3_ENABLED:
        unsafe.append("RECORDING_ENABLED=true while S3_ENABLED=false (recordings would stay only in memory).")
    if settings.S3_ENABLED and not settings.RECORDING_ENABLED:
        warnings.append("S3_ENABLED=true while RECORDING_ENABLED=false (S3 worker active with recording off).")

    if settings.HOST == "0.0.0.0" and is_placeholder_secret(settings.API_BEARER_TOKEN.get_secret_value()):
        unsafe.append("HOST=0.0.0.0 with missing/placeholder API_BEARER_TOKEN exposes endpoints on network interfaces.")

    db_name = settings.MONGODB_DATABASE.strip()
    strict_match = db_name == ALLOWED_DEV_DATABASE
    passes_prod_guard = (
        bool(db_name)
        and db_name.lower() not in FORBIDDEN_PRODUCTION_DATABASES
        and not ("prod" in db_name.lower() and "test" not in db_name.lower() and "dev" not in db_name.lower())
    )
    if not strict_match:
        msg = (
            f"MONGODB_DATABASE='{db_name}' is not '{ALLOWED_DEV_DATABASE}'; "
            "DevMongoRepository strictly requires 'crm_testing_db'."
        )
        if settings.MONGODB_ENABLED:
            unsafe.append(msg)
        else:
            warnings.append(msg)

    creds: dict[str, str] = {}
    for key in _COMMON_SENSITIVE_FIELDS:
        val = getattr(settings, key)
        if hasattr(val, "get_secret_value"):
            raw_val = val.get_secret_value()
        else:
            raw_val = str(val or "")
        creds[key] = mask_credential_status(raw_val, is_phone=(key == "VOBIZ_PHONE_NUMBER"))

    missing_required = list(settings.validate_runtime_requirements())
    if is_placeholder_secret(settings.API_BEARER_TOKEN.get_secret_value()):
        missing_required.insert(0, "API_BEARER_TOKEN")
    if not urls_status["PUBLIC_URL"]["valid"] or "example.com" in settings.PUBLIC_URL.lower():
        if "PUBLIC_URL" not in missing_required:
            missing_required.append("PUBLIC_URL")

    feature_flags = {
        "mongodb_enabled": settings.MONGODB_ENABLED,
        "s3_enabled": settings.S3_ENABLED,
        "recording_enabled": settings.RECORDING_ENABLED,
        "webhook_signature_validation": settings.VOBIZ_WEBHOOK_VALIDATE_SIGNATURE,
        "all_external_persistence_disabled": (
            not settings.MONGODB_ENABLED and not settings.S3_ENABLED and not settings.RECORDING_ENABLED
        ),
    }

    ready_local = len(unsafe) == 0
    ready_live = (
        ready_local
        and len(missing_required) == 0
        and ws_secure
        and settings.VOBIZ_WEBHOOK_VALIDATE_SIGNATURE
    )

    return ConfigAuditResult(
        schema_valid=True,
        environment=settings.APP_ENV,
        port=settings.PORT,
        port_isolated=settings.PORT != 8000,
        public_url_valid=pub_valid,
        ws_url_preview=ws_preview,
        ws_url_secure=ws_secure,
        urls_status=urls_status,
        feature_flags=feature_flags,
        mongodb_allowlist_status={
            "database": db_name,
            "passes_production_guard": passes_prod_guard,
            "matches_strict_allowlist_crm_testing_db": strict_match,
            "allowed_database": ALLOWED_DEV_DATABASE,
        },
        credentials_status=creds,
        missing_or_placeholder_required=missing_required,
        unsafe_combinations=unsafe,
        warnings=warnings,
        ready_for_local_mocked_dev=ready_local,
        ready_for_live_dev_calls=ready_live,
    )


def run_config_audit(env_file: str | Path | None = None) -> ConfigAuditResult:
    """Load ``Settings`` safely (no network calls) and return ``ConfigAuditResult``."""
    try:
        if env_file is not None:
            resolved = Path(env_file)
            if not resolved.exists():
                return ConfigAuditResult(
                    schema_valid=False,
                    schema_errors=[f"Specified env file does not exist: {resolved}"],
                )
            settings = Settings(_env_file=str(resolved))  # type: ignore[call-arg]
        else:
            settings = Settings()
    except ValidationError as exc:
        errors: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(x) for x in err.get("loc", ())) or "settings"
            errors.append(f"{loc}: {err.get('msg', 'invalid value')}")
        return ConfigAuditResult(schema_valid=False, schema_errors=errors)
    return audit_settings(settings)


def format_audit_report(report: ConfigAuditResult) -> str:
    """Format a human-readable report containing zero secret values."""
    lines: list[str] = ["=== Swargaseema Voice Agent Safe Config Audit ==="]
    lines.append(f"Schema valid: {'PASS' if report.schema_valid else 'FAIL'}")
    if report.schema_errors:
        lines.append("Schema / isolation errors:")
        for err in report.schema_errors:
            lines.append(f"  - [ERROR] {err}")
        return "\n".join(lines)

    lines.append(f"Environment: {report.environment} | Port: {report.port} (isolated={report.port_isolated})")
    lines.append(
        "Persistence/Recording disabled by default check: "
        f"mongodb_enabled={report.feature_flags['mongodb_enabled']}, "
        f"s3_enabled={report.feature_flags['s3_enabled']}, "
        f"recording_enabled={report.feature_flags['recording_enabled']}"
    )
    lines.append(
        f"WebSocket URL: {report.ws_url_preview or '[INVALID]'} "
        f"(secure_wss={report.ws_url_secure})"
    )
    mongo = report.mongodb_allowlist_status
    lines.append(
        f"MongoDB allowlist: database={mongo['database']} | "
        f"non_prod_guard={mongo['passes_production_guard']} | "
        f"strict_crm_testing_db={mongo['matches_strict_allowlist_crm_testing_db']}"
    )
    lines.append("Credential status (masked, never printed):")
    for key, val in report.credentials_status.items():
        lines.append(f"  - {key}: {val}")

    if report.missing_or_placeholder_required:
        lines.append("Missing or placeholder settings for real provider/dev calls:")
        for item in report.missing_or_placeholder_required:
            lines.append(f"  - {item}")

    if report.unsafe_combinations:
        lines.append("Unsafe configurations:")
        for item in report.unsafe_combinations:
            lines.append(f"  - [UNSAFE] {item}")

    if report.warnings:
        lines.append("Warnings:")
        for item in report.warnings:
            lines.append(f"  - [WARN] {item}")

    lines.append(
        f"Summary: ready_for_local_mocked_dev={report.ready_for_local_mocked_dev}, "
        f"ready_for_live_dev_calls={report.ready_for_live_dev_calls}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.config_check",
        description="Safe configuration audit for the isolated development voice agent.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional path to an env file to validate (never reads parent repo .env).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero unless live dev credentials, HTTPS/WSS, and webhook auth are all ready.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON audit output (masked, no secrets).",
    )
    args = parser.parse_args(argv)

    report = run_config_audit(args.env_file)
    if args.json:
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print(format_audit_report(report))

    if not report.schema_valid or report.unsafe_combinations:
        return 1
    if args.strict and not report.ready_for_live_dev_calls:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
