"""Where an approved item goes: ``deliver`` in config.yaml.

Each media type is delivered to one target: ``qbittorrent``, ``radarr``,
``sonarr``, ``seerr`` or ``none``. A type that is not listed is not delivered,
and an approved item of that type comes back to a person.

``deliver()`` is the one entry point, called by the search worker for every
approved item. The download client keeps the path it always had (the post's
linked torrent, its own torrent, a search): the worker hands that path in and
this module only decides whether it runs. The other targets take a title, not
a torrent: Radarr and Sonarr are told to add it and search for it themselves,
Seerr is sent a request. So a torrent the post carried or linked to is not
what arrives there, and the item's reasons say so.

After the hand-over the scheduler asks the target whether the files are there
(``poll``), and rejecting the item takes back what the hand-over made
(``withdraw``). Nothing here guesses: an item is completed only when the
target says it has the files, and a target that refuses, loses or declines it
puts the item back in front of a person.

One kind of item has no entry in ``deliver``: a request a ``seerr`` source
took from Seerr. Its delivery is Seerr itself. Approving it approves the
request there (``_answer_request``), rejecting it declines the request
(``decline_request``), and a request somebody decided in Seerr first is
written on the item and left as it is (``reflect_request``).

A request an ``abreq`` source took from AudioBookRequest is the same kind of
item. Approving it asks AudioBookRequest to download the book
(``_answer_abreq``), rejecting it deletes the request (``decline_abreq``),
and a book somebody downloaded or deleted there first is written on the item
(``reflect_abreq``). ``request_kind`` says which of the two an item is.
"""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable

import httpx
from sqlalchemy import delete, or_, select, update

from vettarr import client_cache, dryrun, events, ingest, retry
from vettarr.checker.policy import META_EPISODE, META_IDENTITY, legacy_reasons
from vettarr.config import settings
from vettarr.config.schema import Config
from vettarr.database import async_session
from vettarr.delivery import abreq as abreq_api
from vettarr.delivery import seerr as seerr_api
from vettarr.delivery.abreq import AbreqClient
from vettarr.delivery.http import DeliveryError
from vettarr.delivery.radarr import RadarrClient
from vettarr.delivery.seerr import SeerrClient
from vettarr.delivery.sonarr import SonarrClient, season_numbers, seasons_complete
from vettarr.models import (
    OP_APPROVAL,
    REVIEWABLE_STATUSES,
    AutoDecision,
    ContentCheck,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    merged_changes,
    record_delivery,
)
from vettarr.retry import HandoverError
from vettarr.searcher import providers
from vettarr.searcher.fits import episode_of

log = logging.getLogger(__name__)

QBITTORRENT = "qbittorrent"
RADARR = "radarr"
SONARR = "sonarr"
SEERR = "seerr"
#: AudioBookRequest. Never a ``deliver`` target: only the items an ``abreq``
#: source took from it are handed back to it.
ABREQ = "abreq"
NONE = "none"
#: What Radarr and Sonarr know a title by, and the key it has in ``Download.remote_changes``.
_TITLE_ID = {RADARR: "tmdbId", SONARR: "tvdbId"}
#: The targets that take a title and fetch it themselves.
REMOTE = (RADARR, SONARR, SEERR, ABREQ)
LABELS = {QBITTORRENT: "qBittorrent", RADARR: "Radarr", SONARR: "Sonarr", SEERR: "Seerr", ABREQ: "AudioBookRequest"}

# What `deliver()` answers, beside the download client's own 'downloading',
# 'error' and 'no_match'.
#: Radarr, Sonarr or Seerr has it now; the scheduler watches for the files.
DELIVERED = "delivered"
#: The target already has the files. Nothing was added; the item is completed.
IN_LIBRARY = "in_library"
#: ``deliver`` says none for the type, or does not list it.
NOT_DELIVERED = "not_delivered"
ERROR = "error"
#: Nothing has a release of it yet. It is asked for again once a day (`no_release`).
NO_MATCH = "no_match"
#: The item is a Seerr request that somebody declined or removed in Seerr
#: before the approval got there. The item is rejected, with that reason.
DECIDED_ELSEWHERE = "decided_elsewhere"
#: Something the hand-over needs did not answer. The item stays approved and
#: the worker comes back to it (``retry.py``).
RETRY_LATER = "retry_later"

#: How every reason starts that reports a decision somebody took in Seerr.
DECIDED_IN_SEERR = "decided in Seerr"
#: ... and in AudioBookRequest.
DECIDED_IN_ABREQ = "decided in AudioBookRequest"

#: The kind of an item reason this module writes.
REASON_KIND = "delivery"

_SEASON = re.compile(r"S(\d{1,2})", re.IGNORECASE)
_SEASON_RANGE = re.compile(r"S(\d{1,2})\s*-\s*S(\d{1,2})", re.IGNORECASE)


def _type_name(media_type: Any) -> str:
    return str(getattr(media_type, "value", media_type) or "unknown")


def target_for(media_type: Any, config: Config | None = None) -> str:
    """The target of a media type: its entry in ``deliver``, or ``none``.

    An item whose type could not be read has no entry of its own. A person
    can still approve it, and it then goes to the download client when at
    least one type is delivered there, as it always did. Otherwise it is not
    delivered: no other target can take an item without a type.
    """
    config = config or settings.config
    name = _type_name(media_type)
    if name == "unknown":
        return QBITTORRENT if QBITTORRENT in config.deliver.values() else NONE
    return config.deliver_to(name)


def request_kind(origin_key: str | None) -> str | None:
    """``SEERR`` or ``ABREQ`` for an item that is a request a source took from that app; None for any other.

    Such an item has no ``deliver`` entry and no post: the app it came from
    fetches it, and is told the decision.
    """
    if seerr_api.request_of(origin_key) is not None:
        return SEERR
    if abreq_api.request_of(origin_key) is not None:
        return ABREQ
    return None


def seasons_of(season: str | None) -> list[int] | None:
    """The season numbers a post names (``S02``, ``S01E03``), or None for the whole series.

    ``S01-S03`` names the seasons between the two as well.
    """
    text = season or ""
    numbers = {int(n) for n in _SEASON.findall(text)}
    for first, last in _SEASON_RANGE.findall(text):
        numbers.update(range(int(first), int(last) + 1))
    return sorted(numbers) or None


def whole_series_for(item: Any, config: Config | None = None) -> str | None:
    """Why delivering this item would order a whole series for one episode, or None when it would not.

    Sonarr and Seerr are given seasons. A post that is one episode and names
    no season ("[Group] Some Show - 05", a daily show's day) would have them
    fetch every one. The download client is asked for that very episode.
    """
    if _type_name(item.media_type) != "series":
        return None
    target = target_for(item.media_type, config)
    if target not in (SONARR, SEERR) or seasons_of(item.season):
        return None
    episode = episode_of(item)
    if episode is None:
        return None
    return (
        f"it is one episode ({episode}) of an unknown season, and {LABELS[target]} takes whole seasons: "
        "approving it orders the whole series"
    )


# --- the clients ------------------------------------------------------------

_clients: client_cache.Clients = {}


def _closer(client: Any):
    return client._api.close


def _client_of(target: str, config: Config) -> tuple[tuple, Callable[[], Any]] | None:
    """(what the target's client is made from, how to make it), or None while its integration is off."""
    if target not in REMOTE or not config.integrations.enabled(target):
        return None
    block = getattr(config.integrations, target)
    made_from = (block.url, block.api_key.get_secret_value())
    if target == SEERR:
        made_from = (*made_from, block.user_id)
    build = {RADARR: RadarrClient, SONARR: SonarrClient, SEERR: SeerrClient, ABREQ: AbreqClient}[target]
    return made_from, lambda: build(*made_from)


def client_for(target: str, config: Config | None = None):
    """The client of an arr, of Seerr or of AudioBookRequest, or None while its integration is off.

    One is kept per target. Another URL or key, or switching it off, replaces
    it, and the old one closes when nothing uses it any more (``client_cache``).
    """
    found = _client_of(target, config or settings.config)
    if found is None:
        client_cache.dropped(_clients, target, _closer)
        return None
    made_from, build = found
    return client_cache.kept(_clients, target, made_from, build, _closer)


async def test_connection(target: str, config: Config | None = None) -> str:
    """Test connection, for the Setup page: the service's version, or a ``DeliveryError``.

    With a client of its own: the page tests what the file says now, which
    can be ahead of what the running app delivers with.
    """
    found = _client_of(target, config or settings.config)
    if found is None:
        raise DeliveryError(f"integrations.{target} is not enabled")
    client = found[1]()
    try:
        return await client.test()
    finally:
        await client.close()


_tmdb = None


async def _tvdb_id(tmdb_id: int, *, required: bool = True) -> int | None:
    """The TVDB id of a series, from TMDB's external ids."""
    global _tmdb
    if _tmdb is None:
        from vettarr.checker.tmdb_client import TMDBClient

        _tmdb = TMDBClient()
    try:
        tvdb = await _tmdb.tvdb_id(tmdb_id)
    except Exception as exc:
        # Never the error's text: a TMDB address carries the API key.
        log.warning("TMDB could not be asked for the TVDB id of series %s: %s", tmdb_id, type(exc).__name__)
        failure = retry.failure_of("TMDB", exc)
        if required and (failure.again or isinstance(exc, httpx.TransportError)):
            raise DeliveryError(
                str(failure), unanswered=failure.again, retry_after=failure.retry_after, down=failure.down,
            ) from None
        tvdb = None
    if tvdb is None and required:
        raise DeliveryError("TMDB gave no TVDB id for this series, and Sonarr adds a series by it")
    return tvdb


# --- the hand-over ----------------------------------------------------------


@dataclass
class Handed:
    """What a target answered to a hand-over."""

    #: The target already holds the files; nothing was added.
    in_library: bool = False
    #: Radarr's movie id, Sonarr's series id, Seerr's request id, the book's ASIN.
    remote_id: Any = None
    #: True when this hand-over added the entry, turned its monitoring on or
    #: made the request. False when the target already had all of that.
    created: bool = False
    #: The id the title was added by, and the monitoring flags turned on in
    #: Sonarr (``Download.remote_changes``).
    changes: dict[str, Any] | None = None
    #: Seerr only: the request was there and failed, and Seerr was asked to hand it on again.
    asked_again: bool = False


def _need(block: Any, target: str, field: str) -> str:
    value = getattr(block, field)
    if not value:
        raise DeliveryError(f"integrations.{target}.{field} is not set")
    return value


@dataclass
class _Marked:
    """What an earlier try was about to make at the target, and never heard back about (`_mark`)."""

    remote_id: str | None
    changes: dict[str, Any] | None


#: The columns of a download row a hand-over's mark writes.
_MARK = ("delivery_target", "remote_id", "qbittorrent_hash", "created_torrent", "remote_changes", "status", "started_at")


#: Under which key of ``remote_changes`` a mark keeps when the target was asked.
_ASKED = "asked"
#: How far from that moment the target may date what the lost request made: its answer time, and two clocks.
_ASKED_WITHIN = timedelta(minutes=2)


def _made_then(changes: dict[str, Any] | None, made: datetime | None) -> bool:
    """Whether a Seerr request by the configured user dates from the lost call."""
    asked = (changes or {}).get(_ASKED)
    return bool(asked) and made is not None and abs(made - datetime.fromisoformat(asked)) <= _ASKED_WITHIN


async def _marked(item: Any, target: str) -> _Marked | None:
    async with async_session() as session:
        dl = (
            await session.execute(select(Download).where(Download.media_item_id == item.id))
        ).scalar_one_or_none()
    # One that made nothing (``answered_late``) is no mark: what is there is somebody else's.
    if dl is None or dl.status != DownloadStatus.PENDING or dl.delivery_target != target or not dl.created_torrent:
        return None
    return _Marked(dl.remote_id, dl.remote_changes)


async def _made_by(item_id: int, target: str, entry: dict[str, Any], changes: dict[str, Any] | None) -> bool:
    """Whether an add of this item that was never answered (``changes``) made the entry Radarr or Sonarr has.

    The tag says that vettarr added it, and every item shares that tag. So no
    other item that still wants the title may have the entry on its row, or
    an unanswered add of its own. An add is on its row before it is sent and
    until its answer is, so read the rows only once the entry was seen.
    """
    key, sent = _TITLE_ID[target], changes or {}
    if not sent.get("tag") or sent["tag"] not in (entry.get("tags") or []) or sent.get(key) != entry.get(key):
        return False
    async with async_session() as session:
        others = await session.execute(
            select(Download.remote_id, Download.remote_changes)
            .join(MediaItem, MediaItem.id == Download.media_item_id)
            .where(
                Download.media_item_id != item_id, Download.delivery_target == target,
                MediaItem.status != ItemStatus.REJECTED,
                or_(Download.remote_id == str(entry["id"]), Download.remote_id.is_(None)),
            )
        )
        # A row on this very entry counts unless it names another title: a rebuilt library used the id again.
        return not any(
            (theirs or {}).get(key, entry[key] if known else None) == entry[key] for known, theirs in others.all()
        )


