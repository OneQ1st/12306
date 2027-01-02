"""Offline task-command boundaries; no configured DB, scheduler jobs or HTTP.

Run: .venv/bin/python -m unittest discover -s tests -p test_task_commands.py -v
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api import tasks as api
from backend.app.application.task_commands import TaskCommandError, TaskCommands
from backend.app.models.task import Task, TaskStatus
from backend.app.ports.task_runtime import REVIEW_MARKER
from backend.app.tasks.scheduler import SchedulerTaskRuntime


class OfflineRuntime:
    def __init__(self):
        self.locks = {}
        self.start_locked = AsyncMock(side_effect=self._check_locked)
        self.stop_locked = AsyncMock(side_effect=self._check_locked)

    def lifecycle_lock(self, task_id):
        return self.locks.setdefault(task_id, asyncio.Lock())

    async def _check_locked(self, task_id):
        assert self.lifecycle_lock(task_id).locked()


class TaskCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(
            httpx.AsyncClient, "request", side_effect=AssertionError("offline test"),
        ))
        self.task = Task(id=9, user_id=7, status=TaskStatus.PENDING,
                         retry_count=8, result_message=None)
        self.runtime = OfflineRuntime()
        self.db = AsyncMock(spec=AsyncSession)
        self.db.add = Mock()
        self.result = Mock()
        self.result.scalar_one_or_none.return_value = self.task

        async def read(*args, **kwargs):
            self.assertTrue(self.runtime.lifecycle_lock(9).locked())
            return self.result

        async def commit():
            self.assertTrue(self.runtime.lifecycle_lock(9).locked())

        self.db.execute.side_effect = read
        self.db.commit.side_effect = commit
        self.commands = TaskCommands(self.db, self.runtime)

    def assert_no_write(self):
        self.db.add.assert_not_called()
        self.db.commit.assert_not_awaited()
        self.runtime.start_locked.assert_not_awaited()
        self.runtime.stop_locked.assert_not_awaited()
        self.assertFalse(self.runtime.lifecycle_lock(9).locked())

    async def error(self, command, code, status, message, user_id=7):
        with self.assertRaises(TaskCommandError) as raised:
            await getattr(self.commands, command)(9, user_id)
        exc = raised.exception
        self.assertEqual((exc.code, exc.status_code, str(exc)), (code, status, message))
        self.assert_no_write()

    async def test_missing_tasks_for_every_command(self):
        self.result.scalar_one_or_none.return_value = None
        for command in ("start", "stop", "cancel"):
            with self.subTest(command=command):
                await self.error(command, "task_not_found", 404, "任务不存在")

    async def test_ownership_checked_before_state_for_every_command(self):
        self.task.status = TaskStatus.SUCCESS
        for command in ("start", "stop", "cancel"):
            with self.subTest(command=command):
                await self.error(command, "task_forbidden", 403, "无权访问该任务", user_id=8)

    async def test_start_already_running(self):
        self.task.status = TaskStatus.RUNNING
        self.task.result_message = REVIEW_MARKER
        await self.error("start", "task_already_running", 400, "任务已在运行中")

    async def test_start_success(self):
        self.task.status = TaskStatus.SUCCESS
        await self.error("start", "task_already_completed", 400, "任务已成功完成")

    async def test_start_review_marker_in_message(self):
        self.task.status = TaskStatus.PAUSED
        self.task.result_message = "prefix " + REVIEW_MARKER + " suffix"
        await self.error(
            "start", "task_needs_review", 409,
            "订单待人工核对：请先在 12306 检查未完成订单；此任务保持暂停，勿重复提交",
        )
        self.assertEqual(self.task.status, TaskStatus.PAUSED)

    async def test_stop_requires_running(self):
        for status in TaskStatus:
            if status == TaskStatus.RUNNING:
                continue
            with self.subTest(status=status):
                self.task.status = status
                await self.error("stop", "task_not_running", 400, "任务未在运行中")

    async def test_cancel_success_rejected(self):
        self.task.status = TaskStatus.SUCCESS
        await self.error("cancel", "task_already_completed", 400, "已成功的任务无法取消")

    async def assert_transition(self, command, expected_status, message, level, runtime_method):
        committed = []

        async def commit():
            self.assertTrue(self.runtime.lifecycle_lock(9).locked())
            committed.append(self.task.status)

        async def invoke(task_id):
            self.assertTrue(self.runtime.lifecycle_lock(task_id).locked())
            self.assertEqual(committed, [expected_status])

        self.db.commit.side_effect = commit
        getattr(self.runtime, runtime_method).side_effect = invoke
        result = await getattr(self.commands, command)(9, 7)
        self.assertEqual(result, message)
        self.assertEqual(self.task.status, expected_status)
        self.db.commit.assert_awaited_once()
        self.db.add.assert_called_once()
        log = self.db.add.call_args.args[0]
        self.assertEqual((log.task_id, log.level, log.message), (9, level, message))
        getattr(self.runtime, runtime_method).assert_awaited_once_with(9)
        self.assertFalse(self.runtime.lifecycle_lock(9).locked())

    async def test_start_commits_state_and_log_before_runtime_under_lock(self):
        await self.assert_transition("start", TaskStatus.RUNNING, "任务已启动", "info", "start_locked")
        self.assertIsNotNone(self.task.started_at)
        self.assertEqual(self.task.retry_count, 0)
        self.runtime.stop_locked.assert_not_awaited()

    async def test_stop_commits_state_and_log_before_runtime_under_lock(self):
        self.task.status = TaskStatus.RUNNING
        self.task.result_message = REVIEW_MARKER
        await self.assert_transition("stop", TaskStatus.PAUSED, "任务已暂停", "info", "stop_locked")
        self.assertEqual(self.task.result_message, REVIEW_MARKER)
        self.assertIsNone(self.task.finished_at)
        self.runtime.start_locked.assert_not_awaited()

    async def test_cancel_commits_state_and_log_before_runtime_under_lock(self):
        self.task.status = TaskStatus.RUNNING
        self.task.result_message = REVIEW_MARKER
        await self.assert_transition("cancel", TaskStatus.CANCELLED, "任务已取消", "warning", "stop_locked")
        self.assertIsNotNone(self.task.finished_at)
        self.assertEqual(self.task.result_message, REVIEW_MARKER)
        self.runtime.start_locked.assert_not_awaited()

    async def test_cancel_nonrunning_and_repeated_cancel_still_stop_runtime(self):
        for status in TaskStatus:
            if status == TaskStatus.SUCCESS:
                continue
            with self.subTest(status=status):
                self.task.status = status
                await self.commands.cancel(9, 7)
                self.assertEqual(self.task.status, TaskStatus.CANCELLED)
        self.assertEqual(self.runtime.stop_locked.await_count, len(TaskStatus) - 1)

    async def test_every_command_waits_before_reading_and_is_interruptible(self):
        lock = self.runtime.lifecycle_lock(9)
        async with lock:
            for command in ("start", "stop", "cancel"):
                with self.subTest(command=command):
                    handle = asyncio.create_task(getattr(self.commands, command)(9, 7))
                    await asyncio.sleep(0)
                    self.db.execute.assert_not_awaited()
                    self.db.commit.assert_not_awaited()
                    handle.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await handle
        self.assert_no_write()

    async def test_commit_failure_does_not_invoke_runtime(self):
        self.db.commit.side_effect = RuntimeError("offline commit failure")
        with self.assertRaisesRegex(RuntimeError, "offline commit failure"):
            await self.commands.start(9, 7)
        self.runtime.start_locked.assert_not_awaited()
        self.assertFalse(self.runtime.lifecycle_lock(9).locked())

    async def test_runtime_failure_preserves_prior_commit_and_releases_lock(self):
        self.runtime.start_locked.side_effect = RuntimeError("offline runtime failure")
        with self.assertRaisesRegex(RuntimeError, "offline runtime failure"):
            await self.commands.start(9, 7)
        self.db.commit.assert_awaited_once()
        self.assertEqual(self.task.status, TaskStatus.RUNNING)
        self.assertFalse(self.runtime.lifecycle_lock(9).locked())

    async def test_runtime_cancellation_propagates_without_state_rewrite(self):
        self.runtime.stop_locked.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.commands.cancel(9, 7)
        self.db.commit.assert_awaited_once()
        self.assertEqual(self.task.status, TaskStatus.CANCELLED)
        self.assertFalse(self.runtime.lifecycle_lock(9).locked())

    async def test_adapter_delegates_without_reacquiring_lock(self):
        scheduler = SimpleNamespace(
            lifecycle_lock=self.runtime.lifecycle_lock,
            _start_task=AsyncMock(), _stop_task=AsyncMock(),
        )
        adapter = SchedulerTaskRuntime(scheduler)
        self.assertIs(adapter.lifecycle_lock(9), self.runtime.lifecycle_lock(9))
        async with adapter.lifecycle_lock(9):
            await asyncio.wait_for(adapter.start_locked(9), 1)
            await asyncio.wait_for(adapter.stop_locked(9), 1)
        scheduler._start_task.assert_awaited_once_with(9)
        scheduler._stop_task.assert_awaited_once_with(9)

    async def test_api_maps_application_error_without_changing_message(self):
        with patch.object(api, "_get_task_commands", return_value=self.commands):
            self.task.result_message = REVIEW_MARKER
            with self.assertRaises(HTTPException) as raised:
                await api.start_task(9, SimpleNamespace(id=7), self.db)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            raised.exception.detail,
            "订单待人工核对：请先在 12306 检查未完成订单；此任务保持暂停，勿重复提交",
        )
        self.assert_no_write()

    async def test_api_success_uses_injected_commands(self):
        commands = SimpleNamespace(start=AsyncMock(return_value="任务已启动"),
                                   stop=AsyncMock(return_value="任务已暂停"),
                                   cancel=AsyncMock(return_value="任务已取消"))
        with patch.object(api, "_get_task_commands", return_value=commands):
            for endpoint, method in ((api.start_task, "start"), (api.stop_task, "stop"),
                                     (api.cancel_task, "cancel")):
                with self.subTest(method=method):
                    response = await endpoint(9, SimpleNamespace(id=7), self.db)
                    self.assertTrue(response.success)
                    self.assertEqual(response.message, getattr(commands, method).return_value)
                    getattr(commands, method).assert_awaited_once_with(9, 7)


if __name__ == "__main__":
    unittest.main()
