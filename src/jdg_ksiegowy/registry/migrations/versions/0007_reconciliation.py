"""Pochodzenie zakupów, identyfikacja przelewów i jedna suma wpłat za okres."""

import sqlalchemy as sa
from alembic import op

from jdg_ksiegowy.app.errors import ConflictError

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Przed jakąkolwiek zmianą schematu. Nie wybieramy arbitralnie jednej kwoty.
    conflicts = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT type, year, month, count(*) AS entries FROM tax_payments "
                "GROUP BY type, year, month HAVING count(*) > 1 ORDER BY year, month, type"
            )
        )
        .mappings()
        .all()
    )
    if conflicts:
        raise ConflictError(
            "Migracja 0007 wymaga uzgodnienia powtarzających się wpłat.",
            hint="Uruchom python -m jdg_ksiegowy.registry.review BAZA na kopii bazy.",
            details={"duplicates": [dict(row) for row in conflicts]},
        )
    op.create_index("uq_tax_payment_period", "tax_payments", ["type", "year", "month"], unique=True)
    op.add_column("expenses", sa.Column("ksef_env", sa.String(), nullable=True))
    op.create_index("uq_expense_ksef", "expenses", ["ksef_env", "ksef_number"], unique=True)
    op.create_table(
        "bank_matches",
        sa.Column("transaction_key", sa.String(), primary_key=True),
        sa.Column(
            "invoice_id", sa.String(), sa.ForeignKey("invoices.id"), nullable=False, unique=True
        ),
        sa.Column("transaction_date", sa.Date(), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM bank_matches) OR "
            "EXISTS(SELECT 1 FROM expenses WHERE ksef_env IS NOT NULL)"
        )
    ):
        raise ConflictError(
            "Cofnięcie migracji utraciłoby powiązania przelewów lub źródła kosztów."
        )
    op.drop_table("bank_matches")
    op.drop_index("uq_expense_ksef", table_name="expenses")
    with op.batch_alter_table("expenses") as batch:
        batch.drop_column("ksef_env")
    op.drop_index("uq_tax_payment_period", table_name="tax_payments")
