"""Festival audit integration tests with an isolated SQLite database.

Run: sintex_venv/Scripts/python.exe -m unittest test_festival_usage -v
No configured database, LLM, WhatsApp or image storage is contacted.
"""
import json
import importlib
import logging
import sys
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, select, text
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.analytics.feature_usage_tracker import bind_feature_usage_context
from app.greetings import usage
# Load only the JSON/image router under test. The routers package eagerly imports
# unrelated upload endpoints, which require the optional multipart parser.
package_name = "app.greetings.routers"
original_package = sys.modules.get(package_name)
if original_package is None:
    isolated_package = types.ModuleType(package_name)
    isolated_package.__path__ = [str(Path(__file__).parent / "app" / "greetings" / "routers")]
    sys.modules[package_name] = isolated_package
try:
    api = importlib.import_module("app.greetings.routers.greetings")
finally:
    if original_package is None:
        sys.modules.pop(package_name, None)
from app.greetings.security import require_service
from app.models import Conversation, Festival, FestivalGreetingUsage, Message, Template, User
from app.tools import greeting_tool as tool
from scripts import report_festival_usage as reporting


class AsyncSessionAdapter:
    """Exercise real ORM writes/constraints without an extra async SQLite driver."""
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.session.close()

    async def get(self, *args, **kwargs):
        return self.session.get(*args, **kwargs)

    async def scalar(self, *args, **kwargs):
        return self.session.scalar(*args, **kwargs)

    async def scalars(self, *args, **kwargs):
        return self.session.scalars(*args, **kwargs)

    async def execute(self, *args, **kwargs):
        return self.session.execute(*args, **kwargs)

    def add(self, row):
        self.session.add(row)

    async def commit(self):
        self.session.commit()


class FestivalUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

        @event.listens_for(self.engine, "connect")
        def foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        # Existing feature tests import the models with an isolated Base.
        # Use the models' own metadata so either test import order works.
        FestivalGreetingUsage.metadata.create_all(self.engine)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        self.factory = lambda: AsyncSessionAdapter(self.sessions())
        self.addCleanup(self.engine.dispose)
        with self.sessions() as db:
            db.add_all([User(id=1, mobile_number="9999900001", user_id_evolve="member-1"),
                        User(id=2, mobile_number="9999900002")])
            db.commit()
            db.add_all([Conversation(id=10, user_id=1), Conversation(id=20, user_id=2), Conversation(id=11, user_id=1)])
            db.commit()
            db.add_all([Message(id=100, user_id=1, conversation_id=10, sender="user", message="Create my Diwali card"),
                        Message(id=101, user_id=1, conversation_id=10, sender="user", message="Change my firm to New Shop"),
                        Message(id=200, user_id=2, conversation_id=20, sender="user", message="Another user's message")])
            db.add_all([Festival(id="diwali", label="Diwali", aliases=[]), Festival(id="holi", label="Holi", aliases=[])])
            db.commit()
            db.add_all([Template(id="a" * 32, name="Diwali Original", festival_id="diwali", version=1,
                                 fields=[{"kind": "variable"}], canvas_width=100, canvas_height=100),
                        Template(id="b" * 32, name="Holi Original", festival_id="holi", version=1,
                                 fields=[{"kind": "variable"}], canvas_width=100, canvas_height=100)])
            db.commit()
        patches = [patch.object(usage, "AsyncSessionLocal", self.factory),
                   patch.object(tool, "AsyncSessionLocal", self.factory),
                   patch.object(tool, "render_template", return_value=b"jpeg") ,
                   patch.object(api, "render_template", return_value=b"jpeg"),
                   patch.object(tool.storage, "stash_card", return_value="c" * 32),
                   patch.object(tool, "send_session_image", AsyncMock(return_value={"ok": True, "status": 200}))]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.bind()

    def bind(self, *, user_id=1, conversation_id=10, message_id=100, message="Create my Diwali card"):
        bind_feature_usage_context(user_id=user_id, conversation_id=conversation_id,
                                   message_id=message_id, mobile_number=f"999990000{user_id}", user_message=message)

    async def invoke(self, **kwargs):
        values = dict(festival="Diwali", enterprise="  My Shop  ", name="ravi kumar", language="english")
        values.update(kwargs)
        return json.loads(await tool.generate_festival_greeting.ainvoke(values))

    def row(self, usage_id):
        with self.sessions() as db:
            return db.get(FestivalGreetingUsage, usage_id)

    async def test_tool_records_exact_message_inputs_actual_template_and_send_acceptance(self):
        result = await self.invoke(number="8888800000")
        row = self.row(result["usage_id"])
        self.assertEqual(result["status"], "success")
        self.assertEqual(row.trigger_message, "Create my Diwali card")
        self.assertEqual((row.user_id, row.conversation_id, row.trigger_message_id), (1, 10, 100))
        self.assertEqual(row.user_id_evolve, "member-1")
        self.assertEqual(row.actor_mobile_number, "919999900001")
        self.assertEqual(row.requested_details["enterprise"], "  My Shop  ")
        self.assertEqual(row.rendered_details, {"name": "Ravi Kumar", "enterprise": "My Shop", "number": "+91 88888 00000"})
        self.assertEqual((row.festival_id, row.template_id, row.template_version), ("diwali", "a" * 32, 1))
        self.assertEqual((row.status, row.send_status), ("completed", "accepted"))
        self.assertEqual(row.send_http_status, 200)
        self.assertIsNotNone(row.rendered_at)
        self.assertGreaterEqual(row.completed_at, row.rendered_at)
        self.assertGreaterEqual(row.rendered_at, row.created_at)
        self.assertIsNone(row.last_updated_at)
        self.assertEqual(row.output_bytes, 4)
        self.assertGreaterEqual(row.duration_ms, 0)

    async def test_omitted_number_uses_request_user_and_not_latest_registered_user(self):
        result = await self.invoke()
        row = self.row(result["usage_id"])
        self.assertEqual(row.rendered_details["number"], "+91 99999 00001")
        tool.send_session_image.assert_awaited_once()
        self.assertEqual(tool.send_session_image.call_args.kwargs["phone"], "9999900001")

    async def test_refinement_preserves_original_snapshot_and_advances_root_update_time(self):
        first = await self.invoke()
        original = self.row(first["usage_id"])
        with self.sessions() as db:
            template = db.get(Template, "a" * 32)
            template.name = "Diwali Revised"
            template.version = 2
            db.commit()
        self.bind(message_id=101, message="Change my firm to New Shop")
        second = await self.invoke(enterprise="New Shop", previous_usage_id=first["usage_id"])
        updated = self.row(second["usage_id"])
        root = self.row(first["usage_id"])
        self.assertEqual(updated.card_id, original.id)
        self.assertEqual(updated.previous_usage_id, original.id)
        self.assertEqual((updated.operation, updated.revision_number), ("update", 2))
        self.assertEqual(updated.trigger_message, "Change my firm to New Shop")
        self.assertEqual(updated.template_version, 2)
        self.assertEqual(root.template_version, 1)
        self.assertEqual(root.template_name, "Diwali Original")
        self.assertEqual(root.rendered_details["enterprise"], "My Shop")
        self.assertEqual(root.created_at, original.created_at)
        self.assertEqual(root.rendered_at, original.rendered_at)
        self.assertEqual(root.last_updated_at, updated.rendered_at)
        latest = await usage.latest_greeting(1, 10)
        self.assertEqual(latest["usage_id"], updated.id)
        third = await self.invoke(previous_usage_id=first["usage_id"])
        self.assertEqual(self.row(third["usage_id"]).revision_number, 3)

    async def test_new_card_same_festival_is_not_mistaken_for_revision(self):
        first = await self.invoke()
        second = await self.invoke()
        one, two = self.row(first["usage_id"]), self.row(second["usage_id"])
        self.assertNotEqual(one.card_id, two.card_id)
        self.assertEqual(two.operation, "create")
        self.assertEqual(two.revision_number, 1)
        self.assertIsNone(one.last_updated_at)

    async def test_failed_revision_does_not_change_successful_card_or_last_updated_time(self):
        first = await self.invoke()
        tool.send_session_image.reset_mock()
        with patch.object(tool, "render_template", side_effect=RuntimeError("broken font")):
            result = await self.invoke(previous_usage_id=first["usage_id"])
        row = self.row(result["usage_id"])
        self.assertEqual((row.status, row.error_code), ("failed", "generation_failed"))
        self.assertIsNone(row.rendered_at)
        self.assertIsNotNone(row.completed_at)
        self.assertIsNone(self.row(first["usage_id"]).last_updated_at)
        tool.send_session_image.assert_not_awaited()
        self.assertEqual((await usage.latest_greeting(1, 10))["usage_id"], first["usage_id"])

    async def test_send_failure_is_separate_from_successful_generation(self):
        tool.send_session_image.return_value = {"ok": False, "status": 400, "message": "Session expired"}
        result = await self.invoke()
        row = self.row(result["usage_id"])
        self.assertEqual((row.status, row.send_status, row.send_error), ("completed", "failed", "Session expired"))
        self.assertIsNotNone(row.rendered_at)
        self.assertFalse(result["wati_delivered"])

    async def test_send_checkpoint_outage_keeps_success_and_retries_recording_at_finish(self):
        with patch.object(usage.GreetingAttempt, "sent", AsyncMock(side_effect=RuntimeError("transient write failure"))):
            result = await self.invoke()
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.row(result["usage_id"]).send_status, "accepted")
        tool.send_session_image.assert_awaited_once()

    async def test_final_write_outage_leaves_durable_pending_row_without_repeating_send(self):
        with patch.object(usage.GreetingAttempt, "finish", AsyncMock(side_effect=RuntimeError("write failed"))):
            result = await self.invoke()
        row = self.row(result["usage_id"])
        self.assertEqual(result["status"], "success")
        self.assertEqual((row.status, row.send_status), ("rendered", "accepted"))
        self.assertIsNone(row.completed_at)
        tool.send_session_image.assert_awaited_once()

    async def test_unknown_cross_user_cross_conversation_and_cross_festival_revisions_are_rejected(self):
        first = await self.invoke()
        scenarios = [dict(previous_usage_id="f" * 32),
                     dict(previous_usage_id=first["usage_id"], festival="Holi")]
        for kwargs in scenarios:
            with self.subTest(kwargs=kwargs):
                result = await self.invoke(**kwargs)
                self.assertEqual(result["code"], "invalid_revision")
                self.assertIsNone(self.row(result["usage_id"]).rendered_at)
        self.bind(user_id=2, conversation_id=20, message_id=200)
        result = await self.invoke(previous_usage_id=first["usage_id"])
        self.assertEqual(result["code"], "invalid_revision")
        self.bind(conversation_id=11, message_id=None)
        result = await self.invoke(previous_usage_id=first["usage_id"])
        self.assertEqual(result["code"], "invalid_revision")

    async def test_validation_failure_and_tracking_outage_never_render_or_send(self):
        result = await self.invoke(enterprise="")
        row = self.row(result["usage_id"])
        self.assertEqual(row.error_code, "missing_firm_name")
        self.assertEqual(row.status, "failed")
        tool.render_template.assert_not_called()
        tool.send_session_image.assert_not_awaited()
        with patch.object(tool, "start_attempt", AsyncMock(side_effect=RuntimeError("DB unavailable"))):
            result = await self.invoke()
        self.assertEqual(result["code"], "usage_tracking_unavailable")
        tool.render_template.assert_not_called()
        tool.send_session_image.assert_not_awaited()

    async def test_fallback_records_actual_festival_and_template(self):
        with self.sessions() as db:
            db.get(Template, "a" * 32).is_active = False
            db.commit()
        result = await self.invoke()
        row = self.row(result["usage_id"])
        self.assertEqual(row.requested_festival, "Diwali")
        self.assertEqual((row.festival_id, row.festival_label, row.template_name), ("holi", "Holi", "Holi Original"))
        self.assertEqual(result["festival"], "Holi")

    def api_client(self):
        app = FastAPI()
        app.include_router(api.router)

        async def db_override():
            async with self.factory() as session:
                yield session

        app.dependency_overrides[api.get_db] = db_override
        app.dependency_overrides[require_service] = lambda: None
        return TestClient(app)

    def test_api_json_image_refinements_and_unknown_identity(self):
        with self.api_client() as client:
            data = dict(festival="Diwali", name="ravi", enterprise="My Shop", number="8888800000")
            first = client.post("/api/greetings/render", json=data)
            self.assertEqual(first.status_code, 200, first.text)
            original = self.row(first.json()["usage_id"])
            self.assertIsNone(original.user_id)
            self.assertIsNone(original.actor_mobile_number)
            self.assertIsNone(original.trigger_message)
            self.assertEqual(original.source, "greetings_api")
            self.assertEqual(original.send_status, "not_attempted")
            identified = dict(**data, trigger_message_id=100, trigger_message="Must not replace DB message")
            second = client.post("/api/greetings/render", json=identified)
            self.assertEqual(second.status_code, 200, second.text)
            parent = self.row(second.json()["usage_id"])
            self.assertEqual(parent.trigger_message, "Create my Diwali card")
            self.assertEqual(parent.user_id, 1)
            image = client.post("/api/greetings/render?response=image", json=dict(**identified, previous_usage_id=parent.id))
            self.assertEqual(image.status_code, 200, image.text)
            self.assertEqual(image.content, b"jpeg")
            revised = self.row(image.headers["X-Greeting-Usage-Id"])
            self.assertEqual(revised.previous_usage_id, parent.id)
            self.assertEqual(self.row(parent.id).last_updated_at, revised.rendered_at)
            invalid = client.post("/api/greetings/render", json=dict(**data, trigger_message_id=999))
            self.assertEqual(invalid.status_code, 422)
            invalid_parent = client.post("/api/greetings/render", json=dict(**data, previous_usage_id=parent.id))
            self.assertEqual(invalid_parent.status_code, 422)

    def test_api_external_actor_attribution_does_not_use_printed_phone(self):
        with self.api_client() as client:
            data = dict(festival="Diwali", name="ravi", number="8888800000", enterprise="Shop",
                        actor_mobile_number="+91 99999 00001", trigger_message="मेरा कार्ड बनाओ")
            first = client.post("/api/greetings/render", json=data)
            row = self.row(first.json()["usage_id"])
            self.assertEqual(row.actor_mobile_number, "919999900001")
            self.assertEqual(row.trigger_message, "मेरा कार्ड बनाओ")
            second = client.post("/api/greetings/render", json=dict(**data, previous_usage_id=row.id))
            self.assertEqual(second.status_code, 200, second.text)

    def test_report_dates_use_inclusive_ist_days_and_csv_preserves_text(self):
        params = reporting.date_window(date(2026, 11, 24), date(2026, 11, 30), "Asia/Kolkata")
        self.assertEqual(params["start_at"], datetime(2026, 11, 23, 18, 30, tzinfo=timezone.utc))
        self.assertEqual(params["end_at"], datetime(2026, 11, 30, 18, 30, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            reporting.date_window(date(2026, 11, 30), date(2026, 11, 24), "Asia/Kolkata")
        self.assertEqual(reporting.csv_value("=SUM(A1:A2)"), "'=SUM(A1:A2)")
        self.assertEqual(reporting.csv_value("सिंटेक्स"), "सिंटेक्स")
        self.assertEqual(reporting.csv_value(None), "")

    async def test_report_sql_counts_users_cards_updates_failures_and_unknown_actors(self):
        first = await self.invoke()
        await self.invoke(previous_usage_id=first["usage_id"])
        await self.invoke(enterprise="")
        self.bind(user_id=2, conversation_id=20, message_id=200)
        tool.send_session_image.return_value = {"ok": False, "status": 400, "message": "Expired"}
        await self.invoke()
        with self.api_client() as client:
            result = client.post("/api/greetings/render", json={"festival": "Diwali", "name": "API User"})
            self.assertEqual(result.status_code, 200, result.text)
        day = self.row(first["usage_id"]).created_at.date()
        params = reporting.date_window(day - timedelta(days=1), day + timedelta(days=1), "Asia/Kolkata")
        with self.engine.connect() as conn:
            overview = conn.execute(text(reporting.QUERIES["overview.csv"]), params).mappings().one()
            per_user = conn.execute(text(reporting.QUERIES["user_festival_usage.csv"]), params).mappings().all()
        self.assertEqual(overview["total_attempts"], 5)
        self.assertEqual(overview["unique_users"], 2)
        self.assertEqual(overview["unattributed_attempts"], 1)
        self.assertEqual(overview["new_cards_created"], 3)
        self.assertEqual(overview["successful_updates"], 1)
        self.assertEqual(overview["successful_renders"], 4)
        self.assertEqual(overview["failed_attempts"], 1)
        self.assertEqual(overview["wati_accepted"], 2)
        self.assertEqual(overview["wati_send_failures"], 1)
        self.assertEqual(overview["unfinished_attempts"], 0)
        self.assertEqual(sum(row["total_attempts"] for row in per_user), 5)

    async def test_migration_creates_model_schema_and_is_safe_after_startup_create_all(self):
        # Load by path: the local migration directory is not the Alembic package.
        path = Path(__file__).parent / "alembic/versions/f3a4b5c6d7e8_add_festival_greeting_usage.py"
        spec = importlib.util.spec_from_file_location("festival_usage_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        FestivalGreetingUsage.__table__.drop(self.engine)
        with self.engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        table = FestivalGreetingUsage.__table__
        schema = inspect(self.engine)
        self.assertEqual({column["name"] for column in schema.get_columns(table.name)}, set(table.columns.keys()))
        self.assertEqual({index["name"] for index in schema.get_indexes(table.name)}, {index.name for index in table.indexes})
        first = await self.invoke()
        self.assertEqual(first["status"], "success")
        with self.engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            migration.upgrade()
        self.assertEqual(self.row(first["usage_id"]).status, "completed")


if __name__ == "__main__":
    unittest.main()
