"""SSRF guard: the parser never fetches hosts on the server's own network (http.ensure_public_host)."""

from pathlib import Path

import httpx
import pytest
from leadradar_parser.errors import SourceBlocked
from leadradar_parser.http import HttpClient, is_public_address
from parser_helpers import make_settings


def _no_network(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"network called: {request.url}")


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Host -> addresses; names not listed resolve to a public address."""
    import leadradar_parser.http as http_module

    table: dict[str, list[str]] = {}

    async def resolve(host: str) -> list[str]:
        return table.get(host, ["93.184.215.14"])

    monkeypatch.setattr(http_module, "_resolve", resolve)
    return table


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
    ],
)
def test_non_public_addresses(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses(address: str) -> None:
    assert is_public_address(address)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/api/v1/auth/users",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://10.0.0.5/",
        "http://localhost:6379/",
        "http://postgres.internal/",
        "http://printer.local/",
    ],
)
async def test_private_targets_are_refused_before_network(tmp_path: Path, url: str, dns) -> None:
    async with HttpClient(make_settings(tmp_path), transport=httpx.MockTransport(_no_network)) as client:
        with pytest.raises(SourceBlocked):
            await client.get(url, check_robots=False)


async def test_name_resolving_to_private_address_is_refused(tmp_path: Path, dns) -> None:
    dns["evil.example"] = ["93.184.215.14", "127.0.0.1"]  # one private address is enough
    async with HttpClient(make_settings(tmp_path), transport=httpx.MockTransport(_no_network)) as client:
        with pytest.raises(SourceBlocked):
            await client.get("https://evil.example/", check_robots=False)


async def test_redirect_into_private_network_is_refused(tmp_path: Path, dns) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    async with HttpClient(make_settings(tmp_path), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceBlocked):
            await client.get("https://example.com/", check_robots=False)
    assert seen == ["example.com"]


async def test_download_is_guarded_too(tmp_path: Path, dns) -> None:
    async with HttpClient(make_settings(tmp_path), transport=httpx.MockTransport(_no_network)) as client:
        with pytest.raises(SourceBlocked):
            await client.download("http://192.168.0.10/report.pdf", max_bytes=1000, check_robots=False)


async def test_public_host_is_fetched(tmp_path: Path, dns) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
    async with HttpClient(make_settings(tmp_path), transport=transport) as client:
        assert (await client.get("https://example.com/", check_robots=False)).text == "ok"


async def test_self_hosted_rsshub_is_trusted(tmp_path: Path, dns, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RSSHUB_BASE_URL", "http://rsshub:1200/")
    dns["rsshub"] = ["172.18.0.4"]
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="feed"))
    async with HttpClient(make_settings(tmp_path), transport=transport) as client:
        assert (await client.get("http://rsshub:1200/bing/search/x", check_robots=False)).text == "feed"


async def test_opt_out_for_local_experiments(tmp_path: Path, dns) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="local"))
    settings = make_settings(tmp_path, allow_private_hosts=True)
    async with HttpClient(settings, transport=transport) as client:
        assert (await client.get("http://localhost:8080/", check_robots=False)).text == "local"
