"""Shared setup for core tests.

get_current_principal loads the user from the database on every request, so a token is only accepted when its
user row exists and is active. Tests mint tokens for made-up users all over the place; the wrapper below gives
every such token a real row in auth.user_account (role and organisation as in the token). It is installed before
the test modules import `create_access_token`, so they pick up the wrapper; the app keeps the original.
"""

import sys
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import leadradar_auth.security as auth_security
import psycopg
from leadradar_auth.schemas import Principal
from leadradar_core.settings import settings

_create_access_token = auth_security.create_access_token
_CORE_TESTS = Path(__file__).resolve().parent
_DB_URL = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
# Never matches a real password: these users exist only to back tokens minted in tests.
_NO_PASSWORD = "!test-token-user"


def _backed_by_user(principal: Principal) -> Principal:
    """The principal with a user row behind it; a new id when its id is already taken with another role/org."""
    with psycopg.connect(_DB_URL, autocommit=True) as conn:
        row = conn.execute(
            "SELECT org_id, role FROM auth.user_account WHERE id = %s", (principal.user_id,)
        ).fetchone()
        if row is None:
            email = principal.email.lower()
            if conn.execute("SELECT 1 FROM auth.user_account WHERE email = %s", (email,)).fetchone():
                email = f"u-{principal.user_id.hex}@example.com"
            conn.execute(
                "INSERT INTO auth.user_account (id, org_id, email, password_hash, full_name, role, is_active) "
                "VALUES (%s, %s, %s, %s, %s, %s, true) ON CONFLICT (id) DO NOTHING",
                (
                    principal.user_id,
                    principal.org_id,
                    email,
                    _NO_PASSWORD,
                    principal.full_name,
                    principal.role,
                ),
            )
            return principal
        if (row[0], row[1]) == (principal.org_id, principal.role):
            return principal
    # Same made-up id minted for two roles (e.g. headers(org) and headers(org, "sales")): one user per role.
    other = uuid5(NAMESPACE_URL, f"{principal.user_id}/{principal.org_id}/{principal.role}")
    return _backed_by_user(principal.model_copy(update={"user_id": other}))


def create_access_token(principal: Principal) -> str:
    # Only tokens minted by core tests need a user row; the package tests of auth run without a database.
    caller = Path(sys._getframe(1).f_code.co_filename).resolve()
    if _CORE_TESTS in caller.parents:
        principal = _backed_by_user(principal)
    return _create_access_token(principal)


auth_security.create_access_token = create_access_token
# For tests that need a token whose user does not exist.
auth_security.create_access_token_without_user = _create_access_token  # type: ignore[attr-defined]
