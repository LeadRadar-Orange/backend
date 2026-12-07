"""Pipeline graph nodes executed for one company and its parallel service subgraphs.

Company-level steps (`resolve -> collect -> index`) degrade gracefully on external failures:
an unresolved company continues with its input profile, and a failed collection falls back to
previously stored documents.

Service-level steps (`prefilter -> extract -> verify -> score`) are isolated per service:
an error marks only that service failed, while `QuotaExhausted` marks it paused so sibling
services finish before `run_analysis` raises `AnalysisPaused`.
"""

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import wraps
from typing import Any

import structlog
from langgraph.types import Overwrite

from leadradar_ai.contracts import (
    CollectRequest,
    ProgressEvent,
    RunStats,
    ServiceBundle,
    Stage,
    StageStatus,
    StepError,
)
from leadradar_ai.errors import LeadRadarAIError, QuotaExhausted
from leadradar_ai.extraction.extract import PROMPT_VERSION, extract_service
from leadradar_ai.pipeline.deps import AnalysisDeps
from leadradar_ai.pipeline.state import AnalysisState, ServiceOutcome, ServiceState
from leadradar_ai.retrieval.chunking import chunk_document, index_text
from leadradar_ai.retrieval.prefilter import load_window, prefilter
from leadradar_ai.scoring.derived import derived_for_store
from leadradar_ai.scoring.engine import score_company
from leadradar_ai.verification.verify import verify_extraction

log = structlog.get_logger(__name__)

EMBED_BATCH = 64
MAX_NEWS_TOPICS = 20
MAX_JOB_KEYWORDS = 20


def build_collect_request(
    services: list[ServiceBundle],
    now: datetime,
    max_items: int,
) -> CollectRequest:
    """Merge all service question configs into one company-wide collection request."""
    questions = [question for service in services for question in service.questions]
    source_types = set().union(*(question.source_types for question in questions)) if questions else set()
    max_recency_days = max((question.recency_days for question in questions), default=365)

    news_topics = [
        keyword
        for question in questions
        if question.polarity == "positive" and "news" in question.source_types
        for lang in sorted(question.keywords, key=lambda code: code != "en")
        for keyword in question.keywords[lang]
    ]
    job_keywords = [
        title for question in questions if "jobs" in question.source_types for title in question.job_titles
    ]
    return CollectRequest(
        source_types=source_types,
        since=now - timedelta(days=max_recency_days),
        news_topics=list(dict.fromkeys(news_topics))[:MAX_NEWS_TOPICS],
        job_keywords=list(dict.fromkeys(job_keywords))[:MAX_JOB_KEYWORDS],
        max_items_per_source=max_items,
    )


