import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from core.db import SCHEMA_NAME, Base, uuid_pk

AgentName = Literal["school_chat", "policy_research", "reminder_draft"]
RunStatus = Literal["succeeded", "failed", "timed_out"]

AGENT_LABELS = {
    "school_chat": "School assistant",
    "policy_research": "Policy Research Agent",
    "reminder_draft": "Reminder Draft Agent",
}
RUN_STATUSES = ("succeeded", "failed", "timed_out")


class AgentRun(Base):
    __table_args__ = (
        CheckConstraint("agent IN ('school_chat', 'policy_research', 'reminder_draft')", name="ck_agentrun_agent"),
        CheckConstraint("status IN ('succeeded', 'failed', 'timed_out')", name="ck_agentrun_status"),
        Index("ix_agentrun_school_started", "organization_id", "started_at"),
        Index("ix_agentrun_started", "started_at", "id"),
        Index("ix_agentrun_workflow_started", "workflow_id", "started_at"),
    )

    id: Mapped[uuid_pk]
    organization_id: Mapped[str] = mapped_column(
        ForeignKey(f"{SCHEMA_NAME}.school.organization_id", ondelete="CASCADE"),
    )
    agent: Mapped[str] = mapped_column(String(32))
    workflow_id: Mapped[uuid.UUID | None]
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(40))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int]
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10))
