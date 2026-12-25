"""Every item read gets exactly one decision, whatever fails, restarts or runs twice.

The queue is in memory, so what a restart or an exception leaves behind has
to be found again in the database, and two consumers of one item, or two
copies of one title, have to be told apart there too. Only a real PostgreSQL
answers those questions, so these tests run on one, with the interleaving
under control: a lookup is a point the test stops a run at.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

for name, value in {
    "TELEGRAM_API_ID": "1",
    "TELEGRAM_API_HASH": "hash",
    "TELEGRAM_PHONE": "+10000000000",
    "TELEGRAM_GROUP_ID": "1",
    "TELEGRAM_BOT_TOKEN": "token",
    "TELEGRAM_OWNER_ID": "1",
    "TMDB_API_KEY": "tmdb",
    "PROWLARR_URL": "http://prowlarr",
    "PROWLARR_API_KEY": "prowlarr",
    "QBITTORRENT_URL": "http://qbittorrent",
}.items():
    os.environ.setdefault(name, value)

import policy_fixture
from sqlalchemy import func, select, update
from test_pipeline_auto_approve import (
    _throwaway_postgres,
    example_formats,
    full_guide,
    matched_tmdb,
)

from vettarr import __main__ as cli
from vettarr import events, ingest, pipeline, review, search_jobs
from vettarr.checker.book_client import BookVerdict
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_SEARCH,
    OP_RECHECK,
    OP_REPARSE,
    AutoDecision,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    MediaType,
)

S = ItemStatus
FILM_POST = "Some Film (2024) 1080p WEB-DL DD+5.1 H.264-GROUP\n8.4 GiB"
BOOK_POST = "\U0001f4da NEW EBOOK\nTitle: The Name of the Wind\nLink: https://example.invalid/y"
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)


def drain() -> list[tuple[str, int | None]]:
    return [(kind, item_id) for _at, kind, item_id, _payload in events._drain(10_000)]


class Stop:
    """A point a run stops at until the test lets it go on."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def __call__(self) -> None:
        self.reached.set()
        await self.go.wait()


