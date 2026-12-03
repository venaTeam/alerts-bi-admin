"""Add rule_changes, the append-only audit of what Icecream does to a rule."""

from src.db.ledger import apply_sql

revision = "027_rule_changes"
down_revision = "026_rule_migrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Rows written after upgrade live only in rule_changes, which cannot be changed; "
        "dropping it would lose the audit"
    )
