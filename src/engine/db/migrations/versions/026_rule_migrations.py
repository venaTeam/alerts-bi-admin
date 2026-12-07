"""Add rule_migrations and rule_migration_seed_scans, the migration registry."""

from src.db.ledger import apply_sql

revision = "026_rule_migrations"
down_revision = "025_web_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Rows written after upgrade live only in rule_migrations; dropping it would lose them"
    )