@unittest.skipUnless(
    _throwaway_postgres(), "no throwaway PostgreSQL offered (set MIGRATION_TEST_DSN)",
)
class DatabaseCase(unittest.IsolatedAsyncioTestCase):
    """A database of its own on the server MIGRATION_TEST_DSN names, dropped again."""

    DATABASE = "no_request_lost_probe"

    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        from sqlalchemy import URL, create_engine

        cls.admin = psycopg.connect(_throwaway_postgres(), autocommit=True)
        cls.addClassCleanup(cls.admin.close)
        cls._drop()
        cls.admin.execute(f"CREATE DATABASE {cls.DATABASE}")
        cls.addClassCleanup(cls._drop)
        info = cls.admin.info
        where = dict(
            username=info.user, password=info.password or None, host=info.host, port=info.port,
            database=cls.DATABASE,
        )
        cls.url = URL.create(pipeline.settings.database_url.split(":", 1)[0], **where)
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
        #: What the film lookup does for an item, by id: a coroutine function. None answers at once.
        self.on_lookup: dict = {}
        self.looked_up: list[int] = []
        self.guide = full_guide()
        self.held = mock.AsyncMock()

        async def lookup(item):
            self.looked_up.append(item.id)
            if item.id in self.on_lookup:
                await self.on_lookup[item.id]()

        async def content(_session, item, **_kwargs):
            await lookup(item)
            return matched_tmdb(title=item.title, original_title=item.title, year=item.year), self.guide

        async def book(item):
            if item.media_type is not MediaType.EBOOK:
                return None
            await lookup(item)
            return BookVerdict()

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for patcher in (
            *(mock.patch.object(m, "async_session", self.session) for m in (pipeline, ingest, review, search_jobs)),
            mock.patch.object(pipeline, "settings", policy_fixture.settings_stub()),
            mock.patch.object(pipeline, "_run_content_check", content),
            mock.patch.object(pipeline, "_lookup_book", book),
            mock.patch.object(pipeline, "_get_qbt_names", mock.AsyncMock(return_value=[])),
            mock.patch.object(pipeline, "held_for_review", self.held),
            mock.patch.object(pipeline, "_RETRY_DELAYS", (0.01, 0.01, 0.01), create=True),
            example_formats(),
        ):
            stack.enter_context(patcher)
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        ingest.set_queue(self.queue)
        self.addCleanup(ingest.set_queue, None)
        drain()
        self.addCleanup(drain)

    # --- rows ---

    async def put(self, status=S.PENDING_PARSE, raw_text=FILM_POST, **values) -> int:
        async with self.session() as session:
            n = (await session.execute(select(func.count()).select_from(MediaItem))).scalar_one()
            item = MediaItem(
                telegram_message_id=n + 1, telegram_chat_id=-1, raw_text=raw_text, status=status, **values,
            )
            session.add(item)
            await session.commit()
            return item.id

    async def film(self, status=S.AWAITING_DATA, **values) -> int:
        """A film already read, so it carries its title."""
        values = {"title": "Some Film", "year": 2024, "media_type": MediaType.MOVIE, **values}
        return await self.put(status, **values)

    async def row(self, item_id: int) -> MediaItem:
        async with self.session() as session:
            return await session.get(MediaItem, item_id)

    async def statuses(self, *ids: int) -> list[ItemStatus]:
        return [(await self.row(i)).status for i in ids]

    async def set(self, item_id: int, **values) -> None:
        async with self.session() as session:
            await session.execute(update(MediaItem).where(MediaItem.id == item_id).values(**values))
            await session.commit()

    # --- runs ---

    def hand(self, item_id: int) -> None:
        """Put the item on the queue the way intake does."""
        ingest._added.add(item_id)
        self.queue.put_nowait(item_id)

    @contextlib.asynccontextmanager
    async def workers(self):
        tasks = [asyncio.create_task(pipeline.process_queue(self.queue)) for _ in range(3)]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def until(self, check, what: str) -> None:
        for _ in range(500):
            if await check():
                return
            await asyncio.sleep(0.01)
        self.fail(f"never happened: {what}")

    async def settles(self, item_id: int) -> MediaItem:
        async def decided():
            return (await self.row(item_id)).status not in ingest.UNFINISHED

        await self.until(decided, f"a decision on item {item_id}")
        await self.until(self.nothing_in_hand, "the worker letting go of the item")
        return await self.row(item_id)

    async def nothing_in_hand(self) -> bool:
        return not ingest._added


