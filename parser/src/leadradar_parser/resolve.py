import json
import re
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
_NO_REPLY = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon")
_ASSET_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
_SIZE_RE = re.compile(r"(\d+)x(\d+)")
MIN_LOGO_PX = 64  # smaller icons rank below the schema.org logo
MAX_LOGO_URL_LENGTH = 2048
LINKEDIN_COMPANY_RE = re.compile(
    r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/(company|school|showcase)/([^/?#]+)", re.I
)


@lru_cache
def ats_patterns() -> list[tuple[str, re.Pattern[str]]]:
    data = load_data("ats_patterns.yaml")
    if not isinstance(data, dict):
        raise ValueError("ats_patterns.yaml must contain a mapping")
    return [(str(item["kind"]), re.compile(str(item["pattern"]), re.I)) for item in data.values()]


async def resolve_company(ref: CompanyRef, *, http: HttpClient | None = None) -> ResolvedCompany:
    if http is not None:
        return await _resolve(ref, http)
    async with create_http_client() as owned_http:
        return await _resolve(ref, owned_http)


async def _resolve(ref: CompanyRef, http: HttpClient) -> ResolvedCompany:
    homepage = f"https://{ref.domain}"
    own_domains = {ref.domain}
    careers_url = ref.careers_url
    newsroom_url = ref.newsroom_url
    ats = ref.ats
    linkedin_url = None
    logo_url = None
    emails: list[str] = []
    phones: list[str] = []
    notes: list[str] = []
    try:
        response = await http.get(homepage)
        homepage = str(response.url)
        redirected_host = (response.url.host or "").lower().removeprefix("www.")
        if redirected_host:
            own_domains.add(redirected_host)
        links = _links(response.text, homepage)
        careers_url = careers_url or _first_matching_link(links, CAREER_MARKERS, own_domains)
        newsroom_url = newsroom_url or _first_matching_link(links, NEWS_MARKERS, own_domains)
        ats = ats or detect_ats("\n".join([response.text, *links]))
        linkedin_url = linkedin_company_url(links)
        logo_url = extract_logo(response.text, homepage)
        emails = extract_emails(response.text)
        phones = extract_phones(response.text)
    except (ParserError, httpx.HTTPError, etree.ParserError, ValueError):
        notes.append("homepage unavailable")
    else:
        for url in _contact_pages(links, homepage, own_domains):
            try:
                page = await http.get(url, attempts=1)
                emails.extend(extract_emails(page.text))
                phones.extend(extract_phones(page.text))
                linkedin_url = linkedin_url or linkedin_company_url(_links(page.text, str(page.url)))
            except (ParserError, httpx.HTTPError, etree.ParserError, ValueError):
                continue
    emails = _own_emails(emails, own_domains)
    if not emails:
        notes.append("emails not found")
    phones = list(dict.fromkeys(phones))[:MAX_PHONES]

    if careers_url is None and "homepage unavailable" not in notes:
        careers_url = await _probe_career_paths(homepage, http)
    if careers_url is None:
        notes.append("careers not found")
    elif ats is None:
        ats = detect_ats(careers_url)
        if ats is None:
            ats = await _detect_ats_on_page(careers_url, http)

    if ats:
        notes.append(f"ATS: {ats.kind}")
        if ats.host:
            own_domains.add(ats.host.lower().removeprefix("www."))
    elif careers_url:
        notes.append("ATS not detected; careers_html fallback")

    try:
        firmographics = await resolve_firmographics(ref, http)
    except (ParserError, httpx.HTTPError, ValueError, KeyError, TypeError):
        firmographics = None
        notes.append("wikidata unavailable")
    if firmographics is None and "wikidata unavailable" not in notes:
        notes.append("wikidata entity not found")
    if "gleif" in http.settings.adapters:
        try:
            firmographics = await _complete_with_gleif(ref, firmographics, http, notes)
        except (ParserError, httpx.HTTPError, ValueError, KeyError, TypeError):
            notes.append("gleif unavailable")
    return ResolvedCompany(
        **ref.model_dump(exclude={"careers_url", "newsroom_url", "ats", "country_code", "wikidata_qid"}),
        country_code=ref.country_code or (firmographics.country_code if firmographics else None),
        wikidata_qid=ref.wikidata_qid or (firmographics.wikidata_qid if firmographics else None),
        careers_url=careers_url,
        newsroom_url=newsroom_url,
        ats=ats,
        homepage_url=homepage,
        own_domains=sorted(own_domains),
        linkedin_url=linkedin_url,
        logo_url=logo_url or (firmographics.logo_url if firmographics else None),
        emails=emails,
        phones=phones,
        firmographics=firmographics,
        resolved_at=datetime.now(UTC),
        notes=notes,
    )


async def _complete_with_gleif(
    ref: CompanyRef, firmographics: Firmographics | None, http: HttpClient, notes: list[str]
) -> Firmographics | None:
    """Fill LEI / legal name from GLEIF when Wikidata lacks them (no request when Wikidata has the LEI)."""
    if firmographics is not None and firmographics.lei and firmographics.legal_name:
        return firmographics
    record = None
    if firmographics is not None and firmographics.lei:
        record = await lei_record(firmographics.lei, http)
    else:
        legal_name = firmographics.legal_name if firmographics else None
        names = [name for name in (legal_name, ref.name, *ref.aliases) if name]
        country = ref.country_code or (firmographics.country_code if firmographics else None)
        record = await search_lei(ref.model_copy(update={"country_code": country}), http, names)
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
    for kind, pattern in ats_patterns():
        match = pattern.search(content)
        if not match:
            continue
        groups = match.groupdict()
        host = groups.get("host")
        return AtsRef(
            kind=kind,  # type: ignore[arg-type]
            token=groups["token"],
            host=host.lower() if host else urlsplit(f"https://{match.group(0)}").hostname,
            site=groups.get("site"),
        )
    return None


async def _detect_ats_on_page(url: str, http: HttpClient) -> AtsRef | None:
    try:
        response = await http.get(url)
    except (ParserError, httpx.HTTPError):
        return None
    candidates = [str(response.url), response.text]
    try:
        tree = html.fromstring(response.text)
        candidates.extend(str(value) for value in tree.xpath("//a/@href | //iframe/@src | //script/@src"))
    except (etree.ParserError, ValueError):
        pass
    return detect_ats("\n".join(candidates))


async def _probe_career_paths(homepage: str, http: HttpClient) -> str | None:
    for path in CAREER_PATHS:
        try:
            response = await http.get(urljoin(homepage, path), attempts=1)
        except (ParserError, httpx.HTTPError):
            continue
        final = canonicalize_url(str(response.url))
        if final != canonicalize_url(homepage):
            return str(response.url)
    return None


def _links(document: str, base: str) -> list[str]:
    return [urljoin(base, str(value)) for value in html.fromstring(document).xpath("//a[@href]/@href")]


def _first_matching_link(links: list[str], markers: tuple[str, ...], own_domains: set[str]) -> str | None:
    """Prefer links on the company's own site; never return block-listed hosts."""
    matching = []
    for link in links:
        parts = urlsplit(link)
        host = (parts.hostname or "").lower()
        if parts.scheme not in {"http", "https"} or is_blocked_host(host):
            continue
        if any(marker in f"{host}{parts.path}".lower() for marker in markers):
            matching.append(link)
    own = [link for link in matching if _is_own_host(urlsplit(link).hostname or "", own_domains)]
    return (own or matching or [None])[0]


def _is_own_host(host: str, own_domains: set[str]) -> bool:
    host = host.lower().removeprefix("www.")
    return any(host == domain or host.endswith(f".{domain}") for domain in own_domains)


def extract_logo(document: str, base: str) -> str | None:
    """The best square-ish mark for an avatar: apple-touch-icon, then an SVG or the largest icon, then the
    schema.org Organization logo, then any declared icon. Only absolute http(s) URLs (no inline data:)."""
    try:
        tree = html.fromstring(document)
    except (etree.ParserError, ValueError):
        return None
    ranked: list[tuple[int, int, str]] = []  # (tier, size, href): higher is better
    for link in tree.xpath("//link[@href][@rel]"):
        rel = set(str(link.get("rel")).lower().split())
        href = str(link.get("href"))
        size = _icon_size(link.get("sizes"))
        if rel & {"apple-touch-icon", "apple-touch-icon-precomposed"}:
            ranked.append((4, size, href))
        elif "icon" in rel:
            svg = link.get("type") == "image/svg+xml" or href.lower().split("?", 1)[0].endswith(".svg")
            ranked.append((3 if svg or size >= MIN_LOGO_PX else 1, size, href))
    ranked.extend((2, 0, href) for href in _json_ld_logos(tree))
    for _, _, href in sorted(ranked, key=lambda item: (-item[0], -item[1])):
        url = urljoin(base, href.strip())
        if urlsplit(url).scheme in {"http", "https"} and len(url) <= MAX_LOGO_URL_LENGTH:
            return url
    return None


def _icon_size(sizes: str | None) -> int:
    if sizes and sizes.strip().lower() == "any":
        return 1024
    return max((int(width) for width, _ in _SIZE_RE.findall(sizes or "")), default=0)


def _json_ld_logos(tree: html.HtmlElement) -> list[str]:
    logos: list[str] = []
    for script in tree.xpath("//script[@type='application/ld+json']/text()"):
        try:
            data = json.loads(str(script))
        except ValueError:
            continue
        stack = [data]
        while stack:
            node = stack.pop(0)  # document order: the page's own Organization comes first
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                logo = node.get("logo")
                if isinstance(logo, dict):
                    logo = logo.get("url") or logo.get("contentUrl")
                if isinstance(logo, str) and logo.strip():
                    logos.append(logo)
                if graph := node.get("@graph"):
                    stack.append(graph)
    return logos


def extract_emails(document: str) -> list[str]:
    """Addresses published on a page: mailto links, Cloudflare-protected addresses, plain and "(at)" text."""
    try:
        tree = html.fromstring(document)
    except (etree.ParserError, ValueError):
        return []
    found: list[str] = []
    for href in (str(value) for value in tree.xpath("//a[@href]/@href")):
        if href.lower().startswith("mailto:"):
            found.extend(unquote(href[7:].split("?", 1)[0]).split(","))
        elif "/cdn-cgi/l/email-protection#" in href:
            found.append(_cloudflare_email(href.rsplit("#", 1)[1]))
    found.extend(_cloudflare_email(str(value)) for value in tree.xpath("//@data-cfemail"))
    for element in tree.xpath("//script | //style | //noscript"):
        element.drop_tree()
    text = _DOT_RE.sub(".", _AT_RE.sub("@", " ".join(tree.itertext())))
    found.extend(EMAIL_RE.findall(text))
    return list(dict.fromkeys(email for email in map(_clean_email, found) if email))


def extract_phones(document: str) -> list[str]:
    """Numbers published on a page: tel: links, then numbers after a "Tel" / "Phone" label in the text."""
    try:
        tree = html.fromstring(document)
    except (etree.ParserError, ValueError):
        return []
    found = [
        unquote(href[4:])
        for href in (str(value) for value in tree.xpath("//a[@href]/@href"))
        if href.lower().startswith("tel:")
    ]
    for element in tree.xpath("//script | //style | //noscript"):
        element.drop_tree()
    found.extend(_PHONE_TEXT_RE.findall(" ".join(tree.itertext())))
    return list(dict.fromkeys(phone for phone in map(_clean_phone, found) if phone))


def _clean_phone(raw: str) -> str | None:
    phone = " ".join(raw.split()).strip(" .-/")
    digits = sum(char.isdigit() for char in phone)
    return phone if 7 <= digits <= 15 else None


def linkedin_company_url(links: list[str]) -> str | None:
    """The company page (linkedin.com/company/<slug>), without /jobs, /posts and tracking parameters."""
    for link in links:
        if match := LINKEDIN_COMPANY_RE.match(link):
            return f"https://www.linkedin.com/{match.group(1).lower()}/{match.group(2)}"
    return None


def _contact_pages(links: list[str], homepage: str, own_domains: set[str]) -> list[str]:
    home = canonicalize_url(homepage)
    pages: dict[str, str] = {}
    for link in links:
        parts = urlsplit(link)
        if parts.scheme not in {"http", "https"} or not _is_own_host(parts.hostname or "", own_domains):
            continue
        if any(marker in parts.path.lower() for marker in CONTACT_MARKERS):
            key = canonicalize_url(link)
            if key != home:
                pages.setdefault(key, link)
    return list(pages.values())[:MAX_CONTACT_PAGES]


def _own_emails(emails: list[str], own_domains: set[str]) -> list[str]:
    """Only the company's own addresses: an imprint also lists the web agency and the external DPO."""
    own = [email for email in emails if _is_own_host(email.rsplit("@", 1)[1], own_domains)]
    return list(dict.fromkeys(own))[:MAX_EMAILS]


def _clean_email(raw: str) -> str | None:
    email = raw.strip().strip(".").lower()
    if not EMAIL_RE.fullmatch(email) or email.endswith(_ASSET_SUFFIXES):
        return None
    if email.split("@", 1)[0].startswith(_NO_REPLY):
        return None
    return email


def _cloudflare_email(encoded: str) -> str:
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return ""
    return bytes(byte ^ data[0] for byte in data[1:]).decode("utf-8", "ignore") if data else ""
