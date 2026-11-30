"""add per-task model columns to admin_config

Revision ID: p9q0r1s2t3u4
Revises: o8p9q0r1s2t3
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from alembic import op

revision: str = "p9q0r1s2t3u4"
down_revision = "o8p9q0r1s2t3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Judge model for benchmark runs — same model the admin UI used so far,
    # so existing benchmark scores stay comparable.
    op.add_column(
        "admin_config",
        sa.Column("assess_model", sa.String(128), nullable=False, server_default="gpt-5.2"),
    )
    # Previously hardcoded gpt-4o-mini (snapshots retire 2027-01-14).
    op.add_column(
        "admin_config",
        sa.Column("classification_model", sa.String(128), nullable=False, server_default="gpt-6-luna"),
    )
    # Previously hardcoded gpt-4o (snapshots retire 2027-01-14).
    op.add_column(
        "admin_config",
        sa.Column("autofill_model", sa.String(128), nullable=False, server_default="gpt-6.1-terra"),
    )


def downgrade() -> None:
    op.drop_column("admin_config", "autofill_model")
    op.drop_column("admin_config", "classification_model")
    op.drop_column("admin_config", "assess_model")
