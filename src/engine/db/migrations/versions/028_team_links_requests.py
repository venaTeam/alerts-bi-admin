"""Add team levels, team_links, team_link_applications and migration_requests."""

from src.db.ledger import apply_sql

revision = "028_team_links_requests"
down_revision = "027_rule_changes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Rows written after upgrade live only in migration_requests and the link tables; "
        "dropping them would lose the requests"
    )
