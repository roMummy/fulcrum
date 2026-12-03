"""Add cross-group chat relay rooms, members, and delivery records."""

from alembic import op
import sqlalchemy as sa

revision = "20261130_0050"
down_revision = "20261123_0049"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "group_relay_rooms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("prefix_template", sa.String(200), nullable=False, server_default="[跨群] {sender} ({group})："),
        sa.Column("relay_media", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("relay_quote", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("skip_commands", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("show_source_group", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.UniqueConstraint("tenant_id", "name", name="uq_group_relay_rooms_tenant_name"),
    )
    op.create_index("ix_group_relay_rooms_tenant_id", "group_relay_rooms", ["tenant_id"])
    op.create_index("ix_group_relay_rooms_is_enabled", "group_relay_rooms", ["is_enabled"])

    op.create_table(
        "group_relay_members",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("group_relay_rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("chatroom_id", sa.Integer(), sa.ForeignKey("chatrooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("alias", sa.String(80), nullable=True),
        sa.Column("can_send", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("can_receive", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.UniqueConstraint("tenant_id", "chatroom_id", name="uq_group_relay_members_tenant_chatroom"),
    )
    op.create_index("ix_group_relay_members_tenant_id", "group_relay_members", ["tenant_id"])
    op.create_index("ix_group_relay_members_room_id", "group_relay_members", ["room_id"])

    op.create_table(
        "group_relay_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("group_relay_rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_chatroom_id", sa.Integer(), nullable=False),
        sa.Column("source_channel_id", sa.Integer(), nullable=False),
        sa.Column("source_message_id", sa.Integer(), nullable=True),
        sa.Column("message_type", sa.String(30), nullable=False, server_default="text"),
        sa.Column("sender_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("summary", sa.String(255), nullable=False, server_default=""),
        sa.Column("fingerprint", sa.String(64), nullable=False, server_default=""),
        sa.Column("target_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("queued_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
    )
    op.create_index("ix_group_relay_records_tenant_id", "group_relay_records", ["tenant_id"])
    op.create_index("ix_group_relay_records_source_chatroom_id", "group_relay_records", ["source_chatroom_id"])
    op.create_index("ix_group_relay_records_source_message_id", "group_relay_records", ["source_message_id"])
    op.create_index("ix_group_relay_records_room_time", "group_relay_records", ["tenant_id", "room_id", "created_at"])
    op.create_index("ix_group_relay_records_dedupe", "group_relay_records", ["tenant_id", "room_id", "fingerprint", "created_at"])


def downgrade():
    op.drop_index("ix_group_relay_records_dedupe", table_name="group_relay_records")
    op.drop_index("ix_group_relay_records_room_time", table_name="group_relay_records")
    op.drop_index("ix_group_relay_records_source_message_id", table_name="group_relay_records")
    op.drop_index("ix_group_relay_records_source_chatroom_id", table_name="group_relay_records")
    op.drop_index("ix_group_relay_records_tenant_id", table_name="group_relay_records")
    op.drop_table("group_relay_records")

    op.drop_index("ix_group_relay_members_room_id", table_name="group_relay_members")
    op.drop_index("ix_group_relay_members_tenant_id", table_name="group_relay_members")
    op.drop_table("group_relay_members")

    op.drop_index("ix_group_relay_rooms_is_enabled", table_name="group_relay_rooms")
    op.drop_index("ix_group_relay_rooms_tenant_id", table_name="group_relay_rooms")
    op.drop_table("group_relay_rooms")
