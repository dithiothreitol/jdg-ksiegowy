"""Forma platnosci faktury i identyfikator faktury z systemu zewnetrznego (gra Powiatowka).

- `payment_method`: przelew z terminem (wszystkie dotychczasowe faktury) albo karta — FA(3)
  FormaPlatnosci; faktura oplacona karta ma Zaplacono i DataZaplaty.
- `external_id`: unikalny identyfikator faktury w systemie zrodlowym, np. "powiatowka:<uuid>";
  kolejny przebieg `jdg game sync` nie wystawi tej samej sprzedazy drugi raz.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-20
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
        "invoices",
        sa.Column("payment_method", sa.String, nullable=False, server_default="bank_transfer"),
    )
    op.add_column("invoices", sa.Column("external_id", sa.String))
    op.create_index("ix_invoices_external_id", "invoices", ["external_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_invoices_external_id", table_name="invoices")
    with op.batch_alter_table("invoices") as batch:
        batch.drop_column("external_id")
        batch.drop_column("payment_method")
