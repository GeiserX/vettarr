from __future__ import annotations

import logging
import random
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import or_, select, update

from vettarr import delivery, retry
from vettarr.config import settings
from vettarr.config.schema import Config, KeepAlive
from vettarr.database import async_session
from vettarr.models import (
    COMPLETABLE_STATUSES,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
)
from vettarr.searcher import search_service
from vettarr.searcher.qbittorrent_client import BrokenTorrent, QBittorrentClient

log = logging.getLogger(__name__)

qbt = QBittorrentClient()

_GRACE_PERIOD = timedelta(hours=2)
# The first keep-alive visit after a start, so a session that died while the
# app was down is found within a minute, not after a whole interval.
_FIRST_KEEP_ALIVE = timedelta(minutes=1)
# The first read of a seerr source's pending requests after a start.
_FIRST_SEERR_POLL = timedelta(seconds=20)
# How many checks in a row Radarr, Sonarr or Seerr may leave unanswered before
# the item goes back to a person: an hour, at one check every five minutes.
# Long enough for a restart or an upgrade of the target, short enough that a
# rotated API key is not a silent stall.
UNANSWERED_LIMIT = 12
# How many checks in a row the download client may answer without the torrent
# before a person is told: one that restarts lists its torrents bit by bit.
MISSING_LIMIT = 3


def keep_alive_wait(
    keep: KeepAlive, uniform: Callable[[float, float], float] | None = None
) -> timedelta:
    """How long until the next visit: the interval, moved by the jitter.

    ``every_minutes`` plus or minus a uniform random value up to
    ``jitter_minutes``, and never less than a minute however wide the jitter.
    """
    minutes = float(keep.every_minutes)
    if keep.jitter_minutes:
        minutes += (uniform or random.uniform)(-keep.jitter_minutes, keep.jitter_minutes)
    return timedelta(minutes=max(1.0, minutes))


class JitteredInterval(IntervalTrigger):
    """An interval trigger whose every wait is drawn again by ``keep_alive_wait``."""

    def __init__(self, keep: KeepAlive) -> None:
        super().__init__(minutes=keep.every_minutes)
        self.keep = keep

    def get_next_fire_time(self, previous_fire_time, now):
        if previous_fire_time is None:
            return super().get_next_fire_time(previous_fire_time, now)
        return previous_fire_time + keep_alive_wait(self.keep)


def _live_downloads_query():
    """The downloads the poller is allowed to advance.

    Only a live download. A cancelled one belongs to an item somebody
    rejected, and completing it here would put that item back to COMPLETED.
    """
    return select(Download).where(Download.status == DownloadStatus.DOWNLOADING)


async def _complete_item(
    session, item_id: int, from_statuses=COMPLETABLE_STATUSES, *,
    reason: str | None = None, resume: bool = False, error: str | None = None,
) -> bool:
    """Complete the item or resume a failed delivery, unless somebody moved it on.

    A poll iteration takes as long as qBittorrent takes to answer, and a
    rejection can land inside it. Rejecting cancels the download row, but this
    poller is already holding the list it read before that happened. With
    ``error``, the item must still carry that error: a newer one stays.
    """
    values = {"error_message": None} if ItemStatus.ERROR in from_statuses else {}
    values.update(retry.CLEARED)
    if reason:
        item = await session.get(MediaItem, item_id)
        values["reasons"] = delivery._with_reasons(item, [reason])
    moved = await session.execute(
        update(MediaItem)
        .where(
            MediaItem.id == item_id,
            MediaItem.status.in_(list(from_statuses)),
            *([MediaItem.error_message == error] if error else []),
        )
        .values(status=ItemStatus.DOWNLOADING if resume else ItemStatus.COMPLETED, **values)
        .returning(MediaItem.id)
    )
    return moved.scalar_one_or_none() is not None


async def _complete(dl: Download, *, reason: str | None = None) -> bool:
    """Mark a live download and its item done. False when a rejection or another hand-over got there first.

    The row is completed only while it is still this delivery and still
    DOWNLOADING: one a rejection cancelled during this poll stays cancelled,
    and nothing is reported as completed for an item that was rejected. The
    row ends even when the item moved on: left live, it would be asked about
    for ever.
    """
    async with async_session() as session:
        # The item first, as a rejection locks them.
        await session.get(MediaItem, dl.media_item_id, with_for_update=True)
        live = await session.execute(
            update(Download)
            .where(*delivery.same_delivery(dl), Download.status == DownloadStatus.DOWNLOADING)
            .values(
                status=DownloadStatus.COMPLETED, progress=1.0, completed_at=datetime.now(timezone.utc),
                unanswered_checks=None, missing_checks=None,
            )
            .returning(Download.id)
        )
        done = live.scalar_one_or_none() is not None and await _complete_item(session, dl.media_item_id, reason=reason)
        await session.commit()
    return done


