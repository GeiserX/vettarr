"""What a person can do to an item: approve, reject, search, grab, skip, rerun and set its match.

The web UI and the Telegram bot each carried their own copy of every action,
and the copies drifted: the bot searched without the season, `/rescan` sent
the quality where the season belongs, only the bot wrote a download's
category, and a missing title read as "already being processed". Each action
now lives here once. It does the database work and the calls out, and returns
a small result the caller renders as an htmx fragment, a 409 or a Telegram
message. Nothing here knows about either surface.

The search worker shares the pieces underneath (the one search, `search_for`,
the stored release list, adding a release and the download row) through
`searcher.search_service`, so an approval and a person's own grab write the
same rows the same way.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Iterable, Mapping

from sqlalchemy import and_, exists, or_, select, update

from vettarr import delivery, dryrun, ingest, retry
from vettarr.checker.policy import META_EPISODE, META_MATCH_SET, legacy_reasons, unread_torrent
from vettarr.config import settings
from vettarr.database import async_session
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_DOWNLOAD,
    OP_MANUAL_SEARCH,
    OP_RECHECK,
    REVIEWABLE_STATUSES,
    ContentCheck,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    MediaType,
    TorrentSearch,
)
from vettarr.review import finish_rejection, reject_item
from vettarr.searcher import search_service

if TYPE_CHECKING:
    from vettarr.ingester.telegram_reader import TelegramIngester

log = logging.getLogger(__name__)

BUSY_MESSAGE = "This item is already being processed."
NOT_FOUND_MESSAGE = "This item no longer exists."
# A post nothing could read carries no title: approving it would queue a
# download of nothing.
NO_TITLE_MESSAGE = (
    "This post has no title, so there is nothing to approve. "
    "Teach a format in Setup, or dismiss the post."
)
# The torrent a link names was over a limit, its name included. A link sent
# again with a title above it reads the same torrent; a title alone is searched for.
NO_TITLE_UNREAD = (
    "It has no title, so there is nothing to approve. Send the title and its year "
    "on their own, without the link, to have it searched for, or reject this item."
)

# Statuses no action takes an item out of. Rejecting one is refused with what
# it is, not with "already being processed": nothing is processing it.
_FINISHED_STATUSES = frozenset({
    ItemStatus.REJECTED,
    ItemStatus.COMPLETED,
    ItemStatus.IGNORED,
})


class Status(str, enum.Enum):
    OK = "ok"
    #: Another action or the worker holds the item, or it is already finished
    #: (rejected, completed). The web answers 409.
    BUSY = "busy"
    NOT_FOUND = "not_found"
    #: The action ran, and something outside said no (Prowlarr, qBittorrent).
    FAILED = "failed"


@dataclass
class ActionResult:
    item_id: int
    status: Status
    #: One line a person reads: a toast on the web, a message in the bot.
    message: str
    title: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is Status.OK

    @property
    def conflict(self) -> bool:
        return self.status is Status.BUSY


@dataclass
class RejectResult(ActionResult):
    #: True when the item's post was deleted by this rejection.
    deletes_post: bool = False
    #: What the rejection did at Radarr, Sonarr or Seerr, when the item had
    #: been delivered there. Also the end of `message`.
    remote_note: str | None = None
    #: True when that target could not be told and still has the title.
    remote_failed: bool = False
    #: True when the source's on_reject could not be done to the post: it is still there.
    post_unchanged: bool = False


# What a rejection says, by what its source's on_reject did to the post.
_REJECTED = {
    "deleted": "Rejected, and its post was deleted.",
    "reacted": "Rejected, and its post got a reaction.",
    "none": "Rejected. Its post was left in place.",
}
_REJECTED_POST_UNCHANGED = "Rejected. Its post could not be changed and is still there."
# The same under dry_run: Telegram was not told, so the post is as it was.
_REJECTED_DRY_RUN = {
    "deleted": "Rejected. Dry run: its post would have been deleted, and is still there.",
    "reacted": "Rejected. Dry run: its post would have got a reaction, and has none.",
}


def queued_word() -> str:
    """How an approval's toast starts: under ``dry_run`` nothing reaches the target."""
    return "Would have queued" if dryrun.active() else "Queued"


@dataclass
class SearchOutcome(ActionResult):
    #: None when nothing was stored: the search never ran, or no search completed.
    search_id: int | None = None
    #: The stored releases, best first, as the release list shows them.
    releases: list[dict] = field(default_factory=list)
    #: True once the item was claimed and searched for: its status says how it went.
    ran: bool = False


NO_SEARCH_MESSAGE = "No search is set up. Add Prowlarr or turn on a provider's own search in Setup."


@dataclass
class SkipResult(ActionResult):
    #: The item to show next, or None when nothing else is waiting.
    next_item: MediaItem | None = None


def _busy(item_id: int, cls=ActionResult, **extra) -> ActionResult:
    return cls(item_id=item_id, status=Status.BUSY, message=BUSY_MESSAGE, **extra)