async def _mark(
    item: Any, target: str, remote_id: Any = None, changes: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Write down what is about to be made at the target, before it is asked. Returns what the row said.

    An add whose answer is lost, or a stop right after it, would leave there
    an entry that reads as somebody else's: the next try would call it "had
    it before", and a rejection would leave it fetching. ``remote_id`` is
    None for an entry that is not there yet. Keep the add's tag for Radarr
    and Sonarr, or the request time for Seerr. ``started_at`` is None until the
    target said that it did it. A mark an earlier try left like that is over:
    this try has just seen that nothing came of it.
    """
    if dryrun.active():
        return None
    async with async_session() as session:
        dl = (
            await session.execute(select(Download).where(Download.media_item_id == item.id))
        ).scalar_one_or_none()
        fresh = dl is None
        if fresh:
            dl = Download(media_item_id=item.id)
            session.add(dl)
        if fresh or _in_doubt(dl):
            before = {}  # nothing worth keeping: `_unmark` drops the row
            dl.delivery_target = None  # so `record_delivery` adds to nothing it said
        else:
            before = {name: getattr(dl, name) for name in _MARK}
        if remote_id is None and target == SEERR:
            changes = {**(changes or {}), _ASKED: retry.now().isoformat()}
        record_delivery(dl, target, remote_id, True, changes)
        dl.status, dl.started_at = DownloadStatus.PENDING, None
        await session.commit()
    return before


def _in_doubt(dl: Download) -> bool:
    """Whether the row is a mark the target never answered for (``_mark``)."""
    return dl.status == DownloadStatus.PENDING and dl.delivery_target in REMOTE and dl.started_at is None


async def forget_marks(session: Any, item_ids: Iterable[int]) -> None:
    """Nobody tries any more, or a person starts again: what is at the target now may be anybody's.

    So a mark the target never answered for makes nothing there this item's.
    What it asked for stays on the row: it may have been made (``_made_by``).
    """
    await session.execute(
        update(Download)
        .where(
            Download.media_item_id.in_(list(item_ids)), Download.status == DownloadStatus.PENDING,
            Download.delivery_target.in_(REMOTE), Download.started_at.is_(None),
        )
        .values(status=DownloadStatus.ERROR, created_torrent=False)
    )


async def _leave_target(item: Any, target: str) -> None:
    """End the mark of an earlier try at another target, when ``deliver`` was changed between two tries.

    That target may have the title all the same, so the item says it. What it
    did confirm stays this item's to take back.
    """
    async with async_session() as session:
        row = await session.get(MediaItem, item.id, with_for_update=True)
        dl = (
            await session.execute(select(Download).where(Download.media_item_id == item.id))
        ).scalar_one_or_none()
        if not held_by(row, OP_APPROVAL):
            raise retry.ClaimLost(f"item {item.id}")
        if dl is None or dl.delivery_target not in {*REMOTE} - {target}:
            return
        # A mark whose tries ran out (`forget_marks`) is one that was never answered too.
        if dl.status != DownloadStatus.PENDING and (dl.status, dl.started_at) != (DownloadStatus.ERROR, None):
            return
        label = LABELS[dl.delivery_target]
        note = f"{label} was asked for it before and never answered, so it may have it. Look in {label}"
        if dl.started_at is not None:
            note = f"{label} has it from an earlier try, and may still fetch it"
        await forget_marks(session, [item.id])
        dl.status = DownloadStatus.ERROR
        await session.execute(_claimed(item.id).values(reasons=_with_reasons(row, [note])))
        await session.commit()


async def _unmark(item: Any, before: dict[str, Any] | None) -> None:
    """The target took nothing in, and the row says what it said before."""
    if before is None:
        return
    async with async_session() as session:
        if before:
            await session.execute(update(Download).where(Download.media_item_id == item.id).values(**before))
        else:
            await session.execute(delete(Download).where(Download.media_item_id == item.id))
        await session.commit()


async def _turn_on(
    item: Any, target: str, entry_id: Any, put: Awaitable[None], changes: dict[str, Any] | None = None,
) -> None:
    """Turn monitoring on for an entry that is there, with a mark that says it was this item."""
    before = await _mark(item, target, entry_id, changes)
    try:
        await put
    except DeliveryError as exc:
        if not exc.maybe:
            await _unmark(item, before)
        raise
    if before is not None:
        # Done, whatever becomes of the search after it.
        await _unmark(item, {"started_at": retry.now()})
        async with async_session() as session:
            row = await session.get(MediaItem, item.id)
        if row is not None and row.status == ItemStatus.REJECTED:
            # Rejected while this was asked, so the rejection was undone just now. A search that fails must not hide it.
            await _undo(
                item.id, row.origin_key, target, entry_id, Handed(remote_id=entry_id, created=True, changes=changes),
            )
            raise retry.ClaimLost(f"item {item.id}")


async def _add_once(
    item: Any, target: str, add: Awaitable[dict[str, Any]], find: Callable[[], Awaitable[dict[str, Any] | None]],
    changes: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Add an entry the target does not have. (the entry, whether this item's add made it).

    A concurrent add can win between the lookup and our POST. If the
    answer was lost, ``_made_by`` says whose the entry is.
    """
    before = await _mark(item, target, changes=changes)
    try:
        return await add, True
    except DeliveryError as exc:
        if not exc.maybe:
            await _unmark(item, before)
        found = await find() if exc.maybe or exc.status == 400 else None
        if found is None:
            raise
        return found, exc.maybe and await _made_by(item.id, target, found, changes)


async def _to_radarr(item: Any, config: Config) -> Handed:
    client, block = client_for(RADARR, config), config.integrations.radarr
    marked = await _marked(item, RADARR)
    changes = {"tmdbId": item.tmdb_id}
    movie = await client.find(item.tmdb_id)
    if movie is None:
        marked = None  # Nothing is there, so the earlier try made nothing.
        root = _need(block, RADARR, "root_folder")
        profile = await client.profile_id(block.quality_profile)
        found = await client.lookup(item.tmdb_id)
        if found is None:
            raise DeliveryError(f"Radarr finds no movie for TMDB id {item.tmdb_id}")
        tag = await client.tag_for_add(found)
        movie, ours = await _add_once(
            item, RADARR, client.add(found, root, profile), lambda: client.find(item.tmdb_id), {**changes, **tag},
        )
        if ours:
            return Handed(remote_id=movie["id"], created=True, changes=changes)
    if movie.get("hasFile"):
        return Handed(in_library=True, remote_id=movie["id"])
    turned_on = marked is not None and marked.remote_id == str(movie["id"])
    if movie.get("monitored") and not turned_on:
        ours = marked is not None and await _made_by(item.id, RADARR, movie, marked.changes)
        return Handed(remote_id=movie["id"], created=ours, changes=changes if ours else None)
    # There, with no file, and nobody is looking for one, or an earlier try
    # turned it on and its search was not answered.
    if not movie.get("monitored"):
        await _turn_on(item, RADARR, movie["id"], client.set_monitored(movie, True), changes)
    await client.search(movie["id"])
    return Handed(remote_id=movie["id"], created=True, changes=changes)


def _check_seasons(series: dict[str, Any], wanted: list[int] | None) -> None:
    # Every season Sonarr lists, the specials too: a post may name S00.
    listed = {s.get("seasonNumber") for s in series.get("seasons") or [] if isinstance(s, dict)}
    unknown = [n for n in wanted or [] if n not in listed]
    if unknown:
        raise DeliveryError(
            "Sonarr lists no season " + ", ".join(str(n) for n in unknown) + " of this series"
        )


def _to_turn_on(series: dict[str, Any], wanted: list[int] | None) -> dict[str, Any]:
    """The monitoring flags that are off and that the wanted seasons need on.

    A series has one flag of its own and one per season. What is on already
    is somebody else's doing, and stays out of what this item may take back.
    """
    numbers = set(season_numbers(series) if wanted is None else wanted)
    return {
        "series": not series.get("monitored"),
        "seasons": sorted(
            s["seasonNumber"] for s in series.get("seasons") or []
            if isinstance(s, dict) and s.get("seasonNumber") in numbers and not s.get("monitored")
        ),
    }


async def _to_sonarr(item: Any, config: Config) -> Handed:
    client, block = client_for(SONARR, config), config.integrations.sonarr
    marked = await _marked(item, SONARR)
    tvdb_id = await _tvdb_id(item.tmdb_id)
    wanted = seasons_of(item.season)
    series = await client.find(tvdb_id)
    if series is None:
        marked = None  # Nothing is there, so the earlier try made nothing.
        root = _need(block, SONARR, "root_folder")
        profile = await client.profile_id(block.quality_profile)
        found = await client.lookup(tvdb_id)
        if found is None:
            raise DeliveryError(f"Sonarr finds no series for TVDB id {tvdb_id}")
        _check_seasons(found, wanted)
        # The entry is new, so every flag that is on is this hand-over's.
        changes = {
            "tvdbId": tvdb_id, "series": True,
            "seasons": sorted(season_numbers(found) if wanted is None else wanted),
        }
        tag = await client.tag_for_add(found)
        series, ours = await _add_once(
            item, SONARR, client.add(found, root, profile, wanted), lambda: client.find(tvdb_id),
            {**changes, **tag},
        )
        if ours:
            return Handed(remote_id=series["id"], created=True, changes=changes)
    _check_seasons(series, wanted)
    if seasons_complete(series, wanted):
        return Handed(in_library=True, remote_id=series["id"])
    off = _to_turn_on(series, wanted)
    turned_on = marked is not None and marked.remote_id == str(series["id"])
    changes = {"tvdbId": tvdb_id, **off}
    ours = marked is not None and not turned_on and await _made_by(item.id, SONARR, series, marked.changes)
    if ours:
        # On record as done, so what is turned on now is added to it.
        proven = {k: v for k, v in marked.changes.items() if k != "tag"}
        await _unmark(item, {"remote_id": str(series["id"]), "remote_changes": proven, "started_at": retry.now()})
        changes = merged_changes(proven, changes)
    if not off["series"] and not off["seasons"] and not turned_on:
        return Handed(remote_id=series["id"], created=ours, changes=changes if ours else None)
    if off["series"] or off["seasons"]:
        await _turn_on(item, SONARR, series["id"], client.monitor(series, wanted), changes)
    await client.search(series["id"])
    # What an earlier try turned on is on the row already, and is added to there.
    return Handed(remote_id=series["id"], created=True, changes=changes)


def _seerr_available(info: dict[str, Any], wanted: list[int] | None, key: str = "status") -> bool:
    """Whether Seerr says the title, or each season asked for, is available.

    ``key`` is ``status4k`` for a 4K request: Seerr keeps that copy's status apart.
    """
    if info.get(key) == seerr_api.AVAILABLE:
        return True
    if not wanted:
        return False
    seasons = {s.get("seasonNumber"): s.get(key) for s in info.get("seasons") or [] if isinstance(s, dict)}
    return all(seasons.get(n) == seerr_api.AVAILABLE for n in wanted)


def _open_requests(
    info: dict[str, Any], wanted: list[int] | None = None,
    statuses: Iterable[int] = (seerr_api.REQUEST_PENDING, seerr_api.REQUEST_APPROVED),
) -> list[dict[str, Any]]:
    """The requests Seerr still works on: pending or approved, for the seasons asked.

    A declined, failed or completed request is over and is nothing to wait
    on. With seasons named, a request for other seasons is not this item's.
    """
    live = [
        r for r in info.get("requests") or []
        if isinstance(r, dict) and r.get("status") in statuses
    ]
    if not wanted:
        return live
    return [
        r for r in live
        if any(isinstance(s, dict) and s.get("seasonNumber") in wanted for s in r.get("seasons") or [])
    ]


def _asked_by(
    user_id: int | None, info: dict[str, Any], wanted: list[int] | None, changes: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """The request a lost answer left in Seerr: made as this app's user, then, and not there before (``changes``)."""
    before = (changes or {}).get("before") or []
    statuses = (seerr_api.REQUEST_PENDING, seerr_api.REQUEST_APPROVED, seerr_api.REQUEST_FAILED)
    return next((
        r for r in _open_requests(info, wanted, statuses)
        if (r.get("requestedBy") or {}).get("id") == user_id and r.get("id") not in before
        and _made_then(changes, seerr_api.created_at(r))
    ), None)


async def _to_seerr(item: Any, config: Config) -> Handed:
    client, block = client_for(SEERR, config), config.integrations.seerr
    if block.user_id is None:
        raise DeliveryError(seerr_api.NO_USER)
    series = _type_name(item.media_type) == "series"
    kind = "tv" if series else "movie"
    wanted = seasons_of(item.season) if series else None
    info = await client.media(kind, item.tmdb_id)
    if _seerr_available(info, wanted):
        return Handed(in_library=True)
    marked = await _marked(item, SEERR)
    ours = _asked_by(block.user_id, info, wanted, marked.changes) if marked is not None else None
    if ours is not None:
        failed = ours.get("status") == seerr_api.REQUEST_FAILED
        if failed:
            await client.retry(ours["id"])
        return Handed(remote_id=ours["id"], created=True, asked_again=failed)
    tvdb_id = await _tvdb_id(item.tmdb_id, required=False) if series else None
    changes = {
        "before": [r["id"] for r in info.get("requests") or [] if isinstance(r, dict) and r.get("id")],
        _ASKED: retry.now().isoformat(),
    }
    before = await _mark(item, SEERR, changes=changes)
    try:
        made = await client.request(kind, item.tmdb_id, tvdb_id=tvdb_id, seasons=wanted)
    except DeliveryError as exc:
        if not exc.maybe:
            await _unmark(item, before)
            raise
        ours = _asked_by(block.user_id, await client.media(kind, item.tmdb_id), wanted, changes)
        if ours is None:
            raise
        return Handed(remote_id=ours["id"], created=True)
    if made is None:
        await _unmark(item, before)
    else:
        return Handed(remote_id=made["id"], created=True)
    # Seerr made no request. It answers so when somebody already asked, and
    # also when every season asked for has a status there (available, partly
    # available) with no request at all. Only an open request is something
    # to wait on, so ask again: the answer above is from before the request.
    info = await client.media(kind, item.tmdb_id)
    if _seerr_available(info, wanted):
        return Handed(in_library=True)
    existing = _open_requests(info, wanted)
    failed = [] if existing else _open_requests(info, wanted, (seerr_api.REQUEST_FAILED,))
    if failed:
        # Seerr makes no second request beside one it failed to hand on: that one is asked again.
        await client.retry(failed[0]["id"])
        return Handed(remote_id=failed[0]["id"], asked_again=True)
    if not existing:
        raise DeliveryError(
            "Seerr took no request and holds no open one for it: what was asked for already has "
            "a status there (available or partly available). Request what is missing in Seerr itself"
        )
    return Handed(remote_id=existing[0].get("id"))


_HAND_OVER: dict[str, Callable[[Any, Config], Awaitable[Handed]]] = {
    RADARR: _to_radarr, SONARR: _to_sonarr, SEERR: _to_seerr,
}


def own_torrent_of(row: Any, item: Any, config: Config) -> str | None:
    """The torrent this post would have downloaded as it is, in words, or None."""
    carried = ingest.direct_add_of(row, config) if row is not None else None
    if carried:
        return f"{carried} this post carries"
    if providers.linked_torrent(config.providers, getattr(item, "external_links", None)) is not None:
        return "torrent this post links to"
    return None


def _doubted_match(row: Any) -> str | None:
    """Why the policy doubts the item's TMDB match, or None when it does not."""
    identity = (getattr(row, "signals", None) or {}).get(META_IDENTITY)
    if isinstance(identity, dict) and identity.get("ok") is False:
        return str(identity.get("text") or "no detail")
    return None


def _approved_by_a_person(row: Any) -> bool:
    """Whether the approval being delivered is a person's, not the policy's own.

    The policy stamps ``reviewed_at`` with the moment it decided
    (``auto_decided_at``). A person's approval stamps a later one, and an
    item the policy did not approve can only have been approved by a person.
    """
    if getattr(row, "auto_decision", None) != AutoDecision.AUTO_APPROVE:
        return True
    return getattr(row, "reviewed_at", None) != getattr(row, "auto_decided_at", None)


def _check_identity(row: Any, label: str) -> str | None:
    """Refuse a TMDB id the policy doubts, unless a person approved the item.

    The download client is searched by the post's own title, so a wrong TMDB
    match changes nothing there. Here the id is all the target is given. The
    policy sends such an item to a person where it reads the title; a type it
    approves without reading it arrives here on the policy's word alone, and
    is refused. A person saw the doubt on the card and decided: that approval
    goes through, and the doubt comes back as a reason to write on the item.
    """
    doubt = _doubted_match(row)
    if doubt is None:
        return None
    if _approved_by_a_person(row):
        return f"sent on a person's approval: the policy doubted the TMDB match ({doubt})"
    raise DeliveryError(
        f"the policy doubts the TMDB match ({doubt}), and the id is all {label} is given. "
        "Approve the item yourself to send that match, or reject it"
    )


def _told_of_whole_series(row: Any) -> bool:
    """A person approved the item, and its card said what that orders (``Card.whole_series``)."""
    return _approved_by_a_person(row) and bool((row.signals or {}).get(META_EPISODE))


def _with_reasons(row: Any, texts: list[str]) -> list[dict[str, Any]]:
    """The item's stored reasons with the delivery's own added, each once."""
    stored = [
        r.to_json()
        for r in legacy_reasons(getattr(row, "reasons", None), getattr(row, "auto_reasons", None))
    ]
    known = {r["text"] for r in stored if r["kind"] == REASON_KIND}
    return stored + [
        {"kind": REASON_KIND, "rule": None, "text": text} for text in texts if text not in known
    ]


def _claimed(item_id: int):
    """The item, while the worker's approval still holds it."""
    return update(MediaItem).where(
        MediaItem.id == item_id,
        MediaItem.status == ItemStatus.SEARCHING,
        MediaItem.error_message == OP_APPROVAL,
    )


async def _end(session: Any, item: Any, **values: Any) -> None:
    """Write the end of the approval the worker holds. ``ClaimLost`` when somebody decided meanwhile: then nothing is told."""
    moved = await session.execute(_claimed(item.id).values(**{**retry.CLEARED, **values}).returning(MediaItem.id))
    if moved.scalar_one_or_none() is None:
        raise retry.ClaimLost(f"item {item.id}")


def _emit(kind: str, item: Any, target: str, **payload: Any) -> None:
    events.emit(
        kind, item.id, title=getattr(item, "title", None),
        media_type=_type_name(getattr(item, "media_type", None)), target=target, **payload,
    )


def no_target_reason(media_type: Any, config: Config | None = None) -> str | None:
    """Why nothing can take this type, when ``deliver`` does not say ``none`` for it. Else None.

    ``none`` is a decision: record the approval and fetch nothing. A type the
    map leaves out is more likely a gap in the file than a decision.
    """
    config = config or settings.config
    name = _type_name(media_type)
    if target_for(media_type, config) != NONE or name in config.deliver:
        return None
    if name == "unknown":
        return (
            "its type could not be read, and deliver sends no type to the download client, "
            "the only target that takes an item without one"
        )
    return f"deliver lists no target for {name}"


async def _no_target(item: Any, why: str) -> str:
    """A type ``deliver`` leaves out: the item goes back to a person, and can be approved again.

    Never completed: a completed item cannot be approved again or rejected,
    and it holds every later post of the title as a duplicate.
    """
    message = (
        f"Not delivered: {why}. List the type under deliver (none for a type that is only "
        "decided), then approve the item again"
    )
    async with async_session() as session:
        await _end(session, item, status=ItemStatus.ERROR, error_message=message)
        await session.commit()
    _emit(events.DELIVERY_FAILED, item, NONE, reason=why)
    _emit(events.NEEDS_YOU, item, NONE, reasons=[message])
    log.warning("Item %d ('%s') was not delivered: %s", item.id, item.title, why)
    return ERROR


async def _not_delivered(item: Any) -> str:
    name = _type_name(item.media_type)
    why = f"not delivered: deliver says none for {name}"
    async with async_session() as session:
        row = await session.get(MediaItem, item.id)
        await _end(
            session, item, status=ItemStatus.COMPLETED, error_message=None, reasons=_with_reasons(row, [why]))
        await session.commit()
    # The post's own torrent is not needed: nothing is added anywhere.
    ingest.forget_torrent(item.id)
    _emit(events.COMPLETED, item, NONE, note=why)
    log.info("Item %d ('%s') %s", item.id, item.title, why)
    return NOT_DELIVERED


async def _failed(item: Any, target: str, problem: str, **values: Any) -> str:
    """The target would not take it: the item goes back to a person, with why."""
    # The download client's path asks Prowlarr and the trackers too, and the problem names which it was.
    message = f"{'Download' if target == QBITTORRENT else f'{LABELS[target]} delivery'} failed: {problem}"
    async with async_session() as session:
        await _end(session, item, status=ItemStatus.ERROR, error_message=message, **values)
        await forget_marks(session, [item.id])
        await session.commit()
    _emit(events.DELIVERY_FAILED, item, target, reason=problem)
    _emit(events.NEEDS_YOU, item, target, reasons=[message])
    log.warning("Delivery of item %d ('%s') to %s failed: %s", item.id, item.title, target, problem)
    return ERROR


async def _deliver_remote(item: Any, target: str, config: Config) -> str:
    label = LABELS[target]
    async with async_session() as session:
        row = await session.get(MediaItem, item.id)
    try:
        if not item.tmdb_id:
            raise DeliveryError(
                f"the item has no TMDB id, and {label} is given a title by it "
                "(integrations.tmdb must be on, and must have found the title)"
            )
        overruled = _check_identity(row, label)
        if (too_much := whole_series_for(row, config) if row is not None else None) and not _told_of_whole_series(row):
            # The card says it from here on, so the next approval is of just that.
            return await _failed(
                item, target, f"{too_much}. Approve the item yourself to order it all, or reject it",
                signals={**(row.signals or {}), META_EPISODE: too_much},
            )
        retry.not_while_down(label)
        handed = await _HAND_OVER[target](item, config)
    except HandoverError as exc:
        return await _not_now(item, target, exc)

    notes = [overruled] if overruled else []
    if too_much:
        notes.append(f"sent on a person's approval: {too_much}")
    elif (
        row is not None and _type_name(row.media_type) == "series" and target in (SONARR, SEERR)
        and not handed.in_library
        # A mark that is still there: an add was sent, and nobody knows whose the entry is.
        and (handed.created or handed.asked_again or await _marked(item, target))
    ):
        # Older items can keep the episode in the season field alone.
        season = (row.season or "").upper()
        episode = episode_of(row) or (season if re.match(r"S\d+\s*E\d", season) else "")
        if len(re.findall(r"E\d", episode)) > 1:
            notes.append(f"it is only episodes {episode}, and {label} was asked for the whole season")
        elif episode:
            notes.append(f"it is one episode ({episode}), and {label} was asked for its whole season")
    own = own_torrent_of(row, item, config)
    if own:
        notes.append(f"delivered by title: {label} picks its own release, not the {own}")
    if handed.in_library:
        notes.append(f"already in the library ({label})")
    if handed.asked_again:
        notes.append(_ASKED_AGAIN)
    return await _record_handed(item, target, handed, notes, by_title=bool(own))


async def _not_now(item: Any, target: str, exc: HandoverError) -> str:
    """A hand-over that did not happen: tried again later when that can help, up to ``retry.TRIES`` times."""
    return await (_retry_later(item, exc, target) if exc.again else _failed(item, target, str(exc)))


def held_by(row: Any, op: str) -> bool:
    """Whether the item is still claimed by the operation ``op``."""
    return row is not None and (row.status, row.error_message) == (ItemStatus.SEARCHING, op)


async def answered_late(
    session: Any, item_id: int, item: Any, dl: Any, same: bool, write: Callable[[Download], None],
) -> bool:
    """Whether to undo an add that was answered after its item was taken from the worker.

    The rejection of an item could not take back what was not there yet, and
    an item that goes on with something else needs no second one: both are
    True. ``same`` says that the row names this very add already. Otherwise,
    and when it is only a mark, the row gets it (``write``) as an add whose
    end nobody recorded, which is where the next try takes it up and a
    rejection takes it back.
    """
    if item is None or item.status == ItemStatus.REJECTED:
        return True
    live = (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING, DownloadStatus.COMPLETED)
    if dl is not None and dl.status in live and not (same and _in_doubt(dl)):
        return not same
    if dl is None:
        dl = Download(media_item_id=item_id)
        session.add(dl)
    write(dl)
    dl.status, dl.started_at = DownloadStatus.PENDING, retry.now()
    return False


async def _undo(item_id: int, origin_key: str | None, target: str, remote_id: Any, handed: Handed) -> None:
    """Take back what this very hand-over did, as a rejection does."""
    if handed.asked_again:
        await _rejected_meanwhile(item_id, remote_id, handed.created)
    elif request_kind(origin_key):
        await decline_for(item_id, origin_key)
    elif handed.created:
        await take_back(item_id, target, str(remote_id), True, handed.changes)


async def _record_handed(
    item: Any, target: str, handed: Handed, notes: list[str], *, by_title: bool = False,
) -> str:
    """Write what a hand-over did: the download row a poll reads, the item's status, the event."""
    from vettarr.searcher import search_service

    label = LABELS[target]
    now = datetime.now(timezone.utc)
    # A dry run's delivery is marked: the poll finds it done (`poll`).
    remote = dryrun.mark(handed.remote_id) if dryrun.active() else handed.remote_id
    async with async_session() as session:
        row = await session.get(MediaItem, item.id, with_for_update=True)
        if not handed.in_library and (unchecked := search_service.unchecked_files(row, by_title=True)):
            notes = [*notes, unchecked]
        values: dict[str, Any] = {"error_message": None, **(_asked_again(0) if handed.asked_again else retry.CLEARED)}
        if notes:
            values["reasons"] = _with_reasons(row, notes)
        dl = (
            await session.execute(select(Download).where(Download.media_item_id == item.id))
        ).scalar_one_or_none()
        if not held_by(row, OP_APPROVAL):
            same = dl is not None and dl.delivery_target == target and dl.remote_id in (None, str(remote))
            undo = not handed.in_library and await answered_late(
                session, item.id, row, dl, same,
                lambda late: record_delivery(late, target, remote, handed.created, handed.changes),
            )
            await session.commit()
            if undo:
                await _undo(item.id, getattr(row, "origin_key", None), target, remote, handed)
            raise retry.ClaimLost(f"item {item.id}")
        if handed.in_library:
            values["status"] = ItemStatus.COMPLETED
            if dl is not None:
                # What an earlier delivery left there. The page would go on saying that it failed.
                same = dl.delivery_target == target and (
                    handed.remote_id is None or str(handed.remote_id) == dl.remote_id
                )
                dl.status = DownloadStatus.COMPLETED if same else DownloadStatus.CANCELLED
                dl.progress, dl.completed_at = (1.0, now) if same else (0.0, None)
        else:
            if dl is None:
                dl = Download(media_item_id=item.id)
                session.add(dl)
            dl.torrent_search_id = None
            dl.magnet_url = None
            dl.download_url = None
            dl.category = None
            record_delivery(dl, target, remote, handed.created, handed.changes)
            dl.status = DownloadStatus.DOWNLOADING
            dl.progress = 0.0
            dl.started_at = now
            values["status"] = ItemStatus.DOWNLOADING
        await session.execute(_claimed(item.id).values(**values))
        await session.commit()

    remote_id = str(handed.remote_id) if handed.remote_id is not None else None
    if handed.in_library:
        # The files are there, so the post's own torrent is not needed. A
        # delivery that only started keeps it until the files arrive
        # (`arrived`): the target can still decline, fail or find nothing.
        ingest.forget_torrent(item.id)
        _emit(events.COMPLETED, item, target, remote_id=remote_id, note=notes[-1])
        log.info("Item %d ('%s') is already in the library (%s)", item.id, item.title, label)
        return IN_LIBRARY
    _emit(events.DELIVERED, item, target, remote_id=remote_id, by_title=by_title, created=handed.created)
    log.info("Item %d ('%s') delivered to %s (id %s)", item.id, item.title, label, remote_id)
    return DELIVERED


async def _error_of(item_id: int) -> str | None:
    async with async_session() as session:
        row = await session.get(MediaItem, item_id)
    return getattr(row, "error_message", None)


async def deliver(
    item: Any,
    config: Config | None = None,
    *,
    download_client: Callable[[Any], Awaitable[str]],
) -> str:
    """Hand an approved item to the target ``deliver`` names for its type.

    ``item`` is the worker's ``ItemRef``. ``download_client`` is the path to
    the download client, run as it is when the target is ``qbittorrent``.
    Answers 'downloading', 'no_match' or 'error' from that path, and
    ``DELIVERED``, ``IN_LIBRARY``, ``NOT_DELIVERED`` or ``ERROR`` from the
    others, and ``RETRY_LATER`` from both when something did not answer. The
    item's row is written by the time it returns.

    An item that is a Seerr request (a ``seerr`` source made it) is not sent
    anywhere by ``deliver``: its request is approved in Seerr. That answers
    ``DELIVERED``, ``ERROR``, ``DECIDED_ELSEWHERE`` or ``RETRY_LATER``. The same
    goes for an AudioBookRequest request, which AudioBookRequest is asked to
    download, and which answers 'no_match' when it found no release.

    Raises ``retry.ClaimLost`` when the item was taken from the worker before
    the target answered, with what the hand-over added undone or on record.

    ``none`` completes the item with nothing fetched. A type the map does
    not list at all is not completed: it comes back to a person (``ERROR``).
    """
    config = config or settings.config
    asked = seerr_api.request_of(getattr(item, "origin_key", None))
    if asked is not None:
        # A Seerr request: its delivery is Seerr itself, whatever `deliver` says for the type.
        return await _answer_request(item, asked[1], config)
    book = abreq_api.request_of(getattr(item, "origin_key", None))
    if book is not None:
        return await _answer_abreq(item, book[1], config)
    target = target_for(item.media_type, config)
    await _leave_target(item, target)
    if target == QBITTORRENT:
        try:
            retry.not_while_down(LABELS[target])
            result = await download_client(item)
        except HandoverError as exc:
            return await _not_now(item, target, exc)
        if result == "downloading":
            _emit(events.DELIVERED, item, target)
        elif result == "error":
            # That path wrote why on the item.
            reason = await _error_of(item.id) or "the download client did not take it"
            _emit(events.DELIVERY_FAILED, item, target, reason=reason)
            _emit(events.NEEDS_YOU, item, target, reasons=[reason])
        return result
    if target == NONE:
        unlisted = no_target_reason(item.media_type, config)
        if unlisted:
            return await _no_target(item, unlisted)
        return await _not_delivered(item)
    return await _deliver_remote(item, target, config)


# --- an item that is a Seerr request ----------------------------------------

# The statuses an item waits for a decision in, and so the ones a decision
# taken in Seerr may still be written on.
_UNDECIDED = (ItemStatus.PENDING_REVIEW, ItemStatus.AWAITING_DATA)


#: How far apart Seerr's date of a request and the item's own may be and still be the same request.
_SAME_MOMENT = timedelta(seconds=1)


def same_request(item: Any, request: dict[str, Any]) -> bool:
    """Whether the request Seerr has under an id is the one this item was made from.

    Seerr numbers its requests from 1 again when its database starts again:
    a reinstall, an older backup put back, another Seerr behind the same
    address. The id alone then names somebody else's request. An item knows
    two more things about its own: the title's TMDB id, in the link its text
    carries, and when it was asked for. Either one differing makes it
    another request.
    """
    link = ingest.tmdb_link(getattr(item, "raw_text", None))
    if link is not None:
        media = request.get("media") if isinstance(request.get("media"), dict) else {}
        kind = request.get("type") or media.get("mediaType")
        if kind != link[0] or str(media.get("tmdbId")) != str(link[1]):
            return False
    asked_at, posted_at = seerr_api.created_at(request), getattr(item, "posted_at", None)
    if asked_at is not None and isinstance(posted_at, datetime):
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)
        return abs(asked_at - posted_at) <= _SAME_MOMENT
    return True


async def request_status(client: SeerrClient, request_id: int, item: Any = None) -> int | None:
    """Seerr's status of the request an item is.

    None once it is gone from Seerr, which it also is when Seerr has given
    its id to another request (``same_request``): nothing this item decides
    is carried out on that one.
    """
    request = await client.get_request(request_id)
    if not isinstance(request, dict) or (item is not None and not same_request(item, request)):
        return None
    return request.get("status")


async def _retry_later(item: Any, exc: HandoverError, target: str, *, unlimited: bool = False) -> str:
    """Something did not answer: the item stays approved, and the worker comes back to it.

    Never completed, and an error only after ``retry.TRIES`` tries: then a
    person is told. An approval of a Seerr or AudioBookRequest request is
    ``unlimited``. The request still waits there and only this app knows that
    it was approved, so the item keeps asking.

    A service another item has just found down uses up no try of this one.
    """
    problem, label = str(exc), LABELS[target]
    async with async_session() as session:
        row = await session.get(MediaItem, item.id)
    tries = retry.counts(row)[1]
    left = retry.down_for(exc.down) if exc.down else 0.0
    if left:
        values = retry.wait_it_out(row, max(left, exc.retry_after or 0.0))
    else:
        if exc.down:
            retry.note_down(exc.down, exc.retry_after)
        values = retry.try_again(row, exc.retry_after)
        tries += 1
    if unlimited:
        message = f"{label} could not be told yet ({problem}). Its request is still pending there; this is tried again"
    elif left:
        message = f"Not delivered yet: {problem}. This waits until it answers"
    elif tries >= retry.TRIES and exc.hold:
        from vettarr.searcher import search_service

        return await search_service.hold(item, f"{problem}, and it was asked {tries} times. {exc.hold}")
    elif tries >= retry.TRIES:
        return await _failed(item, target, f"{problem}. It was tried {tries} times; approve the item to try again")
    else:
        message = f"Not delivered yet: {problem}. This is tried again (try {tries} of {retry.TRIES})"
    async with async_session() as session:
        await _end(session, item, status=ItemStatus.APPROVED, error_message=message, **values)
        await session.commit()
    if unlimited and tries == 1 and not left:
        # Once an outage, not once a try.
        _emit(events.DELIVERY_FAILED, item, target, reason=problem, retrying=True)
    log.warning(
        "Item %d was not handed to %s (try %d, next at %s): %s",
        item.id, label, tries, values["retry_after"].isoformat(timespec="seconds"), problem,
    )
    return RETRY_LATER


async def no_release(item_id: int) -> None:
    """An approved item nothing has a release of: it is asked for again tomorrow, ``retry.ASKS`` times in all.

    Only one the worker still holds: a person who acted on it since has the
    last word. The status and the next date are one write, because an item in
    ``NO_MATCH`` with no date is never asked for again. The event says it the
    first and the last time.
    """
    async with async_session() as session:
        row = await session.get(MediaItem, item_id, with_for_update=True)
        if not held_by(row, OP_APPROVAL):
            return
        # With no title there is nothing to ask for.
        values = retry.ask_tomorrow(row) if row.title else dict(retry.CLEARED)
        asks = retry.counts(row)[0] + 1
        kind = request_kind(row.origin_key)
        why = _ABREQ_NOTHING if kind == ABREQ else "no release was found"
        last = values["retry_after"] is None
        then = (
            f"after {asks} tries it is not asked for again by itself. Approve the item to ask again"
            if last else f"it is asked for again in a day (try {asks} of {retry.ASKS})"
        )
        await session.execute(_claimed(item_id).values(
            status=ItemStatus.NO_MATCH, error_message=f"{why[0].upper()}{why[1:]}; {then}", **values,
        ))
        await session.commit()
    if asks == 1 or last:
        _emit(events.DELIVERY_FAILED, row, kind or QBITTORRENT, reason=f"{why}; {then}", retrying=not last, no_release=True)


#: How many items one hour asks for a release again: after a long stop every day is over at once.
_ASKS_AN_HOUR = 10


async def resume_asking(session: Any) -> None:
    """Make the items due whose daily asking a stop of an older version dropped: ``NO_MATCH`` with no date.

    Only what shows that the asking went on: a count short of the last ask,
    or the worker's own claim still on the item. A bare row is left: one from
    before there was a daily asking looks just like it.
    """
    await session.execute(
        update(MediaItem)
        .where(
            MediaItem.status == ItemStatus.NO_MATCH, MediaItem.reviewed_at.is_not(None),
            MediaItem.retry_after.is_(None), MediaItem.title.is_not(None),
            or_(MediaItem.retry_count < retry.last_ask(), MediaItem.error_message == OP_APPROVAL),
        )
        .values(retry_after=retry.now())
    )


async def ask_for_releases() -> int:
    """Hand the worker the items whose day is over and that still have no release, a few at a time. How many.

    Only what a decision approved (``reviewed_at``): a person's own search
    leaves items in ``NO_MATCH`` that nobody approved. One whose title another
    post was approved for since is not asked for beside it (``pipeline.ask_or_leave``).
    """
    from vettarr import pipeline

    async with async_session() as session:
        due = (await session.execute(
            select(MediaItem)
            .where(
                MediaItem.status == ItemStatus.NO_MATCH,
                MediaItem.reviewed_at.is_not(None),
                MediaItem.retry_after <= retry.now(),
            )
            .order_by(MediaItem.retry_after, MediaItem.id)
            .limit(_ASKS_AN_HOUR)
            .with_for_update(skip_locked=True)
        )).scalars().all()
        asked, tell = await pipeline.ask_or_leave(session, due)
        await session.commit()
    await tell()
    return asked


_APPROVED_IN_SEERR = f"{DECIDED_IN_SEERR}: its request was approved there"
# What a rejection of the item wrote when its decline went through, and what
# an approval that comes after it says: the decline was this app's own.
_DECLINED = "Its Seerr request was declined."
# What a rejection writes under dry_run: Seerr was not told, and the request
# still waits there. The source's poll leaves it alone once this is said.
_WOULD_DECLINE = "Dry run: its Seerr request would have been declined; nothing was sent, and it still waits in Seerr."
_DECLINED_HERE = (
    "its Seerr request was declined when this item was rejected. Seerr approves no declined "
    "request, so it has to be asked for again"
)


def _declined_here(row: Any) -> bool:
    """Whether the item's own rejection is what declined its request."""
    return any(
        r["kind"] == REASON_KIND and r["text"] == f"rejected: {_DECLINED}" for r in _with_reasons(row, [])
    )


def _decided(status: int | None) -> str:
    """The reason for a request somebody declined or removed in Seerr."""
    if status is None:
        return f"{DECIDED_IN_SEERR}: its request was removed there"
    return (
        f"{DECIDED_IN_SEERR}: its request is declined there. Seerr approves no declined "
        "request, so it has to be asked for again"
    )


def _approved_before(row: Any) -> list[str]:
    """What an item keeps of a person's approval once the request's own app declined it: `reviewed_at` is then about that."""
    elsewhere = {_APPROVED_IN_SEERR, _ABREQ_DOWNLOADED_THERE} & {r["text"] for r in _with_reasons(row, [])}
    return ["a person had approved it here before that"] if _approved_by_a_person(row) and not elsewhere else []


async def _answer_request(item: Any, request_id: int, config: Config) -> str:
    """Carry out the approval of an item that is a Seerr request.

    The request is read first and approved only while it is still pending.
    One that somebody approved in Seerr meanwhile is waited on like any
    delivery, and one that was declined or removed there rejects the item:
    in both cases nothing is sent, and the item says who decided.

    Seerr approves as its admin here (no ``X-API-User``): deciding a request
    takes the manage-requests permission.
    """
    client = client_for(SEERR, config)
    if client is None:
        return await _failed(item, SEERR, "integrations.seerr is off, so its request cannot be approved")
    async with async_session() as session:
        row = await session.get(MediaItem, item.id)
    ours = asked_again = False
    try:
        retry.not_while_down(LABELS[SEERR])
        status = await request_status(client, request_id, row)
        if status == seerr_api.REQUEST_PENDING:
            try:
                await client.approve(request_id)
            except DeliveryError as exc:
                if exc.status not in (404, 409):
                    raise
                # Somebody decided it between the two calls.
                status = await request_status(client, request_id, row)
            else:
                ours, status = True, seerr_api.REQUEST_APPROVED
        elif status == seerr_api.REQUEST_FAILED:
            try:
                await client.retry(request_id)
            except DeliveryError as exc:
                if exc.status not in (404, 409):
                    raise
                # Somebody retried or removed it between the two calls.
                status = await request_status(client, request_id, row)
            else:
                asked_again = True
    except HandoverError as exc:
        if exc.again:
            return await _retry_later(item, exc, SEERR, unlimited=True)
        return await _failed(item, SEERR, str(exc))
    if status == seerr_api.REQUEST_PENDING:
        return await _failed(item, SEERR, "Seerr would not approve the request, and it is still pending there")

    if status is None or status == seerr_api.REQUEST_DECLINED:
        reason = _decided(status)
        if status == seerr_api.REQUEST_DECLINED and _declined_here(row):
            # A person approved an item the policy had rejected: nobody in Seerr declined it.
            reason = _DECLINED_HERE
        async with async_session() as session:
            await _end(
                session, item, status=ItemStatus.REJECTED, error_message=reason[0].upper() + reason[1:],
                reviewed_at=datetime.now(timezone.utc), reasons=_with_reasons(row, [*_approved_before(row), reason]),
            )
            await session.commit()
        _emit(events.DECLINED, item, SEERR, remote_id=str(request_id), reason=reason)
        log.info("Item %d ('%s'): %s", item.id, item.title, reason)
        return DECIDED_ELSEWHERE
    note = "its Seerr request was approved" if ours else _ASKED_AGAIN if asked_again else _APPROVED_IN_SEERR
    # Not this item's making: the request was there first, so a later
    # rejection takes nothing back from Seerr.
    return await _record_handed(item, SEERR, Handed(remote_id=request_id, asked_again=asked_again), [note])


_ASKED_AGAIN = "Seerr had failed to hand its request on, and was asked again"
#: The wait after each time Seerr is asked again to hand a failed request on.
#: The first is asked at once, and a person is told when the last wait is over.
_SEERR_WAITS = (timedelta(hours=1), timedelta(hours=6), timedelta(minutes=15))


def _asked_again(tries: int) -> dict[str, Any]:
    """The retry columns once Seerr was asked again, after ``tries`` earlier times."""
    return {"retry_count": tries + 1, "retry_after": retry.now() + _SEERR_WAITS[tries]}


async def ask_seerr_again(download: Any, state: RemoteState) -> RemoteState:
    """Have Seerr hand a FAILED request on again, when it is time. What is left of ``state`` after it.

    Three times, with the waits of ``_SEERR_WAITS``; then the failure stands
    and a person is told. Raises ``DeliveryError`` when Seerr cannot be asked,
    which counts as no try.

    The try is taken on the item before Seerr is asked, so of a poll and a
    webhook that both see the request failed only one asks. No lock is held
    while Seerr answers: a person's click never waits for it. An item
    rejected in that time takes back a request it made itself.
    """
    async with async_session() as session:
        item = await session.get(MediaItem, download.media_item_id)
    tries = getattr(item, "retry_count", None) or 0
    after = getattr(item, "retry_after", None)
    if item is None or item.status != ItemStatus.DOWNLOADING or (after is not None and after > retry.now()):
        return RemoteState()
    if tries >= len(_SEERR_WAITS):
        return replace(state, problem=(
            f"{state.problem}, and asking it again {tries} times did not help. "
            "Look at the request in Seerr, then approve the item again"
        ))
    before, taken = {"retry_count": item.retry_count, "retry_after": after}, _asked_again(tries)
    if not await _swap_try(download, before, taken):
        return RemoteState()
    try:
        await client_for(SEERR).retry(state.failed_request)
    except DeliveryError as exc:
        await _swap_try(download, taken, before)
        if exc.maybe:
            await _rejected_meanwhile(item.id, state.failed_request, download.created_torrent)
        if exc.again:
            raise
        if exc.status == 409:
            # It is not failed any more: the next check reads what it is.
            return RemoteState()
        return replace(state, problem=f"{state.problem}, and it could not be asked again: {exc}")
    async with async_session() as session:
        # None when it was deleted while Seerr answered.
        row = await session.get(MediaItem, item.id, with_for_update=True)
        if row is not None and row.status == ItemStatus.DOWNLOADING and await _is_live(session, download):
            row.reasons = _with_reasons(row, [_ASKED_AGAIN])
        await session.commit()
    await _rejected_meanwhile(item.id, state.failed_request, download.created_torrent)
    log.info("Item %d: %s (%d of %d)", item.id, _ASKED_AGAIN, tries + 1, len(_SEERR_WAITS))
    return RemoteState()


async def _is_live(session: Any, download: Any) -> bool:
    """Whether the row is still the live delivery it was read as (``same_delivery``)."""
    found = await session.execute(
        select(Download.id).where(*same_delivery(download), Download.status == DownloadStatus.DOWNLOADING)
    )
    return found.scalar_one_or_none() is not None


async def _swap_try(download: Any, before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Write the retry columns, if this delivery is still the item's live one and they are what was read."""
    async with async_session() as session:
        await session.get(MediaItem, download.media_item_id, with_for_update=True)
        if not await _is_live(session, download):
            return False
        moved = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.id == download.media_item_id, MediaItem.status == ItemStatus.DOWNLOADING,
                *(getattr(MediaItem, name).is_(None) if value is None else getattr(MediaItem, name) == value
                  for name, value in before.items()),
            )
            .values(**after)
            .returning(MediaItem.id)
        )
        done = moved.scalar_one_or_none() is not None
        await session.commit()
    return done


