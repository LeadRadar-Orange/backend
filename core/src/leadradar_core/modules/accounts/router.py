import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, get_args
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from leadradar_auth.dependencies import get_current_principal, require_roles
from leadradar_auth.schemas import Principal
from leadradar_core.db.session import get_db_session
from leadradar_core.errors import UnprocessableException
from leadradar_core.modules.accounts.importer import DuplicatePolicy, MappingName
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.accounts.schemas import (
    CompanyCreate,
    CompanyImportReport,
    CompanyOrigin,
    CompanyOut,
    CompanyUpdate,
    DocumentOut,
    LeadState,
)
from leadradar_core.modules.accounts.service import check_import_size, import_companies
from leadradar_core.modules.alerts.service import watched_company_ids
from leadradar_core.modules.intelligence.models import Document
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.modules.runs.models import AnalysisRun
from leadradar_core.modules.runs.status import (
    company_run_state,
    last_run_status,
    latest_company_event,
    run_members,
)
from leadradar_core.pagination import PaginatedResponse
from leadradar_core.settings import settings
from leadradar_core.utils.domain import normalize_domain
from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

router = APIRouter(tags=["accounts"])


def company_out(company: Company, watched: set[UUID]) -> CompanyOut:
    out = CompanyOut.model_validate(company)
    out.watched = company.id in watched
    return out


def _multi(values: list[str] | None) -> list[str]:
    """`?country=DE&country=FR` and `?country=DE,FR` are both accepted."""
    return [part.strip() for value in values or [] for part in value.split(",") if part.strip()]


COMPANY_SORT_FIELDS = {"name", "last_analyzed_at", "employees"}


def _current_scores(org_id: UUID, service_id: UUID | None):
    """Subquery: the current lead score of every company for `service_id`, else its best-ranking service."""
    stmt = select(
        LeadScore.company_id,
        LeadScore.service_id,
        LeadScore.tier,
        LeadScore.priority,
        LeadScore.computed_at,
    ).where(LeadScore.org_id == org_id, LeadScore.is_current.is_(True))
    if service_id is not None:
        stmt = stmt.where(LeadScore.service_id == service_id)
    return (
        stmt.ext(distinct_on(LeadScore.company_id))
        .order_by(
            LeadScore.company_id, LeadScore.priority.desc(), LeadScore.intent.desc(), LeadScore.fit.desc()
        )
        .subquery("current_score")
    )


