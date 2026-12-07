"""Add run_icecream_alerts and the views Icecream reads."""

from src.db.ledger import apply_sql

revision = "024_icecream_alerts"
down_revision = "023_teams"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Rows written after upgrade live only in run_icecream_alerts; dropping it would lose them"
    )
