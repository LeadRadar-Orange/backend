"""URL, text, timestamp, and deduplication normalization helpers for collected documents."""

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fast_langdetect import detect

from .contracts import Document

TRACKING_PARAMS = {"gclid", "fbclid", "mc_cid", "mc_eid"}
MAX_PAGE_CHARS = 50_000
MAX_JOB_CHARS = 8_000
MAX_REPORT_CHARS = 40_000
MAX_TITLE_CHARS = 500
COOKIE_LINES = re.compile(
    r"^(accept (all )?cookies|cookie settings|manage cookies|privacy settings|alle cookies akzeptieren)$",
    re.IGNORECASE,
)

_WHITESPACE_RE = re.compile(r"\s+")
_MIN_LANG_DETECT_CHARS = 40
_LANG_DETECT_SAMPLE_CHARS = 400
_DEFAULT_PORTS = {80, 443}


def canonicalize_url(url: str) -> str:
    """Normalize scheme, host, default ports, trailing slash, fragment, and tracking parameters."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower() or "https"
    host = (parts.hostname or "").lower()
    netloc = _format_netloc(host, parts.port)
    path = parts.path.rstrip("/") or ""
    query = _strip_tracking_query(parts.query)
    return urlunsplit((scheme, netloc, path, query, ""))


def clean_text(text: str, *, max_chars: int = MAX_PAGE_CHARS) -> str:
    """Collapse inline whitespace, drop cookie prompts and duplicate lines, and enforce max length."""
    seen_lines: set[str] = set()
    kept_lines: list[str] = []
    for raw_line in text.splitlines():
        line = _collapse_whitespace(raw_line)
        folded = line.casefold()
        if not line or COOKIE_LINES.match(line) or folded in seen_lines:
            continue
        seen_lines.add(folded)
        kept_lines.append(line)
    return "\n".join(kept_lines)[:max_chars].rstrip()


def content_hash(text: str) -> str:
    """Compute a whitespace- and case-insensitive SHA-256 fingerprint for deduplication."""
    normalized = _collapse_whitespace(text).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def detect_language(text: str) -> str | None:
    """Detect the dominant ISO language code from a short prefix of cleaned text."""
    if len(text.strip()) < _MIN_LANG_DETECT_CHARS:
        return None
    sample = " ".join(text.split())[:_LANG_DETECT_SAMPLE_CHARS]
    try:
        detected = detect(sample, low_memory=True)
    except (ValueError, RuntimeError):
        return None
    return str(detected.get("lang")) if isinstance(detected, dict) else None


def clean_title(title: str | None) -> str | None:
    """Normalize whitespace in a document title and cap its length."""
    if not title:
        return None
    cleaned = _collapse_whitespace(title)[:MAX_TITLE_CHARS].rstrip()
    return cleaned or None


def utc_datetime(value: datetime | date | str | None) -> datetime | None:
    """Parse ISO 8601, RFC 2822, or date-only inputs into UTC; naive timestamps are assumed UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        parsed: datetime | None = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        parsed = _parse_datetime(value.strip())
    else:
        parsed = value
    if parsed is None:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def deduplicate(documents: Iterable[Document]) -> list[Document]:
    """Keep the first document for each canonical URL and content hash."""
    seen_urls: set[str] = set()
    seen_hashes: set[str] = set()
    unique: list[Document] = []
    for document in documents:
        if document.canonical_url in seen_urls or document.content_hash in seen_hashes:
            continue
        seen_urls.add(document.canonical_url)
        seen_hashes.add(document.content_hash)
        unique.append(document)
    return unique


def _format_netloc(host: str, port: int | None) -> str:
    if port is None or port in _DEFAULT_PORTS:
        return host
    return f"{host}:{port}"


def _strip_tracking_query(query: str) -> str:
    kept_pairs = [
        (key, value)
        for key, value in parse_qsl(query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    return urlencode(kept_pairs)


def _collapse_whitespace(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _parse_datetime(value: str) -> datetime | None:
    iso_value = value.replace("Z", "+00:00")
    for candidate in (iso_value, iso_value.replace(" ", "T", 1)):
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            continue
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
