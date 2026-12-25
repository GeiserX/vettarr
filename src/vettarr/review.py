"""The one place that decides what rejecting an item actually does.

The web UI, the bulk action and the Telegram bot all reject items, and the
rules are the same in all three: which statuses may be rejected, whose
Telegram post may be deleted, and what happens to a torrent that is already
running. Keeping them here means there is a single rule to change.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select

from vettarr import delivery, dryrun, ingest, retry
from vettarr.database import async_session
from vettarr.models import (
    DELETABLE_ON_REJECT,
    REJECTABLE_STATUSES,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    pass_torrent_on,
)

if TYPE_CHECKING:
    from vettarr.ingest import PostActions

log = logging.getLogger(__name__)


@dataclass
class RejectOutcome:
    """What the rejection changed, and what still has to be cleaned up."""

    item_id: int
    rejected: bool = False
    #: Set only when this item's Telegram post may be acted on (on_reject).
    telegram_message_id: int | None = None
    #: Set only when this item's own add put the torrent in qBittorrent, so
    #: dropping it takes away nothing that was there beforehand.
    torrent_hash: str | None = None
    #: Where the item was delivered, when that was Radarr, Sonarr or Seerr,
    #: and what it is called there.
    delivery_target: str | None = None
    remote_id: str | None = None
    #: True only when this item's own delivery made the entry or the request
    #: there, so taking it back undoes nothing that was there beforehand.
    delivery_created: bool = False
    #: Sonarr's finer record of the same: which monitoring flags the delivery
    #: turned on (`Download.remote_changes`).
    delivery_changes: dict | None = None
    #: What was done at the delivery target, in one sentence. Set by
    #: `finish_rejection`.
    remote_note: str | None = None
    #: True when the target could not be told and still has the title.
    remote_failed: bool = False
    #: The item's ``origin_key`` when it is a request a seerr or an abreq
    #: source took (``delivery.request_kind``). Rejecting the item declines
    #: that request in Seerr, or deletes it in AudioBookRequest.
    request_origin: str | None = None


KEPT_FOR_ANOTHER = "Another item downloads the same torrent, so it stays in qBittorrent."
NOT_REMOVED = "qBittorrent could not be told, and may still have its torrent. Remove it in qBittorrent."


async def _left_to_another(session, download: Download) -> bool:
    """Whether another item still wants the torrent this one added. It is then that item's to remove."""
    # Every row of the torrent is locked and read again, this one too, whoever added it: of two
    # rejections at once, the second sees what the first one passed on to it.
    rows = (
        await session.execute(
            select(Download, MediaItem.status).join(MediaItem, MediaItem.id == Download.media_item_id)
            .where(Download.qbittorrent_hash == download.qbittorrent_hash)
            .order_by(Download.id).with_for_update(of=Download).execution_options(populate_existing=True)
        )
    ).all()
    if not download.created_torrent:
        return False
    # An item that failed can keep a row that was never settled. It wants nothing until it is approved again.
    wanted = (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING, DownloadStatus.COMPLETED)
    live = (ItemStatus.APPROVED, ItemStatus.SEARCHING, ItemStatus.DOWNLOADING, ItemStatus.COMPLETED)
    other = next((d for d, item in rows if d is not download and d.status in wanted and item in live), None)
    if other is None:
        return False
    pass_torrent_on(download, other)
    return True


