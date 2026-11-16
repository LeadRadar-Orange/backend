""".env.example uses the prefixes that the settings read."""

from pathlib import Path

from dotenv import dotenv_values
from leadradar_auth import AuthSettings, insecure_jwt_secret_reason
from leadradar_core.settings import AppSettings

ROOT = Path(__file__).resolve().parents[2]


def test_env_example_uses_prefixes_that_settings_read() -> None:
    values = dotenv_values(ROOT / ".env.example")
    app_fields = set(AppSettings.model_fields)
    for key in ("DATABASE_URL", "REDIS_URL", "REFRESH_CRON", "LANGGRAPH_DB_URL", "WORKER_MAX_ASYNC_TASKS"):
        assert key not in values, f"{key} is ignored by core; use APP_{key}"
        assert f"APP_{key}" in values
        assert key in app_fields
    assert not [k for k in values if k.startswith("FEATURE_")]
    for key in values:
        if key.startswith("APP_") and not key.startswith(("APP_TELEGRAM", "APP_HUBSPOT")):
            assert key.removeprefix("APP_") in app_fields, key
        if key.startswith("AUTH_"):
            assert key.removeprefix("AUTH_") in AuthSettings.model_fields, key
    # the placeholder secret is refused outside dev
    assert insecure_jwt_secret_reason(values["AUTH_JWT_SECRET"] or "") is not None
