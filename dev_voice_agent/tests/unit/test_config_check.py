"""Unit tests for the safe python -m app.config_check CLI."""

from __future__ import annotations

import json

from app.config import Settings
from app.config_check import audit_settings, format_audit_report, main, run_config_audit


def test_config_check_example_env_reports_safe_defaults_without_secret_leaks(capsys) -> None:
    rc = main(["--env-file", ".env.example"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Schema valid: PASS" in out
    assert "mongodb_enabled=False" in out
    assert "s3_enabled=False" in out
    assert "recording_enabled=False" in out
    assert "secure_wss=True" in out
    assert "strict_crm_testing_db=True" in out
    assert "SARVAM_API_KEY" in out
    assert "ready_for_live_dev_calls=False" in out


def test_config_check_strict_fails_when_credentials_are_placeholders(capsys) -> None:
    rc = main(["--env-file", ".env.example", "--strict", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["schema_valid"] is True
    assert payload["ready_for_local_mocked_dev"] is True
    assert payload["ready_for_live_dev_calls"] is False
    assert "SARVAM_API_KEY" in payload["missing_or_placeholder_required"]


def test_config_check_masks_all_real_looking_secrets_never_printing_values() -> None:
    super_secret = "sk-REAL-SECRET-DO-NOT-PRINT-998877"
    mongo_secret = "mongodb+srv://devuser:MegaPass123@cluster0.example.net/crm_testing_db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        APP_ENV="development",
        PORT=8001,
        PUBLIC_URL="https://dev-voice.custom-domain.in",
        API_BEARER_TOKEN="bearer-secret-xyz-123456",
        VOBIZ_AUTH_ID="MA1234567890",
        VOBIZ_AUTH_TOKEN="vobiz-token-secret-5555",
        VOBIZ_PHONE_NUMBER="+919876543210",
        SARVAM_API_KEY=super_secret,
        SARVAM_TTS_SPEAKER="ananya_hi_warm",
        CRM_API_TOKEN="crm-secret-token-7777",
        MONGODB_ENABLED=False,
        MONGODB_URI=mongo_secret,
        MONGODB_DATABASE="crm_testing_db",
    )
    report = audit_settings(settings)
    rendered = format_audit_report(report)
    dumped = json.dumps(report.model_dump(mode="json"))

    for secret in (super_secret, "MegaPass123", "devuser", "bearer-secret-xyz-123456", "vobiz-token-secret-5555", "MA1234567890", "987654"):
        assert secret not in rendered
        assert secret not in dumped
    assert report.ready_for_live_dev_calls is True
    assert report.ws_url_secure is True


def test_config_check_rejects_unsafe_combinations_and_prod_db_and_port_8000(tmp_path) -> None:
    bad_port_env = tmp_path / "bad_port.env"
    bad_port_env.write_text("PORT=8000\n", encoding="utf-8")
    port_report = run_config_audit(bad_port_env)
    assert port_report.schema_valid is False
    assert any("PORT" in e or "8000" in e for e in port_report.schema_errors)

    bad_db_env = tmp_path / "bad_db.env"
    bad_db_env.write_text("MONGODB_DATABASE=realestate_prod\n", encoding="utf-8")
    db_report = run_config_audit(bad_db_env)
    assert db_report.schema_valid is False
    assert any("MONGODB_DATABASE" in e or "realestate_prod" in e for e in db_report.schema_errors)

    unsafe_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        APP_ENV="development",
        PORT=8001,
        PUBLIC_URL="http://insecure-dev.example.net",
        VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False,
        RECORDING_ENABLED=True,
        S3_ENABLED=False,
        MONGODB_ENABLED=True,
        MONGODB_DATABASE="other_dev_db",
    )
    audit = audit_settings(unsafe_settings)
    assert audit.ws_url_secure is False
    assert audit.ready_for_local_mocked_dev is False
    assert len(audit.unsafe_combinations) >= 4
