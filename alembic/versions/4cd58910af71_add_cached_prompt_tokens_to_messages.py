"""Store cached prompt tokens on each message."""

from alembic import op

revision = "4cd58910af71"
down_revision = "f3a4b5c6d7e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE messages ADD COLUMN IF NOT EXISTS "
        "cached_prompt_tokens INTEGER NOT NULL DEFAULT 0"
    )


def downgrade() -> None:
    op.drop_column("messages", "cached_prompt_tokens")
