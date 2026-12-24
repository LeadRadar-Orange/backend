"""Postgres Row-Level Security enforcement tests (LeadRadar-Orange/backend#14).

Verifies that:
- Every core tenant table enables FORCE ROW LEVEL SECURITY with the `tenant_isolation` policy
  driven by `app.current_org_id` and the `leadradar_app` non-superuser role.
- A transaction with no org setting (or empty setting) returns zero tenant rows and rejects writes.
- A transaction bound to Org A cannot read, update, delete, or insert Org B rows even when no
  application `WHERE org_id` filter is present, including after `commit()`.
- Both HTTP requests and the worker `analyze_company` job set the org setting before reading or
  writing tenant rows.
"""
# ruff: noqa: F811

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
from _lead_fixtures import create_run, seed_lead
from leadradar_core.db.models import core_metadata
from leadradar_core.db.session import (
    RLS_ORG_SETTING,
    RLS_ROLE,
    TENANT_TABLES,
    async_session_factory,
    engine,
    tenant_session,
)
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.accounts.orgs import create_organization
from leadradar_core.modules.config.models import Service
from leadradar_core.modules.intelligence.models import Document, Signal
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.modules.runs.models import AnalysisRun
from leadradar_core.settings import settings
from leadradar_core.worker import tasks
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import ProgrammingError
from test_ai_integration import (
    create_run as create_analysis_run,
)
from test_ai_integration import (  # noqa: F401 (fixtures)
    fake_parser,
    fake_worker,
    fresh_engine,
    headers,
    seed,
)

TENANT_MODELS = (Company, Service, Document, Signal, LeadScore, AnalysisRun)
WORKER_RLS_TABLES = (
    "core.company",
    "core.service",
    "core.document",
    "core.document_chunk",
    "core.extraction_state",
    "core.signal",
    "core.lead_score",
    "core.run_event",
    "core.domain_event",
)


async def test_rls_policies_cover_every_core_tenant_table() -> None:
    expected = {f"core.{table}" for table in TENANT_TABLES}
    assert set(core_metadata.tables) - {"core.org", "core.registration_request"} == expected

    async with async_session_factory() as session:
        role_row = (
            await session.execute(
                text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :role"),
                {"role": RLS_ROLE},
            )
        ).one()
        assert role_row.rolsuper is False
        assert role_row.rolbypassrls is False

        table_rows = (
            await session.execute(
                text(
                    """
                    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'core' AND c.relname = ANY(:tables)
                    """
                ),
                {"tables": list(TENANT_TABLES)},
            )
        ).all()
        assert {r.relname for r in table_rows} == set(TENANT_TABLES)
        for row in table_rows:
            assert row.relrowsecurity is True, row.relname
            assert row.relforcerowsecurity is True, row.relname

        policies = (
            await session.execute(
                text(
                    """
                    SELECT tablename, policyname, cmd
                    FROM pg_policies
                    WHERE schemaname = 'core' AND tablename = ANY(:tables)
                    """
                ),
                {"tables": list(TENANT_TABLES)},
            )
        ).all()
        assert {(p.tablename, p.policyname, p.cmd) for p in policies} == {
            (table, "tenant_isolation", "ALL") for table in TENANT_TABLES
        }


async def test_transaction_without_setting_returns_no_tenant_rows() -> None:
    org_a, org_b = uuid4(), uuid4()
    await seed_lead(org_a, name=f"Org A {org_a.hex[:6]}")
    await seed_lead(org_b, name=f"Org B {org_b.hex[:6]}")
    await create_run(org_a)
    await create_run(org_b)

    # 1. tenant_session(None) clears the GUC and uses the non-superuser RLS role.
    async with tenant_session(None) as session:
        for model in TENANT_MODELS:
            rows = (await session.execute(select(model))).scalars().all()
            assert rows == [], f"{model.__tablename__} leaked rows when setting was empty"

        session.add(Company(org_id=org_a, name="Should Fail", domain=f"fail-{uuid4().hex[:6]}.example"))
        with pytest.raises(ProgrammingError):
            await session.flush()
        await session.rollback()

    # 2. Raw SET LOCAL ROLE + RESET app.current_org_id (totally unset GUC) returns zero rows too.
    async with async_session_factory() as session, session.begin():
        await session.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))
        await session.execute(text(f"RESET {RLS_ORG_SETTING}"))
        for model in TENANT_MODELS:
            rows = (await session.execute(select(model))).scalars().all()
            assert rows == [], f"{model.__tablename__} leaked rows when GUC was unset"


