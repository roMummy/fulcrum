"""Add platform infrastructure component controls."""

from alembic import op
import sqlalchemy as sa

revision = "20261123_0049"
down_revision = "20261121_0048"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "platform_components",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("health_status", sa.String(20), nullable=False, server_default="unknown"),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_result_summary", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.UniqueConstraint("code", name="uq_platform_components_code"),
        sa.CheckConstraint("code IN ('kitesurf', 'hindsight')", name="ck_platform_components_code"),
        sa.CheckConstraint("health_status IN ('unknown', 'healthy', 'unhealthy', 'unconfigured')", name="ck_platform_components_health"),
    )
    op.create_index("ix_platform_components_code", "platform_components", ["code"])
    op.create_index("ix_platform_components_is_enabled", "platform_components", ["is_enabled"])
    op.create_index("ix_platform_components_health_status", "platform_components", ["health_status"])
    connection = op.get_bind()
    connection.execute(sa.text("INSERT INTO platform_components (code, is_enabled, health_status) VALUES ('kitesurf', 1, 'unknown'), ('hindsight', 1, 'unknown')"))


def downgrade():
    op.drop_index("ix_platform_components_health_status", table_name="platform_components")
    op.drop_index("ix_platform_components_is_enabled", table_name="platform_components")
    op.drop_index("ix_platform_components_code", table_name="platform_components")
    op.drop_table("platform_components")
