import asyncio
import ipaddress
import socket
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from weakref import WeakKeyDictionary

import httpx
from aiolimiter import AsyncLimiter
from hishel import AsyncSqliteStorage, BaseFilter, FilterPolicy, Request, Response
from hishel.httpx import AsyncCacheTransport
from protego import Protego
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .errors import (
    RobotsDenied,
    SourceBlocked,
    SourceRateLimited,
    SourceRequestFailed,
    SourceTimeout,
    SourceTooLarge,
)
from .settings import ParserSettings

BLOCKED_HOSTS = {"linkedin.com", "facebook.com", "instagram.com", "x.com", "twitter.com"}
BLOCKED_LABELS = {"indeed", "glassdoor"}
SECRET_PARAMS = {"api_key", "apikey", "key", "user_key", "token", "access_token", "app_key", "app_id"}
RETRYABLE_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
# Request extension: the polite transport returns the body unread so `HttpClient.download` can cap its size.
STREAM_EXTENSION = "leadradar_stream"

_LOOP_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = WeakKeyDictionary()


@dataclass(frozen=True)
class Download:
    url: str
    content: bytes
    content_type: str


class _RetryableStatus(Exception):
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        super().__init__(f"HTTP {response.status_code}: {response.request.url}")


class _CacheableRequest(BaseFilter[Request]):
    def needs_body(self) -> bool:
        return False

    def apply(self, item: Request, body: bytes | None) -> bool:
        return item.method.upper() == "GET"


class _CacheableResponse(BaseFilter[Response]):
    def needs_body(self) -> bool:
        return False

    def apply(self, item: Response, body: bytes | None) -> bool:
        return item.status_code == 200


def is_blocked_host(host: str) -> bool:
    normalized = host.lower().rstrip(".")
    if any(normalized == item or normalized.endswith(f".{item}") for item in BLOCKED_HOSTS):
        return True
    labels = normalized.split(".")
    return any(label in BLOCKED_LABELS for label in labels)


def redact_url(url: str) -> str:
    """Hide API keys passed as query parameters (SerpAPI, NewsAPI…) before a URL reaches errors or logs."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    query = [
        (k, "***" if k.lower() in SECRET_PARAMS else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(query, safe="*")))


def ensure_allowed_host(host: str) -> None:
    if is_blocked_host(host):
        raise SourceBlocked(f"Requests to {host} are forbidden by source policy")


# Names that never point at the public internet; anything else is judged by the addresses it resolves to.
_PRIVATE_NAME_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")
_ADDRESS_VERDICT_TTL_S = 300.0


def is_public_address(address: str) -> bool:
    """True for a globally routable unicast address; loopback, private, link-local, CGNAT etc. are not."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str) -> list[str]:
    """Addresses the host resolves to; an empty list when it does not resolve (the request then fails anyway)."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return []
    return [str(info[4][0]) for info in infos]


async def ensure_public_host(host: str, settings: ParserSettings) -> None:
    """Refuse hosts on the server's own network (SSRF guard), checked before every request and redirect.

    Company domains come from users and crawled links, so `localhost`, `10.0.0.5`, `169.254.169.254` (cloud
    metadata) or a name that resolves to one of them must never be fetched. Numeric tricks such as
    `2130706433` or `0x7f.1` resolve to loopback and are caught by the resolution check.
    """
    normalized = host.lower().rstrip(".").strip("[]")
    if not normalized:
        raise SourceBlocked("Request without a host")
    if settings.allow_private_hosts or normalized in settings.trusted_private_hosts():
        return
    try:
        ipaddress.ip_address(normalized.split("%", 1)[0])
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not is_public_address(normalized):
            raise SourceBlocked(f"Requests to non-public address {normalized} are forbidden")
        return
    if normalized == "localhost" or normalized.endswith(_PRIVATE_NAME_SUFFIXES):
        raise SourceBlocked(f"Requests to local host {normalized} are forbidden")
    for address in await _resolve(normalized):
        if not is_public_address(address):
            raise SourceBlocked(f"{normalized} resolves to non-public address {address}")


def shared_lock(name: str) -> asyncio.Lock:
    """A process-wide lock per event loop (module-level asyncio locks break across loops)."""
    loop = asyncio.get_running_loop()
    return _LOOP_LOCKS.setdefault(loop, {}).setdefault(name, asyncio.Lock())


class _PoliteTransport(httpx.AsyncBaseTransport):
    """Network-only layer below the cache: block-list (also for redirects), host rate limit, concurrency."""

    def __init__(self, inner: httpx.AsyncBaseTransport, settings: ParserSettings) -> None:
        self._inner = inner
        rps = max(settings.host_rps, 0.001)
        self._limiters: defaultdict[str, AsyncLimiter] = defaultdict(
            lambda: AsyncLimiter(1, 1 / rps) if rps < 1 else AsyncLimiter(rps, 1)
        )
        self._slots = asyncio.Semaphore(max(1, settings.max_concurrency))
        self._settings = settings
        self._public_until: dict[str, float] = {}  # host -> monotonic deadline of its "public" verdict
        self.requests_sent = 0

    async def _ensure_public(self, host: str) -> None:
        now = time.monotonic()
        if self._public_until.get(host, 0.0) > now:
            return
        await ensure_public_host(host, self._settings)
        self._public_until[host] = now + _ADDRESS_VERDICT_TTL_S

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        ensure_allowed_host(host)
        await self._ensure_public(host)  # here, not in HttpClient: redirects pass through this layer too
        async with self._limiters[host], self._slots:
            self.requests_sent += 1
            response = await self._inner.handle_async_request(request)
            if not request.extensions.get(STREAM_EXTENSION):
                await response.aread()
            return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Unowned(httpx.AsyncBaseTransport):
    """Shares a transport with a second client without closing it twice."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None


