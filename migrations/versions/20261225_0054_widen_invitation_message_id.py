"""Widen webridge_group_invitations.message_id for GugaTool UUID event IDs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261225_0054"
down_revision = "20261225_0053"
branch_labels = None
depends_on = None

TABLE = "webridge_group_invitations"


def upgrade():
    op.alter_column(
        TABLE,
        "message_id",
        existing_type=sa.String(32),
        type_=sa.String(128),
        existing_nullable=False,
    )


def downgrade():
    op.alter_column(
        TABLE,
        "message_id",
        existing_type=sa.String(128),
        type_=sa.String(32),
        existing_nullable=False,
    )
