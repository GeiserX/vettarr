from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
from sqlalchemy import or_, select, text, update

from vettarr import delivery, dryrun, events, ingest, retry
from vettarr.config import settings
from vettarr.database import async_session, engine
from vettarr.ingest import add_direct
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_DOWNLOAD,
    OP_RECHECK,
    OP_REPARSE,
    ContentCheck,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    record_torrent_origin,
)
from vettarr.searcher.fits import episode_of
from vettarr.searcher.qbittorrent_client import AddOutcome, before_add
from vettarr.searcher.search_service import (
    ItemRef,
    note_unchecked_files,
    qbittorrent,
    record_download,
    search_and_download,
    still_ours,
)

if TYPE_CHECKING:
    from vettarr.ingest import PostActions

log = logging.getLogger(__name__)

_CONCURRENCY = 3
_POLL_SECONDS = 2
_WORKER_LOCK_ID = 0x4D545249414745
_ERROR_MESSAGE_LIMIT = 200


@asynccontextmanager
async def _closed_on_error(connection):
    """Drop the connection when a statement about the lock fails.

    It may hold the lock all the same, and the pool would keep both.
    """
    try:
        yield
    except BaseException:
        try:
            await connection.invalidate()
        finally:
            await connection.close()
        raise


async def _acquire_worker_lock(stop: asyncio.Event):
    while not stop.is_set():
        connection = await engine.connect()
        async with _closed_on_error(connection):
            acquired = (
                await connection.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": _WORKER_LOCK_ID},
                )
            ).scalar()
        if acquired:
            return connection
        await connection.close()
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass
    return None


async def _recover_interrupted_jobs() -> int:
    async with async_session() as session:
        approval_result = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.status == ItemStatus.SEARCHING,
                MediaItem.error_message == OP_APPROVAL,
            )
            .values(status=ItemStatus.APPROVED, error_message=None)
        )
        # A release a person picked: whether it was added is not known.
        picked = (await session.execute(
            select(MediaItem.id, MediaItem.title).where(
                MediaItem.status == ItemStatus.SEARCHING, MediaItem.error_message == OP_MANUAL_DOWNLOAD,
            )
        )).all()
        await session.execute(
            update(MediaItem)
            .where(MediaItem.status == ItemStatus.SEARCHING)
            .values(
                status=ItemStatus.ERROR,
                error_message="Interrupted operation; recheck item",
            )
        )
        # Items the hourly re-check had claimed when the process stopped. They
        # go back to waiting, which is exactly where they came from.
        await session.execute(
            update(MediaItem)
            .where(
                MediaItem.status == ItemStatus.CHECKING,
                MediaItem.error_message == OP_RECHECK,
            )
            .values(status=ItemStatus.AWAITING_DATA, error_message=None)
        )
        await session.execute(
            update(MediaItem)
            .where(
                MediaItem.status.in_({
                    ItemStatus.PENDING_PARSE,
                    ItemStatus.PARSED,
                    ItemStatus.CHECKING,
                }),
                MediaItem.error_message == OP_REPARSE,
            )
            .values(
                status=ItemStatus.ERROR,
                error_message="Interrupted reparse; recheck item",
            )
        )
        await delivery.resume_asking(session)
        await session.commit()
    reason = "The app stopped while the picked release was being added. Look in qBittorrent, then pick it again or reject"
    for item_id, title in picked:
        events.emit(events.DELIVERY_FAILED, item_id, title=title, target=delivery.QBITTORRENT, reason=reason)
        events.emit(events.NEEDS_YOU, item_id, title=title, target=delivery.QBITTORRENT, reasons=[reason])
    return approval_result.rowcount