async def reject_item(item_id: int) -> RejectOutcome:
    """Mark an item rejected, if its current status allows it.

    An auto-approved item can be taken back right up to the moment the
    download finishes. A PARSE_FAILED item can be rejected, but its Telegram
    post is never deleted: the service could not read that post, so it does not
    get to destroy it.
    """
    async with async_session() as session:
        item = await session.get(MediaItem, item_id, with_for_update=True)
        if item is None or item.status not in REJECTABLE_STATUSES:
            return RejectOutcome(item_id=item_id, rejected=False)

        deletable = item.status in DELETABLE_ON_REJECT
        torrent_hash = kept = None
        delivered: dict = {}

        download = (
            await session.execute(
                select(Download).where(Download.media_item_id == item_id)
            )
        ).scalars().first()
        if download is not None:
            # qBittorrent answers an add with the hash of a torrent it was
            # already holding, so a recorded hash is not proof we put it there.
            # Only a torrent this item created is ours to delete with its files.
            if download.qbittorrent_hash and await _left_to_another(session, download):
                kept = KEPT_FOR_ANOTHER
            elif download.created_torrent:
                torrent_hash = download.qbittorrent_hash
            if download.delivery_target in delivery.REMOTE:
                delivered = {
                    "delivery_target": download.delivery_target,
                    "remote_id": download.remote_id,
                    "delivery_created": bool(download.created_torrent),
                    "delivery_changes": download.remote_changes,
                }
            # Whatever happens to the torrent, the row stops being a live
            # download. Left as DOWNLOADING, the poller would see it finish and
            # flip the rejected item back to completed.
            if download.status in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING):
                download.status = DownloadStatus.CANCELLED

        message_id = item.telegram_message_id
        asked = item.origin_key if delivery.request_kind(item.origin_key) else None
        item.status = ItemStatus.REJECTED
        item.reviewed_at = datetime.now(timezone.utc)
        for column, value in retry.CLEARED.items():
            setattr(item, column, value)
        await session.commit()

    return RejectOutcome(
        item_id=item_id,
        rejected=True,
        telegram_message_id=message_id if deletable else None,
        torrent_hash=torrent_hash,
        request_origin=asked,
        remote_note=kept,
        **delivered,
    )


@dryrun.about_item("outcome")
async def finish_rejection(
    outcome: RejectOutcome,
    posts: PostActions | None,
    qbittorrent=None,
) -> str:
    """Act on the Telegram post (its source's on_reject) and drop the torrent, where allowed.

    An item delivered to Radarr, Sonarr or Seerr is taken back there instead
    (``delivery.take_back``), and an item that is a Seerr or AudioBookRequest
    request has that request declined or deleted (``delivery.decline_for``). ``outcome.remote_note``
    says what was done, and ``outcome.remote_failed`` that the target could
    not be told.

    Returns what happened to the post, as ``PostActions.after`` says it:
    deleted, reacted, none, refused, unavailable or failed.
    """
    if not outcome.rejected:
        return "none"
    # A .torrent the post carried is not needed once the item is rejected.
    ingest.forget_torrent(outcome.item_id)

    if outcome.torrent_hash and qbittorrent is not None:
        try:
            removed = await qbittorrent.remove_torrent(outcome.torrent_hash)
        except Exception:
            log.exception("Could not remove torrent for item %d", outcome.item_id)
            removed = False
        if not removed:
            outcome.remote_note, outcome.remote_failed = NOT_REMOVED, True
            try:
                await delivery._note_taken_back(
                    outcome.item_id, delivery.TakenBack(NOT_REMOVED, failed=True), delivery.QBITTORRENT, outcome.torrent_hash)
            except Exception:
                log.exception("Could not write that the torrent of item %d is still there", outcome.item_id)

    if outcome.request_origin is not None:
        # The item is a request: the app it came from is told no. A request
        # this app had already approved is past declining, and the answer says so.
        try:
            taken = await delivery.decline_for(outcome.item_id, outcome.request_origin)
        except Exception:
            log.exception("Could not decline the request of item %d", outcome.item_id)
        else:
            if taken is not None:
                outcome.remote_note, outcome.remote_failed = taken.note, taken.failed
    elif outcome.delivery_target:
        try:
            taken = await delivery.take_back(
                outcome.item_id, outcome.delivery_target, outcome.remote_id,
                outcome.delivery_created, outcome.delivery_changes,
            )
        except Exception:
            log.exception("Could not take item %d back from %s", outcome.item_id, outcome.delivery_target)
        else:
            if taken is not None:
                outcome.remote_note, outcome.remote_failed = taken.note, taken.failed

    if outcome.telegram_message_id is None or posts is None:
        return "none"
    try:
        return await posts.after("reject", outcome.item_id)
    except Exception:
        log.exception("Telegram on_reject failed for item %d", outcome.item_id)
        return "failed"
