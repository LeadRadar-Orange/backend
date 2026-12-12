"""Enforce organization isolation in Postgres with row-level security.

Revision ID: 2026_09_29_postgres_rls
Revises: 2026_09_28_org_account
Create Date: 2026-09-29 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "2026_09_29_postgres_rls"
down_revision: str | None = "2026_09_28_org_account"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RLS_ROLE = "leadradar_app"
TENANT_TABLES: tuple[str, ...] = (
    "company",
    "service",
    "signal_question",
    "icp_profile",
    "disqualification_rule",
    "scoring_profile",
    "config_revision",
    "document",
    "document_chunk",
    "extraction_state",
    "signal",
    "rejected_evidence",
    "lead_score",
    "analysis_run",
    "run_event",
    "feedback",
    "domain_event",
    "alert_rule",
    "notification",
    "outreach_job",
    "llm_call",
    "llm_cache",
)


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{RLS_ROLE}') THEN
                CREATE ROLE {RLS_ROLE} NOLOGIN NOBYPASSRLS;
            END IF;
        END $$;
        """
    )
    op.execute(f"GRANT USAGE ON SCHEMA core, auth TO {RLS_ROLE};")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA core, auth TO {RLS_ROLE};")
    op.execute(f"REVOKE ALL ON TABLE core.alembic_version FROM {RLS_ROLE};")
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA core, auth TO {RLS_ROLE};")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA core GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {RLS_ROLE};"
    )
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA core GRANT USAGE, SELECT ON SEQUENCES TO {RLS_ROLE};")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA auth GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {RLS_ROLE};"
    )
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA auth GRANT USAGE, SELECT ON SEQUENCES TO {RLS_ROLE};")

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE core.{table} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE core.{table} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON core.{table};")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON core.{table}
                AS PERMISSIVE
                FOR ALL
                USING (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)
                WITH CHECK (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid);
            """
        )


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON core.{table};")
        op.execute(f"ALTER TABLE core.{table} NO FORCE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE core.{table} DISABLE ROW LEVEL SECURITY;")

    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA auth REVOKE USAGE, SELECT ON SEQUENCES FROM {RLS_ROLE};")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA auth REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {RLS_ROLE};"
    )
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA core REVOKE USAGE, SELECT ON SEQUENCES FROM {RLS_ROLE};")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA core REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {RLS_ROLE};"
    )
    op.execute(f"REVOKE USAGE, SELECT ON ALL SEQUENCES IN SCHEMA core, auth FROM {RLS_ROLE};")
    op.execute(f"REVOKE SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA core, auth FROM {RLS_ROLE};")
    op.execute(f"REVOKE USAGE ON SCHEMA core, auth FROM {RLS_ROLE};")
    op.execute(f"DROP ROLE IF EXISTS {RLS_ROLE};")
