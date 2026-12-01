"""Add durable festival card usage and revision history.

Revision ID: f3a4b5c6d7e8
Revises: 2026_10_27_user_name_chatbot
Create Date: 2026-11-24
"""
from alembic import op

revision = "f3a4b5c6d7e8"
down_revision = "2026_10_27_user_name_chatbot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Startup also uses metadata.create_all; support either deployment order.
    op.execute("""
        CREATE TABLE IF NOT EXISTS festival_greeting_usage (
            id VARCHAR(32) PRIMARY KEY,
            card_id VARCHAR(32) NOT NULL,
            previous_usage_id VARCHAR(32) REFERENCES festival_greeting_usage(id) ON DELETE SET NULL,
            revision_number INTEGER NOT NULL,
            operation VARCHAR(10) NOT NULL,
            source VARCHAR(30) NOT NULL,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            user_id_evolve VARCHAR(100),
            actor_mobile_number VARCHAR(40),
            conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
            trigger_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            trigger_message TEXT,
            requested_details JSON NOT NULL,
            rendered_details JSON,
            requested_festival TEXT,
            festival_id VARCHAR(64),
            festival_label VARCHAR(80),
            template_id VARCHAR(32),
            template_name VARCHAR(80),
            template_version INTEGER,
            language VARCHAR(20),
            status VARCHAR(20) NOT NULL,
            send_status VARCHAR(20) NOT NULL,
            send_http_status INTEGER,
            send_error TEXT,
            error_code VARCHAR(80),
            error_message TEXT,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            rendered_at TIMESTAMP WITH TIME ZONE,
            completed_at TIMESTAMP WITH TIME ZONE,
            last_updated_at TIMESTAMP WITH TIME ZONE,
            duration_ms FLOAT,
            output_bytes INTEGER,
            CONSTRAINT uq_greeting_card_revision UNIQUE(card_id, revision_number),
            CONSTRAINT ck_greeting_operation CHECK(operation IN ('create', 'update')),
            CONSTRAINT ck_greeting_status CHECK(status IN ('started', 'rendered', 'completed', 'failed')),
            CONSTRAINT ck_greeting_send_status CHECK(send_status IN ('not_attempted', 'accepted', 'failed'))
        )
    """)
    for column in ("card_id", "user_id", "actor_mobile_number", "conversation_id", "trigger_message_id", "created_at"):
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_festival_greeting_usage_{column} ON festival_greeting_usage ({column})")
    op.execute("CREATE INDEX IF NOT EXISTS ix_greeting_festival_created ON festival_greeting_usage (festival_id, created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_greeting_status_created ON festival_greeting_usage (status, created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_greeting_user_conversation_rendered ON festival_greeting_usage (user_id, conversation_id, rendered_at)")


def downgrade() -> None:
    op.drop_table("festival_greeting_usage")
