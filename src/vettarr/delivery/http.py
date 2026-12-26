"""The request the three delivery clients share, and the one error they raise.

The API key travels in a header, never in a URL, so no address this module
builds, logs or puts in an error can carry it. An error says which service,
what it answered and the service's own short message; never a header.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from vettarr import dryrun
from vettarr.retry import HandoverError, failure_of, is_down, may_have_happened, parse_retry_after, temporary

TIMEOUT_SECONDS = 15.0
_MESSAGE_LIMIT = 200


class DeliveryError(HandoverError):
    """A delivery target said no, or could not be asked.

    ``status`` is the HTTP status, or None when there was no answer at all (a
    timeout, a refused connection) or nothing was sent. ``unanswered`` tells
    those two apart: only the first is worth asking again. ``str()`` is one
    line a person reads.
    """

    def __init__(
        self, message: str, status: int | None = None, *,
        unanswered: bool = False, retry_after: float | None = None, maybe: bool = False, down: str | None = None,
    ) -> None:
        super().__init__(
            message, again=unanswered or (status is not None and temporary(status)), retry_after=retry_after,
            maybe=maybe or (status is not None and may_have_happened(status)), down=down,
        )
        self.status = status


def _upstream_message(resp: httpx.Response) -> str:
    """What the service itself said about the refusal, cut short."""
    try:
        data = resp.json()
    except Exception:
        return ""
    if isinstance(data, list) and data and isinstance(data[0], dict):
        # The arrs answer a validation failure with a list of errors.
        data = data[0]
    if not isinstance(data, dict):
        return ""
    text = data.get("errorMessage") or data.get("message") or data.get("error") or ""
    if not text and isinstance(data.get("detail"), str):
        # FastAPI's shape, which AudioBookRequest answers in.
        text = data["detail"]
    return str(text)[:_MESSAGE_LIMIT]


class Api:
    """One service's JSON API: a base URL, its auth headers, one error type."""

    def __init__(
        self, name: str, url: str, headers: dict[str, str], http: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name
        self._base = url.rstrip("/")
        self._headers = headers
        self._http = http or httpx.AsyncClient(timeout=TIMEOUT_SECONDS)

    async def close(self) -> None:
        await self._http.aclose()

    def cookie(self, name: str) -> str | None:
        """A cookie the service set on an earlier answer, or None."""
        return self._http.cookies.get(name)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        missing_ok: bool = False,
        timeout: float | None = None,
    ) -> Any:
        """The decoded JSON answer. ``missing_ok`` turns a 404 into None.

        ``timeout`` replaces the client's own for this one call, for a service
        that does slow work before it answers.

        Under ``dry_run`` anything but a GET is not sent: it is a
        ``would_have`` event, answered with the body it would have sent and
        a made-up id, which is what an add or a request answers.
        """
        if method.upper() != "GET" and dryrun.active():
            dryrun.would_have(self.name, f"{method.upper()} {path}", method=method.upper(), path=path)
            return {**(json if isinstance(json, dict) else {}), "id": dryrun.mark()}
        try:
            resp = await self._http.request(
                method, self._base + path, params=params, json=json,
                headers={**self._headers, **(headers or {})},
                **({"timeout": timeout} if timeout is not None else {}),
            )
        except httpx.HTTPError as exc:
            failure = failure_of(self.name, exc)
            raise DeliveryError(
                str(failure), unanswered=failure.again, maybe=failure.maybe, down=failure.down,
            ) from None
        if resp.status_code == 404 and missing_ok:
            return None
        if resp.status_code == 401:
            raise DeliveryError(f"{self.name} refused the API key (HTTP 401)", 401)
        if not resp.is_success:
            said = _upstream_message(resp)
            raise DeliveryError(
                f"{self.name} answered HTTP {resp.status_code}" + (f": {said}" if said else ""),
                resp.status_code, retry_after=parse_retry_after(resp.headers.get("Retry-After")),
                down=self.name if is_down(resp.status_code) else None,
            )
        if not resp.content:
            return None
        try:
            return resp.json()
        except Exception:
            raise DeliveryError(
                f"{self.name} answered with something that is not JSON", resp.status_code,
            ) from None


