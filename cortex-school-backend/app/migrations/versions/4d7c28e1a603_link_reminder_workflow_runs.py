"""Correlate the policy research and drafting runs with the saved proposal."""

import sqlalchemy as sa
from alembic import op

from core.config import settings

revision = "4d7c28e1a603"
down_revision = "9f18a30d62be"
branch_labels = None
depends_on = None
schema = settings.database.SCHEMA_NAME


def upgrade():
    op.add_column("agentrun", sa.Column("workflow_id", sa.Uuid()), schema=schema)
    op.add_column("reminderproposal", sa.Column("workflow_id", sa.Uuid()), schema=schema)
    op.create_index("ix_agentrun_workflow_started", "agentrun", ["workflow_id", "started_at"], schema=schema)
    op.drop_constraint("ck_agentrun_agent", "agentrun", type_="check", schema=schema)
    op.create_check_constraint(
        "ck_agentrun_agent", "agentrun",
        "agent IN ('school_chat', 'policy_research', 'reminder_draft')", schema=schema,
    )


def downgrade():
    agent_run = sa.table("agentrun", sa.column("agent"), schema=schema)
    op.execute(agent_run.delete().where(agent_run.c.agent == "policy_research"))
    op.drop_constraint("ck_agentrun_agent", "agentrun", type_="check", schema=schema)
    op.create_check_constraint(
        "ck_agentrun_agent", "agentrun", "agent IN ('school_chat', 'reminder_draft')", schema=schema,
    )
    op.drop_index("ix_agentrun_workflow_started", table_name="agentrun", schema=schema)
    op.drop_column("reminderproposal", "workflow_id", schema=schema)
    op.drop_column("agentrun", "workflow_id", schema=schema)
