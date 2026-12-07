"""Company resolution: inspect homepage, contact pages, careers/ATS, Wikidata, and GLEIF."""

import json
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from lxml import etree, html

from .contracts import AtsRef, CompanyRef, Firmographics, ResolvedCompany
from .errors import ParserError
from .gleif import firmographics_from, lei_record, search_lei
from .http import HttpClient, create_http_client, is_blocked_host
from .normalize import canonicalize_url
from .taxonomy import load_data
from .wikidata import resolve_firmographics

CAREER_MARKERS = ("career", "karriere", "jobs", "vacancies", "stellen", "join-us")
NEWS_MARKERS = ("newsroom", "news", "press", "presse", "media")
CAREER_PATHS = ("/careers", "/karriere", "/jobs", "/en/careers")
CONTACT_MARKERS = ("contact", "kontakt", "impressum", "imprint", "legal-notice", "mentions-legales")
MAX_CONTACT_PAGES = 2
MAX_EMAILS = 5
MAX_PHONES = 3

EMAIL_RE = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24}", re.I)
# "info(at)example.de", "info [at] example [dot] de" — common in German imprints
_AT_RE = re.compile(r"\s*(?:\[at\]|\(at\)|\{at\})\s*", re.I)
_DOT_RE = re.compile(r"\s*(?:\[dot\]|\(dot\)|\{dot\})\s*", re.I)
# "Tel.: +49 (0)228 123-0", "Phone +44 20 7946 0000"; fax numbers carry their own label and are skipped
_PHONE_TEXT_RE = re.compile(
    r"(?<![a-z])(?:tel(?:efon|ephone)?|phone|fon)\.?\s*:?\s*(\+?\d[\d\s()/.\-]{5,}\d)", re.I
)
_NO_REPLY_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon")
_ASSET_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
_SIZE_RE = re.compile(r"(\d+)x(\d+)")
MIN_LOGO_PX = 64  # smaller icons rank below the schema.org logo
MAX_LOGO_URL_LENGTH = 2048
LINKEDIN_COMPANY_RE = re.compile(
    r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/(company|school|showcase)/([^/?#]+)", re.I
)

_HTTP_PARSE_ERRORS = (ParserError, httpx.HTTPError, etree.ParserError, ValueError)
_REGISTRY_ERRORS = (ParserError, httpx.HTTPError, ValueError, KeyError, TypeError)


@dataclass
class _SiteInspection:
    homepage_url: str
    own_domains: set[str]
    careers_url: str | None
    newsroom_url: str | None
    ats: AtsRef | None
    linkedin_url: str | None = None
    logo_url: str | None = None
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    homepage_links: list[str] = field(default_factory=list)
    homepage_reachable: bool = True


@lru_cache
def ats_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """Load compiled ATS URL/HTML regexes from packaged taxonomy data."""
    data = load_data("ats_patterns.yaml")
    if not isinstance(data, dict):
        raise ValueError("ats_patterns.yaml must contain a mapping")
    return [(str(item["kind"]), re.compile(str(item["pattern"]), re.I)) for item in data.values()]


async def resolve_company(ref: CompanyRef, *, http: HttpClient | None = None) -> ResolvedCompany:
    """Resolve a minimal CompanyRef into homepage, contact info, careers/ATS, and firmographics."""
    if http is not None:
        return await _resolve(ref, http)
    async with create_http_client() as owned_http:
        return await _resolve(ref, owned_http)


async def _resolve(ref: CompanyRef, http: HttpClient) -> ResolvedCompany:
    notes: list[str] = []

    site = await _inspect_homepage(ref, http, notes)
    if site.homepage_reachable:
        await _crawl_contact_pages(site, http)

    emails = _filter_own_emails(site.emails, site.own_domains)
    if not emails:
        notes.append("emails not found")
    phones = list(dict.fromkeys(site.phones))[:MAX_PHONES]

    await _resolve_careers_and_ats(site, http, notes)
    firmographics = await _enrich_firmographics(ref, http, notes)

    return ResolvedCompany(
        **ref.model_dump(exclude={"careers_url", "newsroom_url", "ats", "country_code", "wikidata_qid"}),
        country_code=ref.country_code or (firmographics.country_code if firmographics else None),
        wikidata_qid=ref.wikidata_qid or (firmographics.wikidata_qid if firmographics else None),
        careers_url=site.careers_url,
        newsroom_url=site.newsroom_url,
        ats=site.ats,
        homepage_url=site.homepage_url,
        own_domains=sorted(site.own_domains),
        linkedin_url=site.linkedin_url,
        logo_url=site.logo_url or (firmographics.logo_url if firmographics else None),
        emails=emails,
        phones=phones,
        firmographics=firmographics,
        resolved_at=datetime.now(UTC),
        notes=notes,
    )


async def _inspect_homepage(
    ref: CompanyRef,
    http: HttpClient,
    notes: list[str],
) -> _SiteInspection:
    """Fetch the company homepage and extract navigation links, ATS hints, branding, and contacts."""
    site = _SiteInspection(
        homepage_url=f"https://{ref.domain}",
        own_domains={ref.domain},
        careers_url=ref.careers_url,
        newsroom_url=ref.newsroom_url,
        ats=ref.ats,
    )
    try:
        response = await http.get(site.homepage_url)
        site.homepage_url = str(response.url)
        redirected_host = _bare_host(response.url.host or "")
        if redirected_host:
            site.own_domains.add(redirected_host)
        links = _extract_links(response.text, site.homepage_url)
        site.homepage_links = links
        site.careers_url = site.careers_url or _first_matching_link(links, CAREER_MARKERS, site.own_domains)
        site.newsroom_url = site.newsroom_url or _first_matching_link(links, NEWS_MARKERS, site.own_domains)
        site.ats = site.ats or detect_ats("\n".join([response.text, *links]))
        site.linkedin_url = linkedin_company_url(links)
        site.logo_url = extract_logo(response.text, site.homepage_url)
        site.emails = extract_emails(response.text)
        site.phones = extract_phones(response.text)
    except _HTTP_PARSE_ERRORS:
        site.homepage_reachable = False
        notes.append("homepage unavailable")
    return site


async def _crawl_contact_pages(site: _SiteInspection, http: HttpClient) -> None:
    """Visit up to MAX_CONTACT_PAGES own-domain contact/imprint pages for emails, phones, and LinkedIn."""
    for url in _contact_pages(site.homepage_links, site.homepage_url, site.own_domains):
        try:
            page = await http.get(url, attempts=1)
            site.emails.extend(extract_emails(page.text))
            site.phones.extend(extract_phones(page.text))
            if site.linkedin_url is None:
                site.linkedin_url = linkedin_company_url(_extract_links(page.text, str(page.url)))
        except _HTTP_PARSE_ERRORS:
            continue


async def _resolve_careers_and_ats(
    site: _SiteInspection,
    http: HttpClient,
    notes: list[str],
) -> None:
    """Locate a careers page if missing and detect any hosted ATS behind it."""
    if site.careers_url is None and site.homepage_reachable:
        site.careers_url = await _probe_career_paths(site.homepage_url, http)

    if site.careers_url is None:
        notes.append("careers not found")
    elif site.ats is None:
        site.ats = detect_ats(site.careers_url) or await _detect_ats_on_page(site.careers_url, http)

    if site.ats is not None:
        notes.append(f"ATS: {site.ats.kind}")
        if site.ats.host:
            site.own_domains.add(_bare_host(site.ats.host))
    elif site.careers_url is not None:
        notes.append("ATS not detected; careers_html fallback")


async def _enrich_firmographics(
    ref: CompanyRef,
    http: HttpClient,
    notes: list[str],
) -> Firmographics | None:
    """Look up firmographics on Wikidata and fill missing legal identity fields from GLEIF."""
    firmographics: Firmographics | None = None
    wikidata_failed = False
    try:
        firmographics = await resolve_firmographics(ref, http)
    except _REGISTRY_ERRORS:
        wikidata_failed = True
        notes.append("wikidata unavailable")

    if firmographics is None and not wikidata_failed:
        notes.append("wikidata entity not found")

    if "gleif" in http.settings.adapters:
        try:
            firmographics = await _complete_with_gleif(ref, firmographics, http, notes)
        except _REGISTRY_ERRORS:
            notes.append("gleif unavailable")
    return firmographics


async def _complete_with_gleif(
    ref: CompanyRef,
    firmographics: Firmographics | None,
    http: HttpClient,
    notes: list[str],
) -> Firmographics | None:
    """Fill LEI / legal name from GLEIF when Wikidata lacks them (no request when Wikidata has both)."""
    if firmographics is not None and firmographics.lei and firmographics.legal_name:
        return firmographics

    if firmographics is not None and firmographics.lei:
        record = await lei_record(firmographics.lei, http)
    else:
        legal_name = firmographics.legal_name if firmographics else None
        candidate_names = [name for name in (legal_name, ref.name, *ref.aliases) if name]
        country = ref.country_code or (firmographics.country_code if firmographics else None)
        record = await search_lei(ref.model_copy(update={"country_code": country}), http, candidate_names)

    if record is None:
        return firmographics

    notes.append(f"GLEIF: {record.lei}")
    if firmographics is None:
        return firmographics_from(record)
    return firmographics.model_copy(
        update={
            "lei": firmographics.lei or record.lei,
            "legal_name": firmographics.legal_name or record.legal_name,
            "country_code": firmographics.country_code or record.country_code,
            "hq_city": firmographics.hq_city or record.city,
            "source": f"{firmographics.source}+gleif",
        }
    )


def detect_ats(content: str) -> AtsRef | None:
    """Match the first known ATS signature in raw HTML or URLs."""
    for kind, pattern in ats_patterns():
        match = pattern.search(content)
        if not match:
            continue
        groups = match.groupdict()
        raw_host = groups.get("host")
        host = raw_host.lower() if raw_host else urlsplit(f"https://{match.group(0)}").hostname
        return AtsRef(
            kind=kind,  # type: ignore[arg-type]
            token=groups["token"],
            host=host,
            site=groups.get("site"),
        )
    return None


async def _detect_ats_on_page(url: str, http: HttpClient) -> AtsRef | None:
    try:
        response = await http.get(url)
    except (ParserError, httpx.HTTPError):
        return None
    candidates = [str(response.url), response.text]
    tree = _parse_html(response.text)
    if tree is not None:
        candidates.extend(str(value) for value in tree.xpath("//a/@href | //iframe/@src | //script/@src"))
    return detect_ats("\n".join(candidates))


async def _probe_career_paths(homepage: str, http: HttpClient) -> str | None:
    canonical_home = canonicalize_url(homepage)
    for path in CAREER_PATHS:
        try:
            response = await http.get(urljoin(homepage, path), attempts=1)
        except (ParserError, httpx.HTTPError):
            continue
        if canonicalize_url(str(response.url)) != canonical_home:
            return str(response.url)
    return None


def extract_logo(document: str, base: str) -> str | None:
    """Pick the best square-ish brand mark: apple-touch-icon, SVG/large icon, schema.org logo, else any icon."""
    tree = _parse_html(document)
    if tree is None:
        return None

    ranked: list[tuple[int, int, str]] = []  # (priority_tier, pixel_size, href)
    for link in tree.xpath("//link[@href][@rel]"):
        rel_tokens = set(str(link.get("rel")).lower().split())
        href = str(link.get("href"))
        size = _icon_size(link.get("sizes"))
        if rel_tokens & {"apple-touch-icon", "apple-touch-icon-precomposed"}:
            ranked.append((4, size, href))
        elif "icon" in rel_tokens:
            is_svg = link.get("type") == "image/svg+xml" or href.lower().split("?", 1)[0].endswith(".svg")
            tier = 3 if (is_svg or size >= MIN_LOGO_PX) else 1
            ranked.append((tier, size, href))

    ranked.extend((2, 0, href) for href in _json_ld_logos(tree))

    for _, _, href in sorted(ranked, key=lambda item: (-item[0], -item[1])):
        url = urljoin(base, href.strip())
        if urlsplit(url).scheme in {"http", "https"} and len(url) <= MAX_LOGO_URL_LENGTH:
            return url
    return None


def extract_emails(document: str) -> list[str]:
    """Extract published email addresses from mailto links, Cloudflare tokens, and visible text."""
    tree = _parse_html(document)
    if tree is None:
        return []

    raw_candidates: list[str] = []
    for href in (str(value) for value in tree.xpath("//a[@href]/@href")):
        lowered = href.lower()
        if lowered.startswith("mailto:"):
            raw_candidates.extend(unquote(href[7:].split("?", 1)[0]).split(","))
        elif "/cdn-cgi/l/email-protection#" in href:
            raw_candidates.append(_decode_cloudflare_email(href.rsplit("#", 1)[1]))
    raw_candidates.extend(_decode_cloudflare_email(str(value)) for value in tree.xpath("//@data-cfemail"))

    visible_text = _visible_text(tree)
    deobfuscated = _DOT_RE.sub(".", _AT_RE.sub("@", visible_text))
    raw_candidates.extend(EMAIL_RE.findall(deobfuscated))
    return list(dict.fromkeys(cleaned for item in raw_candidates if (cleaned := _clean_email(item))))


def extract_phones(document: str) -> list[str]:
    """Extract published phone numbers from tel: links and labelled text entries."""
    tree = _parse_html(document)
    if tree is None:
        return []

    raw_candidates = [
        unquote(href[4:])
        for href in (str(value) for value in tree.xpath("//a[@href]/@href"))
        if href.lower().startswith("tel:")
    ]
    raw_candidates.extend(_PHONE_TEXT_RE.findall(_visible_text(tree)))
    return list(dict.fromkeys(cleaned for item in raw_candidates if (cleaned := _clean_phone(item))))


def linkedin_company_url(links: list[str]) -> str | None:
    """Return a canonical linkedin.com/company/<slug> URL stripped of subpaths and tracking params."""
    for link in links:
        match = LINKEDIN_COMPANY_RE.match(link)
        if match:
            return f"https://www.linkedin.com/{match.group(1).lower()}/{match.group(2)}"
    return None


def _parse_html(document: str) -> html.HtmlElement | None:
    try:
        return html.fromstring(document)
    except (etree.ParserError, ValueError):
        return None


def _visible_text(tree: html.HtmlElement) -> str:
    for element in tree.xpath("//script | //style | //noscript"):
        element.drop_tree()
    return " ".join(tree.itertext())


def _extract_links(document: str, base: str) -> list[str]:
    return [urljoin(base, str(value)) for value in html.fromstring(document).xpath("//a[@href]/@href")]


def _first_matching_link(links: list[str], markers: tuple[str, ...], own_domains: set[str]) -> str | None:
    """Prefer links on the company's own site; never return block-listed hosts."""
    matching: list[str] = []
    for link in links:
        parts = urlsplit(link)
        host = (parts.hostname or "").lower()
        if parts.scheme not in {"http", "https"} or is_blocked_host(host):
            continue
        if any(marker in f"{host}{parts.path}".lower() for marker in markers):
            matching.append(link)
    own = [link for link in matching if _is_own_host(urlsplit(link).hostname or "", own_domains)]
    return (own or matching or [None])[0]


def _contact_pages(links: list[str], homepage: str, own_domains: set[str]) -> list[str]:
    canonical_home = canonicalize_url(homepage)
    pages: dict[str, str] = {}
    for link in links:
        parts = urlsplit(link)
        if parts.scheme not in {"http", "https"} or not _is_own_host(parts.hostname or "", own_domains):
            continue
        if any(marker in parts.path.lower() for marker in CONTACT_MARKERS):
            key = canonicalize_url(link)
            if key != canonical_home:
                pages.setdefault(key, link)
    return list(pages.values())[:MAX_CONTACT_PAGES]


def _bare_host(host: str) -> str:
    return host.lower().removeprefix("www.")


def _is_own_host(host: str, own_domains: set[str]) -> bool:
    normalized = _bare_host(host)
    return any(normalized == domain or normalized.endswith(f".{domain}") for domain in own_domains)


def _icon_size(sizes: str | None) -> int:
    if sizes and sizes.strip().lower() == "any":
        return 1024
    return max((int(width) for width, _ in _SIZE_RE.findall(sizes or "")), default=0)


def _json_ld_logos(tree: html.HtmlElement) -> list[str]:
    logos: list[str] = []
    for script in tree.xpath("//script[@type='application/ld+json']/text()"):
        try:
            payload = json.loads(str(script))
        except ValueError:
            continue
        queue: deque[object] = deque([payload])
        while queue:
            node = queue.popleft()  # document order: the page's own Organization comes first
            if isinstance(node, list):
                queue.extend(node)
            elif isinstance(node, dict):
                logo = node.get("logo")
                if isinstance(logo, dict):
                    logo = logo.get("url") or logo.get("contentUrl")
                if isinstance(logo, str) and logo.strip():
                    logos.append(logo)
                graph = node.get("@graph")
                if graph is not None:
                    queue.append(graph)
    return logos


def _filter_own_emails(emails: list[str], own_domains: set[str]) -> list[str]:
    """Keep only addresses on the company's own domains (skipping agencies and external DPOs)."""
    own = [email for email in emails if _is_own_host(email.rsplit("@", 1)[1], own_domains)]
    return list(dict.fromkeys(own))[:MAX_EMAILS]


def _clean_email(raw: str) -> str | None:
    email = raw.strip().strip(".").lower()
    if not EMAIL_RE.fullmatch(email) or email.endswith(_ASSET_SUFFIXES):
        return None
    if email.split("@", 1)[0].startswith(_NO_REPLY_PREFIXES):
        return None
    return email


def _clean_phone(raw: str) -> str | None:
    phone = " ".join(raw.split()).strip(" .-/")
    digits = sum(char.isdigit() for char in phone)
    return phone if 7 <= digits <= 15 else None


def _decode_cloudflare_email(encoded: str) -> str:
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return ""
    return bytes(byte ^ data[0] for byte in data[1:]).decode("utf-8", "ignore") if data else ""
