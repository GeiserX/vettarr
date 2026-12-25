"""When an approved item is tried again: the one mechanism, kept on the item.

``MediaItem.retry_after`` is the moment before which nothing asks again, and
``MediaItem.retry_count`` how often it was asked, so a restart neither asks
early nor starts counting again. Every settled or manual transition writes
``CLEARED``.

One column holds two counts. An item whose title has no release yet is asked
for once a day (``asks``), and any of those days can meet an outage of its
own (``tries``): the number is ``100 * asks + tries``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

#: The wait after the first try that fails, doubled after each one, up to the longest.
FIRST_SECONDS = 30.0
MAX_SECONDS = 1800.0
#: How many tries an outage gets before a person is told.
TRIES = 8
#: How often, and how many times in all, a title with no release is asked for.
ASK_EVERY = timedelta(hours=24)
ASKS = 30
#: The longest a server's own Retry-After is followed.
_LONGEST_SECONDS = 86_400.0
_ASK = 100

#: What an item carries once nothing is waiting to be tried again.
CLEARED: dict[str, Any] = {"retry_count": None, "retry_after": None}


class HandoverError(Exception):
    """A service an approved item needs said no, or could not be asked. ``str()`` is one line a person reads.

    ``again`` is True when the same call may work later: no answer, a rate
    limit or a server's own failure. ``retry_after`` is how long the server
    asked to be left alone, in seconds.
    """

    def __init__(self, problem: str, *, again: bool, retry_after: float | None = None) -> None:
        super().__init__(problem)
        self.again = again
        self.retry_after = retry_after


def now() -> datetime:
    return datetime.now(timezone.utc)


def temporary(status: int) -> bool:
    """Whether an HTTP status says to ask again later: a rate limit, or the server's own failure."""
    return status == 429 or status >= 500


def parse_retry_after(value: str | None) -> float | None:
    """Return `Retry-After` as seconds from now, for both allowed forms."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def failure_of(name: str, exc: Exception) -> HandoverError:
    """What an httpx failure means for the item: which service, what it did, and whether to ask again.

    Never the error's own text: an address can carry a key.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        said = f"{name} refused the API key (HTTP 401)" if status == 401 else f"{name} answered HTTP {status}"
        return HandoverError(
            said, again=temporary(status), retry_after=parse_retry_after(exc.response.headers.get("Retry-After")),
        )
    if isinstance(exc, httpx.TimeoutException):
        return HandoverError(f"{name} did not answer in time", again=True)
    if isinstance(exc, httpx.TransportError):
        return HandoverError(f"{name} could not be reached ({type(exc).__name__})", again=True)
    return HandoverError(f"{name} failed ({type(exc).__name__})", again=False)


def counts(item: Any) -> tuple[int, int]:
    """(asks for a release, tries of the hand-over under way) of an item."""
    return divmod(getattr(item, "retry_count", None) or 0, _ASK)


def wait_seconds(tries: int, retry_after: float | None = None) -> float:
    """How long to wait after ``tries`` tries that failed, or as long as the server asked when that is longer."""
    wait = min(FIRST_SECONDS * 2 ** min(tries - 1, 16), MAX_SECONDS)
    return max(wait, min(retry_after or 0.0, _LONGEST_SECONDS))


def try_again(item: Any, retry_after: float | None = None) -> dict[str, Any]:
    """The columns of an item whose hand-over met an outage once more."""
    asks, tries = counts(item)
    tries = min(tries + 1, _ASK - 1)
    return {
        "retry_count": asks * _ASK + tries,
        "retry_after": now() + timedelta(seconds=wait_seconds(tries, retry_after)),
    }


def ask_tomorrow(item: Any) -> dict[str, Any]:
    """The columns of an item no release was found for. ``retry_after`` is None after the last ask."""
    asks = counts(item)[0] + 1
    return {"retry_count": asks * _ASK, "retry_after": now() + ASK_EVERY if asks < ASKS else None}
