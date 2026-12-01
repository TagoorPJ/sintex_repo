"""Durable festival greeting attempts and explicit card revision history.

An attempt is committed before rendering/sending. A failed initial write stops
the action; subsequent failures are logged against its already-persisted id.
UTC timestamps retain microseconds; reporting converts to the client's timezone.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import case, func, select, update

from app.database import AsyncSessionLocal
from app.models import FestivalGreetingUsage, Message, User


class InvalidGreetingRevision(ValueError):
    pass


def normalize_mobile(value: str | None) -> str | None:
    digits = "".join(c for c in (value or "") if c.isdigit())
    return ("91" + digits if len(digits) == 10 else digits) or None


def _send_fields(row: FestivalGreetingUsage, result: dict) -> None:
    row.send_status = "accepted" if result.get("ok") else "failed"
    row.send_http_status = result.get("status")
    row.send_error = None if result.get("ok") else str(result.get("message") or "Send failed")[:1000]


async def message_context(message_id: int) -> dict:
    """Resolve API attribution from a saved incoming message, not display text."""
    async with AsyncSessionLocal() as db:
        message = await db.get(Message, message_id)
        if message is None or message.sender != "user":
            raise ValueError("trigger_message_id must identify an incoming user message")
        return dict(user_id=message.user_id, conversation_id=message.conversation_id,
                    message_id=message.id, raw_user_message=message.message)


async def latest_greeting(user_id: int, conversation_id: int) -> dict | None:
    """Supply an owned, successfully rendered card to the agent for refinements."""
    async with AsyncSessionLocal() as db:
        row = await db.scalar(
            select(FestivalGreetingUsage).where(
                FestivalGreetingUsage.user_id == user_id,
                FestivalGreetingUsage.conversation_id == conversation_id,
                FestivalGreetingUsage.source == "chatbot_tool",
                FestivalGreetingUsage.rendered_at.is_not(None),
            ).order_by(FestivalGreetingUsage.rendered_at.desc(), FestivalGreetingUsage.id.desc()).limit(1)
        )
        if row is None:
            return None
        return dict(usage_id=row.id, card_id=row.card_id, festival=row.festival_label,
                    details=row.rendered_details, revision_number=row.revision_number)


class GreetingAttempt:
    def __init__(self, usage_id: str, context: dict, previous_usage_id: str | None):
        self.id = usage_id
        self.context = context
        self.previous_usage_id = previous_usage_id
        self.started = time.monotonic()

    async def select_template(self, template, values: dict, language: str | None) -> None:
        from app.greetings.service import prepare_render_values

        async with AsyncSessionLocal() as db:
            row = await db.get(FestivalGreetingUsage, self.id)
            if self.previous_usage_id:
                parent = await db.get(FestivalGreetingUsage, self.previous_usage_id)
                same_user = parent is not None and (
                    (row.user_id is not None and parent.user_id == row.user_id)
                    or (row.user_id is None and parent.user_id is None
                        and row.actor_mobile_number is not None
                        and parent.actor_mobile_number == row.actor_mobile_number)
                )
                if (not same_user or parent.source != row.source
                        or parent.conversation_id != row.conversation_id
                        or parent.rendered_at is None
                        or parent.festival_id != template.festival_id):
                    raise InvalidGreetingRevision("The previous card must belong to this user, conversation and festival.")
                # Serialize revision allocation for the same card across workers.
                await db.scalar(select(FestivalGreetingUsage).where(
                    FestivalGreetingUsage.id == parent.card_id).with_for_update())
                number = await db.scalar(select(func.max(FestivalGreetingUsage.revision_number)).where(
                    FestivalGreetingUsage.card_id == parent.card_id))
                row.card_id = parent.card_id
                row.previous_usage_id = parent.id
                row.revision_number = number + 1
            row.festival_id = template.festival_id
            row.festival_label = template.festival.label if template.festival else None
            row.template_id = template.id
            row.template_name = template.name
            row.template_version = template.version
            row.rendered_details = prepare_render_values(values)
            row.language = language
            await db.commit()

    async def rendered(self, byte_count: int) -> None:
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            row = await db.get(FestivalGreetingUsage, self.id)
            row.status = "rendered"
            row.rendered_at = now
            row.output_bytes = byte_count
            if row.previous_usage_id:
                row.last_updated_at = now
                # Do not let an older parallel completion move the timestamp back.
                await db.execute(update(FestivalGreetingUsage).where(
                    FestivalGreetingUsage.id == row.card_id
                ).values(last_updated_at=case(
                    (FestivalGreetingUsage.last_updated_at.is_(None), now),
                    (FestivalGreetingUsage.last_updated_at < now, now),
                    else_=FestivalGreetingUsage.last_updated_at,
                )))
            await db.commit()

    async def sent(self, result: dict) -> None:
        async with AsyncSessionLocal() as db:
            row = await db.get(FestivalGreetingUsage, self.id)
            # API acceptance is not a confirmed WhatsApp delivery/read receipt.
            _send_fields(row, result)
            await db.commit()

    async def finish(self, *, success: bool, code: str | None = None,
                     message: str | None = None, send_result: dict | None = None) -> None:
        async with AsyncSessionLocal() as db:
            row = await db.get(FestivalGreetingUsage, self.id)
            row.status = "completed" if success else "failed"
            row.error_code = code
            row.error_message = message[:1000] if message else None
            row.completed_at = datetime.now(timezone.utc)
            row.duration_ms = round((time.monotonic() - self.started) * 1000, 3)
            if send_result is not None:
                _send_fields(row, send_result)
            await db.commit()


async def start_attempt(
    *, source: str, requested_details: dict, context: dict | None = None,
    previous_usage_id: str | None = None, actor_mobile_number: str | None = None,
    trigger_message: str | None = None,
) -> GreetingAttempt:
    context = context or {}
    usage_id = uuid.uuid4().hex
    async with AsyncSessionLocal() as db:
        user = await db.get(User, context["user_id"]) if context.get("user_id") else None
        row = FestivalGreetingUsage(
            id=usage_id, card_id=usage_id, revision_number=1,
            operation="update" if previous_usage_id else "create", source=source,
            user_id=user.id if user else None,
            user_id_evolve=user.user_id_evolve if user else None,
            actor_mobile_number=normalize_mobile(user.mobile_number if user else actor_mobile_number),
            conversation_id=context.get("conversation_id"),
            trigger_message_id=context.get("message_id"),
            trigger_message=context.get("raw_user_message", trigger_message),
            requested_details=requested_details,
            requested_festival=requested_details.get("festival"),
            status="started", send_status="not_attempted", created_at=datetime.now(timezone.utc),
        )
        db.add(row)
        await db.commit()
    return GreetingAttempt(usage_id, context, previous_usage_id)
