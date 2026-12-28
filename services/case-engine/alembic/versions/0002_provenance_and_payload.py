"""Add provenance and canonicalization_version to evidence.

Revision ID: 0002_provenance_and_payload
Revises: 0001_initial
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_provenance_and_payload"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evidence",
        sa.Column("provenance", postgresql.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "evidence",
        sa.Column(
            "canonicalization_version",
            sa.String(32),
            nullable=False,
            server_default="evidence-v1",
        ),
    )
    op.alter_column("evidence", "confidence", existing_type=sa.Float(), nullable=True)
    op.alter_column("evidence", "hash_sha256", existing_type=sa.String(64), type_=sa.String(66))


def downgrade() -> None:
    op.alter_column("evidence", "hash_sha256", existing_type=sa.String(66), type_=sa.String(64))
    op.alter_column("evidence", "confidence", existing_type=sa.Float(), nullable=False)
    op.drop_column("evidence", "canonicalization_version")
    op.drop_column("evidence", "provenance")