async def test_wrong_org_setting_blocks_reads_and_writes_without_where_clause() -> None:
    org_a, org_b = uuid4(), uuid4()
    seeded_a = await seed_lead(org_a, name=f"Alpha Co {org_a.hex[:6]}")
    seeded_b = await seed_lead(org_b, name=f"Beta Co {org_b.hex[:6]}")
    run_a = await create_run(org_a)
    run_b = await create_run(org_b)

    async with tenant_session(org_a) as session:
        companies = (await session.execute(select(Company))).scalars().all()
        services = (await session.execute(select(Service))).scalars().all()
        docs = (await session.execute(select(Document))).scalars().all()
        signals = (await session.execute(select(Signal))).scalars().all()
        scores = (await session.execute(select(LeadScore))).scalars().all()
        runs = (await session.execute(select(AnalysisRun))).scalars().all()

        assert {c.id for c in companies} == {seeded_a.company_id}
        assert {s.id for s in services} == {seeded_a.service_id}
        assert {d.id for d in docs} == {seeded_a.document_id}
        assert {s.id for s in signals} == set(seeded_a.signal_ids)
        assert {sc.org_id for sc in scores} == {org_a}
        assert {r.id for r in runs} == {run_a}
        assert seeded_b.company_id not in {c.id for c in companies}
        assert run_b not in {r.id for r in runs}

        # Direct PK lookup, update, and delete on Org B's row must affect nothing.
        assert await session.get(Company, seeded_b.company_id) is None
        upd = await session.execute(
            update(Company).where(Company.id == seeded_b.company_id).values(name="Hijacked")
        )
        assert upd.rowcount == 0
        rem = await session.execute(delete(Company).where(Company.id == seeded_b.company_id))
        assert rem.rowcount == 0

        # Inserting a row stamped with Org B's org_id violates the RLS WITH CHECK policy.
        session.add(Company(org_id=org_b, name="Cross Org", domain=f"cross-{uuid4().hex[:6]}.example"))
        with pytest.raises(ProgrammingError):
            await session.flush()
        await session.rollback()

        # Commit ends the transaction; the next transaction on the same session still enforces RLS.
        await session.commit()
        assert await session.get(Company, seeded_b.company_id) is None

    async with async_session_factory() as session:
        company_b = await session.get(Company, seeded_b.company_id)
        assert company_b is not None and company_b.name.startswith("Beta Co")


@pytest.fixture
async def async_client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _is_org_config(statement: str, parameters: object, org_id: UUID) -> bool:
    if "set_config" not in statement:
        return False
    if isinstance(parameters, dict):
        return parameters.get("setting") == RLS_ORG_SETTING and parameters.get("org_id") == str(org_id)
    return RLS_ORG_SETTING in str(parameters) and str(org_id) in str(parameters)