@router.get("/companies", response_model=PaginatedResponse[CompanyOut])
async def list_companies(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    q: str | None = Query(default=None),
    is_tracked: bool | None = Query(default=None),
    service_id: Annotated[
        UUID | None,
        Query(description="The service whose current lead score defines lead_state, tier, priority"),
    ] = None,
    lead_state: Annotated[
        LeadState | None,
        Query(
            description="lead: has a current score for the service (any service when none), analyzed within "
            "stale_days · not_lead: no current score · stale: has a score, last analyzed more than stale_days ago"
        ),
    ] = None,
    stale_days: int = Query(default=7, ge=1, description="Age of an analysis after which a lead is stale"),
    analyzed_within_days: int | None = Query(default=None, ge=1),
    never_analyzed: bool | None = Query(default=None),
    country: Annotated[
        list[str] | None, Query(description="One or more ISO2 country codes (repeat or comma-separate)")
    ] = None,
    industry: Annotated[
        list[str] | None, Query(description="One or more industry ids (repeat or comma-separate)")
    ] = None,
    origin: Annotated[
        list[str] | None,
        Query(description="One or more of manual, csv, discovery, news (repeat or comma-separate)"),
    ] = None,
    sort: str | None = Query(
        default=None, description="name|last_analyzed_at|employees, ':asc' or ':desc'; default: newest first"
    ),
) -> PaginatedResponse[CompanyOut]:
    """Companies with their lead state: three queries (count, page, watched) whatever the filters."""
    org_id = principal.org_id
    now = datetime.now(UTC)
    score = _current_scores(org_id, service_id)
    event = latest_company_event(org_id)
    event_run = aliased(AnalysisRun, name="event_run")
    active = run_members(org_id, active_only=True)
    # the analysis behind the score: the run's timestamp, else (scores computed outside a run) the score's
    analyzed_at = func.coalesce(Company.last_analyzed_at, score.c.computed_at)
    stale_cutoff = now - timedelta(days=stale_days)
    lead_state_expr = case(
        (score.c.company_id.is_(None), literal("not_lead")),
        (analyzed_at < stale_cutoff, literal("stale")),
        else_=literal("lead"),
    )
    stmt = (
        select(
            Company,
            lead_state_expr.label("lead_state"),
            score.c.tier,
            score.c.priority,
            event.c.run_id,
            event.c.stage,
            event.c.status,
            event_run.status.label("event_run_status"),
            active.c.run_id.label("active_run_id"),
            active.c.run_status.label("active_run_status"),
        )
        .outerjoin(score, score.c.company_id == Company.id)
        .outerjoin(event, event.c.company_id == Company.id)
        .outerjoin(event_run, (event_run.id == event.c.run_id) & (event_run.org_id == org_id))
        .outerjoin(active, active.c.company_id == Company.id)
        .where(Company.org_id == org_id)
    )

    if q:
        search_filter = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(Company.name.ilike(search_filter), Company.domain.ilike(search_filter)))
    if is_tracked is not None:
        stmt = stmt.where(Company.is_tracked == is_tracked)
    if lead_state is not None:
        stmt = stmt.where(lead_state_expr == lead_state)
    if analyzed_within_days is not None:
        stmt = stmt.where(Company.last_analyzed_at >= now - timedelta(days=analyzed_within_days))
    if never_analyzed is True:
        stmt = stmt.where(Company.last_analyzed_at.is_(None))
    elif never_analyzed is False:
        stmt = stmt.where(Company.last_analyzed_at.is_not(None))
    if countries := [c.upper() for c in _multi(country)]:
        stmt = stmt.where(Company.country_code.in_(countries))
    if industries := _multi(industry):
        stmt = stmt.where(Company.industry_ids.overlap(industries))
    if origins := _multi(origin):
        if unknown := sorted(set(origins) - set(get_args(CompanyOrigin))):
            raise UnprocessableException(
                "validation_error",
                f"origin must be one of {', '.join(get_args(CompanyOrigin))}",
                {"origin": unknown},
            )
        stmt = stmt.where(Company.origin.in_(origins))

    # Count total
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await session.execute(count_stmt)).scalar() or 0

    field, _, direction = (sort or "").partition(":")
    if field in COMPANY_SORT_FIELDS:
        column = {
            "name": func.lower(Company.name),
            "last_analyzed_at": Company.last_analyzed_at,
            "employees": Company.employees,
        }[field]
        descending = direction == "desc" if field == "name" else direction != "asc"
        order = [column.desc().nulls_last() if descending else column.asc().nulls_last(), Company.id]
    else:
        order = [Company.created_at.desc(), Company.id]

    # Paginate
    offset = (page - 1) * page_size
    rows = (await session.execute(stmt.order_by(*order).offset(offset).limit(page_size))).all()
    watched = await watched_company_ids(session, org_id, principal.user_id)

    items = []
    for company, state, tier, priority, *run_columns in rows:
        out = company_out(company, watched)
        out.lead_state = state
        out.current_tier = tier
        out.current_priority = float(priority) if priority is not None else None
        out.last_run_id, analysis = company_run_state(*run_columns)
        out.last_run_status = last_run_status(analysis)
        items.append(out)
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.post("/companies", response_model=CompanyOut, status_code=status.HTTP_201_CREATED)
async def create_company(
    comp_in: CompanyCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CompanyOut:
    normalized = normalize_domain(comp_in.domain)
    if not normalized:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid domain")

    # Check if exists
    stmt = select(Company).where(Company.org_id == principal.org_id, Company.domain == normalized)
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Company with domain '{normalized}' already exists",
        )

    company = Company(
        org_id=principal.org_id,
        name=comp_in.name,
        domain=normalized,
        country_code=comp_in.country_code,
        industry_ids=comp_in.industry_ids,
        employees=comp_in.employees,
        revenue_eur=comp_in.revenue_eur,
        hq_city=comp_in.hq_city,
        homepage_url=comp_in.homepage_url or f"https://{normalized}",
        careers_url=comp_in.careers_url,
        newsroom_url=comp_in.newsroom_url,
        linkedin_url=comp_in.linkedin_url,
        emails=comp_in.emails,
        phones=comp_in.phones,
        ceo=comp_in.ceo,
        notes=comp_in.notes,
        tags=comp_in.tags,
        origin="manual",
        is_tracked=True,
    )
    session.add(company)
    await session.commit()
    await session.refresh(company)
    return CompanyOut.model_validate(company)


