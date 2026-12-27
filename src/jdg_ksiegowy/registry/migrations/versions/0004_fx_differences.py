"""Roznice kursowe (kursowe roznice kursowe) do faktur sprzedazy.

Tabela `fx_differences`: roznica w PLN ze znakiem (dodatnia = zysk, ujemna = strata),
kwota w walucie i oba kursy (faktury i rozliczenia) jako slad audytowy, data zaplaty
(decyduje o miesiacu ujecia) i stawka ryczaltu sprzedazy.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-27
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fx_differences",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("invoice_number", sa.String(), nullable=False),
        sa.Column("invoice_ksef_number", sa.String(), nullable=True),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("amount_fx", sa.String(), nullable=False),
        sa.Column("booking_rate", sa.String(), nullable=False),
        sa.Column("settlement_rate", sa.String(), nullable=False),
        sa.Column("amount_pln", sa.Integer(), nullable=False),
        sa.Column("payment_date", sa.Date(), nullable=False),
        sa.Column("ryczalt_rate", sa.Integer(), nullable=False),
        sa.Column("voucher_ref", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["invoice_number"], ["invoices.number"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_fx_differences_invoice_number", "fx_differences", ["invoice_number"], unique=False
    )
    op.create_index(
        "ix_fx_differences_payment_date", "fx_differences", ["payment_date"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_fx_differences_payment_date", table_name="fx_differences")
    op.drop_index("ix_fx_differences_invoice_number", table_name="fx_differences")
    op.drop_table("fx_differences")
