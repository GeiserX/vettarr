"""One delivery at a time: a late answer never acts on the item's next delivery, nor on a rejected item.

A download row is used again when its item is approved again, and every call
to a target takes time in which a person or a restart can move the item. Each
test stops the app inside such a call, moves the item, and lets the call
answer. It runs on a real PostgreSQL, because the locks are part of the rule.
"""

import asyncio
import contextlib
import importlib.util
import itertools
import pathlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from test_delivery import TMDB_ID, config, drain
from test_wiring import _throwaway_postgres

import delivery_fakes as fakes
import httpx
from sqlalchemy import event, select, update

from vettarr import actions, delivery, events, ingest, retry, review, scheduler, search_jobs
from vettarr.config import settings
from vettarr.delivery.radarr import RadarrClient
from vettarr.delivery.sonarr import SonarrClient
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_DOWNLOAD,
    ContentCheck,
    Download,
    ItemStatus as S,
    DownloadStatus as D,
    MediaItem,
    MediaType,
    TorrentSearch,
)
from vettarr.searcher import search_service
from vettarr.searcher.prowlarr_client import SearchResult
from vettarr.searcher.qbittorrent_client import AddOutcome

OLD = datetime(2026, 11, 1, tzinfo=timezone.utc)
NEW = OLD + timedelta(hours=1)
HASH, OTHER_HASH = "a" * 40, "b" * 40


def said() -> list[str]:
    return [kind for kind, _item, _payload in drain()]