async def _rejected_meanwhile(item_id: int, request_id: Any, created: bool) -> None:
    """Settle a request Seerr was asked to hand on again when its item was rejected in that moment.

    The rejection found it failed and had nothing to take back. It is
    approved again now, and only a delete undoes that. A request this item
    did not make (``created``) is never deleted: the item says what happened.
    """
    async with async_session() as session:
        row = await session.get(MediaItem, item_id)
    if row is None or row.status != ItemStatus.REJECTED:
        return
    if not created:
        await _note_taken_back(item_id, TakenBack(
            "Seerr had just been asked for it again, so a download may have started. The request is not this "
            "item's, so it is left in Seerr: look there."
        ), SEERR, str(request_id))
        return
    try:
        await client_for(SEERR).remove(request_id)
    except DeliveryError as exc:
        taken = TakenBack(
            f"Seerr had just been asked for it again, and its request could not be removed: {exc}. Delete it in Seerr.",
            failed=True,
        )
    else:
        taken = TakenBack(
            "Its Seerr request was removed after all. Seerr had just been asked for it again, so a download may "
            "have started: look in Seerr's own Radarr or Sonarr."
        )
    await _note_taken_back(item_id, taken, SEERR, str(request_id))


_GONE = "Its Seerr request was already gone from Seerr."
_NOT_PENDING = "Its Seerr request is no longer pending, so it stays as it is in Seerr."


