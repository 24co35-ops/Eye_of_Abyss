"""Add indexes, per-case hash uniqueness, and timezone-aware timestamps.

Revision ID: 0003_indexes_and_tz_utc
Revises: 0002_provenance_and_payload
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_indexes_and_tz_utc"
down_revision = "0002_provenance_and_payload"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_cases_created_by", "cases", ["created_by"])
    op.create_index("ix_evidence_module_id", "evidence", ["module_id"])
    op.create_index("ix_audit_log_timestamp", "audit_log", ["timestamp"])
    op.drop_constraint("evidence_hash_sha256_key", "evidence", type_="unique")
    op.create_index("ix_evidence_hash_sha256", "evidence", ["hash_sha256"])
    op.create_unique_constraint("uq_evidence_case_hash", "evidence", ["case_id", "hash_sha256"])

    for table, col in [
        ("users", "created_at"),
        ("users", "updated_at"),
        ("cases", "created_at"),
        ("cases", "updated_at"),
        ("evidence", "created_at"),
        ("evidence", "submitted_at"),
        ("actor_profiles", "created_at"),
        ("audit_log", "timestamp"),
    ]:
        op.alter_column(
            table,
            col,
            existing_type=sa.DateTime(),
            type_=sa.DateTime(timezone=True),
        )


def downgrade() -> None:
    for table, col in [
        ("audit_log", "timestamp"),
        ("actor_profiles", "created_at"),
        ("evidence", "submitted_at"),
        ("evidence", "created_at"),
        ("cases", "updated_at"),
        ("cases", "created_at"),
        ("users", "updated_at"),
        ("users", "created_at"),
    ]:
        op.alter_column(
            table,
            col,
            existing_type=sa.DateTime(timezone=True),
            type_=sa.DateTime(),
        )

    op.drop_constraint("uq_evidence_case_hash", "evidence", type_="unique")
    op.drop_index("ix_evidence_hash_sha256", table_name="evidence")
    op.create_unique_constraint("evidence_hash_sha256_key", "evidence", ["hash_sha256"])
    op.drop_index("ix_audit_log_timestamp", table_name="audit_log")
    op.drop_index("ix_evidence_module_id", table_name="evidence")
    op.drop_index("ix_cases_created_by", table_name="cases")

