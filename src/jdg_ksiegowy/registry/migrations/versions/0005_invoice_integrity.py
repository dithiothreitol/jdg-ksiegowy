"""Kontekst wysyłki i powiązanie faktury z plikiem i źródłem. Bez zgadywania historii."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for column in ("xml_sha256", "source_sha256", "ksef_env"):
        op.add_column("invoices", sa.Column(column, sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("invoices") as batch:
        for column in ("xml_sha256", "source_sha256", "ksef_env"):
            batch.drop_column(column)