@asynccontextmanager
async def _still_rejected(item_id: int):
    """Hold the item's row while a decline is sent, and say whether it is still rejected.

    A poll reads every item's status before its loop, and a person can
    approve a policy rejection while the loop awaits other books. The row
    lock makes that approval wait until the decline is sent, and the status
    is read again under it, so a decline never goes out for an item a person
    approved first.
    """
    async with async_session() as session:
        row = await session.get(MediaItem, item_id, with_for_update=True)
        yield row is not None and row.status == ItemStatus.REJECTED
        await session.commit()


async def decline_request(
    item_id: int, request_id: int, config: Config | None = None,
) -> TakenBack:
    """Decline in Seerr the request a rejected item is, and write on the item what that did.

    Only a pending request is declined. The request is read first and the
    decline is sent only while it still waits: Seerr itself refuses to
    decline a request that is no longer pending since 3.5.0, and before
    that it set whatever it was told. One that is no longer pending
    (somebody decided it there, or this app approved it before the item was
    rejected) stays as it is, and the answer says so. When Seerr cannot be
    told, the request still waits there: the source's next poll finds it
    pending beside a rejected item and declines it then.
    """
    client = client_for(SEERR, config)
    if client is None:
        taken = TakenBack("Seerr is off, so its request could not be declined and still waits there.", failed=True)
    else:
        async with async_session() as session:
            row = await session.get(MediaItem, item_id)
        try:
            async with _still_rejected(item_id) as rejected:
                if not rejected:
                    return NOT_REJECTED
                status = await request_status(client, request_id, row)
                if status == seerr_api.REQUEST_PENDING:
                    await client.decline(request_id)
        except DeliveryError as exc:
            if exc.status == 404:
                taken = TakenBack(_GONE)
            elif exc.status == 409:
                taken = TakenBack(_NOT_PENDING)
            else:
                log.warning("Could not decline the Seerr request of item %d: %s", item_id, exc)
                taken = TakenBack(
                    f"Seerr could not be told, and its request still waits there: {exc}. "
                    "It is declined at the next poll that reaches Seerr.",
                    failed=True,
                )
        else:
            if status is None:
                taken = TakenBack(_GONE)
            elif status != seerr_api.REQUEST_PENDING:
                taken = TakenBack(_NOT_PENDING)
            else:
                taken = TakenBack(_WOULD_DECLINE if dryrun.active() else _DECLINED)
    await _note_taken_back(item_id, taken, SEERR, str(request_id))
    return taken


