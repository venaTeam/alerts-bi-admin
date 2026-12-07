"""Add web_sessions, where Icecream keeps its sign-in sessions."""

from src.db.ledger import apply_sql

revision = "025_web_sessions"
down_revision = "024_icecream_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sql(revision)


def downgrade() -> None:
    raise NotImplementedError(
        "Sessions written after upgrade live only in web_sessions; dropping it would sign everyone out"
    )
