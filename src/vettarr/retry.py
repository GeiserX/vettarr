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

import ssl
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from random import uniform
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

#: Service -> the moment until which it is known to be down.
_down: dict[str, datetime] = {}

#: What an item carries once nothing is waiting to be tried again.
CLEARED: dict[str, Any] = {"retry_count": None, "retry_after": None}


class HandoverError(Exception):
    """A service an approved item needs said no, or could not be asked. ``str()`` is one line a person reads.

    ``again`` is True when the same call may work later: no answer, a rate
    limit or a server's own failure. ``retry_after`` is how long the server
    asked to be left alone, in seconds. ``maybe`` is True when the request may
    have been received and carried out all the same. ``down`` names the
    service when it is the service that fails, and not this one request.
    ``hold`` is what a person is told to do once the tries are used up, when
    the item then waits for a decision and is not an error. ``status`` is the
    HTTP status it answered with, or 0.
    """

    status: int | None = 0

    def __init__(
        self, problem: str, *, again: bool, retry_after: float | None = None,
        maybe: bool = False, down: str | None = None, hold: str | None = None,
    ) -> None:
        super().__init__(problem)
        self.again = again
        self.retry_after = retry_after
        self.maybe = maybe
        self.down = down
        self.hold = hold


class ClaimLost(Exception):
    """The item was taken from its worker before what it asked for was answered. Nothing is recorded as done."""


def now() -> datetime:
    return datetime.now(timezone.utc)


def temporary(status: int) -> bool:
    """Whether an HTTP status says to ask again later: a rate limit, or the server's own failure."""
    return status == 429 or status >= 500


def may_have_happened(status: int) -> bool:
    """Whether a request answered with this status may have been carried out. A plain 503 took nothing in."""
    return 200 <= status < 300 or (status >= 500 and status != 503)


def is_down(status: int) -> bool:
    """Whether the status is about the whole service. A 500 can be about one title."""
    return status in (429, 502, 503, 504)


def certificate_problem(exc: BaseException | None) -> str | None:
    """Why a certificate was not accepted, when that is what is under this error. Else None."""
    seen: list[BaseException] = []
    waiting = [exc]
    while waiting:
        error = waiting.pop()
        if not isinstance(error, BaseException) or error in seen:
            continue
        if isinstance(error, ssl.SSLCertVerificationError):
            return getattr(error, "verify_message", None) or "it could not be verified"
        seen.append(error)
        # requests carries the cause in its arguments, httpx in the chain.
        waiting += [error.__cause__, error.__context__, getattr(error, "reason", None), *error.args]
    return None


#: The transport errors that say the request never left.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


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
        error = HandoverError(
            said, again=temporary(status), retry_after=parse_retry_after(exc.response.headers.get("Retry-After")),
            maybe=may_have_happened(status), down=name if is_down(status) else None,
        )
        error.status = status
        return error
    if isinstance(exc, httpx.TransportError):
        refused = certificate_problem(exc)
        if refused:
            return HandoverError(f"the certificate of {name} was not accepted ({refused})", again=False)
        said = "did not answer in time" if isinstance(exc, httpx.TimeoutException) else (
            f"could not be reached ({type(exc).__name__})")
        return HandoverError(f"{name} {said}", again=True, maybe=not isinstance(exc, _NEVER_SENT), down=name)
    return HandoverError(f"{name} failed ({type(exc).__name__})", again=False)


def counts(item: Any) -> tuple[int, int]:
    """(asks for a release, tries of the hand-over under way) of an item."""
    return divmod(getattr(item, "retry_count", None) or 0, _ASK)


def last_ask() -> int:
    """The count of an item that was asked for the last time (`ask_tomorrow`)."""
    return ASKS * _ASK


def wait_seconds(tries: int, retry_after: float | None = None) -> float:
    """How long to wait after ``tries`` tries that failed, or as long as the server asked when that is longer.

    Up to a tenth more, so that what one outage stopped does not all come back in one moment.
    """
    wait = min(FIRST_SECONDS * 2 ** min(tries - 1, 16), MAX_SECONDS)
    return max(wait, min(retry_after or 0.0, _LONGEST_SECONDS)) * uniform(1.0, 1.1)


def try_again(item: Any, retry_after: float | None = None) -> dict[str, Any]:
    """The columns of an item whose hand-over met an outage once more."""
    asks, tries = counts(item)
    tries = min(tries + 1, _ASK - 1)
    return {
        "retry_count": asks * _ASK + tries,
        "retry_after": now() + timedelta(seconds=wait_seconds(tries, retry_after)),
    }


def note_down(service: str, retry_after: float | None = None) -> None:
    """The service met one item with an outage: the others leave it alone until the first of them could ask."""
    until = now() + timedelta(seconds=max(FIRST_SECONDS, min(retry_after or 0.0, _LONGEST_SECONDS)))
    # An outage with no time stated does not end the wait an earlier one asked for.
    _down[service] = max(until, _down.get(service, until))


def forget_outages() -> None:
    """A person asks for a try now, perhaps because they brought the service back."""
    _down.clear()


def down_for(service: str) -> float:
    """The seconds a service is still known to be down, 0 when it is not."""
    return max(0.0, (_down[service] - now()).total_seconds()) if service in _down else 0.0


def not_while_down(service: str) -> None:
    """Raise, before anything is asked, while the service is known to be down."""
    left = down_for(service)
    if left:
        raise HandoverError(f"{service} did not answer a moment ago", again=True, retry_after=left, down=service)


def wait_it_out(item: Any, seconds: float) -> dict[str, Any]:
    """The columns of an item that waits for a service another item found down: no try is counted."""
    wait = wait_seconds(max(counts(item)[1], 1), seconds)
    return {"retry_count": getattr(item, "retry_count", None), "retry_after": now() + timedelta(seconds=wait)}


def ask_tomorrow(item: Any) -> dict[str, Any]:
    """The columns of an item no release was found for. ``retry_after`` is None after the last ask."""
    asks = counts(item)[0] + 1
    return {"retry_count": asks * _ASK, "retry_after": now() + ASK_EVERY if asks < ASKS else None}