class Slow:
    """A call to a target that has been sent and is not answered until the test says so."""

    def __init__(self, answer=None) -> None:
        self.answer = answer
        self.sent, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self, *_args, **_kwargs):
        self.sent.set()
        await self.go.wait()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def during(self, call, meanwhile):
        """Run ``call``, and ``meanwhile`` while the target has not answered it."""
        task = asyncio.create_task(call)
        waiting = asyncio.create_task(self.sent.wait())
        await asyncio.wait({task, waiting}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        assert self.sent.is_set(), "the target was never asked"
        await meanwhile()
        self.go.set()
        return await asyncio.wait_for(task, 20)


@unittest.skipUnless(_throwaway_postgres(), "no throwaway PostgreSQL offered (set MIGRATION_TEST_DSN)")
class OneDeliveryCase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        from sqlalchemy import URL, create_engine

        cls.DATABASE = f"one_delivery_{cls.__name__.lower()}"
        cls.admin = psycopg.connect(_throwaway_postgres(), autocommit=True)
        cls.addClassCleanup(cls.admin.close)
        cls._drop()
        cls.admin.execute(f"CREATE DATABASE {cls.DATABASE}")
        cls.addClassCleanup(cls._drop)
        info = cls.admin.info
        where = dict(
            username=info.user, password=info.password or None, host=info.host, port=info.port, database=cls.DATABASE,
        )
        cls.url = URL.create(settings.database_url.split(":", 1)[0], **where)
        engine = create_engine(URL.create("postgresql+psycopg", **where))
        MediaItem.metadata.create_all(engine)
        engine.dispose()

    @classmethod
    def _drop(cls) -> None:
        cls.admin.execute(f"DROP DATABASE IF EXISTS {cls.DATABASE} WITH (FORCE)")

    async def asyncSetUp(self) -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        self.engine = create_async_engine(self.url)
        self.addAsyncCleanup(self.engine.dispose)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("TRUNCATE media_items RESTART IDENTITY CASCADE")
        self.numbers = itertools.count(1)
        self.posts = mock.AsyncMock()
        self.qbt = SimpleNamespace(
            confirm_torrent_healthy=mock.AsyncMock(return_value=True),
            get_torrent_progress=mock.AsyncMock(return_value=0.5),
            remove_torrent=mock.AsyncMock(return_value=True),
            add_torrent=mock.AsyncMock(return_value=AddOutcome(HASH, True)),
            holds=mock.AsyncMock(return_value=True),
        )
        self.radarr = SimpleNamespace(
            get=mock.AsyncMock(side_effect=lambda i: {"id": int(i), "tmdbId": TMDB_ID, "monitored": True, "hasFile": False}),
            set_monitored=mock.AsyncMock(), cancel_downloads=mock.AsyncMock(return_value=1),
        )
        self.seerr = SimpleNamespace(retry=mock.AsyncMock(), remove=mock.AsyncMock())
        clients = {"radarr": self.radarr, "seerr": self.seerr}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for patcher in (
            *(mock.patch.object(m, "async_session", self.session)
              for m in (delivery, search_jobs, search_service, scheduler, review, actions, ingest)),
            mock.patch.object(settings, "_config", config({"movie": "radarr"})),
            mock.patch.object(delivery, "client_for", lambda target, _config=None: clients.get(target)),
            mock.patch.object(scheduler, "qbt", self.qbt),
            mock.patch.object(search_jobs, "qbittorrent", self.qbt),
            mock.patch.object(search_service, "qbittorrent", self.qbt),
            mock.patch.object(ingest, "TORRENTS_DIR", pathlib.Path(tmp.name)),
            mock.patch.dict(retry._down, clear=True),
        ):
            stack.enter_context(patcher)
        drain()
        self.addCleanup(drain)

    # --- rows ---

    async def put(self, status=S.DOWNLOADING, download: dict | None = None, **values) -> int:
        async with self.session() as session:
            item = MediaItem(**{
                "telegram_message_id": next(self.numbers), "telegram_chat_id": -1, "raw_text": "Some Film (2024)",
                "title": "Some Film", "media_type": MediaType.MOVIE, "status": status, "reviewed_at": OLD, **values,
            })
            item.content_check = ContentCheck(tmdb_id=TMDB_ID)
            if download is not None:
                item.download = Download(**{"status": D.DOWNLOADING, "started_at": OLD, **download})
            session.add(item)
            await session.commit()
            return item.id

    def movie(self, remote_id="11", **values) -> dict:
        return {"delivery_target": "radarr", "remote_id": remote_id, "created_torrent": True, **values}

    async def item(self, item_id: int) -> MediaItem:
        async with self.session() as session:
            return await session.get(MediaItem, item_id)

    async def download(self, item_id: int) -> Download | None:
        async with self.session() as session:
            return (await session.execute(select(Download).where(Download.media_item_id == item_id))).scalar_one_or_none()

    async def set_item(self, item_id: int, **values) -> None:
        async with self.session() as session:
            await session.execute(update(MediaItem).where(MediaItem.id == item_id).values(**values))
            await session.commit()

    async def set_download(self, item_id: int, **values) -> None:
        if not values:
            return
        async with self.session() as session:
            await session.execute(update(Download).where(Download.media_item_id == item_id).values(**values))
            await session.commit()

    async def statuses(self, item_id: int) -> tuple:
        dl = await self.download(item_id)
        return (await self.item(item_id)).status, dl and dl.status

    async def reasons(self, item_id: int) -> list[str]:
        return [r["text"] for r in (await self.item(item_id)).reasons or []]

    # --- what happens meanwhile ---

    async def reject(self, item_id: int) -> None:
        self.assertTrue((await actions.reject(item_id, None)).ok)

    async def ref(self, item_id: int):
        """The item as the worker claims it."""
        await self.set_item(item_id, status=S.APPROVED, error_message=None)
        [ref] = await search_jobs._claim_approved_items(1)
        return ref

    async def released(self, item_id: int) -> None:
        """Another process took the worker's lock and gave the item back."""
        await search_jobs._recover_interrupted_jobs()
        self.assertEqual((await self.item(item_id)).status, S.APPROVED)

    def release_and_reject(self, item_id: int):
        async def go():
            await self.released(item_id)
            await self.reject(item_id)
            # What the rejection itself asked for came before there was anything to remove.
            self.qbt.remove_torrent.reset_mock()
        return go


# ---------------------------------------------------------------------------
# A poll that answers late
# ---------------------------------------------------------------------------


class LatePollTests(OneDeliveryCase):
    #: What the row says after a second approval: another entry, or the same one handed over again.
    REPLACEMENTS = (
        {"remote_id": "22", "started_at": NEW},
        {"remote_id": "22"},
        {"started_at": NEW},
        {"remote_id": None, "delivery_target": None, "qbittorrent_hash": HASH, "started_at": NEW},
    )

    async def polled(self, state, replacement: dict) -> int:
        """The item after a check whose answer is about the entry its row named before."""
        item_id = await self.put(download=self.movie())
        poll = Slow(state)
        with mock.patch.object(delivery, "poll", poll):
            await poll.during(
                scheduler._check_downloads(self.posts), lambda: self.set_download(item_id, **replacement),
            )
        return item_id

    async def test_it_neither_completes_nor_fails_the_replacement(self) -> None:
        for state in (delivery.RemoteState(done=True), delivery.RemoteState(problem="gone")):
            for replacement in self.REPLACEMENTS:
                with self.subTest(state=state, replacement=replacement):
                    item_id = await self.polled(state, replacement)
                    self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
                    self.assertEqual(said(), [])
                    self.posts.after.assert_not_awaited()
                    await self.set_download(item_id, status=D.COMPLETED)

    async def test_an_answer_about_the_same_delivery_still_counts(self) -> None:
        item_id = await self.polled(delivery.RemoteState(done=True), {})
        self.assertEqual(await self.statuses(item_id), (S.COMPLETED, D.COMPLETED))
        self.assertEqual(said(), [events.COMPLETED])
        self.posts.after.assert_awaited_once_with("download", item_id)

    async def test_the_silence_of_the_old_entry_does_not_end_the_new_one(self) -> None:
        item_id = await self.put(download=self.movie())
        await self.set_download(item_id, unanswered_checks=scheduler.UNANSWERED_LIMIT - 1)
        poll = Slow(delivery.DeliveryError("Radarr did not answer in time", unanswered=True))
        with mock.patch.object(delivery, "poll", poll):
            await poll.during(
                scheduler._check_downloads(), lambda: self.set_download(item_id, remote_id="22", started_at=NEW),
            )
        self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
        self.assertEqual(said(), [])

    async def test_progress_and_the_end_of_a_torrent_stay_with_that_torrent(self) -> None:
        for progress in (0.7, 1.0):
            with self.subTest(progress=progress):
                item_id = await self.put(download={"qbittorrent_hash": HASH, "progress": 0.1})
                ask = Slow(progress)
                with mock.patch.object(self.qbt, "get_torrent_progress", ask):
                    await ask.during(scheduler._check_downloads(), lambda: self.set_download(
                        item_id, qbittorrent_hash=OTHER_HASH, started_at=NEW, progress=0.0,
                    ))
                self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
                self.assertEqual((await self.download(item_id)).progress, 0.0)
                self.assertEqual(said(), [])
                await self.set_download(item_id, status=D.COMPLETED)

    async def test_no_progress_is_written_on_a_cancelled_download(self) -> None:
        item_id = await self.put(download={"qbittorrent_hash": HASH, "progress": 0.1})
        ask = Slow(0.7)
        with mock.patch.object(self.qbt, "get_torrent_progress", ask):
            await ask.during(scheduler._check_downloads(), lambda: self.reject(item_id))
        self.assertEqual((await self.download(item_id)).progress, 0.1)

    async def test_no_seerr_try_is_charged_to_the_replacement(self) -> None:
        failed = delivery.RemoteState(problem="Seerr could not hand it on", failed_request=11)
        item_id = await self.put(download=self.movie(delivery_target="seerr"))
        poll = Slow(failed)
        with mock.patch.object(delivery, "poll", poll):
            await poll.during(
                scheduler._check_downloads(), lambda: self.set_download(item_id, remote_id="22", started_at=NEW),
            )
        self.seerr.retry.assert_not_awaited()
        item = await self.item(item_id)
        self.assertEqual((item.retry_count, item.retry_after, item.reasons), (None, None, None))

    async def test_a_seerr_answer_is_not_written_on_the_replacement(self) -> None:
        item_id = await self.put(download=self.movie(delivery_target="seerr"))
        self.seerr.retry = Slow()
        dl = await self.download(item_id)
        await self.seerr.retry.during(
            delivery.ask_seerr_again(dl, delivery.RemoteState(problem="no", failed_request=11)),
            lambda: self.set_download(item_id, remote_id="22", started_at=NEW),
        )
        self.assertEqual(await self.reasons(item_id), [])

    async def test_a_recovery_is_about_the_entry_that_failed(self) -> None:
        for replacement in ({"remote_id": "22"}, {"started_at": NEW}):
            with self.subTest(replacement=replacement):
                item_id = await self.put(
                    S.ERROR, self.movie(status=D.ERROR), error_message="Radarr: Radarr no longer has this movie",
                )
                poll = Slow(delivery.RemoteState(done=True))
                with mock.patch.object(delivery, "poll", poll):
                    await poll.during(
                        scheduler._recover(None, set(), {}), lambda: self.set_download(item_id, **replacement),
                    )
                self.assertEqual(await self.statuses(item_id), (S.ERROR, D.ERROR))
                self.assertEqual(said(), [])
                await self.set_item(item_id, status=S.REJECTED)


class LockOrderTests(OneDeliveryCase):
    """A rejection locks the item and then its download. A writer that does it the other way round deadlocks with it."""

    async def assert_item_first(self, item_id: int, call) -> None:
        """While somebody holds the item, ``call`` waits for it with no lock on the download."""
        async with self.session() as session:
            await session.get(MediaItem, item_id, with_for_update=True)
            task = asyncio.create_task(call)

            async def waits() -> bool:
                return self.admin.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND wait_event_type = 'Lock'",
                    (self.DATABASE,),
                ).fetchone()[0] > 0

            for _ in range(1000):
                if await waits():
                    break
                self.assertFalse(task.done(), "it never waited for the item")
                await asyncio.sleep(0.01)
            else:
                self.fail("it never waited for the item")
            try:
                await session.execute(
                    select(Download.id).where(Download.media_item_id == item_id).with_for_update(nowait=True)
                )
            finally:
                await session.rollback()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 20)

    async def test_completion_and_stall(self) -> None:
        for call in (scheduler._complete, lambda dl: delivery.stalled(dl, delivery.RemoteState(problem="gone"))):
            item_id = await self.put(download=self.movie())
            await self.assert_item_first(item_id, call(await self.download(item_id)))

    async def test_recording_a_hand_over(self) -> None:
        item_id = await self.put(download=self.movie(status=D.PENDING))
        ref = await self.ref(item_id)
        await self.assert_item_first(item_id, delivery._record_handed(
            ref, "radarr", delivery.Handed(remote_id=11, created=True), [],
        ))

    async def test_recording_a_torrent(self) -> None:
        item_id = await self.put(download={"status": D.PENDING})
        await self.ref(item_id)

        async def record():
            async with self.session() as session:
                await search_service.record_download(
                    session, item_id, AddOutcome(HASH, True), op=OP_APPROVAL, media_type=MediaType.MOVIE, download_url=None,
                )
        await self.assert_item_first(item_id, record())

    async def test_leaving_a_target(self) -> None:
        item_id = await self.put(download=self.movie(status=D.PENDING))
        ref = await self.ref(item_id)
        await self.assert_item_first(item_id, delivery._leave_target(ref, "sonarr"))


# ---------------------------------------------------------------------------
# The post
# ---------------------------------------------------------------------------


