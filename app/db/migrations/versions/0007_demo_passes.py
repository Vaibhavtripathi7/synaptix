"""demo passes: invite links that spend the server's demo key, within an allowance

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.create_table(
        "demo_passes",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("label", sa.String(64), nullable=False),
        sa.Column("questions_allowed", sa.Integer, nullable=False),
        sa.Column("questions_used", sa.Integer, nullable=False, server_default="0"),
        sa.Column("uploads_allowed", sa.Integer, nullable=False),
        sa.Column("uploads_used", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_upload_pages", sa.Integer, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    op.drop_table("demo_passes")
