import uuid
from datetime import datetime

from sqlalchemy import distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from modules.agent_activity.models import AgentRun
from modules.agent_activity.schemas import AgentActivity, AgentActivityReport, ReminderActivity
from modules.reminders.models import ReminderDelivery, ReminderProposal


def _run_window(start: datetime, end: datetime, organization_id: str | None):
    filters = [AgentRun.started_at.between(start, end)]
    if organization_id is not None:
        filters.append(AgentRun.organization_id == organization_id)
    return filters


async def summarize_activity(
    session: AsyncSession, start: datetime, end: datetime, *, organization_id: str | None,
) -> AgentActivityReport:
    run = AgentRun
    has_tokens = run.input_tokens.is_not(None) & run.output_tokens.is_not(None)
    rows = (await session.execute(select(
        run.agent,
        func.count().label("runs"),
        func.count().filter(run.status == "succeeded").label("succeeded"),
        func.count().filter(run.status == "failed").label("failed"),
        func.count().filter(run.status == "timed_out").label("timed_out"),
        func.percentile_cont(0.5).within_group(run.duration_ms).label("median_ms"),
        func.percentile_cont(0.95).within_group(run.duration_ms).label("p95_ms"),
        func.sum(run.input_tokens).filter(has_tokens).label("input_tokens"),
        func.sum(run.output_tokens).filter(has_tokens).label("output_tokens"),
        func.count().filter(has_tokens).label("token_reporting_runs"),
        func.sum(run.cost_usd).label("cost_usd"),
        func.count(run.cost_usd).label("cost_reporting_runs"),
    ).where(*_run_window(start, end, organization_id))
        .group_by(run.agent).order_by(run.agent.desc()))).mappings().all()
    agents = []
    for row in rows:
        values = dict(row)
        values.update(median_ms=round(row.median_ms), p95_ms=round(row.p95_ms))
        agents.append(AgentActivity(**values))

    proposal, delivery = ReminderProposal, ReminderDelivery
    filters = [proposal.generated_by_ai, proposal.created_at.between(start, end)]
    if organization_id is not None:
        filters.append(proposal.organization_id == organization_id)
    approved = proposal.approved_at <= end
    processed = proposal.completed_at <= end
    proposal_count = func.count(distinct(proposal.id))
    reminders = (await session.execute(select(
        proposal_count.label("generated"),
        proposal_count.filter(or_(proposal.approved_at.is_(None), proposal.approved_at > end)).label("awaiting_approval"),
        proposal_count.filter(approved).label("approved"),
        proposal_count.filter(processed).label("processed"),
        *(func.count(delivery.id).filter(processed, delivery.status == status).label(status)
          for status in ("sent", "skipped", "failed")),
    ).select_from(proposal).outerjoin(delivery, delivery.proposal_id == proposal.id)
        .where(*filters))).mappings().one()
    return AgentActivityReport(agents=agents, reminders=ReminderActivity(**reminders))


async def recent_runs(
    session: AsyncSession, start: datetime, end: datetime, *, organization_id: str | None,
    status: str, offset: int, limit: int, workflow_id: uuid.UUID | None = None,
) -> list[AgentRun]:
    statement = select(AgentRun).where(*_run_window(start, end, organization_id))
    if status:
        statement = statement.where(AgentRun.status == status)
    if workflow_id is not None:
        statement = statement.where(AgentRun.workflow_id == workflow_id)
    return list((await session.scalars(statement.order_by(
        AgentRun.started_at.desc(), AgentRun.id.desc(),
    ).offset(offset).limit(limit))).all())
