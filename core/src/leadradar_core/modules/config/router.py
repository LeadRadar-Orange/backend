from typing import Annotated, Literal
from uuid import UUID

import leadradar_ai as ai
from fastapi import APIRouter, Depends, HTTPException, Query, status
from leadradar_auth.dependencies import get_current_principal, require_roles
from leadradar_auth.schemas import Principal
from leadradar_core.db.session import get_db_session
from leadradar_core.modules.config import tuning
from leadradar_core.modules.config.models import (
    ConfigRevision,
    DisqualificationRule,
    ICPProfile,
    ScoringProfile,
    Service,
    SignalQuestion,
)
from leadradar_core.modules.config.presets import UnknownPreset, create_service_from_preset
from leadradar_core.modules.config.schemas import (
    ConfigRevisionOut,
    DisqualificationRuleCreate,
    DisqualificationRuleOut,
    DisqualificationRuleUpdate,
    ICPProfileIn,
    ICPProfileOut,
    ImpactPreview,
    RescoreResult,
    ScoringProfileIn,
    ScoringProfileOut,
    ServiceCreate,
    ServiceOut,
    ServiceUpdate,
    SignalQuestionCreate,
    SignalQuestionOut,
    SignalQuestionUpdate,
)
from leadradar_core.modules.intelligence.service import rescore_service
from leadradar_core.worker.enqueue import enqueue_expand
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["config"])

# a change of these fields changes what the question means: version + 1 and new keywords (SPEC core §1.7);
# the version is part of the extraction fingerprint, so a new temperature guide re-grades the evidence
MEANING_FIELDS = ("text", "polarity", "source_types", "recency_days", "category", "temperature")
SCORING_PARAMS = set(ai.ScoringProfile.model_fields) - {"id", "version"}


def validate_rule(kind: str, condition: dict, action: str, cap_value: object) -> None:
    """The AI engine's own validation, so a broken rule is rejected here instead of skipped at scoring."""
    try:
        ai.RuleConfig(
            id=UUID(int=0),
            name="check",
            kind=kind,
            condition=condition,
            action=action,
            cap_value=float(cap_value) if cap_value is not None else None,
        )
    except ValidationError as e:
        raise _unprocessable(e) from e


def _unprocessable(e: ValidationError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=e.errors(include_url=False, include_context=False),
    )


def validate_question(q: SignalQuestion) -> None:
    """The stored question must map to ai.QuestionConfig, otherwise rescoring would fail later."""
    try:
        ai.QuestionConfig(
            id=UUID(int=0),
            key=q.key,
            version=max(q.version or 1, 1),
            text=q.text,
            category=q.category,
            polarity=q.polarity,
            weight=q.weight,
            source_types=set(q.source_types or []),
            recency_days=q.recency_days,
            temperature=q.temperature or {},
        )
    except ValidationError as e:
        raise _unprocessable(e) from e


def validate_icp(icp: ICPProfileIn) -> None:
    try:
        ai.ICPConfig(
            countries=icp.countries,
            industries_any=icp.industries_any,
            employees_min=icp.employees_min,
            employees_max=icp.employees_max,
            revenue_min_eur=int(icp.revenue_min_eur) if icp.revenue_min_eur is not None else None,
            nice_to_have=(icp.nice_to_have or {}).get("criteria", []),
        )
    except ValidationError as e:
        raise _unprocessable(e) from e


