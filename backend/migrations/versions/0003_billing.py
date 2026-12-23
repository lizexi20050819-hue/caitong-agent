"""Append cache usage without changing existing call records."""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = depends_on = None


def upgrade():
    op.create_table("llm_billing",
        sa.Column("call_id", sa.Integer, sa.ForeignKey("llm_calls.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("cache_hit", sa.Integer), sa.Column("cache_miss", sa.Integer),
        sa.Column("period", sa.String(16), nullable=False))


def downgrade():
    op.drop_table("llm_billing")