def _not_found(item_id: int, cls=ActionResult, message: str = NOT_FOUND_MESSAGE):
    return cls(item_id=item_id, status=Status.NOT_FOUND, message=message)


def _not_approvable(item: MediaItem) -> str:
    """Why an item is not approved, by what it is: only what is being worked on is "being processed"."""
    status = item.status
    if status is ItemStatus.REJECTED:
        return "This item was already rejected by a person." if item.reviewed_at else "This item was already rejected."
    if status is ItemStatus.COMPLETED:
        # A type `deliver` says none for is completed with nothing fetched.
        fetched = delivery.request_kind(item.origin_key) or delivery.target_for(item.media_type) != delivery.NONE
        if not fetched:
            return "This item is already approved, and nothing is fetched for its type."
        return "This item is already downloaded."
    if status is ItemStatus.IGNORED:
        return "This item was ignored: it is not media."
    if status is ItemStatus.DOWNLOADING:
        return "This item is already downloading."
    if status is ItemStatus.APPROVED or (status is ItemStatus.SEARCHING and item.error_message == OP_APPROVAL):
        return "This item is already approved."
    return BUSY_MESSAGE


def _undecided():
    """The items `rerun` and `set_match` take: held, waiting, or rejected by the policy. No person decided one."""
    return or_(
        MediaItem.status.in_([ItemStatus.PENDING_REVIEW, ItemStatus.AWAITING_DATA]),
        and_(
            MediaItem.status == ItemStatus.REJECTED,
            MediaItem.reviewed_at.is_(None),
            MediaItem.policy_outcome == "reject",
        ),
    )


def _approve_statement(item_ids: Iterable[int], *, overrule: bool = True):
    # A rejection the policy made is a person's to overrule: nobody has
    # looked at the item, and its post is still there. One a person made
    # (`reviewed_at` is set) stays final. `overrule` is off for several at once:
    # that takes a click on the item itself.
    return (
        update(MediaItem)
        .where(
            MediaItem.id.in_(list(item_ids)),
            or_(MediaItem.status.in_(REVIEWABLE_STATUSES), _undecided())
            if overrule else MediaItem.status.in_(REVIEWABLE_STATUSES),
        )
        .values(
            status=ItemStatus.APPROVED,
            reviewed_at=datetime.now(timezone.utc),
            error_message=None,
            **retry.CLEARED,
        )
        .returning(MediaItem.id, MediaItem.title, MediaItem.media_type, MediaItem.origin_key)
    )


def _approved_message(title: str | None, media_type, origin_key: str | None = None) -> str:
    """What approving answers: where `deliver` sends the item's type."""
    what = title or "the item"
    kind = delivery.request_kind(origin_key)
    if kind == delivery.SEERR:
        return f"Approved {what}. Its Seerr request is approved next, and Seerr fetches it."
    if kind == delivery.ABREQ:
        return f"Approved {what}. AudioBookRequest is asked to download it next."
    target = delivery.target_for(media_type)
    # Approved here all the same; only what reaches the target is a would-have.
    queued = queued_word()
    if target == delivery.QBITTORRENT:
        return f"{queued} {what} for download."
    if target in delivery.REMOTE:
        return f"{queued} {what} for {delivery.LABELS[target]}."
    unlisted = delivery.no_target_reason(media_type)
    if unlisted:
        return f"Approved {what}. It will come back: {unlisted}."
    return f"Approved {what}. Nothing is fetched: deliver says none for {getattr(media_type, 'value', media_type)}."


def approvable(item: MediaItem) -> bool:
    """An item has something to fetch: a title to search for, or a torrent of its own."""
    return bool(item.title) or ingest.direct_add_of(item) is not None


async def _without_title(item_ids: list[int]) -> dict[int, str]:
    """The items with nothing to approve, and what to tell a person who tries."""
    async with async_session() as session:
        items = (await session.execute(select(MediaItem).where(MediaItem.id.in_(item_ids)))).scalars().all()
    return {
        item.id: NO_TITLE_UNREAD if unread_torrent(item.reasons) else NO_TITLE_MESSAGE
        for item in items if not approvable(item)
    }


CARD_CHANGED = "This item has changed. Look at it again before you approve it."


def seen(item: MediaItem, check: ContentCheck | None) -> str:
    """A short stamp of what a card says of the item, which its Approve button carries.

    It changes with the title, its match, the state and the reasons: an approval is for
    what the person had before them, and no other.
    """
    said = [r.text for r in legacy_reasons(item.reasons, item.auto_reasons)]
    match = ((item.signals or {}).get(META_MATCH_SET) or {}).get("id")
    about = [item.title, item.year, item.season, match, item.status.value, item.error_message, said]
    if check is not None and check.tmdb_id:
        about += [check.tmdb_id, check.tmdb_title]
    return hashlib.sha256(json.dumps(about).encode()).hexdigest()[:12]