async def declined_by_dry_run(item_id: int) -> bool:
    """Whether a dry run already recorded the decline of this item's Seerr request.

    Seerr was not told, so it still lists the request as pending: the
    source's poll would otherwise decline it again at every poll.
    """
    async with async_session() as session:
        row = await session.get(MediaItem, item_id)
    return row is not None and any(
        r["kind"] == REASON_KIND and r["text"] in (f"rejected: {_WOULD_DECLINE}", f"rejected: {_ABREQ_WOULD_DELETE}")
        for r in _with_reasons(row, [])
    )


async def reflect_request(item_id: int, status: int | None) -> str | None:
    """Write on an item that still waits here what somebody decided about its request in Seerr.

    ``status`` is Seerr's own for the request, None when it is gone. A
    request declined or removed there rejects the item. One approved there
    approves it, and the worker then waits for Seerr's files without sending
    anything. Nothing is ever sent to Seerr from here: whoever decided there
    is not argued with. Answers 'rejected', 'approved' or None when the item
    had moved on.
    """
    if status == seerr_api.REQUEST_PENDING:
        return None
    declined = status is None or status == seerr_api.REQUEST_DECLINED
    return await _reflect(item_id, declined, _decided(status) if declined else _APPROVED_IN_SEERR, SEERR)