@router.get("/companies/{id}", response_model=CompanyOut)
async def get_company(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CompanyOut:
    company = await session.get(Company, id)
    if not company or company.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    return company_out(company, await watched_company_ids(session, principal.org_id, principal.user_id))


@router.patch(
    "/companies/{id}",
    response_model=CompanyOut,
    responses={status.HTTP_403_FORBIDDEN: {"description": "is_tracked is changed by an admin only"}},
)
async def update_company(
    id: UUID,
    comp_in: CompanyUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CompanyOut:
    company = await session.get(Company, id)
    if not company or company.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    changes = comp_in.model_dump(exclude_unset=True)
    # monitoring follows Watch for sales; switching it by hand is the admin's lever on crawling costs
    if "is_tracked" in changes and principal.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only an admin can change is_tracked"
        )

    for field, val in changes.items():
        setattr(company, field, val)

    await session.commit()
    await session.refresh(company)
    return CompanyOut.model_validate(company)


@router.delete(
    "/companies/{id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_roles("admin"))],
)
async def delete_company(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    company = await session.get(Company, id)
    if not company or company.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    await session.delete(company)
    await session.commit()


@router.post("/companies/import", response_model=CompanyImportReport)
async def import_companies_csv(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    file: Annotated[UploadFile, File()],
    column_map: Annotated[
        str | None,
        Form(description='mapping=custom: JSON object target field → CSV column, e.g. {"name": "Company"}'),
    ] = None,
    mapping: Annotated[MappingName, Query()] = "default",
    on_duplicate: Annotated[DuplicatePolicy, Query()] = "merge",
) -> CompanyImportReport:
    """Import companies from CSV (≤ 5 MB, ≤ 5 000 rows). Mappings: default template, crunchbase, custom."""
    content = await file.read(settings.IMPORT_MAX_BYTES + 1)
    check_import_size(len(content), settings.IMPORT_MAX_BYTES)
    parsed_map: dict[str, str] | None = None
    if column_map:
        try:
            raw_map = json.loads(column_map)
        except json.JSONDecodeError as e:
            raise UnprocessableException("invalid_column_map", "column_map must be a JSON object") from e
        if not isinstance(raw_map, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_map.items()
        ):
            raise UnprocessableException(
                "invalid_column_map", "column_map must map field names to column names"
            )
        parsed_map = raw_map
    return await import_companies(
        session,
        principal.org_id,
        content,
        mapping=mapping,
        column_map=parsed_map,
        on_duplicate=on_duplicate,
        max_rows=settings.IMPORT_MAX_ROWS,
    )


@router.get("/companies/{id}/documents", response_model=PaginatedResponse[DocumentOut])
async def get_company_documents(
    id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    source_type: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> PaginatedResponse[DocumentOut]:
    company = await session.get(Company, id)
    if not company or company.org_id != principal.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    stmt = select(Document).where(Document.company_id == id, Document.org_id == principal.org_id)
    if source_type:
        stmt = stmt.where(Document.source_type == source_type)

    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    stmt = (
        stmt.order_by(Document.fetched_at.desc(), Document.id).offset((page - 1) * page_size).limit(page_size)
    )
    res = await session.execute(stmt)
    return PaginatedResponse(
        items=[DocumentOut.model_validate(doc) for doc in res.scalars().all()],
        total=total,
        page=page,
        page_size=page_size,
    )
