"""Organization email-domain normalization, exact matching, and domain errors."""

import re
from collections.abc import Collection, Iterable

MAX_DOMAIN_LEN = 253
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


class InvalidEmailDomainError(ValueError):
    """Raised when a domain or email address is syntactically invalid."""


class EmailDomainNotAllowedError(ValueError):
    """Raised when an email's domain is not in the organization's allowlist."""


class DomainConflictError(ValueError):
    """Raised when a domain already belongs to another organization."""


def normalize_domain(raw: str) -> str:
    """Validate and normalize a domain entry such as '@Orange.com' into 'orange.com'."""
    value = raw.strip().lower()
    if value.startswith("@"):
        value = value[1:]
    if not value or len(value) > MAX_DOMAIN_LEN or not _DOMAIN_RE.match(value):
        raise InvalidEmailDomainError(f"Invalid email domain '{raw}'")
    return value


def normalize_domains(raw_domains: Iterable[str]) -> list[str]:
    """Normalize, deduplicate, and deterministically sort a collection of domain entries."""
    return sorted(dict.fromkeys(normalize_domain(d) for d in raw_domains))


def extract_email_domain(email: str) -> str:
    """Extract the exact lowercased domain after '@' without collapsing subdomains."""
    local, sep, domain = email.strip().partition("@")
    lowered = domain.lower()
    if (
        not local
        or sep != "@"
        or "@" in lowered
        or len(lowered) > MAX_DOMAIN_LEN
        or not _DOMAIN_RE.match(lowered)
    ):
        raise InvalidEmailDomainError(f"Invalid email address '{email}'")
    return lowered


def is_domain_allowed(email: str, allowed_domains: Collection[str]) -> bool:
    """Return True only when the email's exact domain appears in `allowed_domains`."""
    if not allowed_domains:
        return False
    allowed = {normalize_domain(d) for d in allowed_domains}
    return extract_email_domain(email) in allowed
