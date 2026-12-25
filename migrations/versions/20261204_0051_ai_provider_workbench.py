"""Store provider connection and model preferences alongside existing credentials."""

from alembic import op
import sqlalchemy as sa

revision = "20261204_0051"
down_revision = "20261130_0050"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name in {"mysql", "mariadb"}:
        op.execute(
            "ALTER TABLE ai_providers ADD COLUMN connection_json MEDIUMTEXT NULL, "
            "ADD COLUMN model_options_json MEDIUMTEXT NULL, ADD COLUMN catalog_updated_at DATETIME NULL"
        )
        return
    op.add_column("ai_providers", sa.Column("connection_json", sa.Text(), nullable=True))
    op.add_column("ai_providers", sa.Column("model_options_json", sa.Text(), nullable=True))
    op.add_column("ai_providers", sa.Column("catalog_updated_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    if op.get_context().dialect.name in {"mysql", "mariadb"}:
        op.execute(
            "ALTER TABLE ai_providers DROP COLUMN catalog_updated_at, "
            "DROP COLUMN model_options_json, DROP COLUMN connection_json"
        )
        return
    with op.batch_alter_table("ai_providers") as batch:
        batch.drop_column("catalog_updated_at")
        batch.drop_column("model_options_json")
        batch.drop_column("connection_json")
