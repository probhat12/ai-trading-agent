"""Shared bounded shutdown helpers for background scheduler tasks.

The schedulers in this application run inside ``asyncio`` tasks. Stopping them
only sets an event, so an in-flight market scan can keep a task alive longer
than systemd allows. These helpers perform a bounded graceful wait followed by a
bounded cancellation wait, without waiting indefinitely.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS = float(
    os.getenv("SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS", "8")
)
DEFAULT_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS = float(
    os.getenv("SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS", "3")
)

DEFAULT_GRACEFUL_TIMEOUT_SECONDS = DEFAULT_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS
DEFAULT_CANCEL_TIMEOUT_SECONDS = DEFAULT_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS


def _as_float(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if result < 0:
        return default
    return result


def _resolve_task_and_scheduler(
    first: Any = None,
    second: Any = None,
    *,
    task: Any = None,
    scheduler: Any = None,
    stop: Optional[Callable[[], Awaitable[Any]]] = None,
) -> tuple[Optional[asyncio.Task], Any, Optional[Callable[[], Awaitable[Any]]]]:
    resolved_task = task
    resolved_scheduler = scheduler
    resolved_stop = stop

    for candidate in (first, second):
        if candidate is None:
            continue
        if isinstance(candidate, asyncio.Task):
            if resolved_task is None:
                resolved_task = candidate
            continue
        if hasattr(candidate, "stop") and callable(getattr(candidate, "stop")):
            if resolved_scheduler is None:
                resolved_scheduler = candidate
            continue
        if callable(candidate) and resolved_stop is None:
            resolved_stop = candidate

    if resolved_scheduler is not None and resolved_stop is None:
        candidate_stop = getattr(resolved_scheduler, "stop", None)
        if callable(candidate_stop):
            resolved_stop = candidate_stop

    return resolved_task, resolved_scheduler, resolved_stop


def _coerce_timeouts(kwargs: dict[str, Any], graceful_default: float,
                     cancel_default: float) -> tuple[float, float]:
    graceful_keys = (
        "graceful_timeout", "graceful_timeout_seconds", "graceful_wait",
        "graceful_shutdown_timeout", "grace_period", "graceful_grace_period",
        "timeout", "stop_timeout", "shutdown_timeout",
        "graceful_shutdown_seconds",
    )
    cancel_keys = (
        "cancel_timeout", "cancel_timeout_seconds", "cancel_wait",
        "cancel_shutdown_timeout", "cancellation_timeout",
        "cancel_grace_period", "cancel_shutdown_seconds",
    )

    graceful = None
    for key in graceful_keys:
        if key in kwargs and kwargs[key] is not None:
            graceful = kwargs[key]
            break
    cancel = None
    for key in cancel_keys:
        if key in kwargs and kwargs[key] is not None:
            cancel = kwargs[key]
            break

    if graceful is None and "timeout_seconds" in kwargs:
        graceful = kwargs["timeout_seconds"]

    graceful_value = _as_float(graceful, graceful_default)
    cancel_value = _as_float(cancel, cancel_default)
    return graceful_value, cancel_value


async def _await_with_timeout(task: asyncio.Task, timeout: float) -> bool:
    """Wait for a task for at most ``timeout`` seconds. Return True if done."""
    if task.done():
        return True
    try:
        done, pending = await asyncio.wait({task}, timeout=timeout)
    except Exception:
        return task.done()
    return bool(done)


async def shutdown_scheduler_task(
    first: Any = None,
    second: Any = None,
    *,
    task: Any = None,
    scheduler: Any = None,
    stop: Optional[Callable[[], Awaitable[Any]]] = None,
    graceful_timeout: Optional[float] = None,
    cancel_timeout: Optional[float] = None,
    graceful_shutdown_timeout: Optional[float] = None,
    cancel_shutdown_timeout: Optional[float] = None,
    graceful_timeout_seconds: Optional[float] = None,
    cancel_timeout_seconds: Optional[float] = None,
    graceful_wait: Optional[float] = None,
    cancel_wait: Optional[float] = None,
    grace_period: Optional[float] = None,
    cancel_grace_period: Optional[float] = None,
    timeout: Optional[float] = None,
    stop_timeout: Optional[float] = None,
    shutdown_timeout: Optional[float] = None,
    graceful_shutdown_seconds: Optional[float] = None,
    cancel_shutdown_seconds: Optional[float] = None,
    graceful_grace_period: Optional[float] = None,
    cancellation_timeout: Optional[float] = None,
    timeout_seconds: Optional[float] = None,
    **extra: Any,
) -> Optional[asyncio.Task]:
    """Stop a scheduler and wait for its task with bounded graceful/cancel waits."""
    resolved_task, resolved_scheduler, resolved_stop = _resolve_task_and_scheduler(
        first, second, task=task, scheduler=scheduler, stop=stop)

    merged = {
        "graceful_timeout": graceful_timeout,
        "graceful_timeout_seconds": graceful_timeout_seconds,
        "graceful_wait": graceful_wait,
        "graceful_shutdown_timeout": graceful_shutdown_timeout,
        "grace_period": grace_period,
        "graceful_grace_period": graceful_grace_period,
        "timeout": timeout,
        "stop_timeout": stop_timeout,
        "shutdown_timeout": shutdown_timeout,
        "graceful_shutdown_seconds": graceful_shutdown_seconds,
        "cancel_timeout": cancel_timeout,
        "cancel_timeout_seconds": cancel_timeout_seconds,
        "cancel_wait": cancel_wait,
        "cancel_shutdown_timeout": cancel_shutdown_timeout,
        "cancel_grace_period": cancel_grace_period,
        "cancellation_timeout": cancellation_timeout,
        "cancel_shutdown_seconds": cancel_shutdown_seconds,
        "timeout_seconds": timeout_seconds,
    }
    merged.update(extra)
    graceful_default = DEFAULT_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS
    cancel_default = DEFAULT_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS
    graceful_seconds, cancel_seconds = _coerce_timeouts(merged, graceful_default,
                                                       cancel_default)

    # Trigger the scheduler's stop event first. Bound the stop callback too.
    if resolved_stop is not None:
        try:
            result = resolved_stop()
            if asyncio.iscoroutine(result):
                stop_task = asyncio.ensure_future(result)
                finished = await _await_with_timeout(stop_task, graceful_seconds)
                if not finished and not stop_task.done():
                    stop_task.cancel()
                    await _await_with_timeout(stop_task, cancel_seconds)
        except Exception:
            logger.exception("Scheduler stop callback failed")

    if resolved_task is None:
        return None

    if resolved_task.done():
        return resolved_task

    # Bounded graceful wait. Do not cancel implicitly here; just observe.
    finished = await _await_with_timeout(resolved_task, graceful_seconds)
    if not finished and not resolved_task.done():
        resolved_task.cancel()
        await _await_with_timeout(resolved_task, cancel_seconds)

    if resolved_task.done() and not resolved_task.cancelled():
        exception = None
        try:
            exception = resolved_task.exception()
        except asyncio.CancelledError:
            exception = None
        if exception is not None:
            raise exception

    return resolved_task


stop_scheduler_task = shutdown_scheduler_task
stop_scheduler = shutdown_scheduler_task
shutdown_scheduler = shutdown_scheduler_task
bounded_shutdown_scheduler = shutdown_scheduler_task
bounded_scheduler_shutdown = shutdown_scheduler_task
stop_task = shutdown_scheduler_task
shutdown_task = shutdown_scheduler_task
graceful_shutdown_scheduler = shutdown_scheduler_task
cancel_scheduler_task = shutdown_scheduler_task


async def stop_scheduler_tasks(*items: Any, **kwargs: Any) -> None:
    """Stop several scheduler tasks sequentially with the same bounded waits."""
    for item in items:
        await shutdown_scheduler_task(item, **kwargs)


__all__ = [
    "DEFAULT_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS",
    "DEFAULT_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS",
    "DEFAULT_GRACEFUL_TIMEOUT_SECONDS",
    "DEFAULT_CANCEL_TIMEOUT_SECONDS",
    "shutdown_scheduler_task",
    "stop_scheduler_task",
    "stop_scheduler",
    "shutdown_scheduler",
    "bounded_shutdown_scheduler",
    "bounded_scheduler_shutdown",
    "stop_task",
    "shutdown_task",
    "graceful_shutdown_scheduler",
    "cancel_scheduler_task",
    "stop_scheduler_tasks",
]