class PostTests(OneDeliveryCase):
    async def worked(self, meanwhile) -> int:
        """The worker took a download the client confirms only after ``meanwhile``."""
        item_id = await self.put(download={"qbittorrent_hash": HASH, "post_pending": True})
        healthy = Slow(True)
        with (
            mock.patch.object(delivery, "deliver", mock.AsyncMock(return_value="downloading")),
            mock.patch.object(self.qbt, "confirm_torrent_healthy", healthy),
        ):
            await healthy.during(
                search_jobs._process_item(SimpleNamespace(id=item_id), self.posts), lambda: meanwhile(item_id),
            )
        return item_id

    async def test_a_rejection_during_the_health_check_keeps_the_post(self) -> None:
        await self.worked(self.reject)
        self.posts.after.assert_not_awaited()

    async def test_so_does_another_torrent(self) -> None:
        await self.worked(lambda item_id: self.set_download(item_id, qbittorrent_hash=OTHER_HASH))
        self.posts.after.assert_not_awaited()

    async def test_a_download_that_goes_on_or_is_over_already_frees_the_post(self) -> None:
        async def goes_on(_item_id):
            pass

        for meanwhile in (goes_on, lambda item_id: self.set_item(item_id, status=S.COMPLETED)):
            self.posts.after.reset_mock()
            item_id = await self.worked(meanwhile)
            self.posts.after.assert_awaited_once_with("download", item_id)

    async def test_a_title_in_the_library_frees_the_post_only_while_the_item_is_done(self) -> None:
        for status, freed in ((S.COMPLETED, 1), (S.REJECTED, 0)):
            with self.subTest(status=status):
                self.posts.after.reset_mock()
                item_id = await self.put(status)
                with mock.patch.object(delivery, "deliver", mock.AsyncMock(return_value=delivery.IN_LIBRARY)):
                    await search_jobs._process_item(SimpleNamespace(id=item_id), self.posts)
                self.assertEqual(self.posts.after.await_count, freed)

    async def test_so_does_an_arrival(self) -> None:
        for status, freed in ((S.COMPLETED, 1), (S.REJECTED, 0)):
            with self.subTest(status=status):
                self.posts.after.reset_mock()
                item_id = await self.put(status, self.movie(status=D.COMPLETED))
                await delivery.arrived(await self.download(item_id), self.posts)
                self.assertEqual(self.posts.after.await_count, freed)


# ---------------------------------------------------------------------------
# No release yet
# ---------------------------------------------------------------------------


class NoReleaseTests(OneDeliveryCase):
    async def test_no_moment_has_the_status_without_the_next_date(self) -> None:
        """Whatever commits, a stop right after it leaves an item that is asked for again."""
        item_id = await self.put(S.APPROVED)
        ref = await self.ref(item_id)
        states = []

        def committed(_connection) -> None:
            states.append(self.probe.execute(
                "SELECT status, retry_after IS NULL FROM media_items WHERE id = %s", (item_id,),
            ).fetchone())

        import psycopg
        self.probe = psycopg.connect(self.url.set(drivername="postgresql").render_as_string(False), autocommit=True)
        self.addCleanup(self.probe.close)
        # The next statement of any connection sees what the last commit left.
        event.listen(self.engine.sync_engine, "begin", committed)
        with (
            mock.patch.object(settings, "_config", config({"movie": "qbittorrent"})),
            mock.patch.object(search_service, "_trackers_initialized", True),
            mock.patch.object(search_service, "search_for", mock.AsyncMock(return_value=SearchResult(query="x"))),
        ):
            await search_jobs._process_item(ref, None)
        event.remove(self.engine.sync_engine, "begin", committed)
        self.assertNotIn(("NO_MATCH", True), states)
        item = await self.item(item_id)
        self.assertEqual((item.status, item.retry_count), (S.NO_MATCH, 100))
        self.assertGreater(item.retry_after, retry.now())
        self.assertIn("try 1 of 30", item.error_message)

    async def test_an_item_somebody_took_is_left_alone(self) -> None:
        for status, error in ((S.REJECTED, None), (S.APPROVED, None), (S.SEARCHING, OP_MANUAL_DOWNLOAD)):
            with self.subTest(status=status):
                item_id = await self.put(status, error_message=error)
                await delivery.no_release(item_id)
                item = await self.item(item_id)
                self.assertEqual((item.status, item.retry_after), (status, None))
        self.assertEqual(said(), [])

    async def test_a_start_picks_up_the_asking_an_older_version_dropped(self) -> None:
        last = retry.ASKS * 100
        cases = {
            "the second day": ({"retry_count": 100}, True),
            "a book, the first day": ({"error_message": OP_APPROVAL}, True),
            "asked for the last time": ({"retry_count": last, "error_message": "after 30 tries"}, False),
            "never approved": ({"retry_count": 100, "reviewed_at": None}, False),
            "nothing to ask for": ({"error_message": OP_APPROVAL, "title": None}, False),
            "from before the daily asking": ({}, False),
            "waiting for its day": ({"retry_count": 100, "retry_after": retry.now() + timedelta(hours=5)}, False),
        }
        # A title of its own each: one that another post was approved for is not asked for.
        ids = {
            name: await self.put(S.NO_MATCH, **{"title": f"Film of {name}", "raw_text": f"Film of {name}", **values})
            for name, (values, _again) in cases.items()
        }
        await search_jobs._recover_interrupted_jobs()
        await delivery.ask_for_releases()
        for name, (values, again) in cases.items():
            with self.subTest(name):
                item = await self.item(ids[name])
                self.assertEqual(item.status, S.APPROVED if again else S.NO_MATCH)
                self.assertEqual(item.retry_count, values.get("retry_count"))
                if not again:
                    self.assertEqual(item.retry_after, values.get("retry_after"))


# ---------------------------------------------------------------------------
# An answer to an add whose item is not the worker's any more
# ---------------------------------------------------------------------------


