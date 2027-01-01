"""Lokalny identyfikator żądania EWP. Starsze powiązania pozostają nieznane."""

import sqlalchemy as sa
from alembic import op

from jdg_ksiegowy.app.errors import ConflictError

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("filings", sa.Column("request_id", sa.String(120), nullable=True))
    op.create_index(
        "uq_ewp_request",
        "filings",
        ["env", "year", "request_id"],
        unique=True,
        sqlite_where=sa.text(
            "request_id IS NOT NULL AND purpose = 0 AND "
            "status IN ('submitting', 'uncertain', 'submitted', 'accepted')"
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM filings WHERE request_id IS NOT NULL)")
    ):
        raise ConflictError("Cofnięcie migracji utraciłoby identyfikatory żądań EWP.")
    op.drop_index("uq_ewp_request", table_name="filings")
    op.drop_column("filings", "request_id")