async def _claim_approved_items(limit: int) -> list[ItemRef]:
    # An item whose hand-over met an outage waits its turn out here, so a
    # service that is down is not asked every two seconds.
    approved = select(MediaItem).where(
        MediaItem.status == ItemStatus.APPROVED,
        or_(MediaItem.retry_after.is_(None), MediaItem.retry_after <= retry.now()),
    )
    async with async_session() as session:
        result = await session.execute(
            approved
            .order_by(MediaItem.reviewed_at, MediaItem.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        items = result.scalars().all()
        if not items:
            return []

        item_ids = [item.id for item in items]
        checks_result = await session.execute(select(ContentCheck).where(ContentCheck.media_item_id.in_(item_ids)))
        checks = {check.media_item_id: check for check in checks_result.scalars()}

        for item in items:
            item.status = ItemStatus.SEARCHING
            item.error_message = OP_APPROVAL
            # The wait is over; the count goes on until the item settles.
            item.retry_after = None
        await session.commit()

        return [
            ItemRef(
                id=item.id,
                title=item.title,
                year=item.year,
                quality=item.quality,
                season=item.season,
                media_type=item.media_type,
                telegram_message_id=item.telegram_message_id,
                tmdb_id=checks[item.id].tmdb_id if item.id in checks else None,
                imdb_id=checks[item.id].imdb_id if item.id in checks else None,
                tmdb_title=checks[item.id].tmdb_title if item.id in checks else None,
                tmdb_original_title=checks[item.id].tmdb_original_title if item.id in checks else None,
                external_links=list(item.external_links or []),
                origin_key=item.origin_key,
                episode=episode_of(item),
                # Radarr, Sonarr and Seerr need the id all the same, once a person approved it.
                match_doubted=delivery._doubted_match(item) is not None,
            )
            for item in items
        ]


_WHAT_TO_PRESS = ". Press Approve to try again, or Reject; the service log has the details"


def _unreached(exc: BaseException | None) -> str | None:
    """Which service an httpx error is about, by the integration at that address. None for any other error."""
    if not isinstance(exc, httpx.HTTPError):
        return None
    try:
        host = exc.request.url.netloc.decode()
    except RuntimeError:
        return None
    name = "A service"
    for key in ("qbittorrent", "prowlarr"):
        block = getattr(settings.config.integrations, key)
        if block is not None and urlsplit(block.url).netloc == host:
            name = delivery.LABELS.get(key, key.capitalize())
    return str(retry.failure_of(name, exc))


async def _mark_failed(item_id: int, exc: BaseException | None = None) -> None:
    """An error nothing expected: the item goes back to a person, with what is known and what to press."""
    problem = _unreached(exc) or "Search or download failed" + (f" ({type(exc).__name__})" if exc else "")
    reason = f"{problem[:_ERROR_MESSAGE_LIMIT - len(_WHAT_TO_PRESS)]}{_WHAT_TO_PRESS}"
    async with async_session() as session:
        moved = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.id == item_id,
                MediaItem.status == ItemStatus.SEARCHING,
                MediaItem.error_message == OP_APPROVAL,
            )
            .values(
                status=ItemStatus.ERROR,
                error_message=reason,
                **retry.CLEARED,
            )
            .returning(MediaItem.title, MediaItem.media_type)
        )
        row = moved.one_or_none()
        await delivery.forget_marks(session, [item_id])
        await session.commit()
    if row is None:
        return
    about = {"title": row.title, "media_type": getattr(row.media_type, "value", None)}
    events.emit(events.DELIVERY_FAILED, item_id, reason=reason, **about)
    events.emit(events.NEEDS_YOU, item_id, reasons=[reason], **about)


async def _recorded_torrent_hash(item_id: int) -> str | None:
    async with async_session() as session:
        result = await session.execute(
            select(Download.qbittorrent_hash).where(Download.media_item_id == item_id)
        )
        return result.scalars().first()


async def _download_confirmed(item_id: int) -> str | None:
    """The hash of the item's torrent once the client is seen downloading it, else None."""
    torrent_hash = await _recorded_torrent_hash(item_id)
    if not torrent_hash:
        log.warning("No qBittorrent hash recorded for item %d; keeping group post", item_id)
        return None
    if await qbittorrent.confirm_torrent_healthy(torrent_hash):
        return torrent_hash
    log.warning(
        "Torrent %s for item %d is not downloading; keeping group post",
        torrent_hash,
        item_id,
    )
    return None


async def _pending_add(session, item_id: int) -> Download | None:
    """The add of this item whose outcome nobody recorded, if there is one."""
    return (
        await session.execute(select(Download).where(
            Download.media_item_id == item_id,
            Download.status == DownloadStatus.PENDING,
            Download.qbittorrent_hash.is_not(None),
            Download.delivery_target.is_(None),
        ))
    ).scalar_one_or_none()