class LostClaimTests(OneDeliveryCase):
    async def handed(self, handed: delivery.Handed, meanwhile, target="radarr", **values) -> int:
        """The worker hands the item over, and loses it before the target answers."""
        item_id = await self.put(S.APPROVED, **values)
        ref = await self.ref(item_id)
        add = Slow(handed)

        async def hand_over(item, _config):
            # The mark a real hand-over leaves before it asks.
            await delivery._mark(item, target, changes=handed.changes)
            return await add()

        with (
            mock.patch.object(settings, "_config", config({"movie": target})),
            mock.patch.dict(delivery._HAND_OVER, {target: hand_over}),
            mock.patch.object(delivery, "_entry_of", mock.AsyncMock(return_value=None)),
        ):
            await add.during(search_jobs._process_item(ref, self.posts), meanwhile(item_id))
        return item_id

    async def test_an_entry_added_for_a_rejected_item_is_taken_back(self) -> None:
        item_id = await self.handed(delivery.Handed(remote_id=11, created=True), self.release_and_reject)
        self.assertEqual(await self.statuses(item_id), (S.REJECTED, D.CANCELLED))
        self.radarr.set_monitored.assert_awaited_once()
        self.radarr.cancel_downloads.assert_awaited_once_with(11)
        self.assertIn("rejected: Radarr no longer monitors it", (await self.reasons(item_id))[-1])
        self.assertEqual(said(), [])
        self.posts.after.assert_not_awaited()

    async def test_an_entry_that_was_there_before_is_left(self) -> None:
        item_id = await self.handed(delivery.Handed(remote_id=11), self.release_and_reject)
        self.assertEqual(await self.statuses(item_id), (S.REJECTED, D.CANCELLED))
        self.radarr.set_monitored.assert_not_awaited()
        self.assertEqual(said(), [])

    async def test_a_title_in_the_library_does_not_complete_a_rejected_item(self) -> None:
        item_id = await self.handed(delivery.Handed(remote_id=11, in_library=True), self.release_and_reject)
        self.assertEqual(await self.statuses(item_id), (S.REJECTED, D.CANCELLED))
        self.assertEqual(said(), [])
        self.posts.after.assert_not_awaited()

    async def test_a_seerr_request_asked_again_for_a_rejected_item_is_settled(self) -> None:
        item_id = await self.handed(
            delivery.Handed(remote_id=31, created=True, asked_again=True), self.release_and_reject, "seerr",
        )
        self.assertEqual(await self.statuses(item_id), (S.REJECTED, D.CANCELLED))
        self.seerr.remove.assert_awaited_once_with(31)

    async def test_an_item_that_waits_for_its_next_try_keeps_the_mark_it_is_found_by(self) -> None:
        def released(item_id):
            return lambda: self.released(item_id)

        item_id = await self.handed(delivery.Handed(remote_id=11, created=True), released)
        self.assertEqual(await self.statuses(item_id), (S.APPROVED, D.PENDING))
        self.radarr.set_monitored.assert_not_awaited()
        self.assertEqual(said(), [])
        # A rejection from here still finds the entry.
        with mock.patch.object(delivery, "_entry_of", mock.AsyncMock(return_value=(11, True))):
            await self.reject(item_id)
        self.radarr.cancel_downloads.assert_awaited_once_with(11)

    async def test_the_id_an_add_was_answered_with_is_kept_for_an_item_that_waits(self) -> None:
        """Its tag call failed, so nothing but the answer says that the entry is this item's."""
        def released(item_id):
            return lambda: self.released(item_id)

        item_id = await self.handed(delivery.Handed(remote_id=11, created=True, changes={"tmdbId": TMDB_ID}), released)
        dl = await self.download(item_id)
        self.assertEqual((dl.remote_id, dl.created_torrent, dl.remote_changes), ("11", True, {"tmdbId": TMDB_ID}))
        self.assertFalse(delivery._in_doubt(dl))
        await self.reject(item_id)
        self.radarr.cancel_downloads.assert_awaited_once_with(11)

    async def test_an_item_back_with_a_person_says_what_was_added(self) -> None:
        def failed(item_id):
            async def go():
                await self.released(item_id)
                await self.set_item(item_id, status=S.ERROR, error_message="Radarr delivery failed: no")
                async with self.session() as session:
                    await delivery.forget_marks(session, [item_id])
                    await session.commit()
            return go

        item_id = await self.handed(delivery.Handed(remote_id=11, created=True), failed)
        dl = await self.download(item_id)
        self.assertEqual((await self.item(item_id)).status, S.ERROR)
        self.assertEqual((dl.status, dl.remote_id, dl.created_torrent), (D.PENDING, "11", True))
        await self.reject(item_id)
        self.radarr.cancel_downloads.assert_awaited_once_with(11)

    # --- the download client ---

    async def added(self, meanwhile, outcome=AddOutcome(HASH, True), mark=True, op=OP_APPROVAL) -> int:
        """A torrent is added for an item the worker loses before the client answers."""
        item_id = await self.put(S.APPROVED)
        ref = await self.ref(item_id)
        add = Slow(outcome)

        async def client(_ref):
            if mark:
                await search_jobs._remember_add(item_id, HASH, False)
            result = await add()
            async with self.session() as session:
                await search_service.record_download(
                    session, item_id, result, op=op, media_type=MediaType.MOVIE, download_url="http://x.invalid/1",
                )
            return "downloading" if result else "error"

        with (
            mock.patch.object(settings, "_config", config({"movie": "qbittorrent"})),
            mock.patch.object(search_jobs, "_to_download_client", client),
        ):
            await add.during(search_jobs._process_item(ref, self.posts), meanwhile(item_id))
        return item_id

    async def test_a_torrent_added_for_a_rejected_item_is_removed(self) -> None:
        for mark in (True, False):
            with self.subTest(mark=mark):
                self.qbt.remove_torrent.reset_mock()
                item_id = await self.added(self.release_and_reject, mark=mark)
                self.assertEqual(await self.statuses(item_id), (S.REJECTED, D.CANCELLED if mark else None))
                self.assertEqual(self.qbt.remove_torrent.await_args_list, [mock.call(HASH)])
                self.assertEqual(said(), [])
                self.posts.after.assert_not_awaited()

    async def test_a_torrent_the_client_held_before_is_not(self) -> None:
        item_id = await self.added(self.release_and_reject, AddOutcome(HASH, False), mark=False)
        self.assertEqual(await self.statuses(item_id), (S.REJECTED, None))
        self.qbt.remove_torrent.assert_not_awaited()

    async def test_one_that_cannot_be_removed_is_said(self) -> None:
        self.qbt.remove_torrent.return_value = False
        item_id = await self.added(self.release_and_reject, mark=False)
        self.assertIn("could not be removed", (await self.reasons(item_id))[-1])
        self.assertEqual(said(), [events.DELIVERY_FAILED])

    async def test_a_failed_add_says_nothing_on_an_item_that_was_taken(self) -> None:
        item_id = await self.added(self.release_and_reject, search_service.AddRefused("no"), mark=False)
        item = await self.item(item_id)
        self.assertEqual((item.status, item.error_message, await self.download(item_id)), (S.REJECTED, None, None))
        self.assertEqual(said(), [])

    async def test_an_add_with_no_hash_is_never_the_same_one(self) -> None:
        """The item was handed to Radarr meanwhile, whose row has no hash either: the title downloaded twice in silence."""
        item_id = await self.put(S.DOWNLOADING, self.movie())
        drain()
        async with self.session() as session:
            with self.assertRaises(retry.ClaimLost):
                await search_service.record_download(
                    session, item_id, AddOutcome(None, True), op=OP_APPROVAL, media_type=MediaType.MOVIE, download_url=None)
        self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
        self.assertIn(events.DELIVERY_FAILED, [kind for kind, _id, _payload in drain()])

    async def test_a_pick_whose_item_was_rejected_is_answered_so(self) -> None:
        item_id = await self.put(S.PENDING_REVIEW, reviewed_at=None)
        async with self.session() as session:
            search = TorrentSearch(media_item_id=item_id, result_count=1, prowlarr_results=[
                {"title": "Some.Film.2024.1080p", "size": 4 * 1024 ** 3, "magnet_url": "magnet:?xt=urn:btih:" + HASH}])
            session.add(search)
            await session.commit()

        async def rejected_meanwhile(*_a, **_k):
            await self.set_item(item_id, status=S.REJECTED, error_message=None)
            return AddOutcome(HASH, True)

        with (
            mock.patch.object(search_service, "add_release", rejected_meanwhile),
            mock.patch.object(delivery, "grab_refusal", mock.Mock(return_value=None)),
        ):
            result = await actions.grab(item_id, search.id, 0)
        self.assertEqual(result.status, actions.Status.BUSY)
        self.qbt.remove_torrent.assert_awaited_once_with(HASH)
        self.assertEqual((await self.item(item_id)).status, S.REJECTED)

    async def test_a_worker_that_lost_the_item_ends_no_mark_of_its_next_delivery(self) -> None:
        item_id = await self.put(S.APPROVED, self.movie(status=D.PENDING))
        with self.assertRaises(retry.ClaimLost):
            await delivery._leave_target(await self.item(item_id), delivery.QBITTORRENT)
        self.assertEqual(await self.statuses(item_id), (S.APPROVED, D.PENDING))

    async def test_an_outage_is_told_to_nobody_about_an_item_that_was_rejected(self) -> None:
        item_id = await self.put(S.REJECTED)
        drain()
        with self.assertRaises(retry.ClaimLost):
            await delivery._retry_later(
                await self.item(item_id), retry.HandoverError("no answer", again=True), delivery.SEERR, unlimited=True)
        self.assertEqual(drain(), [])

    async def test_the_next_try_takes_up_a_torrent_that_had_no_mark(self) -> None:
        def released(item_id):
            return lambda: self.released(item_id)

        item_id = await self.added(released, mark=False)
        dl = await self.download(item_id)
        self.assertEqual((dl.status, dl.qbittorrent_hash, dl.created_torrent), (D.PENDING, HASH, True))
        self.qbt.remove_torrent.assert_not_awaited()
        [ref] = await search_jobs._claim_approved_items(1)
        self.assertTrue(await search_jobs._attach(ref))
        self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))

    async def test_a_second_torrent_never_runs_beside_the_one_the_item_has(self) -> None:
        def goes_on(info_hash):
            def meanwhile(item_id):
                async def go():
                    await self.set_item(item_id, status=S.DOWNLOADING, error_message=None)
                    await self.set_download(item_id, status=D.DOWNLOADING, qbittorrent_hash=info_hash)
                return go
            return meanwhile

        for info_hash, removed in ((OTHER_HASH, [mock.call(HASH)]), (HASH, [])):
            with self.subTest(info_hash=info_hash):
                self.qbt.remove_torrent.reset_mock()
                item_id = await self.added(goes_on(info_hash))
                self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
                self.assertEqual((await self.download(item_id)).qbittorrent_hash, info_hash)
                self.assertEqual(self.qbt.remove_torrent.await_args_list, removed)


