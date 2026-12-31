"""Trwała rezerwacja wysyłki do KSeF i niepewne wyniki starszych wysyłek MF."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoices", sa.Column("ksef_attempt_id", sa.String(), nullable=True))
    # Poprzedni klient mógł utracić odpowiedź po wysłaniu FinishUpload.
    op.execute(
        "UPDATE filings SET status = 'uncertain' WHERE status = 'submitting' "
        "OR (status = 'error' AND error LIKE 'finish_failed:%')"
    )


def downgrade() -> None:
    with op.batch_alter_table("invoices") as batch:
        batch.drop_column("ksef_attempt_id")
    op.execute("UPDATE filings SET status = 'submitted' WHERE status = 'uncertain'")