async def _reflect(
    item_id: int, declined: bool, reason: str, target: str, approvable: Iterable[ItemStatus] = _UNDECIDED,
) -> str | None:
    """Write a decision taken in the app a request came from on an item that still waits here.

    ``approvable`` are the statuses an approval taken there moves an item from.
    """
    now = datetime.now(timezone.utc)
    async with async_session() as session:
        row = await session.get(MediaItem, item_id)
        if row is None:
            return None
        if declined:
            held = list(REVIEWABLE_STATUSES)
            values: dict[str, Any] = {
                "status": ItemStatus.REJECTED, "error_message": reason[0].upper() + reason[1:],
            }
        else:
            held = list(approvable)
            values = {"status": ItemStatus.APPROVED, "error_message": None}
        values.update(retry.CLEARED)
        moved = await session.execute(
            update(MediaItem)
            .where(MediaItem.id == item_id, MediaItem.status.in_(held))
            .values(reviewed_at=now, reasons=_with_reasons(row, [reason]), **values)
            .returning(MediaItem.id)
        )
        written = moved.scalar_one_or_none() is not None
        await session.commit()
    if not written:
        return None
    if declined:
        events.emit(
            events.DECLINED, item_id, title=getattr(row, "title", None),
            media_type=_type_name(getattr(row, "media_type", None)), target=target, reason=reason,
        )
    log.info("Item %d: %s", item_id, reason)
    return "rejected" if declined else "approved"


# --- an item that is an AudioBookRequest request -------------------------------

_ABREQ_DOWNLOADED_THERE = f"{DECIDED_IN_ABREQ}: the book was downloaded there"
_ABREQ_REMOVED = f"{DECIDED_IN_ABREQ}: its request was removed there"
# What a rejection writes when its delete went through. The source's poll
# reads it: a request for the book listed after it is somebody asking again.
ABREQ_DELETED = "Its AudioBookRequest request was deleted."
_ABREQ_WOULD_DELETE = (
    "Dry run: its AudioBookRequest request would have been deleted; nothing was sent, and it still waits there."
)
_ABREQ_GONE = "Its AudioBookRequest request was already gone."
_ABREQ_ALREADY = "AudioBookRequest already downloaded the book, and cannot take a download back; it stays as it is there."
_ABREQ_DELETED_HERE = (
    "its AudioBookRequest request was deleted when this item was rejected, so the book has to be "
    "asked for again in AudioBookRequest"
)
_ABREQ_NOTHING = (
    "AudioBookRequest found no release it would download, or was already searching for the book, "
    "and the request still waits there"
)


def declined_there(row: Any) -> str | None:
    """The app a request came from, for an item that is rejected because it was declined or removed there."""
    said = str(getattr(row, "error_message", None) or "").lower()
    if row.status != ItemStatus.REJECTED:
        return None
    by = ((DECIDED_IN_SEERR, SEERR), (DECIDED_IN_ABREQ, ABREQ))
    return next((LABELS[app] for start, app in by if said.startswith(f"{start.lower()}:")), None)


def deleted_here(row: Any) -> bool:
    """Whether the item's own rejection deleted its AudioBookRequest request."""
    return row is not None and any(
        r["kind"] == REASON_KIND and r["text"] == f"rejected: {ABREQ_DELETED}" for r in _with_reasons(row, [])
    )


#: What an item says once its request has left AudioBookRequest, whoever
#: removed it: this app's delete, the user, or an ABR admin.
_ABREQ_LEFT = frozenset({
    f"rejected: {ABREQ_DELETED}", f"rejected: {_ABREQ_GONE}", _ABREQ_REMOVED, _ABREQ_DELETED_HERE,
})


def abreq_request_left(row: Any) -> bool:
    """Whether the item's AudioBookRequest request is known to be gone, so a later one for the book is new.

    False for a rejection whose delete failed, was only a dry run, or was
    never sent: the request it rejected may still be the one ABR lists.
    """
    return row is not None and any(
        r["kind"] == REASON_KIND and r["text"] in _ABREQ_LEFT for r in _with_reasons(row, [])
    )


async def _abreq_entry(client: AbreqClient, origin_key: str | None, asin: str) -> dict[str, Any] | None:
    """The book's entry, or None when it is gone, or when a newer item stands for it."""
    if abreq_api.retired(origin_key):
        return None
    return await client.entry(asin)


async def _answer_abreq(item: Any, asin: str, config: Config) -> str:
    """Carry out the approval of an item that is an AudioBookRequest request: the book is downloaded there.

    The book is read first. One nobody asks for any more rejects the item;
    one already downloaded there is recorded as handed over, with nothing
    sent. Otherwise AudioBookRequest is asked to download it, and the book
    is read again, because that call answers the same whether a release was
    grabbed or none was found. A book with no release yet answers
    ``NO_MATCH`` and is asked for again once a day (``no_release``); one whose
    download failed there goes back to a person.
    """
    client = client_for(ABREQ, config)
    if client is None:
        return await _failed(item, ABREQ, "integrations.abreq is off, so its request cannot be carried out")
    async with async_session() as session:
        row = await session.get(MediaItem, item.id)
    origin_key = getattr(row, "origin_key", None) or getattr(item, "origin_key", None)
    ours = False
    refused: DeliveryError | None = None
    try:
        retry.not_while_down(LABELS[ABREQ])
        entry = await _abreq_entry(client, origin_key, asin)
        if entry is not None and not abreq_api.fulfilled(entry):
            try:
                await client.auto_download(asin)
            except DeliveryError as exc:
                if exc.status is None or exc.status in (429, 502, 503, 504):
                    raise
                # Refused, or failed after the grab (a notification of its own
                # that failed): the flag says which.
                refused = exc
            ours = True
            if dryrun.active():
                # Nothing was sent; it is recorded as if the download had started.
                entry = {"book": {"asin": asin, "downloaded": True}}
            else:
                entry = await client.entry(asin)
    except HandoverError as exc:
        if exc.again:
            return await _retry_later(item, exc, ABREQ, unlimited=True)
        return await _failed(item, ABREQ, str(exc))

    if entry is None:
        reason = _ABREQ_DELETED_HERE if deleted_here(row) else _ABREQ_REMOVED
        async with async_session() as session:
            await _end(
                session, item, status=ItemStatus.REJECTED, error_message=reason[0].upper() + reason[1:],
                reviewed_at=datetime.now(timezone.utc), reasons=_with_reasons(row, [*_approved_before(row), reason]),
            )
            await session.commit()
        _emit(events.DECLINED, item, ABREQ, remote_id=asin, reason=reason)
        log.info("Item %d ('%s'): %s", item.id, item.title, reason)
        return DECIDED_ELSEWHERE
    if not abreq_api.fulfilled(entry):
        if refused is not None:
            return await _not_now(item, ABREQ, refused)
        said = str(entry.get("download_error") or "").strip()
        return await _failed(item, ABREQ, said[:200]) if said else NO_MATCH
    note = "AudioBookRequest started the download" if ours else _ABREQ_DOWNLOADED_THERE
    # Never this item's making to undo: AudioBookRequest cannot take a download back.
    return await _record_handed(item, ABREQ, Handed(remote_id=asin), [note])


#: ``decline_abreq``'s ``entry`` when the caller has not read the list.
_UNREAD: Any = object()


async def decline_abreq(
    item_id: int, asin: str, config: Config | None = None, *, entry: dict[str, Any] | None = _UNREAD,
) -> TakenBack:
    """Delete in AudioBookRequest the request a rejected item is, and write on the item what that did.

    Only a book that waits is deleted: one already downloaded stays as it
    is. Deleting removes every user's request for the book, and
    AudioBookRequest tells none of them. When it cannot be told, the request
    still waits there: the source's next poll finds it beside a rejected
    item and deletes it then.

    ``entry`` is the book's entry when the caller read the list already (the
    poll): every call costs ABR a key check and a write, so it is not read
    twice.
    """
    client = client_for(ABREQ, config)
    if client is None:
        taken = TakenBack(
            "AudioBookRequest is off, so its request could not be deleted and still waits there.", failed=True,
        )
    else:
        try:
            async with _still_rejected(item_id) as rejected:
                if not rejected:
                    return NOT_REJECTED
                if entry is _UNREAD:
                    entry = await client.entry(asin)
                if entry is not None and not abreq_api.fulfilled(entry):
                    await client.delete(asin)
        except DeliveryError as exc:
            log.warning("Could not delete the AudioBookRequest request of item %d: %s", item_id, exc)
            taken = TakenBack(
                f"AudioBookRequest could not be told, and its request still waits there: {exc}. "
                "It is deleted at the next poll that reaches AudioBookRequest.",
                failed=True,
            )
        else:
            if entry is None:
                taken = TakenBack(_ABREQ_GONE)
            elif abreq_api.fulfilled(entry):
                taken = TakenBack(_ABREQ_ALREADY)
            else:
                taken = TakenBack(_ABREQ_WOULD_DELETE if dryrun.active() else ABREQ_DELETED)
    await _note_taken_back(item_id, taken, ABREQ, asin)
    return taken


async def reflect_abreq(item_id: int, downloaded: bool) -> str | None:
    """Write on an item that still waits here what happened to its book in AudioBookRequest.

    ``downloaded`` True: somebody had it downloaded there, and the item is
    approved; the worker then records it handed over without sending
    anything. That holds for an item in error too: ABR answers a download
    call with nothing done while a search of its own for the book runs, and
    that search may grab it after. False: nobody asks for it any more, and
    the item is rejected.
    """
    reason = _ABREQ_DOWNLOADED_THERE if downloaded else _ABREQ_REMOVED
    return await _reflect(item_id, not downloaded, reason, ABREQ, REVIEWABLE_STATUSES)


async def decline_for(item_id: int, origin_key: str | None, config: Config | None = None) -> TakenBack | None:
    """Tell the app a rejected request item came from: Seerr declines it, AudioBookRequest deletes it.

    None for an item that is no such request, and for one a newer item of
    the same book stands for: nothing it decides is sent.
    """
    asked = seerr_api.request_of(origin_key)
    if asked is not None:
        return await decline_request(item_id, asked[1], config)
    book = abreq_api.request_of(origin_key)
    if book is not None and not abreq_api.retired(origin_key):
        return await decline_abreq(item_id, book[1], config)
    return None


def grab_refusal(
    media_type: Any, config: Config | None = None, *, origin_key: str | None = None,
) -> str | None:
    """Why a release a person picked cannot be added for this type, or None when it can.

    A picked release goes to the download client. A type delivered anywhere
    else has no use for it, and saying so beats adding a torrent ``deliver``
    did not ask for. Nor has an item that is a Seerr request (``origin_key``).
    """
    if seerr_api.request_of(origin_key) is not None:
        return "This item is a Seerr request, and Seerr picks its own release. Approve it to approve the request."
    if abreq_api.request_of(origin_key) is not None:
        return (
            "This item is an AudioBookRequest request, and AudioBookRequest picks its own release. "
            "Approve it to start the download there."
        )
    target = target_for(media_type, config)
    if target == QBITTORRENT:
        return None
    name = _type_name(media_type)
    if target == NONE:
        return f"Nothing is delivered for {name}: deliver names no target for it."
    return (
        f"A {name} goes to {LABELS[target]}, which picks its own release. "
        "Approve the item to send it there."
    )


# --- completion -------------------------------------------------------------


def same_delivery(download: Any) -> tuple[Any, ...]:
    """The conditions under which a row is still the delivery ``download`` was read as.

    An item approved again reuses its row, so an answer that comes late finds
    another entry, another torrent, or the same one handed over again, under
    the id it asked about. What is written on a target's answer goes only to
    a row that matches, and nothing else happens when none does.

    Whoever writes both rows locks the item first, then its download, as a
    rejection does: the other way round the two can deadlock.
    """
    return (
        Download.id == download.id,
        *(getattr(Download, name).is_not_distinct_from(getattr(download, name))
          for name in ("delivery_target", "remote_id", "qbittorrent_hash", "started_at")),
    )


@dataclass
class RemoteState:
    """What the target says about a delivered item."""

    #: The target has the files.
    done: bool = False
    #: Set when the delivery cannot finish any more: one line for a person.
    problem: str | None = None
    #: The problem is a refusal by a person at the target, not a failure.
    declined: bool = False
    #: Seerr's id of the request when the problem is that Seerr failed to hand
    #: it on: Seerr can be asked to do that again (``ask_seerr_again``).
    failed_request: Any = None


