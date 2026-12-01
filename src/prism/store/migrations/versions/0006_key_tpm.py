"""Add per-key token rate limits."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite" and not op.get_context().as_sql:
        columns = sa.inspect(bind).get_columns("virtual_keys")
        if any(column["name"] == "tpm" for column in columns):
            return
    op.add_column("virtual_keys", sa.Column("tpm", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("virtual_keys", "tpm")