async def approve(item_id: int, *, card: str | None = None) -> ActionResult:
    """Queue the item for the worker, which hands it to its `deliver` target.

    ``card`` is the ``seen`` stamp of the card or page that was approved from:
    nothing is approved once the item says something else.
    """
    if message := (await _without_title([item_id])).get(item_id):
        return ActionResult(item_id=item_id, status=Status.BUSY, message=message)
    async with async_session() as session:
        if card is not None:
            item = await session.get(MediaItem, item_id, with_for_update=True)
            check = await _check_of(session, item_id)
            if item is not None and (item.status in REVIEWABLE_STATUSES or _may_match(item)) and seen(item, check) != card:
                return ActionResult(item_id=item_id, status=Status.BUSY, message=CARD_CHANGED)
        row = (await session.execute(_approve_statement([item_id]))).one_or_none()
        if row is None:
            item = await session.get(MediaItem, item_id)
            if item is None:
                return _not_found(item_id)
            return ActionResult(item_id=item_id, status=Status.BUSY, message=_not_approvable(item))
        await delivery.forget_marks(session, [item_id])
        await session.commit()
    retry.forget_outages()
    title = row.title
    return ActionResult(
        item_id=item_id,
        status=Status.OK,
        message=_approved_message(title, row.media_type, row.origin_key),
        title=title,
    )


async def approve_many(
    item_ids: Iterable[int], *, waiting: Iterable[int] = (), shown: Mapping[int, str] | None = None,
) -> list[int]:
    """Approve every item that may be approved; return the ids that were.

    Never one the policy rejected: overruling it is a decision about that one item (`approve`).
    One that waits for data only when it is in `waiting`: the ids the person
    was told are approved without that data. ``shown`` is the ``seen``
    stamp each was drawn with: one that says something else since, or has none, is left. So is one
    episode that would order its whole series: its own card says that, a row does not.
    """
    ids = [int(i) for i in item_ids]
    if not ids:
        return []
    untitled = await _without_title(ids)
    ids = [i for i in ids if i not in untitled]
    if not ids:
        return []
    async with async_session() as session:
        if shown is not None:
            now = (await session.execute(
                select(MediaItem).where(MediaItem.id.in_(ids)).order_by(MediaItem.id).with_for_update()
            )).scalars().all()
            checks = {c.media_item_id: c for c in (await session.execute(
                select(ContentCheck).where(ContentCheck.media_item_id.in_(ids))
            )).scalars().all()}
            ids = [item.id for item in now if shown.get(item.id) == seen(item, checks.get(item.id))]
        rows = (await session.execute(_approve_statement(ids, overrule=False).where(MediaItem.signals[META_EPISODE].as_string().is_(None), or_(
            MediaItem.status != ItemStatus.AWAITING_DATA, MediaItem.id.in_(list(waiting)),
        )))).all()
        await delivery.forget_marks(session, [row.id for row in rows])
        await session.commit()
    retry.forget_outages()
    return [row.id for row in rows]


async def reject(item_id: int, ingester: TelegramIngester | None) -> RejectResult:
    """Reject the item, drop the torrent it added and act on its post as its source says."""
    outcome = await reject_item(item_id)
    if not outcome.rejected:
        async with async_session() as session:
            item = await session.get(MediaItem, item_id)
        if item is None:
            return _not_found(item_id, RejectResult)
        if item.status in _FINISHED_STATUSES:
            # Nothing holds it; it is past the point a rejection could change.
            return RejectResult(
                item_id=item_id, status=Status.BUSY,
                message=f"This item is already {item.status.value}.",
            )
        return _busy(item_id, RejectResult)
    done = await finish_rejection(outcome, ingester, search_service.qbittorrent)
    message = _REJECTED.get(done, _REJECTED_POST_UNCHANGED)
    if dryrun.active():
        message = _REJECTED_DRY_RUN.get(done, message)
    if outcome.request_origin is not None:
        # A request has no post to speak of.
        message = "Rejected."
    if outcome.remote_note:
        message = f"{message} {outcome.remote_note}"
    return RejectResult(
        item_id=item_id,
        status=Status.OK,
        message=message,
        deletes_post=done == "deleted",
        remote_note=outcome.remote_note,
        remote_failed=outcome.remote_failed,
        post_unchanged=outcome.request_origin is None and done not in _REJECTED,
    )


SEARCH_NOT_STORED = "The search ran, but its releases could not be stored. The item is left as it was; the log says why."


