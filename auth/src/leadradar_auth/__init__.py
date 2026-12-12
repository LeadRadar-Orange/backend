"""LeadRadar Auth package - public API."""

from leadradar_auth.dependencies import get_current_principal, require_roles
from leadradar_auth.domains import (
    DomainConflictError,
    EmailDomainNotAllowedError,
    InvalidEmailDomainError,
    extract_email_domain,
    is_domain_allowed,
    normalize_domain,
    normalize_domains,
)
from leadradar_auth.models import OrgEmailDomain, UserAccount, auth_metadata
from leadradar_auth.router import create_auth_router, reset_login_rate_limit
from leadradar_auth.schemas import (
    LoginIn,
    LoginResponse,
    OrgDomainsOut,
    OrgDomainsUpdate,
    Principal,
    Role,
    TokenResponse,
    UserCreate,
    UserOut,
    UserUpdate,
)
from leadradar_auth.service import AuthService
from leadradar_auth.settings import AuthSettings, auth_settings, insecure_jwt_secret_reason

__all__ = [
    "AuthService",
    "AuthSettings",
    "DomainConflictError",
    "EmailDomainNotAllowedError",
    "InvalidEmailDomainError",
    "LoginIn",
    "LoginResponse",
    "OrgDomainsOut",
    "OrgDomainsUpdate",
    "OrgEmailDomain",
    "Principal",
    "Role",
    "TokenResponse",
    "UserAccount",
    "UserCreate",
    "UserOut",
    "UserUpdate",
    "auth_metadata",
    "auth_settings",
    "create_auth_router",
    "extract_email_domain",
    "get_current_principal",
    "insecure_jwt_secret_reason",
    "is_domain_allowed",
    "normalize_domain",
    "normalize_domains",
    "require_roles",
    "reset_login_rate_limit",
]