class RestartTests(DatabaseCase):
    async def test_an_item_the_last_process_left_undecided_is_decided(self) -> None:
        left = [await self.put(status, title=title, media_type=kind) for status, title, kind in (
            (S.PENDING_PARSE, None, MediaType.UNKNOWN),
            (S.PARSED, "Another Film", MediaType.MOVIE),
            (S.CHECKING, "Third Picture", MediaType.MOVIE),
        )]
        self.assertEqual(await pipeline.requeue_unfinished(), 3)
        self.assertEqual([self.queue.get_nowait() for _ in left], left, "oldest first")
        for item_id in left:
            self.queue.put_nowait(item_id)
        async with self.workers():
            for item_id in left:
                self.assertEqual((await self.settles(item_id)).status, S.APPROVED)

    async def test_a_seerr_request_is_not_left_to_a_poll_that_may_not_list_it(self) -> None:
        """Decided in Seerr while the app was down, it is in no pending list, so no poll queues it."""
        item_id = await self.film(S.PENDING_PARSE, origin_key="seerr:requests:9")
        await pipeline.requeue_unfinished()
        self.assertEqual(self.queue.get_nowait(), item_id)
        self.assertFalse(await ingest.add_again(item_id, S.PENDING_PARSE), "the poll leaves it to the pipeline")
        self.assertTrue(self.queue.empty())

    async def test_what_is_decided_or_held_by_an_operation_is_left_alone(self) -> None:
        kept = [
            await self.film(S.CHECKING, error_message=OP_RECHECK),
            await self.film(S.PENDING_PARSE, error_message=OP_REPARSE),
            await self.film(S.CHECKING, auto_decided_at=LONG_AGO),
            await self.film(S.CHECKING, reviewed_at=LONG_AGO),
            await self.film(S.CHECKING, download=Download(status=DownloadStatus.DOWNLOADING)),
            await self.film(S.APPROVED),
            await self.film(S.REJECTED),
            await self.film(S.PENDING_REVIEW),
            await self.film(S.AWAITING_DATA),
        ]
        before = await self.statuses(*kept)
        self.assertEqual(await pipeline.requeue_unfinished(), 0)
        self.assertEqual(await self.statuses(*kept), before)
        self.assertTrue(self.queue.empty())

    async def test_the_app_does_it_with_a_queue_and_before_any_new_work(self) -> None:
        order = []

        async def requeue():
            order.append(("requeue", ingest._queue is not None))
            return 0

        async def jobs(*_args):
            order.append(("work", True))
            raise RuntimeError("stop")

        async def idle(_queue):
            await asyncio.Event().wait()

        with (
            mock.patch.object(cli, "init_db", mock.AsyncMock()),
            mock.patch.object(pipeline, "requeue_unfinished", requeue),
            mock.patch.object(pipeline, "process_queue", idle),
            mock.patch("vettarr.search_jobs.run_search_jobs", jobs),
            mock.patch("vettarr.scheduler.Scheduler", mock.Mock()),
            mock.patch("vettarr.searcher.search_service.init_trackers", mock.Mock()),
            mock.patch.object(events, "flush_all", mock.AsyncMock(return_value=0)),
        ):
            await cli._run(policy_fixture.config(), [("scheduler", "always")])
        self.assertEqual(order, [("requeue", True), ("work", True)])


class WorkerFailureTests(DatabaseCase):
    def fails(self, item_id: int, times: int | None = None):
        left = [times]

        async def lookup():
            if left[0] is None or left[0] > 0:
                if left[0] is not None:
                    left[0] -= 1
                raise ConnectionError("the database went away")

        self.on_lookup[item_id] = lookup

    async def test_one_failure_does_not_strand_the_item(self) -> None:
        for post in (FILM_POST, BOOK_POST):
            with self.subTest(post=post):
                item_id = await self.put(raw_text=post)
                self.fails(item_id, times=1)
                self.hand(item_id)
                async with self.workers():
                    self.assertEqual((await self.settles(item_id)).status, S.APPROVED)
                self.assertEqual(self.looked_up.count(item_id), 2)

    async def test_an_item_that_keeps_failing_goes_to_a_person_who_is_told_why(self) -> None:
        item_id = await self.put()
        self.fails(item_id)
        self.hand(item_id)
        async with self.workers():
            item = await self.settles(item_id)
        self.assertEqual((item.status, item.auto_decision), (S.PENDING_REVIEW, AutoDecision.NEEDS_REVIEW))
        self.assertEqual((item.policy_outcome, item.reviewed_at), ("review", None))
        self.assertEqual(self.looked_up.count(item_id), 4, "the first try and three more")
        self.assertEqual(
            item.auto_reasons,
            ["It could not be checked: 4 tries failed (ConnectionError). The service log has the details."],
        )
        self.held.assert_awaited_once_with(item_id)
        self.assertEqual(drain(), [(events.DECISION, item_id), (events.NEEDS_YOU, item_id)])

    async def test_an_error_after_the_decision_does_not_redo_it(self) -> None:
        item_id = await self.put()
        with mock.patch.object(pipeline, "emit_decision", mock.Mock(side_effect=RuntimeError("push"))) as emit:
            self.hand(item_id)
            async with self.workers():
                item = await self.settles(item_id)
                await asyncio.sleep(0.1)
        self.assertEqual(item.status, S.APPROVED)
        self.assertEqual((self.looked_up, emit.call_count), ([item_id], 1))

    async def test_a_rejection_while_a_retry_waits_is_the_decision(self) -> None:
        item_id = await self.put()
        self.fails(item_id, times=1)
        with mock.patch.object(pipeline, "_RETRY_DELAYS", (0.3,)):
            self.hand(item_id)
            async with self.workers():
                async def failed():
                    return self.looked_up == [item_id]

                await self.until(failed, "the first failure")
                self.assertFalse(await ingest.add_again(item_id, (await self.row(item_id)).status))
                await self.set(item_id, status=S.REJECTED, reviewed_at=LONG_AGO)
                await self.until(self.nothing_in_hand, "the retry")
        self.assertEqual(await self.statuses(item_id), [S.REJECTED])
        self.assertEqual(self.looked_up, [item_id])

    async def test_a_database_that_is_down_past_the_last_try_loses_nothing(self) -> None:
        """Neither the reset nor the hold can be written, so the item stays in hand until one can."""
        item_id = await self.put()
        calls = [0]

        def session():
            calls[0] += 1
            if calls[0] <= 15:
                raise ConnectionError("down")
            return self.session()

        with mock.patch.object(pipeline, "async_session", session):
            self.hand(item_id)
            async with self.workers():
                item = await self.settles(item_id)
        self.assertIn(item.status, (S.APPROVED, S.PENDING_REVIEW))

    async def test_the_poll_may_queue_an_item_again_once_the_worker_let_go(self) -> None:
        item_id = await self.film(S.PENDING_PARSE)
        self.hand(item_id)
        self.assertFalse(await ingest.add_again(item_id, S.PENDING_PARSE), "it is in hand")
        with mock.patch.object(pipeline, "process_item", mock.AsyncMock()):
            async with self.workers():
                await self.until(self.nothing_in_hand, "the end of the task")
        self.assertTrue(await ingest.add_again(item_id, S.PENDING_PARSE))


