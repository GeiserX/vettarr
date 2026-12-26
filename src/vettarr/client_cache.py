"""One client per service, and the end of the one a new address or key replaces.

A client keeps its connections open, so one is kept per service and asked
again. When the service's address or key changes the next caller gets a new
client. The old one may still be in use: a hand-over holds its client over
several requests. So the old one is only let go of here, and its connections
are closed once the last caller has let go of it too.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

#: A service's name -> what its client was made from, and the client.
Clients = dict[str, tuple[tuple, Any]]

# The loop keeps only a weak reference to a task.
_closing: set[asyncio.Task] = set()


def kept(clients: Clients, name: str, key: tuple, build: Callable[[], Any], closer: Callable[[Any], Callable[[], Awaitable]]) -> Any:
    """The client of ``name`` made from ``key``: the one there is, or a new one in its place.

    ``closer`` gives what closes a client's connections. It must not hold the
    client itself, or the client would never be let go of.
    """
    held = clients.get(name)
    if held is not None and held[0] == key:
        return held[1]
    client = build()
    dropped(clients, name, closer)
    clients[name] = (key, client)
    return client


def dropped(clients: Clients, name: str, closer: Callable[[Any], Callable[[], Awaitable]]) -> None:
    """Forget the client of ``name``, and close it when nobody uses it any more."""
    held = clients.pop(name, None)
    if held is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # No loop runs, so nothing is connected on one either.
    weakref.finalize(held[1], _close_on, loop, closer(held[1])).atexit = False


def _close_on(loop: asyncio.AbstractEventLoop, close: Callable[[], Awaitable]) -> None:
    """Called when the client goes, from whichever thread let go of it last."""
    try:
        loop.call_soon_threadsafe(_start, close)
    except RuntimeError:
        pass  # The loop has ended, and the process with it.


def _start(close: Callable[[], Awaitable]) -> None:
    task = asyncio.ensure_future(_closed(close))
    _closing.add(task)
    task.add_done_callback(_closing.discard)


async def _closed(close: Callable[[], Awaitable]) -> None:
    try:
        await close()
    except Exception as exc:
        log.debug("A replaced client did not close cleanly: %s", type(exc).__name__)
