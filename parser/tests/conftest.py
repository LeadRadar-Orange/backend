from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from leadradar_parser import HttpClient, ParserSettings
from parser_helpers import make_settings


@pytest.fixture
def settings(tmp_path: Path) -> ParserSettings:
    return make_settings(tmp_path)


@pytest.fixture
async def http(settings: ParserSettings) -> AsyncIterator[HttpClient]:
    async with HttpClient(settings) as client:
        yield client


@pytest.fixture(autouse=True)
def reset_gdelt_state(monkeypatch: pytest.MonkeyPatch) -> None:
    import leadradar_parser.adapters.news_gdelt as gdelt

    monkeypatch.setattr(gdelt, "MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr(gdelt, "_last_request_at", 0.0)
    monkeypatch.setattr(gdelt, "_blocked_until", 0.0)
    monkeypatch.setattr(gdelt, "_consecutive_429", 0)


@pytest.fixture(autouse=True)
def no_parser_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must not depend on the developer's .env / PARSER_* variables."""
    for key in ("PARSER_ADAPTERS", "PARSER_CACHE_DIR", "PARSER_HOST_RPS", "PARSER_MAX_CONCURRENCY"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def offline_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never hit DNS: every name resolves to a public address.

    test_http_private_network.py overrides this to make names resolve to private addresses.
    """
    import leadradar_parser.http as http_module

    async def resolve(host: str) -> list[str]:
        return ["93.184.215.14"]

    monkeypatch.setattr(http_module, "_resolve", resolve)