class OneOwnerTests(DatabaseCase):
    async def delivered_meanwhile(self, item_id: int) -> None:
        """Another consumer decides the item and the search worker claims it."""
        await pipeline.process_item(item_id)
        self.assertEqual([ref.id for ref in await search_jobs._claim_approved_items(3)], [item_id])

    async def test_a_consumer_that_read_the_item_before_it_was_decided_writes_nothing(self) -> None:
        for post in (FILM_POST, BOOK_POST):
            with self.subTest(post=post):
                item_id = await self.put(raw_text=post)
                stop = Stop()

                class Session:
                    """The stale consumer's: it stops once it has read the row."""

                    def __init__(session):
                        session.real = self.session()

                    async def __aenter__(session):
                        opened = await session.real.__aenter__()
                        read = opened.get

                        async def stopped(*args, **kwargs):
                            found = await read(*args, **kwargs)
                            await stop()
                            return found

                        opened.get = stopped
                        return opened

                    async def __aexit__(session, *exc):
                        return await session.real.__aexit__(*exc)

                with mock.patch.object(pipeline, "async_session", Session):
                    stale = asyncio.create_task(pipeline.process_item(item_id))
                    await stop.reached.wait()
                await self.delivered_meanwhile(item_id)
                stop.go.set()
                await stale
                item = await self.row(item_id)
                self.assertEqual((item.status, item.error_message), (S.SEARCHING, OP_APPROVAL))
                await self.set(item_id, status=S.REJECTED)

    async def test_a_consumer_overtaken_during_its_lookup_writes_nothing(self) -> None:
        for post in (FILM_POST, BOOK_POST):
            with self.subTest(post=post):
                item_id = await self.put(raw_text=post)
                stop = Stop()
                self.on_lookup[item_id] = stop
                stale = asyncio.create_task(pipeline.process_item(item_id))
                await stop.reached.wait()
                del self.on_lookup[item_id]
                # A second process starts and takes what it finds undecided.
                await self.set(item_id, status=S.PENDING_PARSE)
                await self.delivered_meanwhile(item_id)
                stop.go.set()
                await stale
                item = await self.row(item_id)
                self.assertEqual((item.status, item.error_message), (S.SEARCHING, OP_APPROVAL))
                self.assertEqual([k for k, _ in drain()], [events.DECISION])
                await self.set(item_id, status=S.REJECTED)

    async def test_a_first_pass_never_ends_a_re_check(self) -> None:
        item_id = await self.put()
        stop = Stop()
        self.on_lookup[item_id] = stop
        stale = asyncio.create_task(pipeline.process_item(item_id))
        await stop.reached.wait()
        await self.set(item_id, status=S.CHECKING, error_message=OP_RECHECK)
        stop.go.set()
        await stale
        item = await self.row(item_id)
        self.assertEqual((item.status, item.error_message), (S.CHECKING, OP_RECHECK))

    async def test_a_rejection_during_the_lookup_wins(self) -> None:
        item_id = await self.put()
        stop = Stop()
        self.on_lookup[item_id] = stop
        run = asyncio.create_task(pipeline.process_item(item_id))
        await stop.reached.wait()
        self.assertTrue((await review.reject_item(item_id)).rejected)
        stop.go.set()
        await run
        self.assertEqual(await self.statuses(item_id), [S.REJECTED])
        self.assertEqual(drain(), [])

    async def test_a_rejection_stands_when_the_second_reading_then_fails(self) -> None:
        item_id = await self.put(S.PARSE_FAILED)
        said: list[bool] = []

        async def rejected_then_down():
            said.append((await review.reject_item(item_id)).rejected)
            raise ConnectionError("the lookup went away")

        self.on_lookup[item_id] = rejected_then_down
        with mock.patch.object(pipeline.log, "exception") as failed:
            await pipeline.reprocess_failed()
        self.assertEqual((said, failed.call_count), ([True], 1))
        self.assertEqual(await self.statuses(item_id), [S.REJECTED])


