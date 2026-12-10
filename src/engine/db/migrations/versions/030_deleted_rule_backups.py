"""Add deleted_rule_backups, the append-only backup of every rule Icecream deletes."""

from src.db.ledger import apply_sql

revision = "030_deleted_rule_backups"
down_revision = "029_team_department_group"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Backups written after upgrade live only in deleted_rule_backups, which cannot be "
        "changed; dropping it would lose the only copy of each deleted rule"
    )
