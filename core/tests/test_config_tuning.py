"""Sales tune the ICP and the questions: preview saves nothing, every change is history, any change reverts."""

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
from _lead_fixtures import headers, question, seed_lead
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.activity.models import DomainEvent
from leadradar_core.modules.config.models import ConfigRevision
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.settings import settings
from sqlalchemy import func, select


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def current_score_id(company_id: UUID) -> UUID:
    async with async_session_factory() as session:
        stmt = select(LeadScore.id).where(LeadScore.company_id == company_id, LeadScore.is_current.is_(True))
        return (await session.execute(stmt)).scalar_one()


async def count(model, org_id: UUID) -> int:
    async with async_session_factory() as session:
        stmt = select(func.count()).select_from(model).where(model.org_id == org_id)
        return (await session.execute(stmt)).scalar_one()


async def test_sales_preview_change_and_revert_icp(client: httpx.AsyncClient):
    org_id = uuid4()
    seeded = await seed_lead(org_id, country="DE")
    sales = headers(org_id, "sales", user_id=uuid4())
    url = f"/api/v1/services/{seeded.service_id}/icp"
    original = (await client.get(url, headers=sales)).json()
    score_before = await current_score_id(seeded.company_id)

    body = {"countries": ["FR"], "industries_any": ["banking"], "employees_min": 50000}
    res = await client.post(f"{url}/preview", json=body, headers=sales)
    assert res.status_code == 200, res.text
    preview = res.json()
    assert preview["rescored"] == 1 and preview["requires_reanalysis"] is False
    [mover] = preview["movers"]
    assert mover["company_name"] == "Acme Logistics" and mover["priority_delta"] < 0
    # nothing saved: same current score, no revision, no event
    assert await current_score_id(seeded.company_id) == score_before
    assert await count(ConfigRevision, org_id) == 0

    res = await client.put(url, json=body, headers=sales)
    assert res.status_code == 200, res.text
    [rev] = (await client.get(f"/api/v1/services/{seeded.service_id}/history", headers=sales)).json()
    assert rev["action"] == "update" and rev["user_role"] == "sales" and rev["impact"]["rescored"] == 1
    assert {"countries", "industries_any", "employees_min"} <= set(rev["changed_fields"])
    async with async_session_factory() as session:
        stmt = select(DomainEvent).where(DomainEvent.org_id == org_id, DomainEvent.type == "config.changed")
        assert (await session.execute(stmt)).scalar_one().payload["user_role"] == "sales"

    res = await client.post(f"/api/v1/revisions/{rev['id']}/revert", headers=headers(org_id, "admin"))
    assert res.status_code == 200, res.text
    assert res.json()["action"] == "revert" and res.json()["reverted_from"] == rev["id"]
    restored = (await client.get(url, headers=sales)).json()
    assert restored["countries"] == original["countries"]
    assert restored["employees_min"] == original["employees_min"]


async def test_sales_question_preview_update_and_revert(client: httpx.AsyncClient):
    org_id = uuid4()
    seeded = await seed_lead(org_id)
    sales = headers(org_id, "sales", user_id=uuid4())
    q = await question(seeded.service_id, "ia_ai_projects")
    url = f"/api/v1/questions/{q.id}"

    preview = (await client.post(f"{url}/preview", json={"is_active": False}, headers=sales)).json()
    assert preview["rescored"] == 1 and preview["movers"][0]["priority_delta"] < 0
    assert (await client.post(f"{url}/preview", json={"text": "Other?"}, headers=sales)).json()[
        "requires_reanalysis"
    ] is True
    assert (await question(seeded.service_id, "ia_ai_projects")).is_active

    assert (await client.delete(url, headers=sales)).status_code == 204
    [rev] = (
        await client.get(
            f"/api/v1/services/{seeded.service_id}/history", params={"entity_id": str(q.id)}, headers=sales
        )
    ).json()
    assert rev["action"] == "delete" and rev["changed_fields"] == ["is_active"]
    assert (await client.post(f"/api/v1/revisions/{rev['id']}/revert", headers=sales)).status_code == 200
    assert (await question(seeded.service_id, "ia_ai_projects")).is_active


async def test_sales_still_cannot_touch_rules_and_scoring(client: httpx.AsyncClient):
    org_id = uuid4()
    seeded = await seed_lead(org_id)
    sales = headers(org_id, "sales", user_id=uuid4())
    sid = seeded.service_id
    assert (
        await client.put(f"/api/v1/services/{sid}/scoring-profile", json={"params": {}}, headers=sales)
    ).status_code == 403
    rule = {"name": "x", "kind": "firmographic", "condition": {}, "action": "exclude"}
    assert (await client.post(f"/api/v1/services/{sid}/rules", json=rule, headers=sales)).status_code == 403
    assert (
        await client.patch(f"/api/v1/services/{sid}", json={"name": "x"}, headers=sales)
    ).status_code == 403