class HourlyPassTests(DatabaseCase):
    async def test_one_pass_looks_at_every_waiting_item_once(self) -> None:
        self.guide = ParentsGuide()  # nothing to decide on, so each one waits again
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        ids = [
            await self.film(title=f"Picture Number {n} Alone", created_at=old + timedelta(minutes=n))
            for n in range(25)
        ]
        self.assertEqual(await pipeline.recheck_waiting_items(), 25)
        self.assertEqual(self.looked_up, ids)
        self.assertEqual(set(await self.statuses(*ids)), {S.AWAITING_DATA})

    async def test_an_item_that_cannot_be_claimed_or_given_back_does_not_end_the_pass(self) -> None:
        self.guide = ParentsGuide()
        first, second = await self.film(title="First Picture"), await self.film(title="Second Picture")

        async def lost():
            raise ConnectionError("the database went away")

        self.on_lookup[first] = lost
        with mock.patch.object(pipeline, "_release_waiting_item", mock.AsyncMock(side_effect=ConnectionError)):
            await pipeline.recheck_waiting_items()
        self.assertEqual(self.looked_up, [first, second])
        self.assertEqual(await self.statuses(first), [S.CHECKING])
        del self.on_lookup[first]
        await pipeline.recheck_waiting_items()
        self.assertEqual(self.looked_up, [first, second, first, second], "the next pass gives it back and takes it")
        self.assertEqual(await self.statuses(first), [S.AWAITING_DATA])