# --- Services ---
@router.get("/services", response_model=list[ServiceOut])
async def list_services(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[ServiceOut]:
    stmt = select(Service).where(Service.org_id == principal.org_id)
    res = await session.execute(stmt)
    return [ServiceOut.model_validate(s) for s in res.scalars().all()]


@router.post(
    "/services",
    response_model=ServiceOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_roles("admin"))],
)
async def create_service(
    service_in: ServiceCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ServiceOut:
    service = Service(
        org_id=principal.org_id,
        name=service_in.name,
        slug=service_in.slug,
        description=service_in.description,
        value_proposition=service_in.value_proposition,
        decision_makers=service_in.decision_makers,
        is_active=service_in.is_active,
    )
    session.add(service)
    await session.commit()
    await session.refresh(service)
    return ServiceOut.model_validate(service)


@router.get("/services/{id}", response_model=ServiceOut)
async def get_service(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ServiceOut:
    service = await session.get(Service, id)
    if not service or service.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")
    return ServiceOut.model_validate(service)


@router.patch(
    "/services/{id}",
    response_model=ServiceOut,
    dependencies=[Depends(require_roles("admin"))],
)
async def update_service(
    id: UUID,
    update_in: ServiceUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ServiceOut:
    service = await session.get(Service, id)
    if not service or service.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")

    for field, val in update_in.model_dump(exclude_unset=True).items():
        setattr(service, field, val)

    await session.commit()
    await session.refresh(service)
    return ServiceOut.model_validate(service)


# --- Presets Apply ---
@router.post(
    "/presets/{key}/apply",
    response_model=ServiceOut,
    dependencies=[Depends(require_roles("admin"))],
)
async def apply_preset(
    key: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ServiceOut:
    try:
        service, created = await create_service_from_preset(session, principal.org_id, key)
    except UnknownPreset as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown preset '{key}'") from e
    await session.commit()
    await session.refresh(service)
    if created:
        for q in (
            await session.execute(
                select(SignalQuestion).where(
                    SignalQuestion.service_id == service.id,
                    SignalQuestion.org_id == principal.org_id,
                )
            )
        ).scalars():
            await enqueue_expand(q.id)
    return ServiceOut.model_validate(service)


# --- Questions ---
# admin and sales tune the questions and the ICP; every change is a revertable revision (tuning.py)
EDITORS = require_roles("admin", "sales")


async def _get_question(session: AsyncSession, principal: Principal, id: UUID) -> SignalQuestion:
    q = await session.get(SignalQuestion, id)
    if not q or q.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found")
    return q


async def _apply_question(
    session: AsyncSession, principal: Principal, q: SignalQuestion, changes: dict
) -> tuple[bool, dict | None]:
    """Applies the changes, validates; bumps the version on a meaning change, rescores on weight / activity.

    Returns (meaning_changed, rescore result or None). Commits nothing.
    """
    meaning_changed = any(
        field in changes and changes[field] != getattr(q, field) for field in MEANING_FIELDS
    )
    rescore = any(
        field in changes and changes[field] != getattr(q, field) for field in ("weight", "is_active")
    )
    for field, val in changes.items():
        setattr(q, field, val)
    validate_question(q)
    if meaning_changed:  # stale: new keywords now, new extraction on the next analysis (fingerprint)
        q.version += 1
        q.keywords_status = "pending"
    impact = None
    if rescore:  # weight or activity only change scoring: save and rescore in one transaction
        impact = await rescore_service(session, principal.org_id, q.service_id)
    return meaning_changed, impact


@router.get("/services/{id}/questions", response_model=list[SignalQuestionOut])
async def list_questions(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[SignalQuestionOut]:
    await _get_service(session, principal, id)
    stmt = select(SignalQuestion).where(
        SignalQuestion.service_id == id, SignalQuestion.org_id == principal.org_id
    )
    res = await session.execute(stmt)
    return [SignalQuestionOut.model_validate(q) for q in res.scalars().all()]


@router.post(
    "/services/{id}/questions",
    response_model=SignalQuestionOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(EDITORS)],
)
async def create_question(
    id: UUID,
    q_in: SignalQuestionCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> SignalQuestionOut:
    service = await session.get(Service, id)
    if not service or service.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")
    existing = (
        await session.execute(
            select(SignalQuestion.id).where(
                SignalQuestion.service_id == id,
                SignalQuestion.org_id == principal.org_id,
                SignalQuestion.key == q_in.key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Question key '{q_in.key}' already exists in this service (deleted questions keep their key)",
        )
    q = SignalQuestion(
        org_id=principal.org_id,
        service_id=id,
        key=q_in.key,
        text=q_in.text,
        category=q_in.category,
        polarity=q_in.polarity,
        weight=q_in.weight,
        source_types=q_in.source_types,
        recency_days=q_in.recency_days,
        job_titles=q_in.job_titles,
        negative_terms=q_in.negative_terms,
        temperature=q_in.temperature.model_dump() if q_in.temperature else None,
        keywords_status="pending",
        version=1,
        is_active=True,
    )
    validate_question(q)
    session.add(q)
    await session.flush()
    await tuning.record_revision(
        session, principal, id, "question", q.id, "create", None, tuning.question_snapshot(q)
    )
    await session.commit()
    await session.refresh(q)
    await enqueue_expand(q.id)
    return SignalQuestionOut.model_validate(q)


@router.patch(
    "/questions/{id}",
    response_model=SignalQuestionOut,
    dependencies=[Depends(EDITORS)],
)
async def update_question(
    id: UUID,
    q_in: SignalQuestionUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> SignalQuestionOut:
    q = await _get_question(session, principal, id)
    before = tuning.question_snapshot(q)
    meaning_changed, impact = await _apply_question(
        session, principal, q, q_in.model_dump(exclude_unset=True)
    )
    after = tuning.question_snapshot(q)
    if after != before:
        await tuning.record_revision(
            session, principal, q.service_id, "question", q.id, "update", before, after, impact
        )
    await session.commit()
    await session.refresh(q)
    if meaning_changed:
        await enqueue_expand(q.id)
    return SignalQuestionOut.model_validate(q)


@router.post("/questions/{id}/preview", response_model=ImpactPreview, dependencies=[Depends(EDITORS)])
async def preview_question(
    id: UUID,
    q_in: SignalQuestionUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ImpactPreview:
    """What PATCH /questions/{id} with this body would do to the leads; nothing is saved.

    Weight and activity are exact (stored signals, no AI). A meaning change (text, polarity, sources, ...)
    needs a new analysis to find other evidence: `requires_reanalysis` is set and the leads look unchanged.
    """
    q = await _get_question(session, principal, id)
    before = await tuning.lead_snapshot(session, principal.org_id, q.service_id)
    meaning_changed, _ = await _apply_question(session, principal, q, q_in.model_dump(exclude_unset=True))
    after = await tuning.lead_snapshot(session, principal.org_id, q.service_id)
    diff = await tuning.impact_diff(session, principal.org_id, before, after)
    await session.rollback()
    return ImpactPreview(**diff, requires_reanalysis=meaning_changed)


@router.delete(
    "/questions/{id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(EDITORS)],
)
async def delete_question(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    """Soft delete: the question stops counting, its signals and history stay (rescored in one transaction)."""
    q = await _get_question(session, principal, id)
    if q.is_active:
        before = tuning.question_snapshot(q)
        q.is_active = False
        impact = await rescore_service(session, principal.org_id, q.service_id)
        await tuning.record_revision(
            session,
            principal,
            q.service_id,
            "question",
            q.id,
            "delete",
            before,
            tuning.question_snapshot(q),
            impact,
        )
        await session.commit()


@router.post(
    "/questions/{id}/expand",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(EDITORS)],
)
async def expand_question(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, str]:
    q = await _get_question(session, principal, id)
    q.keywords_status = "pending"
    await session.commit()
    enqueued = await enqueue_expand(id)
    return {"status": "enqueued" if enqueued else "pending", "question_id": str(id)}


# --- ICP ---
async def _get_icp(session: AsyncSession, principal: Principal, service_id: UUID) -> ICPProfile | None:
    stmt = select(ICPProfile).where(
        ICPProfile.service_id == service_id, ICPProfile.org_id == principal.org_id
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _apply_icp(
    session: AsyncSession, principal: Principal, service_id: UUID, icp: ICPProfile | None, values: dict
) -> tuple[ICPProfile, dict]:
    """Writes the ICP (version + 1) and rescores the service in the session. Commits nothing."""
    if icp:
        for field, val in values.items():
            setattr(icp, field, val)
        icp.version += 1
    else:
        icp = ICPProfile(org_id=principal.org_id, service_id=service_id, version=1, **values)
        session.add(icp)
    impact = await rescore_service(session, principal.org_id, service_id)
    return icp, impact


async def _get_service(session: AsyncSession, principal: Principal, id: UUID) -> Service:
    service = await session.get(Service, id)
    if not service or service.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")
    return service


@router.get("/services/{id}/icp", response_model=ICPProfileOut)
async def get_icp(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ICPProfileOut:
    icp = await _get_icp(session, principal, id)
    if not icp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ICP not configured")
    return ICPProfileOut.model_validate(icp)


@router.put(
    "/services/{id}/icp",
    response_model=ICPProfileOut,
    dependencies=[Depends(EDITORS)],
)
async def put_icp(
    id: UUID,
    icp_in: ICPProfileIn,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ICPProfileOut:
    validate_icp(icp_in)
    await _get_service(session, principal, id)
    icp = await _get_icp(session, principal, id)
    before = tuning.icp_snapshot(icp) if icp else None
    icp, impact = await _apply_icp(session, principal, id, icp, icp_in.model_dump())
    after = tuning.icp_snapshot(icp)
    if after != before:
        action = "update" if before is not None else "create"
        await tuning.record_revision(session, principal, id, "icp", icp.id, action, before, after, impact)
    await session.commit()
    await session.refresh(icp)
    return ICPProfileOut.model_validate(icp)


@router.post("/services/{id}/icp/preview", response_model=ImpactPreview, dependencies=[Depends(EDITORS)])
async def preview_icp(
    id: UUID,
    icp_in: ICPProfileIn,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ImpactPreview:
    """What PUT /services/{id}/icp with this body would do to the leads (exact, no AI); nothing is saved."""
    validate_icp(icp_in)
    await _get_service(session, principal, id)
    before = await tuning.lead_snapshot(session, principal.org_id, id)
    await _apply_icp(session, principal, id, await _get_icp(session, principal, id), icp_in.model_dump())
    after = await tuning.lead_snapshot(session, principal.org_id, id)
    diff = await tuning.impact_diff(session, principal.org_id, before, after)
    await session.rollback()
    return ImpactPreview(**diff)


# --- History ---
@router.get("/services/{id}/history", response_model=list[ConfigRevisionOut])
async def list_history(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    entity: Annotated[Literal["icp", "question"] | None, Query()] = None,
    entity_id: Annotated[UUID | None, Query(description="Only the history of this question / ICP")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ConfigRevisionOut]:
    """Changes of the ICP and the questions of the service, newest first: who, what, what it did to the leads."""
    await _get_service(session, principal, id)
    stmt = select(ConfigRevision).where(
        ConfigRevision.service_id == id, ConfigRevision.org_id == principal.org_id
    )
    if entity:
        stmt = stmt.where(ConfigRevision.entity == entity)
    if entity_id:
        stmt = stmt.where(ConfigRevision.entity_id == entity_id)
    res = await session.execute(
        stmt.order_by(ConfigRevision.created_at.desc(), ConfigRevision.id).limit(limit)
    )
    return [ConfigRevisionOut.from_revision(r) for r in res.scalars().all()]


@router.post("/revisions/{id}/revert", response_model=ConfigRevisionOut, dependencies=[Depends(EDITORS)])
async def revert_revision(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ConfigRevisionOut:
    """Brings the question / ICP back to its state before this revision; the revert is a revision itself.

    A created question is deactivated, a created ICP is removed. Later changes of the same entity are
    overwritten by the old state (the history keeps them, they can be reverted in turn).
    """
    rev = await session.get(ConfigRevision, id)
    if not rev or rev.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Revision not found")
    meaning_changed = False
    if rev.entity == "question":
        q = await _get_question(session, principal, rev.entity_id)
        before = tuning.question_snapshot(q)
        target = rev.before or {"is_active": False}
        changes = {f: target[f] for f in tuning.QUESTION_FIELDS if f in target}
        meaning_changed, impact = await _apply_question(session, principal, q, changes)
        after = tuning.question_snapshot(q)
    else:
        icp = await _get_icp(session, principal, rev.service_id)
        before = tuning.icp_snapshot(icp) if icp else None
        if rev.before is None:
            if icp:
                await session.delete(icp)
            impact = await rescore_service(session, principal.org_id, rev.service_id)
            after = None
        else:
            icp, impact = await _apply_icp(session, principal, rev.service_id, icp, dict(rev.before))
            after = tuning.icp_snapshot(icp)
    new_rev = await tuning.record_revision(
        session, principal, rev.service_id, rev.entity, rev.entity_id, "revert", before, after, impact, rev.id
    )
    await session.commit()
    await session.refresh(new_rev)
    if meaning_changed:
        await enqueue_expand(rev.entity_id)
    return ConfigRevisionOut.from_revision(new_rev)


# --- Disqualification Rules ---
@router.get("/services/{id}/rules", response_model=list[DisqualificationRuleOut])
async def list_rules(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[DisqualificationRuleOut]:
    await _get_service(session, principal, id)
    stmt = select(DisqualificationRule).where(
        DisqualificationRule.service_id == id, DisqualificationRule.org_id == principal.org_id
    )
    res = await session.execute(stmt)
    return [DisqualificationRuleOut.model_validate(r) for r in res.scalars().all()]


@router.post(
    "/services/{id}/rules",
    response_model=DisqualificationRuleOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_roles("admin"))],
)
async def create_rule(
    id: UUID,
    rule_in: DisqualificationRuleCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DisqualificationRuleOut:
    await _get_service(session, principal, id)
    validate_rule(rule_in.kind, rule_in.condition, rule_in.action, rule_in.cap_value)
    rule = DisqualificationRule(
        org_id=principal.org_id,
        service_id=id,
        name=rule_in.name,
        kind=rule_in.kind,
        condition=rule_in.condition,
        action=rule_in.action,
        cap_value=rule_in.cap_value,
        is_active=rule_in.is_active,
    )
    session.add(rule)
    await rescore_service(session, principal.org_id, id)
    await session.commit()
    await session.refresh(rule)
    return DisqualificationRuleOut.model_validate(rule)


@router.patch(
    "/rules/{id}",
    response_model=DisqualificationRuleOut,
    dependencies=[Depends(require_roles("admin"))],
)
async def update_rule(
    id: UUID,
    rule_in: DisqualificationRuleUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DisqualificationRuleOut:
    rule = await session.get(DisqualificationRule, id)
    if not rule or rule.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")

    for field, val in rule_in.model_dump(exclude_unset=True).items():
        setattr(rule, field, val)
    validate_rule(rule.kind, rule.condition, rule.action, rule.cap_value)

    await rescore_service(session, principal.org_id, rule.service_id)
    await session.commit()
    await session.refresh(rule)
    return DisqualificationRuleOut.model_validate(rule)


@router.delete(
    "/rules/{id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_roles("admin"))],
)
async def delete_rule(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    rule = await session.get(DisqualificationRule, id)
    if not rule or rule.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    service_id = rule.service_id
    await session.delete(rule)
    await rescore_service(session, principal.org_id, service_id)
    await session.commit()


# --- Scoring Profile ---
@router.get("/services/{id}/scoring-profile", response_model=ScoringProfileOut)
async def get_scoring_profile(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ScoringProfileOut:
    stmt = (
        select(ScoringProfile)
        .where(
            ScoringProfile.service_id == id,
            ScoringProfile.org_id == principal.org_id,
            ScoringProfile.is_current == True,  # noqa: E712
        )
        .order_by(ScoringProfile.version.desc())
    )
    res = await session.execute(stmt)
    profile = res.scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scoring profile not found")
    return ScoringProfileOut.model_validate(profile)


@router.put(
    "/services/{id}/scoring-profile",
    response_model=RescoreResult,
    dependencies=[Depends(require_roles("admin"))],
)
async def put_scoring_profile(
    id: UUID,
    profile_in: ScoringProfileIn,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RescoreResult:
    await _get_service(session, principal, id)
    unknown = set(profile_in.params) - SCORING_PARAMS
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown scoring parameters: {sorted(unknown)}",
        )
    try:
        ai.ScoringProfile(id=UUID(int=0), version=1, **profile_in.params)
    except ValidationError as e:
        raise _unprocessable(e) from e

    # Set all existing profiles for this service to is_current=False
    await session.execute(
        update(ScoringProfile)
        .where(ScoringProfile.service_id == id, ScoringProfile.org_id == principal.org_id)
        .values(is_current=False)
    )

    # Get max version
    stmt = (
        select(ScoringProfile.version)
        .where(ScoringProfile.service_id == id, ScoringProfile.org_id == principal.org_id)
        .order_by(ScoringProfile.version.desc())
        .limit(1)
    )
    res = await session.execute(stmt)
    current_ver = res.scalar_one_or_none() or 0
    new_version = current_ver + 1

    profile = ScoringProfile(
        org_id=principal.org_id,
        service_id=id,
        version=new_version,
        params=profile_in.params,
        is_current=True,
    )
    session.add(profile)
    result = await rescore_service(session, principal.org_id, id)
    await session.commit()
    return RescoreResult(version=new_version, **result)
