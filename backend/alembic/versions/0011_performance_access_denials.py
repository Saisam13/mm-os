"""Preserve performance access denials across directory-derived role resolution."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "0011"
down_revision = "0010"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "performance_access_denials",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )
    # A pilot seat already removed through the grant or people-sheet surface stays removed.
    op.execute("""
        INSERT INTO performance_access_denials (user_id)
        SELECT DISTINCT u.id
        FROM revocations r
        JOIN services s ON s.id = r.service_id AND s.slug = 'performance'
        JOIN users u ON r.subject = 'user:' || CAST(u.id AS TEXT)
        WHERE r.reason = 'grant_removed' AND NOT EXISTS (
            SELECT 1 FROM grants g WHERE g.user_id = u.id AND g.service_id = s.id
        )
        ON CONFLICT DO NOTHING
    """)


def downgrade():
    op.drop_table("performance_access_denials")