class TwinTests(DatabaseCase):
    async def test_a_waiting_title_whose_copy_is_being_searched_for_is_held(self) -> None:
        for copy_first in (True, False):
            with self.subTest(copy_first=copy_first):
                if copy_first:
                    await self.film(S.SEARCHING, error_message=OP_APPROVAL)
                waiting = await self.film()
                if not copy_first:
                    await self.film(S.SEARCHING, error_message=OP_APPROVAL)
                await pipeline.recheck_waiting_items()
                item = await self.row(waiting)
                self.assertEqual(item.status, S.PENDING_REVIEW)
                self.assertEqual(item.auto_reasons, ["Already approved in vettarr: Some Film"])
                self.assertEqual(item.error_message, "Already approved in vettarr: Some Film")
                async with self.engine.begin() as conn:
                    await conn.exec_driver_sql("TRUNCATE media_items RESTART IDENTITY CASCADE")

    async def decided_together(self, post: str, first: int) -> None:
        """Both copies have looked everything up, each seeing the other undecided at most."""
        low, high = await self.put(raw_text=post), await self.put(raw_text=post)
        stops = {low: Stop(), high: Stop()}
        decide = pipeline._decide

        async def stopped(session, item, *args, **kwargs):
            result = await decide(session, item, *args, **kwargs)
            await stops[item.id]()
            return result

        with mock.patch.object(pipeline, "_decide", stopped):
            # The higher one checks for copies before the lower one was even read.
            runs = {high: asyncio.create_task(pipeline.process_item(high))}
            await stops[high].reached.wait()
            runs[low] = asyncio.create_task(pipeline.process_item(low))
            await stops[low].reached.wait()
            for item_id in ((low, high) if first == 0 else (high, low)):
                stops[item_id].go.set()
                await runs[item_id]
        self.assertEqual(await self.statuses(low, high), [S.APPROVED, S.PENDING_REVIEW])
        held = await self.row(high)
        self.assertEqual(held.reasons[0]["kind"], "duplicate")
        self.assertIsNone(held.reviewed_at)
        await self.set(low, status=S.REJECTED)
        await self.set(high, status=S.REJECTED)

    async def test_of_two_copies_decided_at_the_same_moment_the_lower_id_proceeds(self) -> None:
        for post in (FILM_POST, BOOK_POST):
            for first in (0, 1):
                with self.subTest(post=post, first=first):
                    await self.decided_together(post, first)

    async def test_two_copies_that_race_end_with_one_approval(self) -> None:
        for post in (FILM_POST, BOOK_POST):
            for _ in range(5):
                ids = [await self.put(raw_text=post) for _ in range(3)]
                await asyncio.gather(*(pipeline.process_item(i) for i in ids))
                found = await self.statuses(*ids)
                self.assertEqual(sorted(found), sorted([S.APPROVED, S.PENDING_REVIEW, S.PENDING_REVIEW]))
                for item_id in ids:
                    await self.set(item_id, status=S.REJECTED)

    async def test_two_waiting_copies_end_with_one_approval(self) -> None:
        low, high = await self.film(), await self.film()
        await asyncio.gather(
            pipeline.recheck_waiting_items(only_ids=[low]), pipeline.recheck_waiting_items(only_ids=[high]),
        )
        self.assertEqual(await self.statuses(low, high), [S.APPROVED, S.PENDING_REVIEW])

    async def test_an_approval_waits_for_the_one_being_written_and_then_sees_it(self) -> None:
        """Without the lock the second reads past the first's uncommitted approval."""
        copy, mine = await self.film(S.CHECKING), await self.film()
        async with self.session() as other:
            await pipeline._approve_alone(other, MediaType.MOVIE)
            await other.execute(update(MediaItem).where(MediaItem.id == copy).values(status=S.APPROVED))
            run = asyncio.create_task(pipeline.recheck_waiting_items(only_ids=[mine]))

            async def waits():
                async with self.engine.connect() as conn:
                    return (await conn.exec_driver_sql(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                    )).scalar_one() == 1

            await self.until(waits, "the second approval waiting for the first")
            await other.commit()
        await run
        item = await self.row(mine)
        self.assertEqual((item.status, item.error_message), (S.PENDING_REVIEW, "Already approved in vettarr: Some Film"))

    async def test_another_type_is_not_waited_for(self) -> None:
        mine = await self.film()
        async with self.session() as other:
            await pipeline._approve_alone(other, MediaType.EBOOK)
            await asyncio.wait_for(pipeline.recheck_waiting_items(), 5)
        self.assertEqual(await self.statuses(mine), [S.APPROVED])

    async def test_a_copy_a_person_only_searches_for_does_not_hold_the_earlier_one(self) -> None:
        """Nobody approved it, and it may be held because of this very item."""
        mine = await self.film()
        await self.film(S.SEARCHING, error_message=OP_MANUAL_SEARCH)
        await pipeline.recheck_waiting_items()
        self.assertEqual(await self.statuses(mine), [S.APPROVED])


if __name__ == "__main__":
    unittest.main()
