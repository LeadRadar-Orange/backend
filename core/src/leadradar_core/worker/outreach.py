"""Worker task: outreach draft generation (CO-A1). The API enqueues an outreach_job; this task calls the LLM."""

from uuid import UUID

from sqlalchemy import select
from structlog import get_logger

from leadradar_core.db.session import async_session_factory, tenant_session
from leadradar_core.modules.outreach.models import OutreachJob
from leadradar_core.modules.outreach.service import run_job
from leadradar_core.worker.broker import broker
from leadradar_core.worker.deps import worker_context

log = get_logger(__name__)


@broker.task(task_name="generate_outreach", retry_on_error=False)
async def generate_outreach(job_id: str) -> str:
    await worker_context.start()
    jid = UUID(job_id)
    async with async_session_factory() as session:
        org_id = (
            await session.execute(select(OutreachJob.org_id).where(OutreachJob.id == jid))
        ).scalar_one_or_none()
    if org_id is None:
        return "missing"
    async with tenant_session(org_id) as session:
        status = await run_job(session, jid, worker_context.llm_for(org_id))
    log.info("outreach_generated", job_id=job_id, status=status)
    return status
