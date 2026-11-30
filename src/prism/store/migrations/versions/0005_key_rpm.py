"""Add per-key RPM and burst capacity."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = (
        {column["name"] for column in sa.inspect(bind).get_columns("virtual_keys")}
        if bind.dialect.name == "sqlite" and not op.get_context().as_sql
        else set()
    )
    if "rpm" not in columns:
        op.add_column("virtual_keys", sa.Column("rpm", sa.Integer(), nullable=True))
    op.add_column(
        "virtual_keys",
        sa.Column("burst_capacity", sa.Integer(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_column("virtual_keys", "burst_capacity")
    op.drop_column("virtual_keys", "rpm")
