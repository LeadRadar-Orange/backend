"""Shared helpers used across source adapters: document construction, HTML/RSS parsing, and naming."""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import trafilatura
from lxml import etree, html

from ..contracts import Document, ResolvedCompany, SourceType
from ..errors import ParserError
from ..normalize import (
    MAX_PAGE_CHARS,
    canonicalize_url,
    clean_text,
    clean_title,
    content_hash,
    detect_language,
    utc_datetime,
)

_SHORT_NAME_LEN = 4


@dataclass(frozen=True)
class ExtractedPage:
    """Main article text and metadata extracted from an HTML page."""

    text: str
    title: str | None
    date: str | None


@dataclass(frozen=True)
class FeedItem:
    """Single item parsed from an RSS 2.0 feed."""

    title: str
    link: str
    description: str
    published: str | None
    source: str | None


def make_document(
    *,
    source_type: SourceType,
    source_name: str,
    url: str,
    text: str,
    title: str | None = None,
    published_at: datetime | str | None = None,
    language: str | None = None,
    meta: dict[str, Any] | None = None,
    max_chars: int = MAX_PAGE_CHARS,
) -> Document:
    """Build a normalized `Document` with canonical URL, cleaned text, hash, UTC dates, and language."""
    normalized_text = clean_text(text, max_chars=max_chars)
    return Document(
        source_type=source_type,
        source_name=source_name,
        url=url,
        canonical_url=canonicalize_url(url),
        title=clean_title(title),
        text=normalized_text,
        published_at=utc_datetime(published_at),
        fetched_at=datetime.now(UTC),
        language=language or detect_language(normalized_text),
        content_hash=content_hash(normalized_text),
        meta=meta or {},
    )


def is_html(response: httpx.Response) -> bool:
    """Return True when a response looks like HTML or XML (or omits Content-Type)."""
    content_type = response.headers.get("content-type", "").lower()
    return not content_type or "html" in content_type or "xml" in content_type


async def extract_page(document: str, url: str | None = None) -> ExtractedPage | None:
    """Extract main page text and metadata using trafilatura off the event loop."""
    return await asyncio.to_thread(_extract_page_sync, document, url)


def search_name(company: ResolvedCompany) -> str:
    """Choose a disambiguated query name: prefer legal name, expanding short names via aliases."""
    legal_name = company.firmographics.legal_name if company.firmographics else None
    chosen = (legal_name or company.name or company.domain).strip()
    if len(chosen) <= _SHORT_NAME_LEN:
        longer_alias = next(
            (alias.strip() for alias in company.aliases if len(alias.strip()) > len(chosen)),
            None,
        )
        if longer_alias:
            chosen = longer_alias
    return chosen.replace('"', "")


def parse_feed(content: bytes) -> list[FeedItem]:
    """Parse RSS 2.0 `<item>` nodes safely with XML entity expansion and network access disabled."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(content, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ParserError(f"Invalid RSS feed: {exc}") from exc

    items: list[FeedItem] = []
    for node in root.iter("item"):
        items.append(
            FeedItem(
                title=(node.findtext("title") or "").strip(),
                link=(node.findtext("link") or "").strip(),
                description=plain_text(node.findtext("description") or ""),
                published=(node.findtext("pubDate") or "").strip() or None,
                source=(node.findtext("source") or "").strip() or None,
            )
        )
    return items


def plain_text(value: str) -> str:
    """Strip HTML tags from a short fragment while falling back to the raw string on parse error."""
    stripped = value.strip()
    if not stripped or "<" not in stripped:
        return stripped
    try:
        return " ".join(html.fromstring(stripped).text_content().split())
    except (etree.ParserError, ValueError):
        return stripped


def raise_if_nothing_succeeded(succeeded: int, failures: list[Exception]) -> None:
    """Allow partial query failures inside a multi-query adapter, but surface total failure."""
    if not succeeded and failures:
        raise failures[0]


def _extract_page_sync(document: str, url: str | None) -> ExtractedPage | None:
    raw = trafilatura.extract(
        document,
        url=url,
        output_format="json",
        with_metadata=True,
        favor_precision=True,
        include_comments=False,
    )
    if not raw:
        return None
    payload = json.loads(raw)
    text = str(payload.get("text") or "").strip()
    if not text:
        return None
    return ExtractedPage(
        text=text,
        title=payload.get("title") or None,
        date=payload.get("date") or None,
    )