class TwoItemsOneEntryTests(OneDeliveryCase):
    """One tag serves every item, so it says that vettarr added an entry and not which item did."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.servers = {"radarr": fakes.FakeRadarr(), "sonarr": fakes.FakeSonarr()}
        self.clients = {
            "radarr": RadarrClient("http://radarr:7878", fakes.API_KEY, http=self.servers["radarr"].http()),
            "sonarr": SonarrClient("http://sonarr:8989", fakes.API_KEY, http=self.servers["sonarr"].http()),
        }
        for client in self.clients.values():
            self.addAsyncCleanup(client.close)
        for patcher in (
            mock.patch.object(settings, "_config", config({"movie": "radarr", "series": "sonarr"})),
            mock.patch.object(delivery, "client_for", lambda target, _config=None: self.clients.get(target)),
            mock.patch.object(delivery, "_tvdb_id", mock.AsyncMock(return_value=fakes.TVDB_ID)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    #: The target, the season of the item whose add is lost, and that of the other one.
    CASES = (("radarr", None, None), ("sonarr", "S02", "S03"))

    async def approved(self, target: str, season: str | None = None) -> int:
        kind = {"media_type": MediaType.SERIES, "title": "Some Show", "raw_text": "Some Show", "season": season}
        return await self.put(S.APPROVED, **(kind if target == "sonarr" else {}))

    async def work(self, item_id: int) -> None:
        retry._down.clear()
        await self.set_item(item_id, retry_after=None)
        await search_jobs._process_item(await self.ref(item_id), self.posts)

    def adds(self, target: str) -> tuple[str, str]:
        return "POST", "/api/v3/movie" if target == "radarr" else "/api/v3/series"

    async def lost(self, target: str, season: str | None, *, arrives: bool = False) -> int:
        """An item whose add got no answer, and which waits for its next try."""
        server, item_id = self.servers[target], await self.approved(target, season)
        if arrives:
            server.lost.add(self.adds(target))
            silence = delivery.DeliveryError("no answer", unanswered=True)
            find = mock.patch.object(self.clients[target], "find", mock.AsyncMock(side_effect=[None, silence]))
        else:
            server.instead[self.adds(target)] = [httpx.ReadTimeout]
            find = contextlib.nullcontext()
        with find:
            await self.work(item_id)
        self.assertEqual(await self.statuses(item_id), (S.APPROVED, D.PENDING))
        return item_id

    async def delivered(self, target: str, season: str | None) -> int:
        item_id = await self.approved(target, season)
        await self.work(item_id)
        self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
        self.fetching(target, season)
        return item_id

    def entry(self, target: str) -> dict:
        [entry] = getattr(self.servers[target], "movies" if target == "radarr" else "series").values()
        return entry

    def fetching(self, target: str, season: str | None) -> None:
        of = {"movieId": 11} if target == "radarr" else {"seriesId": 21, "seasonNumber": int((season or "S02")[1:])}
        self.servers[target].enqueue(501, **of)

    def assert_goes_on(self, target: str, season: str | None) -> None:
        entry = self.entry(target)
        self.assertTrue(entry["monitored"])
        if season:
            self.assertTrue(entry["seasons"][int(season[1:])]["monitored"])
        self.assertEqual(list(self.servers[target].queue), [501])

    async def assert_left(self, item_id: int) -> None:
        result = await actions.reject(item_id, None)
        self.assertTrue(result.ok)
        self.assertIn("left as it is", result.message)
        self.assertIn("left as it is", (await self.reasons(item_id))[-1])

    async def test_rejecting_the_one_whose_add_was_lost_leaves_the_other_s_download(self) -> None:
        for target, mine, other in self.CASES:
            with self.subTest(target=target):
                await self.asyncSetUp()
                first = await self.lost(target, mine)
                second = await self.delivered(target, other)
                await self.assert_left(first)
                self.assert_goes_on(target, other)
                await scheduler._check_downloads()
                self.assertEqual(await self.statuses(second), (S.DOWNLOADING, D.DOWNLOADING))

    async def test_the_next_try_does_not_claim_the_other_s_entry(self) -> None:
        # The other one takes the whole series, so nothing is left for this one to turn on.
        for target, mine in (("radarr", None), ("sonarr", "S02")):
            with self.subTest(target=target):
                await self.asyncSetUp()
                first = await self.lost(target, mine)
                await self.delivered(target, None)
                await self.work(first)
                self.assertFalse((await self.download(first)).created_torrent)
                await self.assert_left(first)
                self.assert_goes_on(target, mine)

    async def test_the_next_try_takes_back_only_the_season_it_turned_on(self) -> None:
        first = await self.lost("sonarr", "S02")
        await self.delivered("sonarr", "S03")
        await self.work(first)
        self.assertEqual(
            (await self.download(first)).remote_changes, {"tvdbId": fakes.TVDB_ID, "series": False, "seasons": [2]})
        await self.reject(first)
        self.assert_goes_on("sonarr", "S03")
        self.assertFalse(self.entry("sonarr")["seasons"][2]["monitored"])

    async def test_an_entry_found_right_after_the_lost_add_is_the_other_s(self) -> None:
        for target, mine in (("radarr", None), ("sonarr", "S02")):
            with self.subTest(target=target):
                await self.asyncSetUp()
                await self.delivered(target, None)
                first, server = await self.approved(target, mine), self.servers[target]
                server.hide_first_find = True
                server.instead[self.adds(target)] = [httpx.ReadTimeout]
                await self.work(first)
                self.assertFalse((await self.download(first)).created_torrent)
                await self.assert_left(first)
                self.assert_goes_on(target, mine)

    async def test_an_add_that_was_answered_and_is_not_recorded_yet_counts(self) -> None:
        for target, mine, other in self.CASES:
            with self.subTest(target=target):
                await self.asyncSetUp()
                first, second = await self.lost(target, mine), await self.approved(target, other)
                record, slow = delivery._record_handed, Slow()

                async def later(*args, **kwargs):
                    await slow()
                    return await record(*args, **kwargs)

                async def meanwhile():
                    self.fetching(target, other)
                    await self.assert_left(first)

                with mock.patch.object(delivery, "_record_handed", later):
                    await slow.during(self.work(second), meanwhile)
                self.assert_goes_on(target, other)
                self.assertTrue((await self.download(second)).created_torrent)

    async def test_an_add_nobody_heard_about_and_whose_tries_are_over_counts_too(self) -> None:
        for target, mine, other in self.CASES:
            with self.subTest(target=target):
                await self.asyncSetUp()
                first, second = await self.lost(target, mine), await self.lost(target, other, arrives=True)
                self.fetching(target, other)
                await self.set_item(second, status=S.ERROR)
                async with self.session() as session:
                    await delivery.forget_marks(session, [second])
                    await session.commit()
                await self.assert_left(first)
                self.assert_goes_on(target, other)

    async def test_an_old_item_of_another_title_under_the_same_id_claims_nothing(self) -> None:
        """A rebuilt library counts its ids from one again."""
        for target, mine, _ in self.CASES:
            with self.subTest(target=target):
                await self.asyncSetUp()
                first = await self.lost(target, mine, arrives=True)
                key = delivery._TITLE_ID[target]
                old = {
                    **self.movie(), "delivery_target": target, "remote_id": str(self.entry(target)["id"]),
                    "status": D.COMPLETED, "remote_changes": {key: 70001},
                }
                await self.put(S.COMPLETED, download=old)
                await self.reject(first)
                self.assertFalse(self.entry(target)["monitored"])

    async def test_monitoring_turned_on_after_the_rejection_is_turned_off_again(self) -> None:
        """The answer came after the item was rejected, and then the search failed."""
        server, client = self.servers["radarr"], self.clients["radarr"]
        server.hold(has_file=False, monitored=False)
        server.instead[("POST", "/api/v3/command")] = [httpx.ReadTimeout]
        item_id = await self.approved("radarr")
        put = client.set_monitored

        async def late(movie, on):
            if on:
                await self.released(item_id)
                await self.reject(item_id)
            return await put(movie, on)

        with mock.patch.object(client, "set_monitored", late):
            await self.work(item_id)
        self.assertEqual((await self.statuses(item_id))[0], S.REJECTED)
        self.assertFalse(self.entry("radarr")["monitored"])

    async def test_an_item_that_is_rejected_claims_nothing(self) -> None:
        for target, mine, other in self.CASES:
            with self.subTest(target=target):
                await self.asyncSetUp()
                first, second = await self.lost(target, mine, arrives=True), await self.delivered(target, other)
                await self.reject(second)
                await self.reject(first)
                self.assertFalse(self.entry(target)["monitored"])

    async def test_an_entry_a_late_answer_said_was_there_before_is_not_claimed_by_the_next_try(self) -> None:
        """The next try took the id on the row for the mark of something this item had turned on."""
        self.servers["radarr"].hold(has_file=False)
        item_id = await self.approved("radarr")
        async with self.session() as session:
            session.add(Download(media_item_id=item_id, **{**self.movie(), "created_torrent": False, "status": D.PENDING}))
            await session.commit()
        await self.work(item_id)
        self.assertFalse((await self.download(item_id)).created_torrent)


class RejectionNoteTests(OneDeliveryCase):
    TAKEN = delivery.TakenBack("Radarr no longer monitors it.")

    async def note(self, meanwhile) -> int:
        """A note written while somebody else holds the item and changes it."""
        item_id = await self.put(S.REJECTED, reasons=[{"kind": "rule", "rule": "a", "text": "first"}])
        async with self.session() as session:
            item = await session.get(MediaItem, item_id, with_for_update=True)
            task = asyncio.create_task(delivery._note_taken_back(item_id, self.TAKEN, "radarr", "11"))
            for _ in range(1000):
                if self.admin.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND wait_event_type = 'Lock'",
                    (self.DATABASE,),
                ).fetchone()[0]:
                    break
                await asyncio.sleep(0.01)
            meanwhile(item)
            await session.commit()
        await asyncio.wait_for(task, 20)
        return item_id

    async def test_it_keeps_a_reason_written_meanwhile(self) -> None:
        def newer(item):
            item.reasons = [*item.reasons, {"kind": "rule", "rule": "b", "text": "second"}]

        self.assertEqual(
            await self.reasons(await self.note(newer)),
            ["first", "second", "rejected: Radarr no longer monitors it."],
        )

    async def test_it_is_not_written_once_the_item_is_not_rejected(self) -> None:
        def approved(item):
            item.status = S.APPROVED

        self.assertEqual(await self.reasons(await self.note(approved)), ["first"])


# ---------------------------------------------------------------------------
# A target that does not answer, and what a sweep costs
# ---------------------------------------------------------------------------


class SilentClientTests(OneDeliveryCase):
    TIMEOUT = httpx.ReadTimeout("no answer")

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        patcher = mock.patch.object(settings, "_config", config({"movie": "qbittorrent"}))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def silent_for(self, checks: int) -> None:
        for _ in range(checks):
            await scheduler._check_downloads()

    async def poll_after_restart(self, posts=None) -> None:
        # A new module has no state from the previous checks.
        fresh = importlib.util.module_from_spec(scheduler.__spec__)
        scheduler.__spec__.loader.exec_module(fresh)
        fresh.async_session, fresh.qbt = self.session, self.qbt
        await fresh._check_downloads(posts)

    async def picked(self) -> int:
        item_id = await self.put(S.PENDING_REVIEW, reviewed_at=None)
        async with self.session() as session:
            search = TorrentSearch(media_item_id=item_id, result_count=1, prowlarr_results=[
                {"title": "Some.Film.2024.1080p", "magnet_url": "magnet:?xt=urn:btih:" + HASH}])
            session.add(search)
            await session.commit()
        with mock.patch.object(search_service, "add_release", return_value=AddOutcome(HASH, True)):
            self.assertTrue((await actions.grab(item_id, search.id, 0)).ok)
        return item_id

    async def test_picked_release_frees_post_once_when_seen(self) -> None:
        item_id = await self.picked()
        self.qbt.get_torrent_progress.side_effect = [None, 0.2, 1.0]
        await scheduler._check_downloads(self.posts)
        self.posts.after.assert_not_awaited()
        await self.poll_after_restart(self.posts)
        self.posts.after.assert_awaited_once_with("download", item_id)
        await self.poll_after_restart(self.posts)
        self.posts.after.assert_awaited_once_with("download", item_id)

    async def test_late_confirmation_frees_post_even_at_completion(self) -> None:
        item_id = await self.put(S.APPROVED)
        ref = await self.ref(item_id)
        async with self.session() as session:
            await search_service.record_download(
                session, item_id, AddOutcome(HASH, True), op=OP_APPROVAL,
                media_type=MediaType.MOVIE, download_url=None,
            )
        self.qbt.confirm_torrent_healthy.return_value = False
        with mock.patch.object(delivery, "deliver", return_value="downloading"):
            await search_jobs._process_item(ref, self.posts)
        self.posts.after.assert_not_awaited()
        self.qbt.get_torrent_progress.return_value = 1.0
        await self.poll_after_restart(self.posts)
        self.posts.after.assert_awaited_once_with("download", item_id)
        self.assertEqual(await self.statuses(item_id), (S.COMPLETED, D.COMPLETED))

    async def test_first_sighting_after_an_outage_frees_post_once(self) -> None:
        item_id = await self.picked()
        self.qbt.get_torrent_progress.side_effect = self.TIMEOUT
        await self.silent_for(scheduler.UNANSWERED_LIMIT)
        self.assertEqual(await self.statuses(item_id), (S.ERROR, D.ERROR))
        self.qbt.get_torrent_progress.side_effect = [1.0]
        await self.poll_after_restart(self.posts)
        self.posts.after.assert_awaited_once_with("download", item_id)
        self.assertEqual(await self.statuses(item_id), (S.COMPLETED, D.COMPLETED))

    async def test_an_old_download_does_not_repeat_the_action_on_upgrade(self) -> None:
        await self.put(download={"qbittorrent_hash": HASH})
        await scheduler._check_downloads(self.posts)
        self.posts.after.assert_not_awaited()

    async def test_only_one_confirmation_takes_the_post(self) -> None:
        item_id = await self.picked()
        await asyncio.gather(
            delivery.release_post(item_id, self.posts, HASH),
            scheduler._check_downloads(self.posts),
            delivery.release_post(item_id, self.posts, HASH),
        )
        await self.poll_after_restart(self.posts)
        self.posts.after.assert_awaited_once_with("download", item_id)

    async def test_post_action_holds_no_row_locks_even_during_recovery(self) -> None:
        for recover in (False, True):
            with self.subTest(recover=recover):
                item_id = await self.picked()
                if recover:
                    await self.set_item(item_id, status=S.ERROR, error_message=f"qBittorrent: {delivery.SILENT}")
                    await self.set_download(item_id, status=D.ERROR)
                slow = Slow()
                self.posts.after = slow
                task = asyncio.create_task(scheduler._check_downloads(self.posts))
                try:
                    await asyncio.wait_for(slow.sent.wait(), 10)
                    async with self.session() as session:
                        await session.get(MediaItem, item_id, with_for_update={"nowait": True})
                        dl = (await session.execute(
                            select(Download).where(Download.media_item_id == item_id).with_for_update(nowait=True)
                        )).scalar_one()
                        self.assertFalse(dl.post_pending)
                finally:
                    slow.go.set()
                    await task
                await self.set_download(item_id, status=D.COMPLETED)

    async def test_a_picked_release_in_shadow_still_acts_on_the_post(self) -> None:
        cfg = config({"movie": "qbittorrent"}, policy={"auto_approve": "shadow"})
        with mock.patch.object(settings, "_config", cfg):
            item_id = await self.picked()
            await scheduler._check_downloads(self.posts)
            self.posts.after.assert_awaited_once_with("download", item_id)

    async def test_dry_run_and_simulated_torrents_leave_the_post(self) -> None:
        with mock.patch.object(settings, "_config", config({"movie": "qbittorrent"}, dry_run=True)):
            item_id = await self.picked()
            await delivery.release_post(item_id, self.posts, HASH)
            await scheduler._check_downloads(self.posts)
            self.posts.after.assert_not_awaited()
        await self.put(download={"qbittorrent_hash": "dry-run", "post_pending": True})
        await scheduler._check_downloads(self.posts)
        self.posts.after.assert_not_awaited()

    async def test_silence_survives_a_restart(self) -> None:
        item_id = await self.put(download={"qbittorrent_hash": HASH})
        self.qbt.get_torrent_progress.side_effect = self.TIMEOUT
        await self.silent_for(scheduler.UNANSWERED_LIMIT - 1)
        await self.poll_after_restart()
        self.assertEqual(await self.statuses(item_id), (S.ERROR, D.ERROR))

    async def test_missing_torrent_survives_a_restart(self) -> None:
        item_id = await self.put(download={"qbittorrent_hash": HASH})
        self.qbt.get_torrent_progress.return_value = None
        await self.silent_for(scheduler.MISSING_LIMIT - 1)
        await self.poll_after_restart()
        self.assertEqual(await self.statuses(item_id), (S.ERROR, D.ERROR))

    async def test_an_hour_of_silence_is_said_on_the_item(self) -> None:
        item_id = await self.put(download={"qbittorrent_hash": HASH})
        self.qbt.get_torrent_progress.side_effect = self.TIMEOUT
        await self.silent_for(scheduler.UNANSWERED_LIMIT - 1)
        self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
        await self.silent_for(1)
        self.assertEqual(await self.statuses(item_id), (S.ERROR, D.ERROR))
        error = (await self.item(item_id)).error_message
        self.assertIn(f"qBittorrent: it could not be asked for {scheduler.UNANSWERED_LIMIT} checks in a row", error)
        self.assertIn("did not answer in time", error)
        self.assertEqual(said(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    async def test_an_answer_starts_the_count_again(self) -> None:
        item_id = await self.put(download={"qbittorrent_hash": HASH})
        for _ in range(2):
            self.qbt.get_torrent_progress.side_effect = self.TIMEOUT
            await self.silent_for(scheduler.UNANSWERED_LIMIT - 1)
            # Before the client answers: its answer would take a stall back.
            self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))
            self.qbt.get_torrent_progress.side_effect = None
            await self.silent_for(1)
            self.assertIsNone((await self.download(item_id)).unanswered_checks)
        self.assertEqual(said(), [])

    async def test_silence_does_not_count_as_a_missing_torrent(self) -> None:
        item_id = await self.put(download={"qbittorrent_hash": HASH})
        for answer in ([None], [None], self.TIMEOUT, [None], [None]):
            self.qbt.get_torrent_progress.side_effect = answer
            await self.silent_for(1)
        self.assertEqual(await self.statuses(item_id), (S.DOWNLOADING, D.DOWNLOADING))

    async def test_a_download_goes_on_when_the_client_is_back(self) -> None:
        for progress, ends in ((0.6, (S.DOWNLOADING, D.DOWNLOADING)), (1.0, (S.COMPLETED, D.COMPLETED))):
            with self.subTest(progress=progress):
                item_id = await self.put(download={"qbittorrent_hash": HASH})
                self.qbt.get_torrent_progress.side_effect = self.TIMEOUT
                await self.silent_for(scheduler.UNANSWERED_LIMIT + 1)
                self.assertEqual((await self.item(item_id)).status, S.ERROR)
                self.qbt.get_torrent_progress.side_effect = [progress]
                await self.silent_for(1)
                self.assertEqual(await self.statuses(item_id), ends)
                self.assertIsNone((await self.item(item_id)).error_message)
                await self.set_download(item_id, status=D.COMPLETED)

    async def test_only_silence_is_taken_back_for_a_torrent(self) -> None:
        item_id = await self.put(
            S.ERROR, {"qbittorrent_hash": HASH, "status": D.ERROR}, error_message="qBittorrent: it no longer has the torrent",
        )
        await self.silent_for(1)
        self.assertEqual((await self.item(item_id)).status, S.ERROR)
        self.qbt.get_torrent_progress.assert_not_awaited()


class RejectedTorrentTests(OneDeliveryCase):
    """What a rejection does with the torrent, when it is wanted elsewhere or the client is away."""

    def torrent(self, **values) -> dict:
        return {"delivery_target": "qbittorrent", "qbittorrent_hash": HASH, "created_torrent": True, **values}

    async def test_the_torrent_of_another_approved_item_stays_and_becomes_its_own(self) -> None:
        for status in (D.PENDING, D.DOWNLOADING, D.COMPLETED):
            with self.subTest(status=status.value):
                first = await self.put(S.DOWNLOADING, self.torrent())
                second = await self.put(S.DOWNLOADING, self.torrent(created_torrent=False, status=status))
                result = await actions.reject(first, None)
                self.assertIn("Another item downloads the same torrent", result.message)
                self.qbt.remove_torrent.assert_not_awaited()
                self.assertTrue((await self.download(second)).created_torrent)
                # The last one that wants it takes it away.
                await self.set_download(second, status=D.DOWNLOADING)
                await self.reject(second)
                self.qbt.remove_torrent.assert_awaited_once_with(HASH)
                self.qbt.remove_torrent.reset_mock()

    async def test_a_row_that_is_over_keeps_nothing(self) -> None:
        first = await self.put(S.DOWNLOADING, self.torrent())
        await self.put(S.ERROR, self.torrent(created_torrent=False, status=D.PENDING))  # Its add failed for good.
        await self.put(S.REJECTED, self.torrent(created_torrent=False, status=D.CANCELLED))
        await self.put(S.DOWNLOADING, self.torrent(qbittorrent_hash=OTHER_HASH))
        await self.reject(first)
        self.qbt.remove_torrent.assert_awaited_once_with(HASH)

    async def test_two_rejections_at_once_leave_no_torrent(self) -> None:
        for _ in range(10):
            both = [await self.put(S.DOWNLOADING, self.torrent(created_torrent=n == 0)) for n in range(2)]
            await asyncio.gather(*(self.reject(i) for i in both))
            self.qbt.remove_torrent.assert_awaited_once_with(HASH)
            self.qbt.remove_torrent.reset_mock()

    async def test_an_add_that_was_never_sent_leaves_what_it_was_given_meanwhile(self) -> None:
        for held, ours in (True, True), (False, False):
            with self.subTest(held=held):
                first = await self.put(S.DOWNLOADING, self.torrent())
                second = await self.put(S.SEARCHING, None, error_message=OP_APPROVAL)
                never_sent = await search_jobs._remember_add(second, HASH, held)
                if held:
                    await self.reject(first)
                await never_sent()
                self.assertEqual((await self.download(second)).created_torrent, ours)
                self.qbt.remove_torrent.assert_not_awaited()
                await self.set_item(second, status=S.APPROVED, error_message=None)  # To be tried again.
                await self.reject(second)
                self.assertEqual(self.qbt.remove_torrent.await_count, held)
                self.qbt.remove_torrent.reset_mock()

    async def test_a_request_declined_after_it_was_handed_over_says_where(self) -> None:
        """Every way the poll can learn it, with a person's approval here kept on the item."""
        from vettarr.web import cards

        for origin, app, problem in (
            ("seerr:abc:7", "Seerr", "the request was removed in Seerr"),
            ("seerr:abc:7", "Seerr", "the request was declined in Seerr"),
            ("seerr:abc:7", "Seerr", "Seerr has no open request for it any more"),
        ):
            with self.subTest(problem=problem):
                item_id = await self.put(
                    S.DOWNLOADING, {"delivery_target": "seerr", "remote_id": "7"}, origin_key=f"{origin}{next(self.numbers)}")
                await delivery.stalled(await self.download(item_id), delivery.RemoteState(problem=problem, declined=True))
                item = await self.item(item_id)
                self.assertEqual((item.status, delivery.declined_there(item)), (S.REJECTED, app))
                self.assertIn("a person had approved it here before that", await self.reasons(item_id))
                self.assertNotIn("Rejected by a person", [m.text for m in cards.history(item, [], None)])

    async def test_a_client_that_is_away_is_said_on_the_item(self) -> None:
        for answer in ({"return_value": False}, {"side_effect": RuntimeError("away")}):
            with self.subTest(answer=answer):
                self.qbt.remove_torrent = mock.AsyncMock(**answer)
                item_id = await self.put(S.DOWNLOADING, self.torrent())
                drain()
                result = await actions.reject(item_id, None)
                self.assertTrue(result.ok and result.remote_failed)
                self.assertIn(review.NOT_REMOVED, result.message)
                self.assertEqual(await self.reasons(item_id), [f"rejected: {review.NOT_REMOVED}"])
                self.assertEqual(said(), [events.DELIVERY_FAILED])


