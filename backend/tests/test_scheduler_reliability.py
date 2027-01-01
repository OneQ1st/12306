"""Offline reliability regressions. Uses a temporary SQLite DB; network is forbidden.

Run: PYTHONPATH=backend python -m unittest discover -s backend/tests -p test_scheduler_reliability.py -v
"""
import asyncio
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.database import Base
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services.order_service import OrderService, OrderResult, OrderToken, Passenger

module = importlib.import_module("app.tasks.scheduler")


def train():
    return SimpleNamespace(
        train_code="G1", train_date="2027-02-01", from_station="A", to_station="B",
        secret_str="fixture", business_seat="有", first_seat="有", second_seat="有",
        soft_sleeper="--", hard_sleeper="--", hard_seat="--", start_time="08:00",
        arrive_time="09:00",
    )


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Even accidental real requests fail immediately, without touching 12306.
        self.net = patch.object(httpx.AsyncClient, "request", side_effect=AssertionError("offline test"))
        self.net.start()
        self.addCleanup(self.net.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.tmp.name) / 'test.db'}")
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db_patch = patch.object(module, "AsyncSessionLocal", self.factory)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.scheduler = object.__new__(module.TicketScheduler)
        self.scheduler._initialized = True
        self.scheduler._active_tasks = {1: object()}
        self.scheduler._task_locks = {}
        self.scheduler._lifecycle_locks = {}
        self.scheduler._running_tasks = {}
        self.scheduler._notification_config = {}
        self.scheduler.scheduler = Mock()
        self.scheduler.scheduler.add_job = Mock()
        self.query = SimpleNamespace(query=AsyncMock(return_value=([train(), train()], "")), close=AsyncMock())
        self.query_patch = patch.object(module, "QueryService", return_value=self.query)
        self.query_patch.start()
        self.addCleanup(self.query_patch.stop)
        async with self.factory() as db:
            db.add(User(id=1, username="offline", session_data='{"cookies":{}}'))
            db.add(Task(id=1, user_id=1, name="offline", from_station="A", to_station="B",
                        train_date="2027-02-01", seat_types="O,M", passengers=json.dumps([
                            {"passenger_name": "fixture", "passenger_id_no": "fixture-id"}
                        ]), status=TaskStatus.RUNNING, retry_count=0, max_retry_count=10,
                        query_interval=3, auto_submit=True))
            await db.commit()

    async def asyncTearDown(self):
        for handle in list(self.scheduler._running_tasks.values()):
            if handle is not asyncio.current_task() and not handle.done():
                handle.cancel()
                await asyncio.gather(handle, return_exceptions=True)
        await self.engine.dispose()

    async def task(self):
        async with self.factory() as db:
            return await db.get(Task, 1)

    async def set_status(self, status, **values):
        async with self.factory() as db:
            await db.execute(update(Task).where(Task.id == 1).values(status=status, **values))
            await db.commit()

    def order_patches(self, client):
        passenger = Passenger("fixture", "fixture-id")
        patches = [
            patch.object(OrderService, "get_client", AsyncMock(return_value=client)),
            patch.object(OrderService, "query_passengers", AsyncMock(return_value=(True, [passenger], ""))),
            patch.object(OrderService, "init_dc", AsyncMock(return_value=(True, ""))),
            patch.object(OrderService, "check_order_info", AsyncMock(return_value=(True, ""))),
            patch.object(OrderService, "get_queue_count", AsyncMock(return_value=(True, 1, 0, ""))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_same_task_interval_and_immediate_are_serial(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def execute(task_id):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()

        self.scheduler._execute_ticket_task = execute
        self.scheduler._active_tasks.clear()
        await self.scheduler.start_task(1)  # actual immediate-start path
        await entered.wait()
        await asyncio.gather(*(self.scheduler._run_ticket_task(1) for _ in range(10)))
        self.assertEqual(calls, 1)
        self.assertIn(1, self.scheduler._running_tasks)
        release.set()
        await self.scheduler._running_tasks[1]
        self.assertNotIn(1, self.scheduler._running_tasks)

    async def test_public_start_waits_for_old_stop_cleanup(self):
        entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def execute(task_id):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
                raise

        self.scheduler._execute_ticket_task = execute
        run = asyncio.create_task(self.scheduler._run_ticket_task(1))
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(self.scheduler.stop_task(1))
        await asyncio.wait_for(cancelling.wait(), 2)
        with patch.object(self.scheduler, "_start_task", wraps=self.scheduler._start_task) as inner:
            start = asyncio.create_task(self.scheduler.start_task(1))
            try:
                await asyncio.sleep(0)
                inner.assert_not_awaited()
                self.assertFalse(start.done())
                self.assertNotIn(1, self.scheduler._active_tasks)
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(stop, start), 2)
        self.assertTrue(run.cancelled())
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)
        self.scheduler.scheduler.add_job.assert_not_called()

    async def test_api_start_waits_before_read_and_commit_until_old_stop_finishes(self):
        api = importlib.import_module("app.api.tasks")
        entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        old_token = self.scheduler._active_tasks[1]

        async def execute(task_id):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
                raise

        self.scheduler._execute_ticket_task = execute
        old_run = asyncio.create_task(self.scheduler._run_ticket_task(1))
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(self.scheduler.stop_task(1))
        await asyncio.wait_for(cancelling.wait(), 2)
        with patch.object(api, "get_scheduler", return_value=self.scheduler):
            async with self.factory() as db:
                with patch.object(api, "_get_owned_task", wraps=api._get_owned_task) as read:
                    start = asyncio.create_task(api.start_task(1, SimpleNamespace(id=1), db))
                    try:
                        await asyncio.sleep(0)
                        read.assert_not_awaited()
                        self.assertFalse(start.done())
                    finally:
                        release.set()
                        await asyncio.wait_for(asyncio.gather(stop, start), 2)
        self.assertTrue(old_run.cancelled())
        self.assertEqual((await self.task()).status, TaskStatus.RUNNING)
        self.assertIsNot(self.scheduler._active_tasks[1], old_token)
        self.scheduler.scheduler.add_job.assert_called_once()

    async def test_api_stop_and_cancel_wait_before_status_commit(self):
        api = importlib.import_module("app.api.tasks")
        for endpoint, expected in [(api.stop_task, TaskStatus.PAUSED),
                                   (api.cancel_task, TaskStatus.CANCELLED)]:
            with self.subTest(endpoint=endpoint.__name__):
                await self.set_status(TaskStatus.RUNNING)
                self.scheduler._active_tasks[1] = object()
                lock = self.scheduler.lifecycle_lock(1)
                await lock.acquire()
                with patch.object(api, "get_scheduler", return_value=self.scheduler):
                    async with self.factory() as db:
                        with patch.object(api, "_get_owned_task", wraps=api._get_owned_task) as read:
                            control = asyncio.create_task(endpoint(1, SimpleNamespace(id=1), db))
                            try:
                                await asyncio.sleep(0)
                                read.assert_not_awaited()
                                self.assertEqual((await self.task()).status, TaskStatus.RUNNING)
                            finally:
                                lock.release()
                                await asyncio.wait_for(control, 2)
                self.assertEqual((await self.task()).status, expected)
                self.assertNotIn(1, self.scheduler._active_tasks)

    async def test_api_control_keeps_lock_through_scheduler_inner_call(self):
        api = importlib.import_module("app.api.tasks")
        for endpoint, before, after, helper in [
            (api.start_task, TaskStatus.PAUSED, TaskStatus.RUNNING, "_start_task"),
            (api.stop_task, TaskStatus.RUNNING, TaskStatus.PAUSED, "_stop_task"),
            (api.cancel_task, TaskStatus.RUNNING, TaskStatus.CANCELLED, "_stop_task"),
        ]:
            with self.subTest(endpoint=endpoint.__name__):
                await self.set_status(before)

                async def inner(task_id):
                    self.assertTrue(self.scheduler.lifecycle_lock(task_id).locked())
                    self.assertEqual((await self.task()).status, after)

                with patch.object(api, "get_scheduler", return_value=self.scheduler), \
                     patch.object(self.scheduler, helper, AsyncMock(side_effect=inner)) as called:
                    async with self.factory() as db:
                        await asyncio.wait_for(endpoint(1, SimpleNamespace(id=1), db), 2)
                called.assert_awaited_once_with(1)

    async def test_external_stop_cancels_execution_waiting_to_self_stop(self):
        entered, self_stop = asyncio.Event(), asyncio.Event()

        async def execute(task_id):
            entered.set()
            await self_stop.wait()
            await self.scheduler.stop_task(task_id)

        self.scheduler._execute_ticket_task = execute
        run = asyncio.create_task(self.scheduler._run_ticket_task(1))
        await asyncio.wait_for(entered.wait(), 2)
        # Model the API owning the lifecycle boundary while execution requests stop.
        async with self.scheduler.lifecycle_lock(1):
            self_stop.set()
            await asyncio.sleep(0)
            self.assertFalse(run.done())
            await asyncio.wait_for(self.scheduler._stop_task(1), 2)
        self.assertTrue(run.cancelled())
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)

    async def test_lifecycle_locks_are_per_task_and_separate_from_execution(self):
        lock = self.scheduler.lifecycle_lock(1)
        self.assertIs(lock, self.scheduler.lifecycle_lock(1))
        self.assertIsNot(lock, self.scheduler.lifecycle_lock(2))
        async with lock:
            await asyncio.wait_for(self.scheduler.stop_task(2), 2)
        entered = asyncio.Event()

        async def execute(task_id):
            entered.set()
            await self.scheduler.stop_task(task_id)

        self.scheduler._execute_ticket_task = execute
        await asyncio.wait_for(self.scheduler._run_ticket_task(1), 2)
        self.assertTrue(entered.is_set())
        self.assertIsNot(lock, self.scheduler._task_locks[1])
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)

    async def test_start_api_still_rejects_durable_review_marker(self):
        api = importlib.import_module("app.api.tasks")
        await self.set_status(TaskStatus.PAUSED, result_message=module.REVIEW_MARKER)
        self.scheduler._active_tasks.clear()
        with patch.object(api, "get_scheduler", return_value=self.scheduler):
            async with self.factory() as db:
                with self.assertRaises(api.HTTPException) as error:
                    await api.start_task(1, SimpleNamespace(id=1), db)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)
        self.scheduler.scheduler.add_job.assert_not_called()

    async def test_stop_during_passenger_lookup_prevents_first_submission(self):
        entered = asyncio.Event()
        client = SimpleNamespace(post=AsyncMock())
        self.order_patches(client)

        async def passengers():
            entered.set()
            await asyncio.Event().wait()

        with patch.object(OrderService, "query_passengers", AsyncMock(side_effect=passengers)):
            run = asyncio.create_task(self.scheduler._run_ticket_task(1))
            await entered.wait()
            await self.scheduler.stop_task(1)
            self.assertTrue(run.cancelled())
        client.post.assert_not_awaited()
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)

    async def test_stop_after_initial_submission_prevents_confirm(self):
        entered = asyncio.Event()
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": True})))
        self.order_patches(client)

        async def init():
            entered.set()
            await asyncio.Event().wait()

        with patch.object(OrderService, "init_dc", AsyncMock(side_effect=init)):
            run = asyncio.create_task(self.scheduler._run_ticket_task(1))
            await entered.wait()
            await self.scheduler.stop_task(1)
        self.assertTrue(run.cancelled())
        self.assertEqual(client.post.await_count, 1)
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.PAUSED)
        self.assertIn(module.REVIEW_MARKER, task.result_message)

    async def test_submit_timeout_pauses_and_never_tries_next_seat_or_round(self):
        client = SimpleNamespace(post=AsyncMock(side_effect=httpx.ReadTimeout("offline timeout")))
        self.order_patches(client)
        await self.scheduler._run_ticket_task(1)
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.PAUSED)
        self.assertIn(module.REVIEW_MARKER, task.result_message)
        self.assertEqual(client.post.await_count, 1)
        await self.scheduler._run_ticket_task(1)
        self.assertEqual(client.post.await_count, 1)
        self.assertNotIn(1, self.scheduler._active_tasks)

    async def test_restart_and_manual_start_keep_durable_review_hold(self):
        await self.set_status(TaskStatus.RUNNING, result_message=module.REVIEW_MARKER + " interrupted")
        self.scheduler._active_tasks.clear()
        await self.scheduler.resume_tasks()
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)
        self.scheduler.scheduler.add_job.assert_not_called()
        # Current API writes RUNNING before calling scheduler.start_task.
        await self.set_status(TaskStatus.RUNNING)
        await self.scheduler.start_task(1)
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)
        self.scheduler.scheduler.add_job.assert_not_called()

    async def test_stale_success_must_not_overwrite_external_pause(self):
        async def query(task, cookies, db):
            await self.set_status(TaskStatus.PAUSED)
            return True, "fixture-order", "success", {}

        self.scheduler._query_and_order = query
        await self.scheduler._run_ticket_task(1)
        self.assertEqual((await self.task()).status, TaskStatus.PAUSED)
        self.assertIsNone((await self.task()).order_id)

    async def test_db_pause_without_cancellation_blocks_confirmation(self):
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": True})))
        self.order_patches(client)

        async def init(service):
            service._order_token = OrderToken()
            await self.set_status(TaskStatus.PAUSED)
            return True, ""

        with patch.object(OrderService, "init_dc", init):
            await self.scheduler._run_ticket_task(1)
        self.assertEqual(client.post.await_count, 1)
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.PAUSED)
        self.assertIn(module.REVIEW_MARKER, task.result_message)

    async def test_success_clears_review_marker_and_stops(self):
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": True, "data": {"submitStatus": True}})))
        self.order_patches(client)

        async def init(service):
            service._order_token = OrderToken()
            return True, ""

        with patch.object(OrderService, "init_dc", init), patch.object(
            OrderService, "query_order_wait_time", AsyncMock(return_value=OrderResult(
                success=True, order_id="fixture-order", message="出票成功"))
        ):
            await self.scheduler._run_ticket_task(1)
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.SUCCESS)
        self.assertEqual(task.order_id, "fixture-order")
        self.assertNotIn(module.REVIEW_MARKER, task.result_message)
        self.assertNotIn(1, self.scheduler._active_tasks)
        self.assertEqual(client.post.await_count, 2)

    async def test_cancellation_after_confirmation_stays_paused_on_restart(self):
        entered = asyncio.Event()
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": True, "data": {"submitStatus": True}})))
        self.order_patches(client)

        async def init(service):
            service._order_token = OrderToken()
            return True, ""

        async def wait():
            entered.set()
            await asyncio.Event().wait()

        with patch.object(OrderService, "init_dc", init), patch.object(
            OrderService, "query_order_wait_time", AsyncMock(side_effect=wait)
        ):
            run = asyncio.create_task(self.scheduler._run_ticket_task(1))
            await entered.wait()
            await self.scheduler.stop_task(1)
        self.assertTrue(run.cancelled())
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.PAUSED)
        self.assertIn(module.REVIEW_MARKER, task.result_message)
        self.assertEqual(client.post.await_count, 2)
        self.scheduler.scheduler.add_job.reset_mock()
        await self.scheduler.resume_tasks()
        self.scheduler.scheduler.add_job.assert_not_called()

    async def test_confirmation_transport_failure_is_review(self):
        service = OrderService()
        service._order_token = OrderToken()
        client = SimpleNamespace(post=AsyncMock(side_effect=[
            SimpleNamespace(status_code=200, json=lambda: {"status": True}),
            httpx.ConnectError("connection lost"),
        ]))
        self.order_patches(client)
        result = await service.buy_ticket(train(), "fixture", [Passenger("fixture", "fixture-id")])
        self.assertFalse(result.success)
        self.assertTrue(result.needs_review)
        self.assertEqual(client.post.await_count, 2)

    async def test_confirmation_wait_timeout_is_review(self):
        service = OrderService()
        service._order_token = OrderToken()
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": True, "data": {"submitStatus": True}})))
        self.order_patches(client)
        with patch.object(service, "query_order_wait_time", AsyncMock(return_value=OrderResult(message="等待超时"))):
            result = await service.buy_ticket(train(), "fixture", [Passenger("fixture", "fixture-id")])
        self.assertTrue(result.needs_review)

    async def test_explicit_initial_rejection_is_not_unknown(self):
        service = OrderService()
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": False, "messages": ["sold out"]})))
        self.order_patches(client)
        result = await service.buy_ticket(train(), "fixture", [Passenger("fixture", "fixture-id")])
        self.assertFalse(result.success)
        self.assertFalse(result.needs_review)

    async def test_unstructured_submit_response_is_unknown(self):
        service = OrderService()
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: {})))
        self.order_patches(client)
        result = await service.buy_ticket(train(), "fixture", [Passenger("fixture", "fixture-id")])
        self.assertTrue(result.needs_review)

    async def test_cancelled_inflight_submit_keeps_marker_and_cancelled_status(self):
        entered = asyncio.Event()

        async def post(*args, **kwargs):
            # This snapshot must exist on disk before the first mutation is sent.
            self.assertIn(module.REVIEW_MARKER, (await self.task()).result_message)
            entered.set()
            await asyncio.Event().wait()

        client = SimpleNamespace(post=AsyncMock(side_effect=post))
        self.order_patches(client)
        run = asyncio.create_task(self.scheduler._run_ticket_task(1))
        await entered.wait()
        await self.set_status(TaskStatus.CANCELLED)
        await self.scheduler.stop_task(1)
        self.assertTrue(run.cancelled())
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.CANCELLED)
        self.assertIn(module.REVIEW_MARKER, task.result_message)
        self.assertEqual(client.post.await_count, 1)

    async def test_unexpected_exception_after_submit_is_persisted_review(self):
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"status": True})))
        self.order_patches(client)
        with patch.object(OrderService, "init_dc", AsyncMock(side_effect=RuntimeError("fixture failure"))):
            await self.scheduler._run_ticket_task(1)
        task = await self.task()
        self.assertEqual(task.status, TaskStatus.PAUSED)
        self.assertIn(module.REVIEW_MARKER, task.result_message)
        self.assertEqual(client.post.await_count, 1)

    async def test_cancelled_error_propagates(self):
        service = OrderService()
        with patch.object(service, "_buy_ticket", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await service.buy_ticket(train(), "fixture")


if __name__ == "__main__":
    unittest.main()
