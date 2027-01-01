"""Offline regressions for DB-backed login checks and task list serialization.

Run from the repository root:
    .venv/bin/python -m unittest discover -s tests -p test_session_and_updates.py -v

All session values are synthetic. HTTP uses MockTransport; task writes use an
in-memory SQLite database, never the application's configured database.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.app.api import auth, tasks
from backend.app.core.database import Base
from backend.app.models.task import Task, TaskStatus
from backend.app.models.user import User
from backend.app.schemas.task import TaskUpdate
from backend.app.services.login_service import LoginService


class LoginStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.enterContext(patch.object(LoginService, "_session_dir", Path(self.directory.name)))
        self.enterContext(patch.object(LoginService, "_sessions", {}))
        self.user = User(
            id=17, username="fixture-user", railway_username="fixture-railway",
            is_logged_in=True, is_active=True,
            session_data=json.dumps({
                "cookies": {"fixture_cookie": "db-only-value"},
                "username": "fixture-railway", "is_logged_in": True,
                "login_time": "2026-01-01T09:00:00",
            }),
        )
        self.db = AsyncMock(spec=AsyncSession)
        self.requests = []
        self.payload = {"status": True, "data": {"fixture": True}}
        self.status_code = 200
        self.failure = None
        self.raw_body = None

        async def respond(request):
            self.requests.append(request)
            if self.failure is not None:
                raise self.failure
            if self.raw_body is not None:
                return httpx.Response(self.status_code, content=self.raw_body)
            return httpx.Response(self.status_code, json=self.payload)

        self.transport = httpx.MockTransport(respond)
        self.client = httpx.AsyncClient(transport=self.transport)
        self.addAsyncCleanup(self.client.aclose)

        async def get_fixture_client(service):
            if self.client.is_closed:
                self.client = httpx.AsyncClient(transport=self.transport)
                self.addAsyncCleanup(self.client.aclose)
            service._client = self.client
            self.client.cookies.update(service.session.cookies)
            return self.client

        self.enterContext(patch.object(LoginService, "get_client", get_fixture_client))

    async def check(self):
        return await auth.check_login_status(self.user.id, self.user, self.db)

    async def test_db_session_works_without_user_session_file(self):
        result = await self.check()
        self.assertTrue(result.success)
        self.assertTrue(result.data.is_logged_in)
        self.assertEqual(result.data.railway_username, "fixture-railway")
        self.assertEqual(len(self.requests), 1)
        self.assertIn("fixture_cookie=db-only-value", self.requests[0].headers["cookie"])
        self.assertEqual(self.requests[0].url.path, "/otn/index/initMy12306Api")
        self.assertFalse(list(Path(self.directory.name).iterdir()))
        self.assertTrue(self.client.is_closed)
        self.db.commit.assert_not_awaited()

    async def test_stale_file_cannot_override_database_session(self):
        session_file = Path(self.directory.name) / f"session_{self.user.id}.json"
        session_file.write_text(json.dumps({
            "cookies": {"stale_cookie": "file-value"},
            "username": "wrong-file-user", "is_logged_in": False,
        }), encoding="utf-8")
        result = await self.check()
        self.assertTrue(result.data.is_logged_in)
        cookie = self.requests[0].headers["cookie"]
        self.assertIn("fixture_cookie=db-only-value", cookie)
        self.assertNotIn("stale_cookie", cookie)
        self.assertEqual(result.data.railway_username, "fixture-railway")

    async def test_legacy_cookie_dictionary_is_supported(self):
        self.user.session_data = json.dumps({"fixture_cookie": "legacy-value"})
        result = await self.check()
        self.assertTrue(result.success)
        self.assertTrue(result.data.is_logged_in)
        self.assertIn("fixture_cookie=legacy-value", self.requests[0].headers["cookie"])

    async def test_confirmed_invalid_session_updates_flag(self):
        self.payload = {"status": False, "data": {}}
        result = await self.check()
        self.assertTrue(result.success)
        self.assertFalse(result.data.is_logged_in)
        self.assertFalse(self.user.is_logged_in)
        self.db.commit.assert_awaited_once()
        self.assertTrue(self.client.is_closed)

    async def test_empty_authenticated_data_is_invalid(self):
        self.payload = {"status": True, "data": {}}
        result = await self.check()
        self.assertTrue(result.success)
        self.assertFalse(result.data.is_logged_in)
        self.db.commit.assert_awaited_once()

    async def test_valid_db_session_repairs_stale_database_flag(self):
        self.user.is_logged_in = False
        result = await self.check()
        self.assertTrue(result.data.is_logged_in)
        self.assertTrue(self.user.is_logged_in)
        self.db.commit.assert_awaited_once()

    async def test_missing_db_session_does_not_fall_back_to_file(self):
        self.user.session_data = None
        session_file = Path(self.directory.name) / f"session_{self.user.id}.json"
        session_file.write_text(json.dumps({"is_logged_in": True}), encoding="utf-8")
        result = await self.check()
        self.assertTrue(result.success)
        self.assertFalse(result.data.is_logged_in)
        self.assertEqual(self.requests, [])
        self.db.commit.assert_awaited_once()

    async def test_local_logged_out_session_does_not_make_request(self):
        self.user.session_data = json.dumps({"cookies": {}, "is_logged_in": False})
        result = await self.check()
        self.assertTrue(result.success)
        self.assertFalse(result.data.is_logged_in)
        self.assertEqual(self.requests, [])

    async def test_network_failures_preserve_last_known_state(self):
        for failure in (httpx.ReadTimeout("fixture timeout"),
                        httpx.ConnectError("fixture connection failure")):
            with self.subTest(failure=type(failure).__name__):
                self.failure = failure
                result = await self.check()
                self.assertFalse(result.success)
                self.assertTrue(result.data.is_logged_in)
                self.assertTrue(self.user.is_logged_in)
                self.db.commit.assert_not_awaited()
                self.assertTrue(self.client.is_closed)

    async def test_http_errors_do_not_mean_session_expiration(self):
        self.status_code = 503
        self.payload = {"status": False}
        result = await self.check()
        self.assertFalse(result.success)
        self.assertTrue(self.user.is_logged_in)
        self.db.commit.assert_not_awaited()
        self.assertTrue(self.client.is_closed)

    async def test_non_json_response_preserves_last_known_state(self):
        self.raw_body = b"<html>fixture upstream error</html>"
        result = await self.check()
        self.assertFalse(result.success)
        self.assertTrue(result.data.is_logged_in)
        self.db.commit.assert_not_awaited()

    async def test_unrecognized_response_preserves_last_known_state(self):
        for payload in ({}, [], {"status": True}, {"status": "false"}):
            with self.subTest(payload=payload):
                self.payload = payload
                result = await self.check()
                self.assertFalse(result.success)
                self.assertTrue(result.data.is_logged_in)
                self.db.commit.assert_not_awaited()

    async def test_malformed_stored_session_does_not_clear_login(self):
        for stored in ("not-json", "[]", '{"cookies": []}',
                       '{"cookies": {}, "login_time": "invalid-date"}'):
            with self.subTest(stored=stored):
                self.user.session_data = stored
                result = await self.check()
                self.assertFalse(result.success)
                self.assertTrue(self.user.is_logged_in)
                self.assertEqual(self.requests, [])
                self.db.commit.assert_not_awaited()

    async def test_other_users_status_is_forbidden(self):
        with self.assertRaises(HTTPException) as caught:
            await auth.check_login_status(999, self.user, self.db)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(self.requests, [])


class TaskUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.db.close)
        self.user = User(username="task-fixture", is_active=True, is_logged_in=True)
        self.db.add(self.user)
        await self.db.flush()
        self.task = Task(
            user_id=self.user.id, name="Fixture task", from_station="AAA",
            to_station="BBB", train_date="2026-01-01", train_codes="G1,G2",
            train_types="G,D", seat_types="O,M", passengers="[]",
            status=TaskStatus.PENDING,
        )
        self.db.add(self.task)
        await self.db.commit()
        await self.db.refresh(self.task)

    async def update(self, **values):
        result = await tasks.update_task(
            self.task.id, TaskUpdate(**values), self.user, self.db,
        )
        # Expunge and reload to check persisted SQL values, not only Python attributes.
        self.db.expunge_all()
        persisted = (await self.db.execute(
            select(Task).where(Task.id == result.data.id)
        )).scalar_one()
        return result, persisted

    async def test_empty_arrays_are_serialized_before_sql_binding(self):
        result, persisted = await self.update(train_codes=[], train_types=[], seat_types=[])
        self.assertTrue(result.success)
        self.assertIsNone(persisted.train_codes)
        self.assertIsNone(persisted.train_types)
        self.assertEqual(persisted.seat_types, "")
        self.assertEqual(result.data.seat_types, "")

    async def test_nonempty_arrays_keep_order(self):
        result, persisted = await self.update(
            train_codes=["D3", "G1"], train_types=["D", "G"], seat_types=["M", "O"],
        )
        self.assertTrue(result.success)
        self.assertEqual(persisted.train_codes, "D3,G1")
        self.assertEqual(persisted.train_types, "D,G")
        self.assertEqual(persisted.seat_types, "M,O")

    async def test_omitted_arrays_are_not_changed(self):
        _, persisted = await self.update(name="Renamed fixture")
        self.assertEqual(persisted.train_codes, "G1,G2")
        self.assertEqual(persisted.train_types, "G,D")
        self.assertEqual(persisted.seat_types, "O,M")

    async def test_nullable_filters_accept_null(self):
        _, persisted = await self.update(train_codes=None, train_types=None)
        self.assertIsNone(persisted.train_codes)
        self.assertIsNone(persisted.train_types)
        self.assertEqual(persisted.seat_types, "O,M")

    async def test_null_seat_types_is_rejected_without_mutation(self):
        with self.assertRaises(HTTPException) as caught:
            await self.update(seat_types=None, name="Must not be applied")
        self.assertEqual(caught.exception.status_code, 400)
        await self.db.refresh(self.task)
        self.assertEqual(self.task.seat_types, "O,M")
        self.assertEqual(self.task.name, "Fixture task")

    async def test_running_task_still_cannot_be_modified(self):
        self.task.status = TaskStatus.RUNNING
        await self.db.commit()
        with self.assertRaises(HTTPException) as caught:
            await self.update(train_codes=[], train_types=[], seat_types=[])
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(self.task.train_codes, "G1,G2")

    async def test_other_users_task_is_forbidden(self):
        other = User(id=self.user.id + 1, username="other-fixture")
        with self.assertRaises(HTTPException) as caught:
            await tasks.update_task(self.task.id, TaskUpdate(train_codes=[]), other, self.db)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(self.task.train_codes, "G1,G2")


if __name__ == "__main__":
    unittest.main()
