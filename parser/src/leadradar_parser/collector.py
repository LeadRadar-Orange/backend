"""Concurrent document collection across enabled source adapters within a time budget."""

import asyncio
from time import monotonic

import httpx

from .adapters.base import SourceAdapter
from .adapters.registry import ADAPTERS
from .contracts import CollectPlan, CollectResult, Document, ResolvedCompany, SourceError
from .errors import (
    RobotsDenied,
    SourceBlocked,
    SourceDisabled,
    SourceRateLimited,
    SourceRequestFailed,
    SourceTimeout,
)
from .http import HttpClient, create_http_client
from .normalize import deduplicate


async def collect(
    company: ResolvedCompany,
    plan: CollectPlan,
    *,
    http: HttpClient | None = None,
) -> CollectResult:
    """Run all matching enabled adapters concurrently and return deduplicated documents and errors."""
    started = monotonic()
    if http is not None:
        return await _collect(company, plan, http, started)
    async with create_http_client() as owned_http:
        return await _collect(company, plan, owned_http, started)


async def _collect(
    company: ResolvedCompany,
    plan: CollectPlan,
    http: HttpClient,
    started: float,
) -> CollectResult:
    runnable, errors, stats = _select_runnable_adapters(plan, http)
    tasks, buckets, timed_out = await _run_adapters_within_budget(runnable, company, plan, http)
    documents = _harvest_results(tasks, buckets, timed_out, plan, errors, stats)
    duration_ms = int((monotonic() - started) * 1_000)
    return CollectResult(
        documents=deduplicate(documents),
        errors=errors,
        stats=stats,
        duration_ms=duration_ms,
    )


def _select_runnable_adapters(
    plan: CollectPlan,
    http: HttpClient,
) -> tuple[list[SourceAdapter], list[SourceError], dict[str, int]]:
    """Filter the adapter registry by settings, requested source types, and required credentials."""
    runnable: list[SourceAdapter] = []
    errors: list[SourceError] = []
    stats: dict[str, int] = {}
    for adapter_id, adapter in ADAPTERS.items():
        if adapter_id not in http.settings.adapters or adapter.source_type not in plan.source_types:
            continue
        if adapter.requires_env and not http.settings.env(adapter.requires_env):
            errors.append(
                SourceError(
                    adapter=adapter_id,
                    kind="disabled",
                    message=f"{adapter.requires_env} is not set",
                )
            )
            stats[adapter_id] = 0
            continue
        runnable.append(adapter)
    return runnable, errors, stats


async def _run_adapters_within_budget(
    runnable: list[SourceAdapter],
    company: ResolvedCompany,
    plan: CollectPlan,
    http: HttpClient,
) -> tuple[dict[asyncio.Task[None], str], dict[str, list[Document]], set[asyncio.Task[None]]]:
    """Stream each adapter into its own bucket so partial results survive errors or timeouts."""
    buckets: dict[str, list[Document]] = {adapter.id: [] for adapter in runnable}
    tasks: dict[asyncio.Task[None], str] = {
        asyncio.create_task(_drain_adapter(adapter, company, plan, http, buckets[adapter.id])): adapter.id
        for adapter in runnable
    }
    timed_out: set[asyncio.Task[None]] = set()
    try:
        if tasks:
            _, timed_out = await asyncio.wait(tasks, timeout=plan.time_budget_s)
    finally:
        await _cancel_pending_tasks(tasks)
    return tasks, buckets, timed_out


async def _drain_adapter(
    adapter: SourceAdapter,
    company: ResolvedCompany,
    plan: CollectPlan,
    http: HttpClient,
    sink: list[Document],
) -> None:
    async for document in adapter.fetch(company, plan, http):
        sink.append(document)


async def _cancel_pending_tasks(tasks: dict[asyncio.Task[None], str]) -> None:
    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _harvest_results(
    tasks: dict[asyncio.Task[None], str],
    buckets: dict[str, list[Document]],
    timed_out: set[asyncio.Task[None]],
    plan: CollectPlan,
    errors: list[SourceError],
    stats: dict[str, int],
) -> list[Document]:
    """Collect documents from all buckets and record timeout or runtime failures per adapter."""
    documents: list[Document] = []
    for task, adapter_id in tasks.items():
        collected = buckets[adapter_id]
        documents.extend(collected)
        stats[adapter_id] = len(collected)
        if task in timed_out:
            errors.append(
                SourceError(
                    adapter=adapter_id,
                    kind="timeout",
                    message=f"Time budget of {plan.time_budget_s}s exceeded after {len(collected)} documents",
                )
            )
        elif (exc := task.exception()) is not None:
            errors.append(_source_error(adapter_id, exc))
    return documents


def _source_error(adapter: str, exc: BaseException) -> SourceError:
    """Translate an adapter exception into a structured SourceError."""
    if isinstance(exc, SourceRateLimited):
        return SourceError(
            adapter=adapter,
            kind="rate_limited",
            message=str(exc),
            retry_after_s=exc.retry_after_s,
        )
    if isinstance(exc, SourceDisabled):
        return SourceError(adapter=adapter, kind="disabled", message=str(exc))
    if isinstance(exc, SourceBlocked):
        return SourceError(adapter=adapter, kind="blocked", message=str(exc))
    if isinstance(exc, RobotsDenied):
        return SourceError(adapter=adapter, kind="robots", message=str(exc))
    if isinstance(exc, (SourceTimeout, TimeoutError, httpx.TimeoutException)):
        return SourceError(adapter=adapter, kind="timeout", message=str(exc) or type(exc).__name__)
    if isinstance(exc, (SourceRequestFailed, httpx.HTTPError)):
        return SourceError(adapter=adapter, kind="not_found", message=str(exc))
    return SourceError(adapter=adapter, kind="parse_error", message=f"{type(exc).__name__}: {exc}")