class Nodes:
    """Bound node implementations backed by injected `AnalysisDeps` ports."""

    def __init__(self, deps: AnalysisDeps) -> None:
        self.deps = deps

    async def emit(
        self,
        state: AnalysisState | ServiceState,
        stage: Stage,
        status: StageStatus,
        message: str = "",
        **data: Any,
    ) -> None:
        inp = state["input"]
        service = state.get("service")
        await self.deps.progress.emit(
            ProgressEvent(
                run_id=inp.run_id,
                company_id=inp.company.id,
                service_id=service.service_id if service else None,
                stage=stage,
                status=status,
                message=message,
                data=data,
            )
        )

    async def _with_retries[T](self, attempts: int, call: Callable[[], Awaitable[T]]) -> T:
        for attempt in range(1, attempts + 1):
            try:
                return await call()
            except QuotaExhausted:
                raise
            except Exception:
                if attempt == attempts:
                    raise
                await asyncio.sleep(self.deps.retry_backoff_s * attempt)
        raise AssertionError("unreachable")

    # --- company-level stages -------------------------------------------------------------------

    async def resolve(self, state: AnalysisState) -> dict:
        """Resolve company metadata and reset accumulating channels for a clean run on the thread."""
        started = time.perf_counter()
        company = state["input"].company
        errors: list[StepError] = []
        await self.emit(state, "resolving", "started")
        try:
            company = await self._with_retries(
                self.deps.resolve_attempts,
                lambda: self.deps.collector.resolve(company),
            )
            await self.emit(
                state,
                "resolving",
                "done",
                domain=company.domain,
                own_domains=company.own_domains,
            )
        except Exception as exc:
            log.warning("resolve_failed", company=company.domain, error=str(exc))
            await self.emit(state, "resolving", "done", f"Could not resolve the company: {exc}")
            errors.append(StepError(stage="resolving", error_type=type(exc).__name__, message=str(exc)))

        return {
            "company": company,
            "outcomes": Overwrite([]),
            "errors": Overwrite(errors),
            "durations": Overwrite({"resolving": _elapsed_ms(started)}),
        }

    async def collect(self, state: AnalysisState) -> dict:
        """Fetch fresh documents for all requested sources, degrading to stored data on error."""
        started = time.perf_counter()
        inp = state["input"]
        company = state["company"]
        request = build_collect_request(inp.services, inp.now, self.deps.max_items_per_source)
        await self.emit(state, "collecting", "started", sources=sorted(request.source_types))
        try:
            documents = await self._with_retries(
                self.deps.collect_attempts,
                lambda: self.deps.collector.collect(company, request),
            )
        except Exception as exc:
            log.warning("collect_failed", company=company.domain, error=str(exc))
            await self.emit(
                state,
                "collecting",
                "done",
                f"Collection failed, using stored documents: {exc}",
            )
            return {
                "documents_by_source": {},
                "durations": {"collecting": _elapsed_ms(started)},
                "errors": [StepError(stage="collecting", error_type=type(exc).__name__, message=str(exc))],
            }

        counts = dict(Counter(doc.source_type for doc in documents))
        await self.emit(state, "collecting", "done", _format_source_counts(counts), **counts)
        return {
            "documents_by_source": counts,
            "durations": {"collecting": _elapsed_ms(started)},
        }

    async def index(self, state: AnalysisState) -> dict:
        """Chunk and embed every unindexed document for the company in batches."""
        started = time.perf_counter()
        company = state["company"]
        await self.emit(state, "indexing", "started")

        documents = await self.deps.store.documents_without_chunks(company.id)
        docs_by_id = {doc.id: doc for doc in documents}
        chunks = [chunk for doc in documents for chunk in chunk_document(doc, company.id)]

        for offset in range(0, len(chunks), EMBED_BATCH):
            batch = chunks[offset : offset + EMBED_BATCH]
            passages = [
                index_text(
                    chunk.text,
                    docs_by_id[chunk.document_id].title,
                    docs_by_id[chunk.document_id].source_type,
                )
                for chunk in batch
            ]
            vectors = await asyncio.to_thread(self.deps.embedder.embed_passages, passages)
            embedded = [
                chunk.model_copy(update={"embedding": vector})
                for chunk, vector in zip(batch, vectors, strict=True)
            ]
            await self.deps.store.save_chunks(embedded)

        await self.emit(
            state,
            "indexing",
            "done",
            f"{len(documents)} new documents, {len(chunks)} snippets",
            documents=len(documents),
            snippets=len(chunks),
        )
        return {
            "snippets_indexed": len(chunks),
            "durations": {"indexing": _elapsed_ms(started)},
        }

    # --- service-level stages -------------------------------------------------------------------

    @staticmethod
    def service_node(stage: Stage) -> Callable:
        """Wrap a service-level node with progress emission, timing, and fault isolation."""

        def decorator(fn: Callable[["Nodes", ServiceState], Awaitable[dict]]) -> Callable:
            @wraps(fn)
            async def wrapped(self: "Nodes", state: ServiceState) -> dict:
                started = time.perf_counter()
                service = state["service"]
                await self.emit(state, stage, "started")
                try:
                    update = await fn(self, state)
                except QuotaExhausted as exc:
                    # Pause only this service so sibling services can complete before pausing the run.
                    await self.emit(state, "paused", "paused", str(exc), step=stage)
                    return {
                        "failed": True,
                        "outcomes": [ServiceOutcome(service_id=service.service_id, status="paused")],
                    }
                except Exception as exc:
                    if isinstance(exc, LeadRadarAIError):
                        log.warning(
                            "service_step_failed",
                            stage=stage,
                            service=service.key,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    else:
                        log.exception("service_step_failed", stage=stage, service=service.key)
                    await self.emit(state, "failed", "failed", f"{stage}: {exc}", step=stage)
                    return {
                        "failed": True,
                        "errors": [
                            StepError(
                                stage=stage,
                                service_id=service.service_id,
                                error_type=type(exc).__name__,
                                message=str(exc),
                            )
                        ],
                        "outcomes": [ServiceOutcome(service_id=service.service_id, status="failed")],
                    }

                message = update.pop("_message", "")
                data = update.pop("_data", {})
                await self.emit(state, stage, "done", message, **data)
                return {**update, "durations": {stage: _elapsed_ms(started)}}

            return wrapped

        return decorator

    @service_node("prefiltering")
    async def prefilter(self, state: ServiceState) -> dict:
        inp = state["input"]
        company = state["company"]
        bundle = state["service"]

        since, sources = load_window(bundle, inp.now)
        snippets = await self.deps.store.load_snippets(company.id, since, sources)
        pre = await asyncio.to_thread(
            prefilter,
            company,
            bundle,
            snippets,
            self.deps.embedder,
            inp.now,
            PROMPT_VERSION,
            self.deps.prefilter,
        )
        stored_fingerprint = await self.deps.store.get_fingerprint(company.id, bundle.service_id)
        skip_extraction = inp.mode == "incremental" and stored_fingerprint == pre.fingerprint
        message = "Nothing new to check" if skip_extraction else f"{len(pre.snippets)} snippets selected"
        return {
            "pre": pre,
            "skip_extraction": skip_extraction,
            "_message": message,
            "_data": pre.stats,
        }

    @service_node("extracting")
    async def extract(self, state: ServiceState) -> dict:
        extraction = await extract_service(
            self.deps.llm,
            state["company"],
            state["service"],
            state["pre"],
            max_input_tokens=self.deps.max_input_tokens,
            run_id=state["input"].run_id,
        )
        return {
            "extraction": extraction,
            "_data": {"llm_calls": extraction.llm_calls, "blocked": extraction.blocked},
        }

    @service_node("verifying")
    async def verify(self, state: ServiceState) -> dict:
        inp = state["input"]
        company = state["company"]
        bundle = state["service"]
        pre = state["pre"]

        verified = verify_extraction(
            state["extraction"],
            bundle,
            pre.snippets,
            inp.now,
            PROMPT_VERSION,
            company=company,
        )
        # Save derived NIS2/DORA signals alongside extracted ones so score breakdown IDs resolve to stored rows.
        derived = derived_for_store(company, bundle, inp.now)
        await self.deps.store.save_extraction(
            inp.run_id,
            company.id,
            bundle.service_id,
            pre.fingerprint,
            [*verified.signals, *derived],
            verified.rejected,
        )
        return {
            "signals_verified": len(verified.signals),
            "evidence_rejected": len(verified.rejected),
            "final_answers": dict(verified.final_answers),
            "_message": f"{len(verified.signals)} verified signals, {len(verified.rejected)} rejected",
        }

    @service_node("scoring")
    async def score(self, state: ServiceState) -> dict:
        inp = state["input"]
        company = state["company"]
        bundle = state["service"]

        signals = await self.deps.store.load_signals(company.id, bundle.service_id)
        lead_score = score_company(company, bundle, signals, inp.now)
        change = await self.deps.store.save_score(inp.run_id, lead_score)
        extraction = state.get("extraction")
        outcome = ServiceOutcome(
            service_id=bundle.service_id,
            status="done",
            extraction_skipped=bool(state.get("skip_extraction")),
            score=lead_score,
            change=change,
            llm_calls=extraction.llm_calls if extraction else 0,
            llm_cache_hits=extraction.cache_hits if extraction else 0,
            signals_verified=state.get("signals_verified", 0),
            evidence_rejected=state.get("evidence_rejected", 0),
            final_answers=state.get("final_answers", {}),
            auto_no=extraction.auto_no if extraction else [],
        )
        return {
            "outcomes": [outcome],
            "_message": f"Priority {lead_score.priority} ({lead_score.tier})",
            "_data": {"priority": lead_score.priority, "tier": lead_score.tier},
        }

    # --- finalization ---------------------------------------------------------------------------

    async def finalize(self, state: AnalysisState) -> dict:
        """Aggregate service outcomes into final scores, run statistics, and terminal progress event."""
        outcomes = state.get("outcomes", [])
        scores = [outcome.score for outcome in outcomes if outcome.score is not None]
        stats = RunStats(
            documents_by_source=state.get("documents_by_source", {}),
            snippets_indexed=state.get("snippets_indexed", 0),
            llm_calls=sum(outcome.llm_calls for outcome in outcomes),
            llm_cache_hits=sum(outcome.llm_cache_hits for outcome in outcomes),
            signals_verified=sum(outcome.signals_verified for outcome in outcomes),
            evidence_rejected=sum(outcome.evidence_rejected for outcome in outcomes),
            extraction_skipped_services=sum(outcome.extraction_skipped for outcome in outcomes),
            duration_ms_by_stage=state.get("durations", {}),
        )
        failed = [str(outcome.service_id) for outcome in outcomes if outcome.status == "failed"]
        paused = [str(outcome.service_id) for outcome in outcomes if outcome.status == "paused"]

        terminal_stage: Stage = "paused" if paused else "done"
        terminal_status: StageStatus = "paused" if paused else "done"
        await self.emit(
            state,
            terminal_stage,
            terminal_status,
            _format_finalize_message(len(scores), len(failed), len(paused)),
            scores=[
                {"service_id": str(score.service_id), "priority": score.priority, "tier": score.tier}
                for score in scores
            ],
            failed_services=failed,
            paused_services=paused,
        )
        return {"scores": scores, "stats": stats}


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1_000)


def _format_source_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{count} {source}" for source, count in sorted(counts.items())) or "no new documents"


def _format_finalize_message(scored: int, failed: int, paused: int) -> str:
    parts = [f"{scored} services scored"]
    if failed:
        parts.append(f"{failed} failed")
    if paused:
        parts.append(f"{paused} paused (LLM quota)")
    return ", ".join(parts)