async def search(
    item_id: int,
    *,
    from_statuses: Iterable[ItemStatus] = REVIEWABLE_STATUSES,
    op: str = OP_MANUAL_SEARCH,
) -> SearchOutcome:
    """Search Prowlarr for the item and store what came back for a person to pick.

    The query is the worker's: the season, never the quality, and no year for
    books. `/rescan` passes NO_MATCH as the only status it may claim from.
    Not for a request of Seerr or AudioBookRequest: that app searches for it.

    Searching decides nothing: the item goes back to the status and the message
    it had, with what was found on offer. The state it was in tells, not
    `reviewed_at`: an approved item whose releases did not fit waits for a
    person with that still set. Only an approved item that waits for a release
    (NO_MATCH) takes the search's outcome, and one that failed (ERROR) moves
    when there are releases to pick from.
    """
    statuses = list(from_statuses)
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        if item is None:
            return _not_found(item_id, SearchOutcome)
        if not item.title:
            return SearchOutcome(
                item_id=item_id, status=Status.FAILED,
                message="This item has no title to search for.",
            )
        if delivery.request_kind(item.origin_key) is not None:
            return SearchOutcome(
                item_id=item_id, status=Status.FAILED,
                message=delivery.grab_refusal(item.media_type, origin_key=item.origin_key),
            )
        if not search_service.has_search():
            # It could only fail: nothing is claimed, stored or changed.
            return SearchOutcome(item_id=item_id, status=Status.FAILED, message=NO_SEARCH_MESSAGE)
        before, error_before, approved = item.status, item.error_message, item.reviewed_at is not None
        moves_on = {ItemStatus.NO_MATCH, ItemStatus.ERROR} if approved else set()
        claim = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.id == item_id,
                MediaItem.status == before,
                MediaItem.status.in_(statuses),
            )
            .values(status=ItemStatus.SEARCHING, error_message=op)
            .returning(
                MediaItem.title,
                MediaItem.year,
                MediaItem.season,
                MediaItem.media_type,
                MediaItem.raw_text,
                MediaItem.signals,
            )
        )
        claimed = claim.one_or_none()
        if claimed is None:
            return _busy(item_id, SearchOutcome)
        # What the worker's ItemRef carries, so a person's search asks the
        # trackers the same question: a direct search filters by these ids.
        asked = search_service.asked_of(claimed, await _check_of(session, item_id))
        await session.commit()

    try:
        try:
            result = await search_service.search_for(asked)
        except Exception as exc:
            log.exception("The search for item %d raised", item_id)
            result = search_service.SearchResult(error=type(exc).__name__)
        failure = search_service.search_failure(result)

        async with async_session() as session:
            # A search that did not complete stores nothing: the last one that did
            # stays the item's latest, with its releases still on offer.
            ts = None if failure else search_service.store_search(
                session, item_id, result, search_service.first_that_fits(result, asked),
            )
            await session.flush()
            final_status = (
                ItemStatus.PENDING_REVIEW
                if result.results
                else ItemStatus.ERROR if result.error else ItemStatus.NO_MATCH
            )
            put_back = before not in moves_on or (before is ItemStatus.ERROR and not result.results)
            await session.execute(
                update(MediaItem)
                .where(
                    MediaItem.id == item_id,
                    MediaItem.status == ItemStatus.SEARCHING,
                    MediaItem.error_message == op,
                )
                .values(
                    status=before if put_back else final_status,
                    # Still no release: what the daily asking wrote is still true.
                    error_message=error_before if put_back or final_status is ItemStatus.NO_MATCH else failure,
                    # Still no release: an approved item goes on being asked for every day.
                    **({} if put_back or final_status is ItemStatus.NO_MATCH else retry.CLEARED),
                )
            )
            await session.commit()
            search_id = ts.id if ts is not None else None
            releases = list(ts.prowlarr_results or []) if ts is not None else []
    except BaseException as exc:
        # Nothing else takes the item out of the claim before a restart. Shielded: a cancelled request ends here too.
        await asyncio.shield(_let_go(item_id, op, before, error_before))
        if not isinstance(exc, Exception):
            raise
        log.exception("What the search for item %d found could not be stored", item_id)
        return SearchOutcome(item_id=item_id, status=Status.FAILED, title=claimed.title, message=SEARCH_NOT_STORED)

    left = " The item is left as it was." if put_back else ""
    if failure:
        return SearchOutcome(
            item_id=item_id, status=Status.FAILED, title=claimed.title,
            message=f"{failure}.{left}", search_id=search_id, ran=True,
        )
    count = len(result.results)
    return SearchOutcome(
        item_id=item_id,
        status=Status.OK,
        title=claimed.title,
        message=(
            f"Found {count} release{'s' if count != 1 else ''}."
            if count else f"No releases found.{left}"
        ),
        search_id=search_id,
        releases=releases,
        ran=True,
    )


