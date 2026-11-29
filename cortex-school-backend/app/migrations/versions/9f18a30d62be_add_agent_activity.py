"""Store AI run metadata and identify AI-generated reminder proposals."""

import sqlalchemy as sa
from alembic import op

from core.config import settings

revision = "9f18a30d62be"
down_revision = "08b5d2a9c4e1"
branch_labels = None
depends_on = None
schema = settings.database.SCHEMA_NAME


def upgrade():
    op.create_table(
        "agentrun",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.String(255),
                  sa.ForeignKey(f"{schema}.school.organization_id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent", sa.String(32), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(255)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(40)),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("cost_usd", sa.Numeric(20, 10)),
        sa.CheckConstraint("agent IN ('school_chat', 'reminder_draft')", name="ck_agentrun_agent"),
        sa.CheckConstraint("status IN ('succeeded', 'failed', 'timed_out')", name="ck_agentrun_status"),
        schema=schema,
    )
    op.create_index("ix_agentrun_school_started", "agentrun", ["organization_id", "started_at"], schema=schema)
    op.create_index("ix_agentrun_started", "agentrun", ["started_at", "id"], schema=schema)
    op.add_column("reminderproposal", sa.Column(
        "generated_by_ai", sa.Boolean(), nullable=False, server_default=sa.false(),
    ), schema=schema)
    op.create_index(
        "ix_reminderproposal_ai_school_created", "reminderproposal", ["organization_id", "created_at"],
        schema=schema, postgresql_where=sa.text("generated_by_ai"),
    )


def downgrade():
    op.drop_index("ix_reminderproposal_ai_school_created", table_name="reminderproposal", schema=schema)
    op.drop_column("reminderproposal", "generated_by_ai", schema=schema)
    op.drop_table("agentrun", schema=schema)
