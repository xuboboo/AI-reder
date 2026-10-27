"""Completion-order async mapping with bounded tasks and explicit cancellation."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")


async def bounded_map(
    function: Callable[[T], Awaitable[R]], items: Iterable[T], *, limit: int,
) -> AsyncIterator[R]:
    if limit < 1:
        raise ValueError("limit must be positive")
    iterator = iter(items)
    pending: set[asyncio.Task[R]] = set()
    done: set[asyncio.Task[R]] = set()
    try:
        while True:
            while len(pending) < limit:
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                pending.add(asyncio.create_task(function(item)))
            if not pending:
                break
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            while done:
                task = done.pop()
                yield task.result()
                del task
    finally:
        # Closing the stream or a failed item must not leave network tasks alive.
        remaining = pending | done
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)
