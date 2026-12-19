"""request_log: index on created_at, so that purging old rows does not scan the whole table

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_request_log_created", "request_log", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_request_log_created", table_name="request_log")