class SweepTests(OneDeliveryCase):
    async def test_a_sweep_costs_the_same_however_many_items_it_has(self) -> None:
        counts = []
        event.listen(
            self.engine.sync_engine, "before_cursor_execute", lambda *_args: counts.__setitem__(-1, counts[-1] + 1),
        )
        for more in (2, 20):
            counts.append(0)
            for _ in range(more):
                await self.put(download=self.movie())
                await self.put(S.ERROR, self.movie(status=D.ERROR), error_message="Radarr: gone")
            # Only what the sweep itself runs. The failed ones resume at the first.
            self.radarr.get.side_effect = lambda i: {"id": int(i), "tmdbId": TMDB_ID, "monitored": True}
            await scheduler._check_downloads()
            counts.append(0)
            await scheduler._check_downloads()
        self.assertEqual(counts[1], counts[3])
        self.assertLessEqual(counts[3], 5)

    async def test_the_items_are_still_read_right(self) -> None:
        """The title that was checked is what the target's entry is compared with."""
        right, wrong = [await self.put(download=self.movie(str(n))) for n in (11, 12)]
        async with self.session() as session:
            await session.execute(update(ContentCheck).where(ContentCheck.media_item_id == wrong).values(tmdb_id=9))
            await session.commit()
        await scheduler._check_downloads()
        self.assertEqual((await self.item(right)).status, S.DOWNLOADING)
        self.assertIn("another movie under the id", (await self.item(wrong)).error_message)

    async def test_a_client_that_refuses_the_login_is_asked_once(self) -> None:
        for n in range(3):
            await self.put(S.DOWNLOADING, {"qbittorrent_hash": f"{n}" * 40})
        answer = httpx.Response(403, request=httpx.Request("GET", "http://qbittorrent.invalid"))
        self.qbt.get_torrent_progress.side_effect = httpx.HTTPStatusError("no", request=answer.request, response=answer)
        await scheduler._check_downloads()
        self.qbt.get_torrent_progress.assert_awaited_once()

    async def test_a_target_whose_server_is_down_is_asked_once(self) -> None:
        for status, asks in ((503, 1), (429, 1), (500, 3)):
            with self.subTest(status=status):
                for _ in range(3):
                    await self.put(download=self.movie())
                down = delivery.DeliveryError(
                    f"Radarr answered HTTP {status}", status, down="Radarr" if retry.is_down(status) else None,
                )
                self.radarr.get = mock.AsyncMock(side_effect=down)
                await scheduler._check_downloads()
                self.assertEqual(self.radarr.get.await_count, asks)
                async with self.session() as session:
                    counts = await session.scalars(select(Download.unanswered_checks).where(Download.status == D.DOWNLOADING))
                    self.assertEqual(counts.all(), [1, 1, 1])
                    await session.execute(update(Download).values(status=D.COMPLETED))
                    await session.commit()


