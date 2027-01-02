"""Task control use cases, independent of HTTP and scheduler implementations."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.task import Task, TaskLog, TaskStatus
from ..ports.task_runtime import REVIEW_MARKER, TaskRuntime


@dataclass
class TaskCommandError(Exception):
    """Stable application error, translated to HTTP only at the API boundary."""

    code: str
    status_code: int
    message: str

    def __str__(self) -> str:
        return self.message


class TaskCommands:
    def __init__(self, db: AsyncSession, runtime: TaskRuntime):
        self.db = db
        self.runtime = runtime

    async def _owned_task(self, task_id: int, user_id: int) -> Task:
        result = await self.db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if task is None:
            raise TaskCommandError("task_not_found", 404, "任务不存在")
        if task.user_id != user_id:
            raise TaskCommandError("task_forbidden", 403, "无权访问该任务")
        return task

    async def start(self, task_id: int, user_id: int) -> str:
        async with self.runtime.lifecycle_lock(task_id):
            task = await self._owned_task(task_id, user_id)
            if task.status == TaskStatus.RUNNING:
                raise TaskCommandError("task_already_running", 400, "任务已在运行中")
            if task.status == TaskStatus.SUCCESS:
                raise TaskCommandError("task_already_completed", 400, "任务已成功完成")
            if REVIEW_MARKER in (task.result_message or ""):
                raise TaskCommandError(
                    "task_needs_review", 409,
                    "订单待人工核对：请先在 12306 检查未完成订单；此任务保持暂停，勿重复提交",
                )
            task.status = TaskStatus.RUNNING
            task.started_at = datetime.utcnow() + timedelta(hours=8)
            task.retry_count = 0
            self.db.add(TaskLog(task_id=task.id, level="info", message="任务已启动"))
            await self.db.commit()
            await self.runtime.start_locked(task_id)
        return "任务已启动"

    async def stop(self, task_id: int, user_id: int) -> str:
        async with self.runtime.lifecycle_lock(task_id):
            task = await self._owned_task(task_id, user_id)
            if task.status != TaskStatus.RUNNING:
                raise TaskCommandError("task_not_running", 400, "任务未在运行中")
            task.status = TaskStatus.PAUSED
            self.db.add(TaskLog(task_id=task.id, level="info", message="任务已暂停"))
            await self.db.commit()
            await self.runtime.stop_locked(task_id)
        return "任务已暂停"

    async def cancel(self, task_id: int, user_id: int) -> str:
        async with self.runtime.lifecycle_lock(task_id):
            task = await self._owned_task(task_id, user_id)
            if task.status == TaskStatus.SUCCESS:
                raise TaskCommandError("task_already_completed", 400, "已成功的任务无法取消")
            task.status = TaskStatus.CANCELLED
            task.finished_at = datetime.utcnow() + timedelta(hours=8)
            self.db.add(TaskLog(task_id=task.id, level="warning", message="任务已取消"))
            await self.db.commit()
            await self.runtime.stop_locked(task_id)
        return "任务已取消"