async def test_http_request_binds_rls_setting_from_session_org(
    async_client: httpx.AsyncClient,
) -> None:
    org_a, org_b = uuid4(), uuid4()
    seeded_a = await seed_lead(org_a, name=f"HTTP A {org_a.hex[:6]}")
    seeded_b = await seed_lead(org_b, name=f"HTTP B {org_b.hex[:6]}")

    executed: list[tuple[str, object]] = []

    def listener(conn, cursor, statement, parameters, *args):
        executed.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", listener)
    try:
        res = await async_client.get("/api/v1/companies", headers=headers(org_a))
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert res.status_code == 200, res.text
    company_ids = {item["id"] for item in res.json()["items"]}
    assert str(seeded_a.company_id) in company_ids
    assert str(seeded_b.company_id) not in company_ids

    role_idx = next(
        i for i, (stmt, _) in enumerate(executed) if stmt.startswith(f"SET LOCAL ROLE {RLS_ROLE}")
    )
    cfg_idx = next(i for i, (stmt, params) in enumerate(executed) if _is_org_config(stmt, params, org_a))
    comp_idx = next(i for i, (stmt, _) in enumerate(executed) if "FROM core.company" in stmt)
    assert role_idx < cfg_idx < comp_idx


async def test_analysis_job_sets_org_setting_before_every_read_and_write(fake_worker, fake_parser) -> None:
    org_a, org_b = uuid4(), uuid4()
    async with async_session_factory() as session:
        await create_organization(session, f"Worker Org A {org_a.hex[:6]}", org_id=org_a)
        await create_organization(session, f"Worker Org B {org_b.hex[:6]}", org_id=org_b)

    service_a, company_a = await seed(org_a)
    _, company_b = await seed(org_b)
    run_a = await create_analysis_run(org_a, [company_a], [service_a])

    tx_state: dict[int, dict[str, bool]] = {}
    violations: list[str] = []

    def on_begin(conn) -> None:
        tx_state[id(conn)] = {"role": False, "org": False}

    def on_end(conn) -> None:
        tx_state.pop(id(conn), None)

    def on_exec(conn, cursor, statement, parameters, *args) -> None:
        state = tx_state.setdefault(id(conn), {"role": False, "org": False})
        if statement.startswith(f"SET LOCAL ROLE {RLS_ROLE}"):
            state["role"] = True
            return
        if _is_org_config(statement, parameters, org_a):
            state["org"] = True
            return
        touches_tenant = any(tbl in statement for tbl in WORKER_RLS_TABLES)
        writes_run = "core.analysis_run" in statement and not statement.lstrip().startswith("SELECT ")
        if (touches_tenant or writes_run) and not (state["role"] and state["org"]):
            violations.append(statement)

    sync_engine = engine.sync_engine
    event.listen(sync_engine, "begin", on_begin)
    event.listen(sync_engine, "commit", on_end)
    event.listen(sync_engine, "rollback", on_end)
    event.listen(sync_engine, "before_cursor_execute", on_exec)
    try:
        outcome = await tasks.analyze_company(str(run_a), str(company_a), [str(service_a)])
    finally:
        event.remove(sync_engine, "begin", on_begin)
        event.remove(sync_engine, "commit", on_end)
        event.remove(sync_engine, "rollback", on_end)
        event.remove(sync_engine, "before_cursor_execute", on_exec)

    assert outcome == "done"
    assert violations == [], f"Tenant statements executed without RLS setting: {violations}"

    async with tenant_session(org_a) as session:
        signals = (
            (await session.execute(select(Signal).where(Signal.company_id == company_a))).scalars().all()
        )
        score = (
            await session.execute(
                select(LeadScore).where(LeadScore.company_id == company_a, LeadScore.is_current.is_(True))
            )
        ).scalar_one()
        assert signals
        assert score.org_id == org_a

    # A run belonging to Org A must fail safely and never read or mutate Org B's company.
    cross_run = await create_analysis_run(org_a, [company_b], [service_a])
    cross_outcome = await tasks.analyze_company(str(cross_run), str(company_b), [str(service_a)])
    assert cross_outcome == "failed"

    async with async_session_factory() as session:
        b_row = await session.get(Company, company_b)
        assert b_row is not None and b_row.last_analyzed_at is None
        b_signals = (
            (await session.execute(select(Signal).where(Signal.company_id == company_b))).scalars().all()
        )
        assert b_signals == []
