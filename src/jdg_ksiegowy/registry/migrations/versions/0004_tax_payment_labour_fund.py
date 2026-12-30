"""Fundusz Pracy w zaplatach skladek spolecznych.

Zaplaty `zus_social` zapisane wczesniej dostaja `labour_fund = 0` (odliczane w calosci,
jak dotad) — z rejestru nie wiadomo, czy kwota zawierala Fundusz Pracy.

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
        "tax_payments", sa.Column("labour_fund", sa.Integer, nullable=False, server_default="0")
    )


def downgrade() -> None:
    with op.batch_alter_table("tax_payments") as batch:
        batch.drop_column("labour_fund")
