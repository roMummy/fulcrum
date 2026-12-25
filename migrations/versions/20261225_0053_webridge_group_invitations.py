"""Add webridge_group_invitations table for WeBridge 8080 group invitation inbox."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261225_0053"
down_revision = "20261204_0051"
branch_labels = None
depends_on = None

TABLE = "webridge_group_invitations"


def upgrade():
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("channel_id", sa.Integer(), sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("owner_account_id", sa.String(128), nullable=False),
        sa.Column("message_id", sa.String(32), nullable=False),
        sa.Column("url_digest", sa.String(64), nullable=True),
        sa.Column("inviter_external_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("inviter_name", sa.String(255), nullable=True),
        sa.Column("card_title", sa.String(255), nullable=False, server_default=""),
        sa.Column("card_desc", sa.String(512), nullable=False, server_default=""),
        sa.Column("room_id", sa.String(128), nullable=True),
        sa.Column("room_name", sa.String(255), nullable=True),
        sa.Column("member_count", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("request_submitted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("membership_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("restriction_code", sa.String(64), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(512), nullable=True),
        sa.Column("warning", sa.String(512), nullable=True),
        sa.Column("active_job_id", sa.Integer(), nullable=True),
        sa.Column("last_action", sa.String(32), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "tenant_id",
            "channel_id",
            "owner_account_id",
            "message_id",
            name="uq_webridge_group_inv_msg",
        ),
    )
    for col in ("tenant_id", "channel_id", "status", "active_job_id"):
        op.create_index(f"ix_{TABLE}_{col}", TABLE, [col])
    op.create_index(
        "ix_webridge_group_invitations_list",
        TABLE,
        ["tenant_id", "channel_id", "owner_account_id", "status", "id"],
    )


def downgrade():
    op.drop_index("ix_webridge_group_invitations_list", table_name=TABLE)
    for col in ("active_job_id", "status", "channel_id", "tenant_id"):
        op.drop_index(f"ix_{TABLE}_{col}", table_name=TABLE)
    op.drop_table(TABLE)
