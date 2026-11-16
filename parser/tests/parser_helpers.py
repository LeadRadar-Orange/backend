"""Helpers shared by the parser tests.

Imported as `from parser_helpers import ...`; `from conftest import ...` would pick up whichever conftest.py
pytest loaded last (core/tests has one too).
"""

import json
from datetime import UTC, datetime
from pathlib import Path

from leadradar_parser import CollectPlan, ParserSettings, ResolvedCompany

FIXTURES = Path(__file__).parent / "fixtures" / "http"
# Fixed "now" for plans so recorded fixtures never age out of the collection window.
SINCE = datetime(2026, 9, 1, tzinfo=UTC)


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> object:
    return json.loads(fixture_text(name))


def make_settings(tmp_path: Path, **updates: object) -> ParserSettings:
    values: dict[str, object] = {
        "cache_dir": tmp_path / "cache",
        "host_rps": 1_000,
        "retry_attempts": 2,
        "retry_min_wait_s": 0,
        "retry_max_wait_s": 0,
    }
    values.update(updates)
    return ParserSettings(**values)


def make_company(**updates: object) -> ResolvedCompany:
    values: dict[str, object] = {
        "name": "Example AG",
        "domain": "example.com",
        "homepage_url": "https://example.com",
        "own_domains": ["example.com"],
        "resolved_at": datetime(2026, 9, 25, tzinfo=UTC),
    }
    values.update(updates)
    return ResolvedCompany.model_validate(values)


def make_plan(*source_types: str, **updates: object) -> CollectPlan:
    return CollectPlan(source_types=set(source_types), since=SINCE, **updates)