# ---------------------------------------------------------------------------
# The worker's lock
# ---------------------------------------------------------------------------


class WorkerLockTests(unittest.IsolatedAsyncioTestCase):
    def connection(self, *answers):
        connection = mock.AsyncMock()
        connection.execute.side_effect = answers
        return connection, mock.patch.object(
            search_jobs, "engine", SimpleNamespace(connect=mock.AsyncMock(return_value=connection)),
        )

    async def test_a_lock_that_cannot_be_asked_for_closes_the_connection(self) -> None:
        connection, patched = self.connection(OSError("gone"))
        with patched, self.assertRaisesRegex(OSError, "gone"):
            await search_jobs._acquire_worker_lock(asyncio.Event())
        connection.close.assert_awaited_once()

    async def test_the_worker_s_own_failure_is_the_one_that_is_told(self) -> None:
        locked = SimpleNamespace(scalar=lambda: True)
        for answer in (OSError("the unlock failed"), None):
            with self.subTest(answer=answer):
                connection, patched = self.connection(locked, answer)
                own = mock.AsyncMock(side_effect=RuntimeError("the worker failed"))
                with (
                    patched, mock.patch.object(search_jobs, "_recover_interrupted_jobs", own),
                    self.assertRaisesRegex(RuntimeError, "the worker failed"),
                ):
                    await search_jobs.run_search_jobs(None, asyncio.Event())
                connection.close.assert_awaited_once()
                # A lock that may still be held must not go back to the pool with its connection.
                self.assertEqual(connection.invalidate.await_count, 1 if answer else 0)


if __name__ == "__main__":
    unittest.main()
