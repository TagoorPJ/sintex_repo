"""Export read-only client reports from festival_greeting_usage (PostgreSQL).

Deploy: python -X utf8 -m alembic upgrade head, then restart the application.
Example: python scripts/report_festival_usage.py --from-date 2026-11-24 \
    --to-date 2026-11-30 --output-dir reports/festival_usage

Dates are inclusive in --timezone (default Asia/Kolkata). Four CSVs contain an
overall summary, daily festival/template totals, user/festival totals, and full
attempt history. Overall unique users must not be summed from daily totals.
User identity uses the normalized requesting mobile, falling back to user_id;
unattributed attempts are reported separately and never treated as one user.
Creation means a successful render, separate from WhatsApp API acceptance.
The original card's last_updated_at reflects all successful revisions as of
export time, including revisions outside the selected attempt-date window.
Unfinished started/rendered rows should be investigated after worker failures.

Exports contain user messages and personal details. Share summaries with the
client unless the client specifically needs the restricted detailed export.
Existing rows in this table are never backfilled from approximate log matches.
API callers should supply trigger_message_id, or actor_mobile_number plus
trigger_message, for attribution. The number printed on a card is not identity.
Use previous_usage_id for explicit refinements; omission means a new card.
Admin previews (/api/templates/{id}/render) are excluded from customer usage.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import engine


COUNTS = """
    COUNT(*) AS total_attempts,
    COUNT(DISTINCT trigger_message_id) AS triggering_chat_messages,
    COUNT(DISTINCT COALESCE('mobile:' || actor_mobile_number, 'user:' || CAST(user_id AS TEXT))) AS unique_users,
    COUNT(*) FILTER (WHERE actor_mobile_number IS NULL AND user_id IS NULL) AS unattributed_attempts,
    COUNT(*) FILTER (WHERE operation = 'create' AND rendered_at IS NOT NULL) AS new_cards_created,
    COUNT(*) FILTER (WHERE operation = 'update' AND rendered_at IS NOT NULL) AS successful_updates,
    COUNT(*) FILTER (WHERE rendered_at IS NOT NULL) AS successful_renders,
    COUNT(*) FILTER (WHERE status = 'failed') AS failed_attempts,
    COUNT(*) FILTER (WHERE status IN ('started', 'rendered')) AS unfinished_attempts,
    COUNT(*) FILTER (WHERE send_status = 'accepted') AS wati_accepted,
    COUNT(*) FILTER (WHERE send_status = 'failed') AS wati_send_failures,
    ROUND(CAST(AVG(duration_ms) AS NUMERIC), 2) AS average_duration_ms
"""
PERIOD = "FROM festival_greeting_usage WHERE created_at >= :start_at AND created_at < :end_at"
QUERIES = {
    "overview.csv": f"SELECT {COUNTS} {PERIOD}",
    "daily_festival_templates.csv": f"""
        SELECT CAST(created_at AT TIME ZONE :timezone AS DATE) AS local_date,
               source, festival_id, festival_label, template_id, template_name, template_version,
               {COUNTS}
        {PERIOD}
        GROUP BY local_date, source, festival_id, festival_label, template_id, template_name, template_version
        ORDER BY local_date, source, festival_label, template_name, template_version
    """,
    "user_festival_usage.csv": f"""
        SELECT actor_mobile_number, user_id, user_id_evolve, festival_id, festival_label,
               MIN(created_at) AS first_attempt_at, MAX(created_at) AS last_attempt_at,
               {COUNTS}
        {PERIOD}
        GROUP BY actor_mobile_number, user_id, user_id_evolve, festival_id, festival_label
        ORDER BY actor_mobile_number, user_id, festival_label
    """,
    "attempt_details.csv": """
        SELECT u.*, root.rendered_at AS card_created_at,
               root.last_updated_at AS card_last_updated_at,
               u.created_at AT TIME ZONE :timezone AS attempt_at_local,
               u.rendered_at AT TIME ZONE :timezone AS rendered_at_local,
               root.rendered_at AT TIME ZONE :timezone AS card_created_at_local,
               root.last_updated_at AT TIME ZONE :timezone AS card_last_updated_at_local
        FROM festival_greeting_usage u
        LEFT JOIN festival_greeting_usage root ON root.id = u.card_id
        WHERE u.created_at >= :start_at AND u.created_at < :end_at
        ORDER BY u.created_at, u.id
    """,
}


def date_window(first: date, last: date, timezone_name: str) -> dict:
    if last < first:
        raise ValueError("--to-date must be on or after --from-date")
    try:
        tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        if timezone_name not in {"Asia/Kolkata", "Asia/Calcutta"}:
            raise ValueError("Unknown timezone or missing timezone database") from None
        tz = timezone(timedelta(hours=5, minutes=30))
    return dict(
        start_at=datetime.combine(first, time.min, tz).astimezone(timezone.utc),
        end_at=datetime.combine(last + timedelta(days=1), time.min, tz).astimezone(timezone.utc),
        timezone=timezone_name,
    )


def csv_value(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, (date, datetime)):
        value = value.isoformat()
    # User-supplied text must remain plain text in spreadsheet applications.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


async def export_reports(params: dict, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    try:
        async with engine.connect() as conn:
            # All four reports share one consistent, read-only database snapshot.
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            for filename, query in QUERIES.items():
                count = 0
                async with conn.stream(text(query), params) as rows:
                    with (destination / filename).open("w", encoding="utf-8-sig", newline="") as output:
                        writer = csv.writer(output)
                        writer.writerow(rows.keys())
                        async for row in rows:
                            writer.writerow([csv_value(value) for value in row])
                            count += 1
                print(f"{filename}: {count} rows")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from-date", required=True, type=date.fromisoformat)
    parser.add_argument("--to-date", required=True, type=date.fromisoformat)
    parser.add_argument("--timezone", default="Asia/Kolkata")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        params = date_window(args.from_date, args.to_date, args.timezone)
    except ValueError as exc:
        parser.error(str(exc))
    asyncio.run(export_reports(params, args.output_dir))


if __name__ == "__main__":
    main()
