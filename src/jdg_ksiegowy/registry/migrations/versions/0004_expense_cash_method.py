"""Metoda kasowa sprzedawcy: znacznik i data zaplaty faktury zakupu.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "expenses", sa.Column("cash_method", sa.Boolean, nullable=False, server_default="0")
    )
    op.add_column("expenses", sa.Column("paid_on", sa.Date))


def downgrade() -> None:
    with op.batch_alter_table("expenses") as batch:
        batch.drop_column("paid_on")
        batch.drop_column("cash_method")
