"""Fire-and-forget tasks that are neither garbage-collected nor silent.

asyncio keeps only a weak reference to a running task, so a bare
``asyncio.create_task()`` whose result is dropped can disappear mid-flight,
and its exception only surfaces as "Task exception was never retrieved" when
it is collected. ``spawn`` holds a strong reference until the task finishes
and logs the failure right away.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()


def _on_done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Background task %s failed: %s",
            task.get_name(),
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def spawn(coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task:
    """Schedule ``coro`` on the running loop and keep it alive until done.

    Raises RuntimeError (and closes ``coro``) when no loop is running, the
    same as ``asyncio.create_task``.
    """
    try:
        task = asyncio.create_task(coro, name=name)
    except RuntimeError:
        coro.close()
        raise
    _tasks.add(task)
    task.add_done_callback(_on_done)
    return task


def pending_count() -> int:
    return len(_tasks)


async def drain(timeout: float = 5.0) -> None:
    """Shutdown: let outstanding tasks finish for up to ``timeout`` seconds,
    then cancel the rest. Call before the DB pool closes."""
    tasks = [t for t in _tasks if not t.done()]
    if not tasks:
        return
    _, still_running = await asyncio.wait(tasks, timeout=timeout)
    for t in still_running:
        t.cancel()
    if still_running:
        await asyncio.wait(still_running, timeout=1.0)