async def _radarr_state(client: RadarrClient, download: Any, item: Any, tmdb_id: int | None) -> RemoteState:
    movie = await client.get(download.remote_id)
    if movie is None:
        return RemoteState(problem="Radarr no longer has this movie")
    if tmdb_id and movie.get("tmdbId") and movie["tmdbId"] != tmdb_id:
        # A rebuilt Radarr counts its ids from one again.
        return RemoteState(problem="Radarr has another movie under the id this one had")
    if movie.get("hasFile"):
        return RemoteState(done=True)
    if not movie.get("monitored"):
        return RemoteState(problem="the movie was unmonitored in Radarr before it had a file")
    return RemoteState()


async def _another_series(series: dict[str, Any], tmdb_id: int) -> bool:
    """Whether Sonarr's entry is not the item's series. A rebuilt Sonarr counts its ids from one again.

    Sonarr 3 gives no TMDB id, and Sonarr's own can differ from TMDB's, so
    only the TVDB id the series was added by settles a difference.
    """
    if series.get("tmdbId") == tmdb_id or not series.get("tvdbId"):
        return False
    tvdb_id = await _tvdb_id(tmdb_id, required=False)
    if tvdb_id is None:
        # A status, because Sonarr did answer: its other series are still asked about.
        raise DeliveryError("TMDB gave no TVDB id, so nothing can say whether Sonarr's series is this one", 502)
    return series["tvdbId"] != tvdb_id


async def _sonarr_state(client: SonarrClient, download: Any, item: Any, tmdb_id: int | None) -> RemoteState:
    series = await client.get(download.remote_id)
    if series is None:
        return RemoteState(problem="Sonarr no longer has this series")
    if tmdb_id and await _another_series(series, tmdb_id):
        return RemoteState(problem="Sonarr has another series under the id this one had")
    wanted = seasons_of(getattr(item, "season", None))
    if seasons_complete(series, wanted):
        return RemoteState(done=True)
    numbers = set(season_numbers(series) if wanted is None else wanted)
    watched = [s for s in series.get("seasons") or [] if s.get("seasonNumber") in numbers and s.get("monitored")]
    if not series.get("monitored") or not watched:
        return RemoteState(problem="the series was unmonitored in Sonarr before its files arrived")
    return RemoteState()


async def _seerr_state(client: SeerrClient, download: Any, item: Any, tmdb_id: int | None) -> RemoteState:
    if not tmdb_id:
        return RemoteState(problem="the item lost its TMDB id, and Seerr is asked by it")
    series = _type_name(getattr(item, "media_type", None)) == "series"
    info = await client.media("tv" if series else "movie", tmdb_id)
    requests = [r for r in info.get("requests") or [] if isinstance(r, dict)]
    ours = (
        next((r for r in requests if str(r.get("id")) == str(download.remote_id)), None)
        if download.remote_id else None
    )
    # A 4K request (only a Seerr user makes one) is done when the 4K copy is there.
    key = "status4k" if ours is not None and ours.get("is4k") else "status"
    if _seerr_available(info, seasons_of(getattr(item, "season", None)) if series else None, key):
        return RemoteState(done=True)
    if download.remote_id:
        if ours is None:
            return RemoteState(problem="the request was removed in Seerr", declined=True)
        if ours.get("status") == seerr_api.REQUEST_DECLINED:
            return RemoteState(problem="the request was declined in Seerr", declined=True)
        if ours.get("status") == seerr_api.REQUEST_FAILED:
            return RemoteState(
                problem="Seerr could not hand the request on to its own download service",
                failed_request=ours["id"],
            )
    elif not _open_requests(info):
        return RemoteState(problem="Seerr has no open request for it any more", declined=True)
    return RemoteState()


async def _abreq_state(client: AbreqClient, download: Any, item: Any, tmdb_id: int | None) -> RemoteState:
    """Done once AudioBookRequest is read again.

    A delivery is recorded only once the book is downloaded there, which in
    AudioBookRequest means handed to its download client. Nothing it says
    later can undo that, a request deleted after it included. So the one
    thing this waits for is an answer.
    """
    await client.entry(str(download.remote_id))
    return RemoteState(done=True)


_STATE = {RADARR: _radarr_state, SONARR: _sonarr_state, SEERR: _seerr_state, ABREQ: _abreq_state}


async def subjects(downloads: Iterable[Any]) -> dict[int, tuple[Any, int | None]]:
    """What ``poll`` reads of the items of these downloads, by item id: the item and its TMDB id."""
    ids = [download.media_item_id for download in downloads]
    if not ids:
        return {}
    async with async_session() as session:
        items = (await session.execute(select(MediaItem).where(MediaItem.id.in_(ids)))).scalars().all()
        checked = dict((await session.execute(
            select(ContentCheck.media_item_id, ContentCheck.tmdb_id).where(ContentCheck.media_item_id.in_(ids))
        )).all())
    return {item.id: (item, checked.get(item.id)) for item in items}


#: How the problem of a target that left every check unanswered starts.
SILENT = "it could not be asked"


async def poll(
    download: Any, config: Config | None = None, about: dict[int, tuple[Any, int | None]] | None = None,
) -> RemoteState:
    """Ask the target of a live delivery whether the files are there.

    Radarr answers with the movie's ``hasFile``, Sonarr with the episode file
    statistics of the seasons the item asked for, Seerr with the media
    status. Raises ``DeliveryError`` when the target could not be asked,
    which says nothing about the item: the next poll asks again.
    ``about`` is what ``subjects`` read for a whole list of downloads.
    """
    config = config or settings.config
    target = download.delivery_target
    if dryrun.simulated(download.remote_id):
        # Handed over by would-have: it arrived as it was handed, with no wait.
        return RemoteState(done=True)
    client = client_for(target, config)
    if client is None:
        return RemoteState(problem=f"integrations.{target} is off, so nothing can say whether it arrived")
    if about is None:
        about = await subjects([download])
    item, tmdb_id = about.get(download.media_item_id, (None, None))
    if seerr_api.request_of(getattr(item, "origin_key", None)) is not None:
        # A Seerr request names its title itself; the content check may have found nothing.
        link = ingest.tmdb_link(getattr(item, "raw_text", None))
        tmdb_id = link[1] if link else tmdb_id
    return await _STATE[target](client, download, item, tmdb_id)


async def completed(download: Any, *, note: str | None = None) -> None:
    """The event of a delivery that finished, whatever its target. ``note`` says why, when nothing confirmed it."""
    async with async_session() as session:
        item = await session.get(MediaItem, download.media_item_id)
    target = download.delivery_target or QBITTORRENT
    events.emit(
        events.COMPLETED, download.media_item_id,
        title=getattr(item, "title", None), media_type=_type_name(getattr(item, "media_type", None)),
        target=target, remote_id=download.remote_id, **({"note": note} if note else {}),
    )


async def arrived(download: Any, posts: Any = None) -> None:
    """The target has the files: the post's ``on_download`` runs now, and its kept torrent goes.

    The download client's path acts on the post once its torrent is seen
    downloading. A title handed to Radarr, Sonarr or Seerr can still be
    declined or never found, and the post, with whatever torrent it carried,
    is then all there is to fall back on. So it stays until the files exist.
    """
    if not dryrun.simulated(download.remote_id):
        await release_post(download.media_item_id, posts)


async def _spare(session, item_id: int, torrent_hash: str | None, download: Download | None) -> bool:
    """Claim a confirmed torrent once, even if the worker and poller saw it together."""
    item = await session.get(MediaItem, item_id, with_for_update=True)
    if item is None or torrent_hash is None:
        return item is not None and item.status == ItemStatus.COMPLETED
    if item.status not in (ItemStatus.DOWNLOADING, ItemStatus.COMPLETED):
        return False
    dl = (await session.execute(
        select(Download).where(
            Download.media_item_id == item_id, Download.qbittorrent_hash == torrent_hash,
            *(same_delivery(download) if download is not None else ()),
        ).with_for_update()
    )).scalar_one_or_none()
    if dl is None or not dl.post_pending or dl.status not in (DownloadStatus.DOWNLOADING, DownloadStatus.COMPLETED):
        return False
    dl.post_pending = False
    return True


async def release_post(
    item_id: int, posts: Any, torrent_hash: str | None = None, *, download: Download | None = None,
) -> None:
    """Act only while the item still has this torrent or the target has its files.

    Commit before calling Telegram so a slow call cannot block rejection.
    A stop between the commit and the call leaves the post in place.
    """
    async with async_session() as session:
        if not await _spare(session, item_id, torrent_hash, download):
            return
        await session.commit()
    if torrent_hash is None:
        ingest.forget_torrent(item_id)
    await _on_download(item_id, posts, torrent_hash)


async def _on_download(item_id: int, posts: Any, torrent_hash: str | None) -> None:
    if posts is None or dryrun.active() or dryrun.simulated(torrent_hash):
        return
    try:
        await posts.after("download", item_id)
    except Exception:
        log.exception("on_download failed for item %d", item_id)


def still_waits_on(download: Any, error: str | None, origin_key: str | None, media_type: Any) -> bool:
    """Whether an item's error is the one this delivery's own stall wrote, at the target the item still goes to.

    A row outlives the approval that made it. When a later approval fails
    before it is handed over, the item carries that newer error beside the
    older row, and the older target's recovery says nothing about it. Only
    ``stalled`` writes an error that starts with the target's name and a colon.
    """
    target = download.delivery_target or QBITTORRENT
    current = request_kind(origin_key) or target_for(media_type)
    # A torrent that is gone or broken is a person's to look at. Only silence ends by itself.
    wrote = f"{LABELS[target]}: " + (SILENT if target == QBITTORRENT else "")
    return target == current and (error or "").startswith(wrote)


async def stalled(download: Any, state: RemoteState) -> None:
    """A delivery the target will not finish: the item goes back to a person, with why.

    Only while the item is still the live delivery it was: a rejection or
    another hand-over that landed in the meantime stands.
    """
    target = download.delivery_target or QBITTORRENT
    message = f"{LABELS[target]}: {state.problem}"
    async with async_session() as session:
        item = await session.get(MediaItem, download.media_item_id, with_for_update=True)
        # A Seerr request declined or removed in Seerr after it was approved:
        # somebody decided there, and the item says so. It is not an error
        # for a person to sort out, and nothing is sent back.
        kind = request_kind(getattr(item, "origin_key", None))
        elsewhere = state.declined and kind is not None
        values: dict[str, Any] = {"status": ItemStatus.ERROR, "error_message": message}
        if elsewhere:
            reason = f"{DECIDED_IN_ABREQ if kind == ABREQ else DECIDED_IN_SEERR}: {state.problem}"
            values = {
                "status": ItemStatus.REJECTED, "error_message": reason[0].upper() + reason[1:],
                "reviewed_at": datetime.now(timezone.utc), "reasons": _with_reasons(item, [*_approved_before(item), reason]),
            }
        live = await session.execute(
            update(Download)
            .where(*same_delivery(download), Download.status == DownloadStatus.DOWNLOADING)
            .values(
                status=DownloadStatus.CANCELLED if elsewhere else DownloadStatus.ERROR,
                unanswered_checks=None, missing_checks=None,
            )
            .returning(Download.id)
        )
        if live.scalar_one_or_none() is None:
            return
        moved = await session.execute(
            update(MediaItem)
            .where(MediaItem.id == download.media_item_id, MediaItem.status == ItemStatus.DOWNLOADING)
            .values(**values, **retry.CLEARED)
            .returning(MediaItem.id)
        )
        held = moved.scalar_one_or_none() is not None
        await session.commit()
    if not held:
        return
    payload = {
        "title": getattr(item, "title", None),
        "media_type": _type_name(getattr(item, "media_type", None)),
        "target": target,
    }
    events.emit(
        events.DECLINED if state.declined else events.DELIVERY_FAILED, download.media_item_id,
        remote_id=download.remote_id, reason=state.problem, **payload,
    )
    if not elsewhere:
        events.emit(events.NEEDS_YOU, download.media_item_id, reasons=[message], **payload)
    log.warning("Delivery of item %d to %s will not finish: %s", download.media_item_id, target, state.problem)


# --- rejection --------------------------------------------------------------


@dataclass
class TakenBack:
    """What rejecting a delivered item did at its target."""

    #: One sentence for the person.
    note: str
    #: The target could not be told, so what the delivery made is still
    #: there and still fetching.
    failed: bool = False


#: What a decline answers when the item stopped being rejected before it was
#: sent: a person approved it after the poll read it. Nothing is sent and
#: nothing is written on the item.
NOT_REJECTED = TakenBack("The item is no longer rejected, so nothing was sent.")