async def _remember_add(item_id: int, info_hash: str, held_before: bool, **release) -> Callable[[], Awaitable[None]]:
    """Write down the torrent about to be added, and whether the client held it already (`before_add`).

    Returns what to call when the add never reached the client: that torrent
    is then no more this item's than it was.
    """
    async with async_session() as session:
        dl = (
            await session.execute(select(Download).where(Download.media_item_id == item_id))
        ).scalar_one_or_none()
        if dl is None:
            dl = Download(media_item_id=item_id)
            session.add(dl)
        # What this call writes is all `never_sent` takes back: a rejection meanwhile can pass a held torrent on to this item.
        claimed = not held_before and not (dl.created_torrent and dl.qbittorrent_hash == info_hash)
        record_torrent_origin(dl, still_ours(dl, AddOutcome(hash=info_hash, created=not held_before)))
        for name in ("download_url", "magnet_url", "torrent_search_id"):
            setattr(dl, name, release.get(name))
        dl.status, dl.progress, dl.started_at = DownloadStatus.PENDING, 0.0, None
        await session.commit()

    async def never_sent() -> None:
        if not claimed:
            return
        async with async_session() as session:
            await session.execute(
                update(Download)
                .where(Download.media_item_id == item_id, Download.qbittorrent_hash == info_hash)
                .values(created_torrent=False)
            )
            await session.commit()

    return never_sent


async def _attach(ref: ItemRef) -> bool:
    """Take up the torrent an earlier try added and never heard back about, if the client holds it.

    Asked before any search: a new one can pick another release, and the
    title would download twice. Raises ``HandoverError`` when the client
    cannot say. A torrent that never arrived is forgotten.
    """
    async with async_session() as session:
        dl = await _pending_add(session, ref.id)
        if dl is None:
            return False
        if not await qbittorrent.holds(dl.qbittorrent_hash):
            record_torrent_origin(dl, None)
            await session.commit()
            return False
        await record_download(
            session, ref.id, AddOutcome(hash=dl.qbittorrent_hash, created=dl.created_torrent), op=OP_APPROVAL,
            media_type=ref.media_type, download_url=dl.download_url, magnet_url=dl.magnet_url,
            torrent_search_id=dl.torrent_search_id,
        )
    ingest.forget_torrent(ref.id)
    log.info("Item %d goes on with the torrent an earlier try added", ref.id)
    return True


async def _to_download_client(ref: ItemRef) -> str:
    """The download client's path: the post's own torrent, else its linked one, else a search."""
    result = "downloading"
    if not await _attach(ref):
        token = before_add.set(partial(_remember_add, ref.id))
        try:
            # A torrent the post carried itself (a .torrent, a magnet) needs no search.
            result = await add_direct(ref) or await search_and_download(ref)
        finally:
            before_add.reset(token)
    if result == "downloading":
        await note_unchecked_files(ref.id)
    return result


@dryrun.about_item("ref")
async def _process_item(
    ref: ItemRef,
    posts: PostActions | None,
) -> None:
    try:
        # `deliver` in config.yaml says where this type goes; the path above
        # runs only when that is the download client.
        result = await delivery.deliver(ref, download_client=_to_download_client)
    except retry.ClaimLost:
        log.warning("Item %d was taken from the worker before its hand-over was answered", ref.id)
        return
    except Exception as exc:
        log.exception("Background search/download failed for item %d", ref.id)
        await _mark_failed(ref.id, exc)
        return

    if result == "no_match":
        await delivery.no_release(ref.id)
        return
    if posts is None:
        return
    confirmed = None
    if result == "downloading":
        try:
            confirmed = await _download_confirmed(ref.id)
        except Exception:
            log.exception("qBittorrent confirmation failed for item %d", ref.id)
            return
        if not confirmed:
            return
    elif result != delivery.IN_LIBRARY:
        # Only a target that already has the files makes the post spare now.
        # A title Radarr, Sonarr or Seerr has just taken can still be declined
        # or never found, so its post waits until the files are there: the
        # download poll acts on it then (`delivery.arrived`).
        return

    await delivery.release_post(ref.id, posts, confirmed)


async def run_search_jobs(
    posts: PostActions | None,
    stop: asyncio.Event,
) -> None:
    connection = await _acquire_worker_lock(stop)
    if connection is None:
        return
    log.info("Acquired singleton search-worker lock")
    try:
        recovered = await _recover_interrupted_jobs()
        if recovered:
            log.warning("Recovered %d interrupted search jobs", recovered)

        while not stop.is_set():
            refs = await _claim_approved_items(_CONCURRENCY)
            if refs:
                await asyncio.gather(*(_process_item(ref, posts) for ref in refs))
                continue
            try:
                await asyncio.wait_for(stop.wait(), timeout=_POLL_SECONDS)
            except TimeoutError:
                pass
    finally:
        try:
            async with _closed_on_error(connection):
                await connection.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": _WORKER_LOCK_ID},
                )
        except Exception:
            # The lock went with the connection. What ended the worker is the error to tell.
            log.warning("The search-worker lock could not be released", exc_info=True)
        else:
            await connection.close()