class HttpClient:
    def __init__(
        self,
        settings: ParserSettings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        cache: bool = True,
    ) -> None:
        self.settings = settings or ParserSettings()
        self._network = _PoliteTransport(
            transport
            or httpx.AsyncHTTPTransport(
                limits=httpx.Limits(max_connections=max(1, self.settings.max_concurrency))
            ),
            self.settings,
        )
        outer: httpx.AsyncBaseTransport = self._network
        if cache:
            self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
            outer = AsyncCacheTransport(
                next_transport=self._network,
                storage=AsyncSqliteStorage(
                    database_path=self.settings.cache_dir / "http.sqlite3",
                    default_ttl=self.settings.cache_ttl_s,
                ),
                policy=FilterPolicy(
                    request_filters=[_CacheableRequest()], response_filters=[_CacheableResponse()]
                ),
            )
        self._client = httpx.AsyncClient(
            transport=outer,
            headers={"User-Agent": self.settings.user_agent, "Accept": "*/*"},
            timeout=self.settings.request_timeout_s,
            follow_redirects=True,
        )
        # Large binaries (PDF reports) bypass the HTTP cache and are streamed with a size cap.
        self._stream_client = httpx.AsyncClient(
            transport=_Unowned(self._network),
            headers={"User-Agent": self.settings.user_agent, "Accept": "*/*"},
            timeout=self.settings.request_timeout_s,
            follow_redirects=True,
        )
        self._robots: dict[str, tuple[datetime, Protego | None]] = {}
        self._robots_lock = asyncio.Lock()

    @property
    def network_requests(self) -> int:
        """Requests that actually left the process (cache hits are not counted)."""
        return self._network.requests_sent

    async def __aenter__(self) -> "HttpClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._stream_client.aclose()
        await self._client.aclose()

    async def allowed(self, url: str) -> bool:
        parser = await self._robots_for(url)
        return parser is None or parser.can_fetch(url, self.settings.user_agent)

    async def robots_sitemaps(self, url: str) -> list[str]:
        parser = await self._robots_for(url)
        return list(parser.sitemaps) if parser is not None else []

    async def _robots_for(self, url: str) -> Protego | None:
        parts = urlsplit(url)
        ensure_allowed_host(parts.hostname or "")
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        cached = self._robots.get(origin)
        if cached and cached[0] > datetime.now(UTC):
            return cached[1]
        async with self._robots_lock:
            cached = self._robots.get(origin)
            if cached and cached[0] > datetime.now(UTC):
                return cached[1]
            try:
                response = await self._request("GET", f"{origin}/robots.txt")
                parser = Protego.parse(response.text) if response.status_code == 200 else None
            except (SourceRequestFailed, SourceRateLimited):
                parser = None
            expires = datetime.now(UTC) + timedelta(seconds=self.settings.cache_ttl_s)
            self._robots[origin] = (expires, parser)
            return parser

    async def request(
        self,
        method: str,
        url: str,
        *,
        check_robots: bool = True,
        attempts: int | None = None,
        **kwargs: object,
    ) -> httpx.Response:
        ensure_allowed_host(urlsplit(url).hostname or "")
        if check_robots and method.upper() in {"GET", "HEAD"} and not await self.allowed(url):
            raise RobotsDenied(f"robots.txt disallows {redact_url(url)}")
        return await self._request(method, url, attempts=attempts, **kwargs)

    async def get(self, url: str, **kwargs: object) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def download(
        self,
        url: str,
        *,
        max_bytes: int,
        timeout_s: float | None = None,
        check_robots: bool = True,
        headers: dict[str, str] | None = None,
    ) -> "Download":
        """GET a binary without the cache or retries; aborts as soon as the body exceeds `max_bytes`."""
        ensure_allowed_host(urlsplit(url).hostname or "")
        safe_url = redact_url(url)
        if check_robots and not await self.allowed(url):
            raise RobotsDenied(f"robots.txt disallows {safe_url}")
        deadline = timeout_s or self.settings.request_timeout_s
        try:
            async with (
                asyncio.timeout(deadline),
                self._stream_client.stream(
                    "GET", url, headers=headers, extensions={STREAM_EXTENSION: True}
                ) as response,
            ):
                if response.status_code == 429:
                    retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
                    raise SourceRateLimited(f"Rate limited by {response.url.host}", retry_after)
                if response.status_code >= 400:
                    raise SourceRequestFailed(f"HTTP {response.status_code}: {safe_url}")
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > max_bytes:
                    raise SourceTooLarge(f"{safe_url} is {int(declared)} bytes (limit {max_bytes})")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise SourceTooLarge(f"{safe_url} exceeds {max_bytes} bytes")
                    chunks.append(chunk)
                return Download(
                    url=str(response.url),
                    content=b"".join(chunks),
                    content_type=response.headers.get("Content-Type", "").lower(),
                )
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise SourceTimeout(f"Timeout downloading {safe_url}") from exc
        except httpx.TransportError as exc:
            raise SourceRequestFailed(f"Network error downloading {safe_url}: {type(exc).__name__}") from exc

    async def post(self, url: str, **kwargs: object) -> httpx.Response:
        kwargs.setdefault("check_robots", False)
        return await self.request("POST", url, **kwargs)

    async def _request(
        self, method: str, url: str, *, attempts: int | None = None, **kwargs: object
    ) -> httpx.Response:
        host = urlsplit(url).hostname or ""
        ensure_allowed_host(host)
        safe_url = redact_url(url)
        last_response: httpx.Response | None = None
        retrying = AsyncRetrying(
            stop=stop_after_attempt(max(1, attempts or self.settings.retry_attempts)),
            wait=self._wait,
            retry=retry_if_exception_type((*RETRYABLE_ERRORS, _RetryableStatus)),
            reraise=True,
        )
        # httpx timeouts are per operation (connect / each read); a host that trickles bytes never trips
        # them. Cap the whole attempt as well (Wikidata passes timeout=60 explicitly).
        deadline = float(kwargs.get("timeout") or self.settings.request_timeout_s)  # type: ignore[arg-type]
        try:
            async for attempt in retrying:
                with attempt:
                    async with asyncio.timeout(deadline):
                        response = await self._client.request(method, url, **kwargs)
                    if response.status_code == 429 or response.status_code >= 500:
                        raise _RetryableStatus(response)
                    response.raise_for_status()
                    return response
        except _RetryableStatus as exc:
            last_response = exc.response
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise SourceTimeout(f"Timeout requesting {safe_url}") from exc
        except httpx.TransportError as exc:
            raise SourceRequestFailed(f"Network error requesting {safe_url}: {type(exc).__name__}") from exc
        except httpx.HTTPStatusError as exc:
            raise SourceRequestFailed(f"HTTP {exc.response.status_code}: {safe_url}") from exc

        if last_response is not None and last_response.status_code == 429:
            retry_after = _retry_after_seconds(last_response.headers.get("Retry-After"))
            raise SourceRateLimited(f"Rate limited by {host}", retry_after)
        status = last_response.status_code if last_response is not None else "unknown"
        raise SourceRequestFailed(f"HTTP {status}: {safe_url}")

    def _wait(self, state: RetryCallState) -> float:
        exc = state.outcome.exception() if state.outcome else None
        if isinstance(exc, _RetryableStatus):
            retry_after = _retry_after_seconds(exc.response.headers.get("Retry-After"))
            if retry_after is not None:
                return min(float(retry_after), self.settings.retry_max_wait_s)
        backoff = wait_exponential(
            multiplier=self.settings.retry_min_wait_s,
            min=self.settings.retry_min_wait_s,
            max=self.settings.retry_max_wait_s,
        )
        return backoff(state)


def _retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, int((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()))
        except (TypeError, ValueError):
            return None


def create_http_client(settings: ParserSettings | None = None) -> HttpClient:
    return HttpClient(settings)
