"""Add a team's department and group."""

from src.db.ledger import apply_sql

revision = "029_team_department_group"
down_revision = "028_team_links_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Departments and groups typed after upgrade live only in these columns; "
        "dropping them would lose what admins set"
    )
