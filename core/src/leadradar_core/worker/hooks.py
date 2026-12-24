"""Lead hooks (B3): one or two AI sentences per current lead score — why this company, why this score.

Scores are saved by analyze, refresh and rescore without waiting for the hook: a new current `lead_score` row
has `hook_input_hash` NULL, and the scheduled `generate_hooks` task (APP_HOOKS_CRON) picks such rows up.
The input is built only from stored data (company, service, fit details, the strongest active signals,
negative signals as blockers, rule hits, data gaps, the scores); when an earlier row of the same company and
service had the same input hash, its hook is reused without an LLM call (an unchanged rescore costs nothing).
A disqualified lead gets a template naming the rule. A hook that fails the grounding check stays NULL.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import leadradar_ai as ai
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog import get_logger

from leadradar_core.db.session import tenant_session
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.config.models import Service
from leadradar_core.modules.intelligence.models import Signal
from leadradar_core.modules.leads.models import LeadScore

log = get_logger(__name__)

_STRENGTH_ORDER = case({"strong": 0, "moderate": 1}, value=Signal.strength, else_=2)


def _hook_signal(s: Signal) -> ai.HookSignal:
    return ai.HookSignal(
        id=s.id,
        summary=s.summary,
        quote=s.quote,
        polarity=s.polarity,
        strength=s.strength,
        event_date=s.event_date,
        source_name=s.source_name,
    )


async def build_input(session: AsyncSession, score: LeadScore) -> ai.HookInput | None:
    """The hook's input from stored data; None when the company or the service is gone."""
    company = await session.get(Company, score.company_id)
    service = await session.get(Service, score.service_id)
    if company is None or service is None:
        return None

    async def strongest(polarity: str, limit: int) -> list[ai.HookSignal]:
        rows = await session.execute(
            select(Signal)
            .where(
                Signal.company_id == score.company_id,
                Signal.service_id == score.service_id,
                Signal.status == "active",
                Signal.polarity == polarity,
            )
            .order_by(
                _STRENGTH_ORDER, Signal.confidence.desc(), Signal.event_date.desc().nulls_last(), Signal.id
            )
            .limit(limit)
        )
        return [_hook_signal(s) for s in rows.scalars()]

    criteria: Any = (score.fit_details or {}).get("criteria", [])
    return ai.HookInput(
        company=company.name,
        country_code=company.country_code,
        industry_ids=sorted(company.industry_ids or []),
        employees=company.employees,
        service=service.name,
        tier="disqualified" if score.disqualified else score.tier,
        priority=float(score.priority),
        fit=float(score.fit),
        intent=float(score.intent),
        risk=float(score.risk),
        fit_details=criteria if isinstance(criteria, list) else [],
        signals=await strongest("positive", 3),
        blockers=await strongest("negative", 3),
        rule_hits=[
            {k: h.get(k) for k in ("name", "kind", "action", "cap_value")} for h in score.rule_hits or []
        ],
        data_gaps=sorted(score.data_gaps or []),
    )


def _exclusion_rule(score: LeadScore) -> str | None:
    return next((h.get("name") for h in score.rule_hits or [] if h.get("action") == "exclude"), None)


async def _reusable(session: AsyncSession, score: LeadScore, input_hash: str) -> LeadScore | None:
    """An earlier score of the same lead with the same hook input."""
    return (
        await session.execute(
            select(LeadScore)
            .where(
                LeadScore.company_id == score.company_id,
                LeadScore.service_id == score.service_id,
                LeadScore.id != score.id,
                LeadScore.hook_input_hash == input_hash,
            )
            .order_by(LeadScore.computed_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _set(score: LeadScore, input_hash: str, hook: str | None, signal_ids: list[Any]) -> None:
    score.hook = hook
    score.hook_signal_ids = [str(i) for i in signal_ids]
    score.hook_input_hash = input_hash


async def process_score(
    session_factory: async_sessionmaker[AsyncSession],
    score_id: UUID,
    llm: ai.LLMClient,
    *,
    org_id: UUID | None = None,
) -> str:
    """Hook of one lead score: "reused", "template", "generated", "rejected", "skipped" (gone, taken by
    another tick, or no longer current). ai.QuotaExhausted / ai.LLMUnavailable propagate: retried later."""
    if org_id is None:
        async with session_factory() as session:
            org_id = (
                await session.execute(select(LeadScore.org_id).where(LeadScore.id == score_id))
            ).scalar_one_or_none()
        if org_id is None:
            return "skipped"
    async with tenant_session(org_id, session_factory) as session, session.begin():
        score = (
            await session.execute(
                select(LeadScore)
                .where(
                    LeadScore.id == score_id,
                    LeadScore.is_current.is_(True),
                    LeadScore.hook_input_hash.is_(None),
                )
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if score is None:
            return "skipped"
        inp = await build_input(session, score)
        if inp is None:
            _set(score, "", None, [])
            return "skipped"
        input_hash = ai.hook_input_hash(inp)
        if previous := await _reusable(session, score, input_hash):
            _set(score, input_hash, previous.hook, previous.hook_signal_ids or [])
            return "reused"
        if score.disqualified:
            template = ai.disqualified_hook(_exclusion_rule(score))
            _set(score, input_hash, template.hook, [])
            return "template"

    # the LLM call runs outside any transaction
    try:
        hook = await ai.generate_hook(llm, inp)
    except (ai.QuotaExhausted, ai.LLMUnavailable):
        raise
    except Exception as e:  # a bad answer or request: no hook for this input, never retried in a loop
        log.warning("lead_hook_failed", score_id=str(score_id), error=f"{type(e).__name__}: {e}")
        hook = ai.LeadHook(hook=None, rejected=f"{type(e).__name__}")
    async with tenant_session(org_id, session_factory) as session, session.begin():
        score = await session.get(LeadScore, score_id, with_for_update=True)
        if score is None or score.hook_input_hash is not None:
            return "skipped"
        _set(score, input_hash, hook.hook, hook.signal_ids)
    if hook.hook is None:
        log.info("lead_hook_rejected", score_id=str(score_id), reason=hook.rejected)
        return "rejected"
    return "generated"


async def generate_pending_hooks(
    session_factory: async_sessionmaker[AsyncSession],
    llm: ai.LLMClient,
    limit: int,
    *,
    only_org: UUID | None = None,
) -> dict[str, int]:
    """One pass over the oldest current scores without a hook; returns {outcome: count}."""
    stmt = select(LeadScore.id, LeadScore.org_id).where(
        LeadScore.is_current.is_(True), LeadScore.hook_input_hash.is_(None)
    )
    if only_org is not None:
        stmt = stmt.where(LeadScore.org_id == only_org)
    async with session_factory() as session:
        rows = list(
            (await session.execute(stmt.order_by(LeadScore.computed_at, LeadScore.id).limit(limit))).all()
        )
    outcomes: dict[str, int] = {}
    for score_id, org_id in rows:
        try:
            outcome = await process_score(session_factory, score_id, llm, org_id=org_id)
        except (ai.QuotaExhausted, ai.LLMUnavailable) as e:
            log.info("lead_hooks_paused", reason=f"{type(e).__name__}: {e}", at=datetime.now(UTC).isoformat())
            break
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return outcomes
