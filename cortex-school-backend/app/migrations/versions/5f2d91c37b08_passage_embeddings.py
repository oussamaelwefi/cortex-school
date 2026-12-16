"""Store Mistral embeddings alongside the existing full-text indexes."""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

from core.config import settings

revision = "5f2d91c37b08"
down_revision = "4d7c28e1a603"
branch_labels = None
depends_on = None
schema = settings.database.SCHEMA_NAME
tables = ("schoolpolicypassage", "tutorpassage", "tutorclasspassage")


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    for table in tables:
        op.add_column(table, sa.Column("embedding", Vector(1024), nullable=True), schema=schema)


def downgrade():
    for table in tables:
        op.drop_column(table, "embedding", schema=schema)
    # Other schemas may still use the extension.