def _season_words(numbers: list[int]) -> str:
    names = [str(n) for n in numbers]
    if len(names) == 1:
        return f"season {names[0]}"
    return "seasons " + ", ".join(names[:-1]) + " and " + names[-1]


def _said(note: str, label: str) -> str:
    """What taking a delivery back says: under ``dry_run``, that the target was not told."""
    if not dryrun.active():
        return note
    return f"Dry run: {label} was not told. Live, this would say: {note}"


async def _cancelled(note: str, label: str, cancel: Awaitable[int]) -> TakenBack:
    """``note``, with what became of the downloads the target was running for it."""
    try:
        count = await cancel
    except DeliveryError as exc:
        log.warning("Could not cancel the downloads of a rejected delivery at %s: %s", label, exc)
        return TakenBack(
            f"{_said(note, label)} Its running download could not be cancelled: {exc}. Cancel it in {label}.",
            failed=True,
        )
    return TakenBack(_said(f"{note} Its running download was cancelled." if count else note, label))


async def _entry_of(item_id: int, target: str, changes: dict[str, Any] | None) -> tuple[Any, bool]:
    """(the id at the target of what a hand-over may have made without hearing back (`_mark`), whether it made it)."""
    client = client_for(target)
    if target in _TITLE_ID:
        asked = (changes or {}).get(_TITLE_ID[target])
        found = await client.find(asked) if client is not None and asked else None
        return (found["id"], await _made_by(item_id, target, found, changes)) if found else (None, False)
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        tmdb_id = (
            await session.execute(select(ContentCheck.tmdb_id).where(ContentCheck.media_item_id == item_id))
        ).scalar_one_or_none()
    if not tmdb_id or client is None:
        return None, False
    series = _type_name(item.media_type) == "series"
    info = await client.media("tv" if series else "movie", tmdb_id)
    wanted = seasons_of(item.season) if series else None
    if found := _asked_by(settings.config.integrations.seerr.user_id, info, wanted, changes):
        return found["id"], True
    before = (changes or {}).get("before") or []
    return next((r.get("id") for r in _open_requests(info, wanted) if r.get("id") not in before), None), False


async def withdraw(
    target: str | None,
    remote_id: str | None,
    created: bool,
    changes: dict[str, Any] | None = None,
    config: Config | None = None,
) -> TakenBack | None:
    """Take back what delivering a now-rejected item made, or None when there is nothing to say.

    Radarr and Sonarr are told to stop monitoring it: a PUT with ``monitored``
    false, which deletes no file and no entry. What they are downloading for
    it is cancelled. A Seerr request is deleted
    while it is still pending. Only undo what the delivery recorded. In Sonarr
    that goes flag by flag (``changes``): the seasons this delivery turned
    on, and the series' own flag only when this delivery turned that on too.
    """
    if dryrun.simulated(remote_id) and not dryrun.active():
        # A dry run handed it over by would-have: the target never got it,
        # so there is nothing there to take back.
        return None
    # The id a dry run's hand-over was recorded with; none when it only made one up.
    remote_id = dryrun.unmark(remote_id)
    if target not in REMOTE or not remote_id:
        return None
    label = LABELS[target]
    if target == ABREQ:
        return TakenBack(_ABREQ_ALREADY)
    not_ours = TakenBack(f"{label} has it, but nothing shows that this item added it, so it is left as it is.")
    if not created:
        return not_ours
    client = client_for(target, config)
    if client is None:
        return TakenBack(f"{label} is off, so it could not be told and still has it.", failed=True)
    try:
        if target in _TITLE_ID:
            entry = await client.get(remote_id)
            if entry is None:
                return TakenBack(f"{label} no longer has this entry. Nothing changed.")
            # A rebuilt library may reuse an id for another title. A row from 1.6 does not say which it was.
            added_by = (changes or {}).get(_TITLE_ID[target])
            if added_by and entry.get(_TITLE_ID[target]) != added_by:
                return TakenBack(f"{label} now has a different title under this id. Its downloads were left alone.")
        if target == RADARR:
            await client.set_monitored(entry, False)
            return await _cancelled(
                "Radarr no longer monitors it; its entry and files are untouched.", label,
                client.cancel_downloads(entry["id"]),
            )
        if target == SONARR:
            seasons = sorted((changes or {}).get("seasons") or [])
            series_too = bool((changes or {}).get("series"))
            if not seasons and not series_too:
                return not_ours
            await client.unmonitor(entry, seasons, series_too=series_too)
            note = "Sonarr no longer monitors it; its entry and files are untouched." if series_too else (
                f"Sonarr no longer monitors {_season_words(seasons)} of it. The series was monitored "
                "before this item and stays so; nothing was deleted."
            )
            return await _cancelled(note, label, client.cancel_downloads(entry["id"], seasons))
        request = await client.get_request(remote_id)
        if request is None:
            return None
        if request.get("status") != seerr_api.REQUEST_PENDING:
            return TakenBack("Its Seerr request was no longer pending, so the rejection left it there.")
        await client.withdraw(remote_id)
        return TakenBack(_said("Its Seerr request was withdrawn.", label))
    except DeliveryError as exc:
        log.warning("Could not take the rejected delivery back from %s: %s", target, exc)
        return TakenBack(f"{label} could not be told, and still has it: {exc}.", failed=True)


async def take_back(
    item_id: int,
    target: str | None,
    remote_id: str | None,
    created: bool,
    changes: dict[str, Any] | None = None,
) -> TakenBack | None:
    """``withdraw``, and write what it did where a person looks later.

    The sentence is kept on the item as a delivery reason, so the item page
    says it and not only the answer to the click. A target that could not be
    told still holds the title: that is a ``delivery_failed`` event, which
    notifies.
    """
    if target in REMOTE and not remote_id:
        label, there = LABELS[target], True
        if created:
            try:
                there, created = await _entry_of(item_id, target, changes)
            except DeliveryError as exc:
                taken = TakenBack(f"{label} could not be told, and may still have it: {exc}.", failed=True)
                await _note_taken_back(item_id, taken, target, None)
                return taken
            remote_id = str(there) if there is not None else None
        if not created and (there is not None or target in (RADARR, SONARR)):
            # The add cannot be verified, or its mark was cleared (`forget_marks`).
            taken = TakenBack(
                f"{label} was asked for it and never answered. What is there may be somebody else's, so it is "
                f"left as it is. Look in {label}."
            )
            await _note_taken_back(item_id, taken, target, None)
            return taken
    taken = await withdraw(target, remote_id, created, changes)
    if taken is None:
        return None
    await _note_taken_back(item_id, taken, target, remote_id)
    return taken


async def _note_taken_back(item_id: int, taken: TakenBack, target: str | None, remote_id: str | None) -> None:
    """Keep what a rejection did at the target on the item, and raise the event when it could not be told.

    Added to the reasons the item has now, and only while it is rejected: the
    target can answer long after the rejection.

    The event is raised once for an item and a problem: a decline the poll
    sends again every few minutes, and that fails the same way each time,
    does not notify each time.
    """
    text = f"rejected: {taken.note}"
    async with async_session() as session:
        row = await session.get(MediaItem, item_id, with_for_update=True)
        reasons = _with_reasons(row, []) if row is not None else []
        said_before = any(r["kind"] == REASON_KIND and r["text"] == text for r in reasons)
        if row is not None and row.status == ItemStatus.REJECTED and not said_before:
            row.reasons = _with_reasons(row, [text])
        await session.commit()
    if taken.failed and not said_before:
        events.emit(
            events.DELIVERY_FAILED, item_id,
            title=getattr(row, "title", None), media_type=_type_name(getattr(row, "media_type", None)),
            target=target, remote_id=remote_id, reason=taken.note, rejected=True,
        )


# --- the library ------------------------------------------------------------


def library_of(media_type: Any, config: Config | None = None) -> str | None:
    """The arr this type is delivered to, whose library joins the `in_library` signal."""
    target = target_for(media_type, config)
    return target if target in (RADARR, SONARR) else None


async def in_library(item: Any, tmdb_id: int, config: Config | None = None) -> bool | None:
    """Whether the arr this item would go to already has its files.

    True, False, or None when it could not be asked: the answers of
    ``JellyfinClient.has_tmdb_id``, which the signal already reads.
    """
    target = library_of(getattr(item, "media_type", None), config)
    client = client_for(target, config) if target else None
    if client is None:
        return None
    if target == RADARR:
        return await client.has_tmdb_id(tmdb_id)
    tvdb_id = await _tvdb_id(tmdb_id, required=False)
    if tvdb_id is None:
        return None
    return await client.has_tvdb_id(tvdb_id, seasons_of(getattr(item, "season", None)))


async def film_in_library(item_id: int) -> bool:
    """Whether the media server has the film of an item, which it did not have when the item was decided.

    Only what proves that the item arrived: the media server knows a series
    and not which seasons it has, and a match the policy doubts may be
    another film.
    """
    from vettarr.checker import jellyfin_client

    client = jellyfin_client.client_for(settings.config)
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        check = (
            await session.execute(select(ContentCheck).where(ContentCheck.media_item_id == item_id))
        ).scalar_one_or_none()
    if (
        client is None or check is None or not check.tmdb_id or _type_name(item.media_type) != "movie"
        or _doubted_match(item) or (item.signals or {}).get("in_library") is True
    ):
        return False
    return await client.has_tmdb_id(
        check.tmdb_id, "movie", (check.tmdb_title, check.tmdb_original_title, item.title),
    ) is True


# --- what a person is shown -------------------------------------------------

_STATES = {
    DownloadStatus.PENDING: "it did not answer yet, and is tried again",
    DownloadStatus.DOWNLOADING: "it has the title and is fetching it",
    DownloadStatus.COMPLETED: "the files are there",
    DownloadStatus.ERROR: "it will not finish",
    DownloadStatus.CANCELLED: "rejected after it was sent",
}


def where(item: Any, download: Any = None, config: Config | None = None) -> str | None:
    """One line saying where the item went, or where approving will send it.

    None for the download client before anything is sent: that is the
    default, and the page and the bot say nothing more than they did.
    """
    notes = [
        str(r.get("text")) for r in getattr(item, "reasons", None) or []
        if isinstance(r, dict) and r.get("kind") == REASON_KIND
    ]
    sent = getattr(download, "delivery_target", None)
    if sent in REMOTE:
        state = _STATES.get(download.status, "sent")
        waits = getattr(getattr(item, "status", None), "value", None) in ("approved", "searching")
        if download.status == DownloadStatus.PENDING and not waits:
            state = "its last answer did not come, and it is not asked again by itself"
        elif download.status == DownloadStatus.ERROR and download.started_at is None:
            state = "it never answered"
        if sent == ABREQ and download.status in (DownloadStatus.DOWNLOADING, DownloadStatus.COMPLETED):
            state = "it handed the book to its download client. Its arrival is not tracked here"
        line = f"{LABELS[sent]}: {state}"
        if download.remote_id:
            line += f" (id {download.remote_id})"
        return "; ".join([line, *notes])
    if notes:
        return "; ".join(notes)
    if download is not None:
        return None
    asked = seerr_api.request_of(getattr(item, "origin_key", None))
    if asked is not None:
        if getattr(getattr(item, "status", None), "value", None) not in _BEFORE_DELIVERY:
            return None
        return (
            f"Seerr request {asked[1]}: approving approves it in Seerr, and rejecting declines it there. "
            "Seerr fetches it; deliver is not read for it."
        )
    book = abreq_api.request_of(getattr(item, "origin_key", None))
    if book is not None:
        if getattr(getattr(item, "status", None), "value", None) not in _BEFORE_DELIVERY:
            return None
        return (
            f"AudioBookRequest request {book[1]}: approving starts its download in AudioBookRequest, and "
            "rejecting deletes the request there. AudioBookRequest picks the release; deliver is not read for it."
        )
    target = target_for(getattr(item, "media_type", None), config)
    if target == QBITTORRENT:
        return None
    if getattr(getattr(item, "status", None), "value", None) not in _BEFORE_DELIVERY:
        return None
    name = _type_name(getattr(item, "media_type", None))
    config = config or settings.config
    if target == NONE:
        unlisted = no_target_reason(getattr(item, "media_type", None), config)
        if unlisted:
            return f"Nothing can take it: {unlisted}. Approving it now brings it back here."
        return f"Approving records the decision and fetches nothing: deliver says none for {name}."
    line = f"Approving sends the title to {LABELS[target]}, which picks its own release."
    own = own_torrent_of(item, item, config)
    if own:
        line += f" The {own} is not what downloads."
    doubt = _doubted_match(item)
    if doubt:
        line += f" The policy doubts the TMDB match ({doubt}); approving sends that match."
    return line


_BEFORE_DELIVERY = frozenset({
    "pending_review", "awaiting_data", "no_match", "parse_failed", "error", "approved", "checking",
})