async def _record_check(dl: Download, *, unanswered: int | None = None, missing: int | None = None) -> None:
    """Only this delivery can inherit its last check. Skip writes on a healthy run."""
    if (dl.unanswered_checks, dl.missing_checks) == (unanswered, missing):
        return
    async with async_session() as session:
        await session.execute(
            update(Download)
            .where(*delivery.same_delivery(dl), Download.status == DownloadStatus.DOWNLOADING)
            .values(unanswered_checks=unanswered, missing_checks=missing)
        )
        await session.commit()


async def _left_unanswered(dl: Download, exc: Exception) -> None:
    """The target could not be asked. After ``UNANSWERED_LIMIT`` checks in a row, a person is told."""
    # Silence does not say that the torrent is missing.
    count = (dl.unanswered_checks or 0) + 1
    if count < UNANSWERED_LIMIT:
        await _record_check(dl, unanswered=count)
        log.warning(
            "Could not ask %s about item %d (%d in a row): %s", _target(dl), dl.media_item_id, count, exc,
        )
        return
    await delivery.stalled(dl, delivery.RemoteState(
        problem=f"{delivery.SILENT} for {count} checks in a row, an hour ({exc})",
    ))


def _target(dl: Download) -> str:
    return dl.delivery_target or delivery.QBITTORRENT


def _note_silence(target: str, exc: retry.HandoverError, silent: dict[str, Exception]) -> None:
    """Remember a target that would answer the next item just the same: it is down, or it refuses the key."""
    if exc.down is not None or getattr(exc, "status", 0) in (None, 401, 403):
        silent[target] = exc


async def _check(dl: Download, posts, silent: dict[str, Exception], about) -> None:
    """One check of a delivery: completed only when its target has the files.

    Never by the clock. A target that could not be asked says nothing about
    the item and is asked again at the next check; after an hour of that the
    item goes back to a person. One that lost, unmonitored or declined it
    hands the item back at once.

    ``silent`` holds the targets that did not answer, or refused the key,
    earlier in this same check. They are not asked again for the next item:
    each request to a target that is down waits out its whole timeout.
    """
    target = _target(dl)
    if target in silent:
        await _left_unanswered(dl, silent[target])
        return
    try:
        if target in delivery.REMOTE:
            await _settle(dl, await delivery.poll(dl, about=about), posts)
        else:
            await _check_torrent(dl, posts)
    except retry.HandoverError as exc:
        _note_silence(target, exc, silent)
        await _left_unanswered(dl, exc)


async def _settle(dl: Download, state: delivery.RemoteState, posts) -> None:
    """Act on what the target answered about a live delivery."""
    if state.failed_request is not None:
        # Before the silence is over: a Seerr that answers and takes no write is still counted.
        state = await delivery.ask_seerr_again(dl, state)
    if state.done:
        if await _complete(dl):
            await delivery.completed(dl)
            await delivery.arrived(dl, posts)
            log.info("%s has the files of item %d", dl.delivery_target, dl.media_item_id)
    elif state.problem:
        await delivery.stalled(dl, state)
    else:
        await _record_check(dl)


async def check_delivery(dl: Download, posts=None) -> None:
    """One check of one live delivery, now: Seerr's webhook said something happened to its request.

    Raises ``DeliveryError`` when the target cannot be asked. That silence
    is not counted: only the five-minute check counts toward the hour an
    item is given, so a run of webhook calls during an outage cannot use
    the hour up in seconds.
    """
    await _settle(dl, await delivery.poll(dl), posts)


async def _progress(dl: Download) -> float | None:
    """The torrent's progress, None when the client has no such torrent. ``HandoverError`` when it cannot be asked."""
    try:
        return await qbt.get_torrent_progress(dl.qbittorrent_hash)
    except httpx.HTTPError as exc:
        raise retry.failure_of(delivery.LABELS[delivery.QBITTORRENT], exc) from None


