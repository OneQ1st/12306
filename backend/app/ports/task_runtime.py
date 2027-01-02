"""Application-facing runtime port; lifecycle operations share one task lock."""
from typing import AsyncContextManager, Protocol


REVIEW_MARKER = "订单待人工核对"


class TaskRuntime(Protocol):
    """The caller holds lifecycle_lock across DB work and *_locked calls.

    Implementations must not reacquire the lifecycle lock in *_locked methods.
    Lock acquisition and runtime cancellation remain interruptible.
    """

    def lifecycle_lock(self, task_id: int) -> AsyncContextManager[None]: ...

    async def start_locked(self, task_id: int) -> None: ...

    async def stop_locked(self, task_id: int) -> None: ...
