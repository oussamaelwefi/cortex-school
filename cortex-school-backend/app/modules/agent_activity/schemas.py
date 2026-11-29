from decimal import Decimal

from pydantic import BaseModel

from modules.agent_activity.models import AgentName


class AgentActivity(BaseModel):
    agent: AgentName
    runs: int
    succeeded: int
    failed: int
    timed_out: int
    median_ms: int
    p95_ms: int
    input_tokens: int | None
    output_tokens: int | None
    token_reporting_runs: int
    cost_usd: Decimal | None
    cost_reporting_runs: int


class ReminderActivity(BaseModel):
    generated: int
    awaiting_approval: int
    approved: int
    processed: int
    sent: int
    skipped: int
    failed: int


class AgentActivityReport(BaseModel):
    agents: list[AgentActivity]
    reminders: ReminderActivity