async def _check_torrent(dl: Download, posts=None) -> None:
    """A torrent in the download client: its progress, its end, or that it will not get there."""
    try:
        progress = await _progress(dl)
    except BrokenTorrent as exc:
        await delivery.stalled(dl, delivery.RemoteState(problem=str(exc)))
        return
    if progress is None:
        count = (dl.missing_checks or 0) + 1
        if count < MISSING_LIMIT:
            await _record_check(dl, missing=count)
            return
        if await delivery.film_in_library(dl.media_item_id):
            reason = "the torrent left the download client, and the library has the film"
            if await _complete(dl, reason=reason):
                await delivery.completed(dl, note=reason)
            return
        await delivery.stalled(dl, delivery.RemoteState(
            problem=f"it no longer has the torrent, in {MISSING_LIMIT} checks in a row. Either it finished and the "
            "client's seeding rule removed it, or somebody removed it. Look in the library before you approve "
            "the item again, because that downloads it again; or reject it",
        ))
        return
    if dl.post_pending and posts is not None:
        await delivery.release_post(dl.media_item_id, posts, dl.qbittorrent_hash, download=dl)
    if progress >= 1.0:
        if await _complete(dl):
            log.info("Download complete for item %d", dl.media_item_id)
            await delivery.completed(dl)
        return
    async with async_session() as session:
        await session.execute(
            update(Download)
            .where(*delivery.same_delivery(dl), Download.status == DownloadStatus.DOWNLOADING)
            .values(progress=progress, unanswered_checks=None, missing_checks=None)
        )
        await session.commit()


async def _asked_anew(dl: Download, about) -> delivery.RemoteState:
    """What the target of a failed delivery says now."""
    if dl.delivery_target in delivery.REMOTE:
        return await delivery.poll(dl, about=about)
    try:
        progress = await _progress(dl)
    except BrokenTorrent as exc:
        return delivery.RemoteState(problem=str(exc))
    if progress is None:
        return delivery.RemoteState(problem="it has no such torrent")
    return delivery.RemoteState(done=progress >= 1.0)


async def _recover(posts, live: set[int], silent: dict[str, Exception]) -> None:
    """Follow an existing delivery again when the target resumes or finishes it.

    Only an error this delivery wrote itself is cleared, never a newer one
    (``delivery.still_waits_on``), and of a torrent only the client's silence.
    Skip rows checked as live this time, including ones that just failed.
    Silence leaves an error alone. Only a healthy answer starts a fresh
    run of live checks, without another hand-over or notification.
    """
    async with async_session() as session:
        failed = (await session.execute(
            select(Download, MediaItem.error_message, MediaItem.origin_key, MediaItem.media_type)
            .join(MediaItem, MediaItem.id == Download.media_item_id).where(
                Download.status == DownloadStatus.ERROR,
                MediaItem.status == ItemStatus.ERROR,
                or_(Download.delivery_target.in_(delivery.REMOTE), Download.qbittorrent_hash.is_not(None)),
            )
        )).all()
    failed = [
        (dl, error) for dl, error, origin_key, media_type in failed
        if dl.id not in live and delivery.still_waits_on(dl, error, origin_key, media_type)
    ]
    about = await delivery.subjects(dl for dl, _error in failed if dl.delivery_target in delivery.REMOTE)
    for dl, error in failed:
        target = _target(dl)
        if target in silent:
            continue
        try:
            state = await _asked_anew(dl, about)
            if state.problem or state.declined:
                continue
        except retry.HandoverError as exc:
            _note_silence(target, exc, silent)
            log.debug("Could not ask %s again about item %d: %s", target, dl.media_item_id, exc)
            continue
        except Exception:
            log.exception("Re-checking the %s delivery of item %d failed", target, dl.media_item_id)
            continue
        async with async_session() as session:
            if not await _complete_item(
                session, dl.media_item_id, {ItemStatus.ERROR}, resume=not state.done, error=error,
            ):
                continue
            values = {"status": DownloadStatus.DOWNLOADING}
            if state.done:
                values.update(status=DownloadStatus.COMPLETED, progress=1.0, completed_at=datetime.now(timezone.utc))
            moved = await session.execute(
                update(Download).where(*delivery.same_delivery(dl), Download.status == DownloadStatus.ERROR)
                .values(**values).returning(Download.id)
            )
            if moved.scalar_one_or_none() is None:
                continue  # Closing the session rolls back the item update too.
            # This answer may be the first sight of the torrent and its last.
            release = (
                target == delivery.QBITTORRENT and dl.post_pending and posts is not None
                and await delivery._spare(session, dl.media_item_id, dl.qbittorrent_hash, dl)
            )
            await session.commit()
        if release:
            await delivery._on_download(dl.media_item_id, posts, dl.qbittorrent_hash)
        if not state.done:
            continue
        await delivery.completed(dl)
        if target in delivery.REMOTE:
            await delivery.arrived(dl, posts)
        log.info("%s has the files of item %d after all; its error is cleared", target, dl.media_item_id)


