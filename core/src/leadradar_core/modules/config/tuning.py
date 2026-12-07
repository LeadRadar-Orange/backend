"""Safe tuning of the ICP and the signal questions by admin and sales.

- history: every change is a `config_revision` row (who, before / after, what it did to the leads) and a
  `config.changed` domain event in the /activity feed; any revision can be reverted.
- preview: the change is applied and the service rescored inside the request's transaction, the tiers are
  compared and everything is rolled back. Rescoring reads stored signals only: no AI call, cheap.
"""

from collections import Counter
from typing import Any
from uuid import UUID

from leadradar_auth.schemas import Principal
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.activity.events import emit_event
from leadradar_core.modules.config.models import ConfigRevision, ICPProfile, Service, SignalQuestion
from leadradar_core.modules.config.schemas import changed_fields
from leadradar_core.modules.leads.models import LeadScore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

CONFIG_CHANGED = "config.changed"

QUESTION_FIELDS = (
    "text",
    "category",
    "polarity",
    "weight",
    "source_types",
    "recency_days",
    "job_titles",
    "negative_terms",
    "temperature",
    "is_active",
)
ICP_FIELDS = (
    "countries",
    "industries_any",
    "employees_min",
    "employees_max",
    "revenue_min_eur",
    "nice_to_have",
)
MOVERS_LIMIT = 20


def question_snapshot(q: SignalQuestion) -> dict[str, Any]:
    return {f: getattr(q, f) for f in QUESTION_FIELDS} | {"key": q.key}


def icp_snapshot(icp: ICPProfile) -> dict[str, Any]:
    snap = {f: getattr(icp, f) for f in ICP_FIELDS}
    if snap["revenue_min_eur"] is not None:
        snap["revenue_min_eur"] = float(snap["revenue_min_eur"])
    return snap


async def record_revision(
    session: AsyncSession,
    principal: Principal,
    service_id: UUID,
    entity: str,
    entity_id: UUID,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    impact: dict[str, Any] | None = None,
    reverted_from: UUID | None = None,
) -> ConfigRevision:
    """Adds the revision and its `config.changed` event to the session; the caller commits both with the change."""
    rev = ConfigRevision(
        org_id=principal.org_id,
        service_id=service_id,
        entity=entity,
        entity_id=entity_id,
        action=action,
        before=before,
        after=after,
        user_id=principal.user_id,
        user_name=principal.full_name or principal.email,
        user_role=principal.role,
        impact={k: impact[k] for k in ("rescored", "tier_changes") if k in impact} if impact else None,
        reverted_from=reverted_from,
    )
    session.add(rev)
    await session.flush()
    service = await session.get(Service, service_id)
    if service is not None and service.org_id != principal.org_id:
        service = None
    emit_event(
        session,
        principal.org_id,
        CONFIG_CHANGED,
        {
            "revision_id": str(rev.id),
            "service_id": str(service_id),
            "service_name": service.name if service else None,
            "entity": entity,
            "entity_id": str(entity_id),
            "action": action,
            "label": (after or before or {}).get("text") if entity == "question" else "ICP",
            "changed_fields": changed_fields(before, after),
            "user_id": str(principal.user_id),
            "user_name": rev.user_name,
            "user_role": principal.role,
            "impact": rev.impact,
        },
    )
    return rev


def _state(score: LeadScore) -> str:
    return "disqualified" if score.disqualified else score.tier


async def lead_snapshot(
    session: AsyncSession, org_id: UUID, service_id: UUID
) -> dict[UUID, tuple[str, float]]:
    """company_id → (tier or 'disqualified', priority) of the current lead scores of the service."""
    await session.flush()
    rows = await session.execute(
        select(LeadScore).where(
            LeadScore.org_id == org_id, LeadScore.service_id == service_id, LeadScore.is_current.is_(True)
        )
    )
    return {s.company_id: (_state(s), float(s.priority)) for s in rows.scalars()}


async def impact_diff(
    session: AsyncSession,
    org_id: UUID,
    before: dict[UUID, tuple[str, float]],
    after: dict[UUID, tuple[str, float]],
) -> dict[str, Any]:
    """What a rescore did: counts of tier transitions ("hot→warm") and the companies that moved most."""
    transitions: Counter[str] = Counter()
    moved = []
    for company_id, (tier_after, prio_after) in after.items():
        tier_before, prio_before = before.get(company_id, (None, 0.0))
        delta = round(prio_after - prio_before, 2)
        if tier_before != tier_after:
            transitions[f"{tier_before}→{tier_after}"] += 1
        if tier_before != tier_after or delta:
            moved.append((company_id, tier_before, tier_after, prio_before, prio_after, delta))
    # tier changes first, then the biggest priority shifts
    moved.sort(key=lambda m: (m[1] == m[2], -abs(m[5])))
    promoted = sum(1 for m in moved if _rank(m[2]) > _rank(m[1]))
    demoted = sum(1 for m in moved if _rank(m[2]) < _rank(m[1]))
    moved = moved[:MOVERS_LIMIT]
    names = dict(
        (
            await session.execute(
                select(Company.id, Company.name).where(
                    Company.org_id == org_id, Company.id.in_([m[0] for m in moved])
                )
            )
        ).all()
    )
    return {
        "rescored": len(after),
        "tier_changes": sum(transitions.values()),
        "transitions": dict(transitions.most_common()),
        "promoted": promoted,
        "demoted": demoted,
        "movers": [
            {
                "company_id": cid,
                "company_name": names.get(cid),
                "tier_before": tb,
                "tier_after": ta,
                "priority_before": pb,
                "priority_after": pa,
                "priority_delta": d,
            }
            for cid, tb, ta, pb, pa, d in moved
        ],
    }


def _rank(tier: str | None) -> int:
    return {"disqualified": 0, "cold": 1, "warm": 2, "hot": 3}.get(tier or "", 1)