async def latest_search(item_id: int) -> TorrentSearch | None:
    """The item's most recent stored search, if it has one."""
    async with async_session() as session:
        return (
            await session.execute(
                select(TorrentSearch)
                .where(TorrentSearch.media_item_id == item_id)
                .order_by(TorrentSearch.searched_at.desc(), TorrentSearch.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _check_of(session, item_id: int) -> ContentCheck | None:
    return (
        await session.execute(select(ContentCheck).where(ContentCheck.media_item_id == item_id))
    ).scalar_one_or_none()


async def grab_best(item_id: int) -> ActionResult | None:
    """Grab the best release of the latest search, which is its first. None when that is not the item's title."""
    stored = await latest_search(item_id)
    async with async_session() as session:
        item, check = await session.get(MediaItem, item_id), await _check_of(session, item_id)
    if stored is None or item is None:
        return None
    if not search_service.still_best(stored.best_match_title, stored.best_match_size, item, check):
        return None
    return await grab(item_id, stored.id, 0)


PICK_UNKNOWN = "It is not known whether the picked release was added. Look in qBittorrent, then pick it again or reject the item."


@dryrun.about_item("item_id")
async def grab(item_id: int, search_id: int, index: int) -> ActionResult:
    """Add the release a person picked from a stored search to qBittorrent.

    Only for a type `deliver` sends to the download client. Radarr, Sonarr
    and Seerr pick their own release, and a type delivered nowhere gets none.
    """
    async with async_session() as session:
        ts = await session.get(TorrentSearch, search_id)
        item = await session.get(MediaItem, item_id)
    releases = (ts.prowlarr_results or []) if ts is not None else []
    if ts is None or ts.media_item_id != item_id or not 0 <= index < len(releases):
        return _not_found(
            item_id, message="That release is no longer listed. Search again.",
        )
    refusal = (
        delivery.grab_refusal(item.media_type, origin_key=item.origin_key) if item is not None else None
    )
    if refusal:
        return ActionResult(item_id=item_id, status=Status.FAILED, title=item.title, message=refusal)
    selected = releases[index]
    magnet = selected.get("magnet_url")
    download_url = selected.get("download_url")

    async with async_session() as session:
        claim = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.id == item_id,
                MediaItem.status.in_(REVIEWABLE_STATUSES),
                # A match a person set meanwhile took the search with it: the release is of the title before.
                exists().where(TorrentSearch.id == search_id),
            )
            .values(status=ItemStatus.SEARCHING, error_message=OP_MANUAL_DOWNLOAD)
            .returning(MediaItem.media_type, MediaItem.title)
        )
        claimed = claim.one_or_none()
        if claimed is None:
            return _busy(item_id)
        # A torrent an earlier approval may have added, with no answer to say so.
        dl = (
            await session.execute(select(Download).where(Download.media_item_id == item_id))
        ).scalar_one_or_none()
        unsettled = dl is not None and dl.status == DownloadStatus.PENDING and dl.created_torrent
        left = dl.qbittorrent_hash if unsettled else None
        await session.commit()

    try:
        add_result = await search_service.add_release(selected, claimed.media_type)

        async with async_session() as session:
            await search_service.record_download(
                session, item_id, add_result, op=OP_MANUAL_DOWNLOAD,
                media_type=claimed.media_type,
                download_url=download_url, magnet_url=magnet, torrent_search_id=search_id,
            )
            if left and not add_result:
                # Still the torrent to look for when the item is approved again.
                await session.execute(
                    update(Download).where(Download.media_item_id == item_id)
                    .values(status=DownloadStatus.PENDING, qbittorrent_hash=left, created_torrent=True)
                )
                await session.commit()
    except retry.ClaimLost:
        # Somebody decided meanwhile. What was added is taken back, or said on the item.
        return _busy(item_id)
    except BaseException as exc:
        # Nothing else takes the item out of the claim before a restart. Shielded: a cancelled request ends here too.
        await asyncio.shield(_let_go(item_id, OP_MANUAL_DOWNLOAD, ItemStatus.ERROR, PICK_UNKNOWN))
        if not isinstance(exc, Exception):
            raise
        log.exception("The release picked for item %d could not be added", item_id)
        return ActionResult(item_id=item_id, status=Status.FAILED, title=claimed.title, message=PICK_UNKNOWN)

    also = ""
    if add_result and add_result.hash and left and left != add_result.hash:
        # The picked release takes its place: the title does not download twice.
        # Said on the item first: its row names the new one now, and nothing else knows of this one.
        note = f"an earlier torrent of it (hash {left[:16]}) may still be in qBittorrent. Look there, and remove it"
        await _say(item_id, note)
        if await search_service.qbittorrent.remove_torrent(left):
            await _say(item_id, note, over=True)
        else:
            also = " An earlier torrent of it could not be removed. Look in qBittorrent."
    title = selected.get("title") or claimed.title
    if add_result:
        return ActionResult(
            item_id=item_id, status=Status.OK, title=title,
            message=f"{'Would have downloaded' if dryrun.active() else 'Downloading'} {title or 'the release'}.{also}",
        )
    return ActionResult(
        item_id=item_id, status=Status.FAILED, title=title,
        message=search_service.refusal_of(add_result),
    )


async def _say(item_id: int, note: str, *, over: bool = False) -> None:
    """Write a delivery reason on the item, or take it off once it is over."""
    async with async_session() as session:
        item = await session.get(MediaItem, item_id, with_for_update=True)
        if item is None:
            return
        said = delivery._with_reasons(item, [note])
        item.reasons = [r for r in said if r["text"] != note] if over else said
        await session.commit()


async def next_for_review(after: MediaItem | None = None) -> MediaItem | None:
    """The next item waiting for a decision, oldest first.

    With `after`, the first one queued after it, wrapping round to the oldest;
    `after` itself is never the answer.
    """
    query = (
        select(MediaItem)
        .where(MediaItem.status == ItemStatus.PENDING_REVIEW)
        .order_by(MediaItem.created_at.asc(), MediaItem.id.asc())
        .limit(1)
    )
    async with async_session() as session:
        if after is None:
            return (await session.execute(query)).scalar_one_or_none()
        query = query.where(MediaItem.id != after.id)
        if after.created_at is not None:
            later = (
                await session.execute(
                    query.where(
                        or_(
                            MediaItem.created_at > after.created_at,
                            and_(
                                MediaItem.created_at == after.created_at,
                                MediaItem.id > after.id,
                            ),
                        )
                    )
                )
            ).scalar_one_or_none()
            if later is not None:
                return later
        return (await session.execute(query)).scalar_one_or_none()


async def skip(item_id: int) -> SkipResult:
    """Leave the item as it is and move on to the one queued after it.

    Skipping changes nothing about the item. It used to answer with the oldest
    pending item, which is the one just skipped, so Skip showed it again.
    """
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
    nxt = await next_for_review(item if item is not None else MediaItem(id=item_id))
    return SkipResult(
        item_id=item_id,
        status=Status.OK,
        message="Skipped." if nxt is not None else "Skipped. Nothing else is waiting for you.",
        title=item.title if item is not None else None,
        next_item=nxt,
    )


# What a re-run says, by what the policy did with the item this time.
_RERUN = {
    "approve": "The policy approved it. It is queued for download.",
    "review": "The policy still leaves it to you.",
    "wait": "The policy is still waiting for data.",
    "reject": "The policy rejected it.",
}
RERUN_LOOKUP_MISSED = (
    "TMDB did not find the title this time, so nothing was changed: "
    "the item keeps its data and its verdict. Try again later."
)
RERUN_NOT_RUN = "The policy could not be run again just now. Nothing was changed."
RERUN_STILL_WAITING = (
    "The policy could not be run again just now. "
    "The item waits for data and is tried again within the hour."
)
RERUN_NO_MATCH = " TMDB gave nothing for the title, so it was decided without that data."
RERUN_UNREAD = (
    "Its .torrent was not read, so the policy has nothing to decide it on. "
    "Nothing was changed: approve or reject it yourself."
)
RERUN_SEERR_DECLINED = (
    "The policy's rejection declined its Seerr request, and Seerr approves no declined request. "
    "Nothing was changed: the title has to be asked for again in Seerr."
)
RERUN_ABREQ_DELETED = (
    "The policy's rejection deleted its AudioBookRequest request. "
    "Nothing was changed: the book has to be asked for again in AudioBookRequest."
)


async def _put_back(item_id: int, status: ItemStatus, error_message: str | None, *held) -> None:
    """Return an item an action took to where it was, unless something took it since.

    ``held`` is what tells that nothing did; `rerun` moves its item to waiting.
    """
    async with async_session() as session:
        await session.execute(
            update(MediaItem)
            .where(MediaItem.id == item_id, *(held or (MediaItem.status == ItemStatus.AWAITING_DATA,)))
            .values(status=status, error_message=error_message)
        )
        await session.commit()


async def _let_go(item_id: int, op: str, status: ItemStatus, error_message: str | None) -> None:
    """Take an item out of a claim whose work broke off. Never raises: the hourly pass tries again."""
    from vettarr import pipeline

    try:
        await _put_back(item_id, status, error_message, MediaItem.status == ItemStatus.SEARCHING, MediaItem.error_message == op)
    except Exception:
        log.exception("Item %d could not be put back; the next re-check does", item_id)
        pipeline.give_back_later(item_id, status, error_message, held=(ItemStatus.SEARCHING, op))


async def rerun(item_id: int) -> ActionResult:
    """Decide the item again, under the policy as it is now.

    Only an item no person has decided: one in the review queue, one waiting
    for data, or one the policy rejected. It goes back to waiting and through
    the hourly re-check's own claim and conditional write, so its lookups are
    asked again and a decision a person takes meanwhile is the one that
    stands. The reviewers are not told a second time about an item that is
    held again.

    Not a Seerr request the policy rejected: that rejection declined the
    request (or the next poll does), and a declined request cannot be
    approved. Deciding the item again would only set it against Seerr. The
    same for an AudioBookRequest request, which the rejection deleted.

    Nor one whose .torrent was not read: a search moves it to the review
    queue, and the policy would decide it on the file's name alone.

    A re-run that decides nothing changes nothing. TMDB answers an outage, a
    refused key and a rate limit the way it answers "no such title", so an
    item that had a match and gets none now keeps its stored data, its
    reasons and its place: deciding it on the empty answer would erase what
    the reviewer reads, and could approve a title held for what that data said.
    """
    from vettarr.pipeline import recheck_waiting_items

    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        if item is None:
            return _not_found(item_id)
        if unread_torrent(item.reasons) is not None:
            return ActionResult(item_id=item_id, status=Status.FAILED, title=item.title, message=RERUN_UNREAD)
        kind = delivery.request_kind(item.origin_key)
        if (
            kind is not None and item.status is ItemStatus.REJECTED
            and item.reviewed_at is None and item.policy_outcome == "reject"
        ):
            refused = RERUN_ABREQ_DELETED if kind == delivery.ABREQ else RERUN_SEERR_DECLINED
            return ActionResult(item_id=item_id, status=Status.FAILED, title=item.title, message=refused)
        before, error_before = item.status, item.error_message
        row = (
            await session.execute(
                update(MediaItem)
                .where(
                    MediaItem.id == item_id,
                    MediaItem.status == before,
                    _undecided(),
                )
                .values(status=ItemStatus.AWAITING_DATA, error_message=None)
                .returning(MediaItem.title)
            )
        ).one_or_none()
        if row is None:
            return _busy(item_id)
        await session.commit()

    decisions: list[str] = []
    missed: list[int] = []
    await recheck_waiting_items(
        1, only_ids=[item_id], decisions=decisions, push_held=False, keep_match=True, missed=missed,
    )
    if not decisions:
        await _put_back(item_id, before, error_before)
        if missed:
            message = RERUN_LOOKUP_MISSED
        elif before is ItemStatus.AWAITING_DATA:
            message = RERUN_STILL_WAITING
        else:
            message = RERUN_NOT_RUN
        return ActionResult(item_id=item_id, status=Status.FAILED, title=row.title, message=message)

    message = _RERUN.get(decisions[0], "The policy was run again.")
    async with async_session() as session:
        looked_up = (
            await session.execute(
                select(ContentCheck.tmdb_id).where(ContentCheck.media_item_id == item_id)
            )
        ).one_or_none()
    # A check row with no match: the title was looked up and TMDB had nothing.
    if looked_up is not None and looked_up[0] is None:
        message += RERUN_NO_MATCH
    return ActionResult(item_id=item_id, status=Status.OK, title=row.title, message=message)


# --- another TMDB match --------------------------------------------------------

_KIND = {MediaType.MOVIE: ("movie", "film"), MediaType.SERIES: ("tv", "series")}
_BARE_ID = re.compile(r"[0-9]+")
#: A title's page on TMDB and nothing around it: this field names one title.
_TITLE_PAGE = re.compile(
    r"(?:https?://)?(?:www\.)?themoviedb\.org/(?:[a-z]{2}(?:-[a-z]{2})?/)?"
    r"(?:(?P<movie>movie)|tv)/(?P<id>[0-9]+)(?:-[\w%.~-]*)?(?(movie)|(?:/season/[0-9]+)?)/?"
    r"(?:\?[\w%&=.~-]*)?(?:#[\w%.~-]*)?",
    re.IGNORECASE,
)
_LINK_MAX_CHARS = 500
#: The id column is an int4: TMDB has no title past it, and the database no room.
_TMDB_ID_MAX = 2**31 - 1

MATCH_NOT_VIDEO = "Only a film or a series has a TMDB match."
MATCH_REQUEST = "This item is a request, and the request itself names its title. Reject it and ask for the right one there."
MATCH_UNREAD = "Its .torrent was not read, so a match would decide nothing. Approve or reject it yourself."
MATCH_NO_TITLE = "This post has no title, so there is nothing to match."
MATCH_TMDB_OFF = "TMDB is switched off in Setup, so no title can be looked up."
MATCH_NOT_READ = "That is not a TMDB link or id. Paste the title's page from themoviedb.org, or its number."
MATCH_TMDB_SILENT = "TMDB did not answer, so nothing was changed. Try again in a moment."
MATCH_NOT_WAITING = "A match can only be set while the item waits for a decision. Nothing was changed."
MATCH_MOVED = "This item changed in the meantime, so the match was not set. Look at it again."
MATCH_NOT_RUN = "The item could not be checked on that title just now. Nothing was changed."
MATCH_NOT_PUT_BACK = (
    "The item could not be checked on that title, and the database did not answer to put it back. "
    "That is done within the hour, before the next re-check."
)


def match_refusal(item: MediaItem) -> str | None:
    """Why the item's kind takes no other TMDB match, whatever its status. The page asks it too."""
    if item.media_type not in _KIND:
        return MATCH_NOT_VIDEO
    if delivery.request_kind(item.origin_key) is not None:
        return MATCH_REQUEST
    if unread_torrent(item.reasons) is not None:
        return MATCH_UNREAD
    if not item.title:
        return MATCH_NO_TITLE
    if not settings.config.integrations.enabled("tmdb"):
        return MATCH_TMDB_OFF
    return None


def _asked_id(text: str, media_type: MediaType) -> tuple[int | None, str]:
    """The TMDB id a person typed or pasted, or None and why it is refused."""
    text = (text or "").strip()
    if len(text) > _LINK_MAX_CHARS:
        return None, MATCH_NOT_READ
    kind, called = _KIND[media_type]
    if _BARE_ID.fullmatch(text):
        return int(text), ""
    page = _TITLE_PAGE.fullmatch(text)
    if page is None:
        return None, MATCH_NOT_READ
    if (kind == "movie") != bool(page["movie"]):
        other = "film" if page["movie"] else "series"
        return None, f"That link is a {other} on TMDB, and this item is a {called}. Nothing was changed."
    return int(page["id"]), ""


def _not_matchable(item: MediaItem) -> str:
    """Why an item in this status takes no match now."""
    if item.status in REVIEWABLE_STATUSES:
        return MATCH_NOT_WAITING
    return _not_approvable(item)


def _may_match(item: MediaItem) -> bool:
    """`_undecided`, read from a loaded row."""
    if item.status is ItemStatus.REJECTED:
        return item.reviewed_at is None and item.policy_outcome == "reject"
    return item.status in (ItemStatus.PENDING_REVIEW, ItemStatus.AWAITING_DATA)


async def set_match(item_id: int, text: str) -> ActionResult:
    """Say which TMDB title the item is, and have the policy decide it again on that title.

    Never an approval by itself: the rules read the new title's data, and what
    they say is done. Only for an item no person has decided, as `rerun`, and
    never for a request, which names its title itself.

    TMDB is asked before anything is claimed, and once: every refusal leaves
    the item exactly as it was. The claim then holds only for the status and
    the named id that were read first, so of two clicks one acts. What the
    title brings and the decision are written together (`decide_with_match`),
    and a run that breaks off, or whose request is cancelled, puts the item back.
    """
    from vettarr import pipeline

    def refused(message: str, status: Status = Status.FAILED) -> ActionResult:
        return ActionResult(item_id=item_id, status=status, title=item.title, message=message)

    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
    if item is None:
        return _not_found(item_id)
    if message := match_refusal(item):
        return refused(message)
    if not _may_match(item):
        return refused(_not_matchable(item), Status.BUSY)
    before, error_before, named_before = item.status, item.error_message, item.named_tmdb_id
    tmdb_id, message = _asked_id(text, item.media_type)
    if tmdb_id is None:
        return refused(message)
    if tmdb_id == named_before:
        return refused(f"This item is already matched to TMDB {tmdb_id}. Rerun policy checks it again.")
    called = _KIND[item.media_type][1]
    unknown = f"TMDB knows no {called} with the id {tmdb_id}. Nothing was changed."
    if not 0 < tmdb_id <= _TMDB_ID_MAX:
        return refused(unknown)
    match = await pipeline.tmdb_client.by_id(tmdb_id, item.media_type)
    if match.lookup_failed:
        return refused(MATCH_TMDB_SILENT)
    if not match.tmdb_id or not (match.title or match.original_title):
        return refused(unknown)

    async def put_back() -> bool:
        try:
            await _put_back(
                item_id, before, error_before,
                MediaItem.status == ItemStatus.CHECKING, MediaItem.error_message == OP_RECHECK,
            )
            return True
        except Exception:
            log.exception("Item %d could not be put back; the next re-check does", item_id)
            pipeline.give_back_later(item_id, before, error_before)
            return False

    outcome = None
    try:
        async with async_session() as session:
            claimed = (
                await session.execute(
                    update(MediaItem)
                    .where(
                        MediaItem.id == item_id,
                        MediaItem.status == before,
                        MediaItem.named_tmdb_id.is_not_distinct_from(named_before),
                        _undecided(),
                    )
                    .values(status=ItemStatus.CHECKING, error_message=OP_RECHECK)
                    .returning(MediaItem.id)
                )
            ).one_or_none()
            if claimed is None:
                now = await session.get(MediaItem, item_id, populate_existing=True)
                if now is None:
                    return _not_found(item_id)
                return refused(MATCH_MOVED if _may_match(now) else _not_matchable(now), Status.BUSY)
            await session.commit()
        outcome = await pipeline.decide_with_match(
            item_id, match, was_held=before is ItemStatus.PENDING_REVIEW,
        )
    except asyncio.CancelledError:
        # Shielded: a second cancellation must not leave it half way either.
        await asyncio.shield(put_back())
        raise
    except Exception:
        log.exception("Item %d could not be decided on the match a person set", item_id)
    if outcome is None:
        if not await asyncio.shield(put_back()):
            return refused(MATCH_NOT_PUT_BACK)
        async with async_session() as session:
            now = await session.get(MediaItem, item_id)
        if now is None:
            return _not_found(item_id)
        if not _may_match(now):
            return refused(_not_matchable(now), Status.BUSY)
        return refused(MATCH_NOT_RUN)
    name = match.title or match.original_title
    what = f"{name} ({match.year})" if match.year else name
    return ActionResult(
        item_id=item_id, status=Status.OK, title=name,
        message=f"Matched to {what}. {_RERUN.get(outcome, 'The policy was run again.')}",
    )