async def _check_downloads(posts=None) -> None:
    """One check of every live download. ``posts`` runs a post's on_download once its files arrive."""
    async with async_session() as session:
        result = await session.execute(_live_downloads_query())
        downloads = result.scalars().all()

    # Read once for the whole list, not once an item.
    about = await delivery.subjects(dl for dl in downloads if dl.delivery_target in delivery.REMOTE)

    live = {dl.id for dl in downloads}
    silent: dict[str, Exception] = {}
    # The download client's torrents first: a target that is down must not
    # hold up reading their progress.
    for dl in sorted(downloads, key=lambda d: d.delivery_target in delivery.REMOTE):
        try:
            if dl.delivery_target in delivery.REMOTE or dl.qbittorrent_hash:
                await _check(dl, posts, silent, about)
            else:
                if dl.started_at and datetime.now(timezone.utc) - dl.started_at > _GRACE_PERIOD:
                    reason = "assumed complete after two hours because there was no torrent hash to confirm completion"
                    if await _complete(dl, reason=reason):
                        await delivery.completed(dl, note=reason)
                        log.info("Marked hashless download as complete for item %d (past grace period)", dl.media_item_id)
        except Exception:
            log.exception("Error checking download %d", dl.id)
    try:
        await _recover(posts, live, silent)
    except Exception:
        log.exception("Re-checking failed deliveries failed")


async def _recheck_waiting() -> None:
    """Give items parked without parental-guide data another chance."""
    from vettarr.pipeline import recheck_waiting_items

    try:
        count = await recheck_waiting_items()
        if count:
            log.info("Re-checked %d items waiting for parental-guide data", count)
    except Exception:
        log.exception("Waiting-item re-check failed")


async def _ask_for_releases() -> None:
    """Send the approved items no release was found for to the worker again, once a day each."""
    try:
        count = await delivery.ask_for_releases()
        if count:
            log.info("Asking again for a release of %d approved items", count)
    except Exception:
        log.exception("Asking again for missing releases failed")


async def _flush_events() -> None:
    """Write queued events and hand each to the notifier."""
    from vettarr.events import flush

    try:
        await flush()
    except Exception:
        log.exception("Event flush failed")


class Scheduler:
    def __init__(self, posts=None) -> None:
        self._scheduler = AsyncIOScheduler()
        # What on_download does to a post, for the deliveries whose files
        # arrive long after the hand-over.
        self._posts = posts

    def start(self) -> None:
        self._scheduler.add_job(
            _check_downloads, "interval", minutes=5, id="check_downloads", args=[self._posts],
        )
        self._scheduler.add_job(
            _recheck_waiting, "interval", hours=1, id="recheck_waiting",
        )
        self._scheduler.add_job(
            _ask_for_releases, "interval", hours=1, id="ask_for_releases",
        )
        self._scheduler.add_job(_flush_events, "interval", seconds=5, id="flush_events")
        kept = self.add_keep_alive_jobs(settings.config)
        polled = self.add_seerr_poll_jobs(settings.config)
        self._scheduler.start()
        log.info(
            "Scheduler started (download check every 5 min, waiting re-check hourly, "
            "session keep-alive for %d provider(s), poll of %d request source(s))", kept, polled,
        )

    def add_seerr_poll_jobs(self, config: Config) -> int:
        """One recurring read of the requests per `seerr` and `abreq` source, every `poll_minutes`.

        The first runs soon after the start, so what the webhook sent while
        the app was down is not left waiting a whole interval.
        """
        from vettarr import abreq_source, seerr_source

        jobs = {"seerr": (seerr_source.poll_job, "Seerr"), "abreq": (abreq_source.poll_job, "AudioBookRequest")}
        count = 0
        for source in config.sources:
            if source.kind not in jobs:
                continue
            job, label = jobs[source.kind]
            self._scheduler.add_job(
                job, "interval", minutes=source.poll_minutes, args=[source.key],
                next_run_time=datetime.now(timezone.utc) + _FIRST_SEERR_POLL,
                id=f"{source.kind}_poll_{source.key}",
            )
            log.info("Source %s: %s's requests are read every %d min", source.key, label, source.poll_minutes)
            count += 1
        return count

    def add_keep_alive_jobs(self, config: Config) -> int:
        """One recurring visit per provider whose `keep_alive` is enabled."""
        count = 0
        for provider in config.providers:
            keep = provider.keep_alive
            if not keep.enabled:
                continue
            # No jitter is the plain fixed interval it always was.
            trigger = JitteredInterval(keep) if keep.jitter_minutes else IntervalTrigger(minutes=keep.every_minutes)
            self._scheduler.add_job(
                search_service.keep_alive, trigger, args=[provider.key],
                next_run_time=datetime.now(timezone.utc) + _FIRST_KEEP_ALIVE,
                id=f"keep_alive_{provider.key}",
            )
            log.info(
                "Provider %s: keep-alive every %d min%s", provider.key, keep.every_minutes,
                f", plus or minus up to {keep.jitter_minutes} min" if keep.jitter_minutes else "",
            )
            count += 1
        return count

    def shutdown(self) -> None:
        self._scheduler.shutdown(wait=False)
