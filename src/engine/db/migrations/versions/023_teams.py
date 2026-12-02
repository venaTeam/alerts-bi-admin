"""Add the team registry tables: teams, their operators and folders, and the change trail."""

from src.db.ledger import apply_sql

revision = "023_teams"
down_revision = "022_long_key_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Teams edited after upgrade live only in the teams tables; dropping them would lose them"
    )