class ArrClient:
    """Proof of an add, shared by the Radarr and Sonarr v3 APIs."""

    _api: Api

    async def _find_tag(self) -> dict[str, Any] | None:
        tags = await self._api.request("GET", "/api/v3/tag")
        if not isinstance(tags, list):
            raise DeliveryError(f"{self._api.name} did not return its tags")
        return next((t for t in tags if isinstance(t, dict) and t.get("label") == "vettarr"), None)

    async def tag_for_add(self, entry: dict[str, Any], identity: str) -> dict[str, Any]:
        """Only a lost add needs the tag. Never let a tag failure stop the add."""
        if dryrun.active():
            return {}
        try:
            tag = await self._find_tag()
            if tag is None:
                try:
                    tag = await self._api.request("POST", "/api/v3/tag", json={"label": "vettarr"})
                except DeliveryError as exc:
                    if exc.status not in (400, 409):
                        return {}
                    # Another add may have created the tag after our GET.
                    tag = await self._find_tag()
        except DeliveryError:
            return {}
        if not isinstance(tag, dict) or tag.get("label") != "vettarr":
            return {}
        tag_id = tag.get("id")
        if type(tag_id) is not int or tag_id <= 0:
            return {}
        # Attach it in the POST itself. A later PUT could tag someone else's entry.
        tags = entry.get("tags") or []
        if tag_id not in tags:
            entry["tags"] = [*tags, tag_id]
        return {"tag": {"id": tag_id, identity: entry[identity]}}


def tagged(entry: dict[str, Any], changes: dict[str, Any] | None) -> bool:
    tag = (changes or {}).get("tag")
    return (
        isinstance(tag, dict) and type(tag.get("id")) is int and tag["id"] > 0
        and any(tag.get(key) and tag[key] == entry.get(key) for key in ("tmdbId", "tvdbId"))
        and isinstance(entry.get("tags"), list)
        and any(type(n) is int and n == tag["id"] for n in entry["tags"])
    )


async def arr_profile_id(api: Api, wanted: str | int | None) -> int:
    """The quality profile id Radarr and Sonarr want, from an id or a name.

    A number is the id as it is. A name is looked up in
    ``/api/v3/qualityprofile``, without case; digits that name no profile are
    read as the id.
    """
    if wanted is None or (isinstance(wanted, str) and not wanted.strip()):
        raise DeliveryError(f"integrations.{api.name.lower()}.quality_profile is not set")
    if isinstance(wanted, int) and not isinstance(wanted, bool):
        return wanted
    name = str(wanted).strip()
    profiles = [p for p in await api.request("GET", "/api/v3/qualityprofile") or [] if isinstance(p, dict)]
    for profile in profiles:
        if str(profile.get("name", "")).strip().lower() == name.lower():
            return int(profile["id"])
    if name.isdigit():
        return int(name)
    known = ", ".join(sorted(str(p.get("name")) for p in profiles)) or "none"
    raise DeliveryError(f"{api.name} has no quality profile named {name!r}; it has: {known[:_MESSAGE_LIMIT]}")


async def arr_queue(api: Api, field: str, entry_id: int | str) -> list[dict[str, Any]]:
    """What Radarr or Sonarr is downloading for one entry. ``field`` is ``movieId`` or ``seriesId``."""
    rows = await api.request("GET", "/api/v3/queue/details", params={field: entry_id}) or []
    return [row for row in rows if isinstance(row, dict) and row.get("id") is not None]


async def arr_cancel(api: Api, rows: list[dict[str, Any]]) -> None:
    """Cancel downloads of the queue, in the download client too, with no search for another release.

    The rows of one download leave together, so one that is gone already is no error.
    """
    for row in rows:
        await api.request("DELETE", f"/api/v3/queue/{row['id']}", missing_ok=True, params={
            "removeFromClient": "true", "blocklist": "false", "skipRedownload": "true",
        })


def dated(value: Any) -> datetime | None:
    """A moment as a target writes it, or None when it wrote none."""
    try:
        moment = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


async def arr_version(api: Api) -> str:
    """Test connection: ``GET /api/v3/system/status`` answers only to a valid key."""
    status = await api.request("GET", "/api/v3/system/status")
    return str((status or {}).get("version") or "unknown")
