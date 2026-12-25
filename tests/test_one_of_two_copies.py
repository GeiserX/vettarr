"""Two posts of one title: a post that waits for a release, and a copy that is approved meanwhile.

On a real database, because what keeps the two apart is a lock and what each
transaction sees of the other.
"""

import asyncio
import contextlib
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from test_wiring import _throwaway_postgres

from vettarr import delivery, events, pipeline, retry, search_jobs
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.checker.policy import APPROVE, Applied, Decision, Reason
from vettarr.checker.tmdb_client import TMDBResult
from vettarr.config import settings
from vettarr.config.schema import Config
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_SEARCH,
    AutoDecision,
    ContentCheck,
    ItemStatus,
    MediaItem,
    MediaType,
)

FILM = "Copper Lighthouse"
CONFIG = Config.model_validate({
    "telegram": {"bot_token": "123456:fake", "reviewers": [1]},
    "integrations": {"qbittorrent": {"url": "http://qbittorrent:8080"}},
    "deliver": {"movie": "qbittorrent", "series": "qbittorrent", "ebook": "qbittorrent"},
    "policy": {"auto_approve": "on"},
})
CLEAN = (Reason("clear", None, "no rule hit"),)
S = ItemStatus


def now() -> datetime:
    return datetime.now(timezone.utc)


@unittest.skipUnless(_throwaway_postgres(), "no throwaway PostgreSQL offered (set MIGRATION_TEST_DSN)")
class TwoCopiesTests(unittest.TestCase):
    DATABASE = "two_copies_probe"

    def setUp(self) -> None:
        import psycopg
        from sqlalchemy import URL
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        self.admin = psycopg.connect(_throwaway_postgres(), autocommit=True)
        self.addCleanup(self.admin.close)
        self._drop()
        self.admin.execute(f"CREATE DATABASE {self.DATABASE}")
        self.addCleanup(self._drop)
        info = self.admin.info
        self.engine = create_async_engine(URL.create(
            settings.database_url.split(":", 1)[0], username=info.user, password=info.password or None,
            host=info.host, port=info.port, database=self.DATABASE,
        ), poolclass=NullPool)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.pushed = mock.AsyncMock()
        #: Item ids a release exists for, and the ids that were downloaded.
        self.released: set[int] = set()
        self.downloads: list[int] = []
        self.posts = 0
        self.search = mock.AsyncMock(return_value=TMDBResult())
        approve = pipeline.Verdict(Decision(APPROVE, CLEAN, "v1"), Applied(APPROVE, CLEAN), {})
        for patcher in (
            *(mock.patch.object(module, "async_session", self.session) for module in (pipeline, delivery, search_jobs)),
            mock.patch.object(settings, "_config", CONFIG),
            mock.patch.object(pipeline, "_get_qbt_names", mock.AsyncMock(return_value=[])),
            mock.patch.object(pipeline.tmdb_client, "search", self.search),
            mock.patch.object(pipeline, "fetch_parents_guide", mock.AsyncMock(return_value=ParentsGuide())),
            mock.patch.object(pipeline, "_film_after_all", mock.AsyncMock(return_value=({}, None))),
            mock.patch.object(pipeline, "held_for_review", self.pushed),
            mock.patch.object(search_jobs, "_to_download_client", self.download_client),
            mock.patch.object(retry, "_down", {}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Every rule is content with every item here; what is asked is who may go on.
        real = pipeline._judge
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(pipeline, "_judge", lambda item, signals, at: (
            real(item, signals, at) if signals.get("_duplicate") else
            pipeline.Verdict(approve.decision, approve.applied, signals))).start()
        events._drain(1000)
        self.addCleanup(events._drain, 1000)
        asyncio.run(self.create())

    def _drop(self) -> None:
        self.admin.execute(f"DROP DATABASE IF EXISTS {self.DATABASE} WITH (FORCE)")

    async def create(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(MediaItem.metadata.create_all)

    async def download_client(self, ref) -> str:
        if ref.id not in self.released:
            return "no_match"
        self.downloads.append(ref.id)
        await self.write(ref.id, status=S.DOWNLOADING, error_message=None)
        return "downloading"

    async def add(self, title=FILM, media_type=MediaType.MOVIE, checked=None, **columns) -> int:
        self.posts += 1
        async with self.session() as session:
            item = MediaItem(**{
                "telegram_message_id": self.posts, "telegram_chat_id": -1, "title": title, "media_type": media_type,
                "raw_text": f"{title} {columns.get('season') or ''}", "year": 2024, "status": S.PENDING_PARSE, **columns,
            })
            session.add(item)
            await session.flush()
            if checked:
                session.add(ContentCheck(media_item_id=item.id, tmdb_id=checked, tmdb_title=title))
            await session.commit()
            return item.id

    async def waiting(self, title=FILM, *, person=False, due=True, **columns) -> int:
        """Approved, with no release found, and due to be asked for again."""
        decided = now() - timedelta(days=1)
        return await self.add(title, **{
            "status": S.NO_MATCH, "auto_decision": AutoDecision.NEEDS_REVIEW if person else AutoDecision.AUTO_APPROVE,
            "auto_decided_at": decided, "reviewed_at": decided + timedelta(hours=1) if person else decided,
            "signals": {}, "reasons": [], "retry_count": 100,
            "retry_after": now() + timedelta(hours=0 if due else 1) - timedelta(seconds=1), **columns,
        })

    async def write(self, item_id: int, **columns) -> None:
        async with self.session() as session:
            row = await session.get(MediaItem, item_id)
            for name, value in columns.items():
                setattr(row, name, value)
            await session.commit()

    async def row(self, item_id: int) -> MediaItem:
        async with self.session() as session:
            return await session.get(MediaItem, item_id)

    async def statuses(self, *ids: int) -> list[ItemStatus]:
        return [(await self.row(i)).status for i in ids]

    async def day_later(self, *ids: int) -> None:
        for item_id in ids:
            due = (await self.row(item_id)).retry_after
            if due is not None:  # Who was asked for last stays last.
                await self.write(item_id, retry_after=due - timedelta(days=1, hours=1))
        await delivery.ask_for_releases()

    async def work(self) -> None:
        for ref in await search_jobs._claim_approved_items(10):
            await search_jobs._process_item(ref, None)

    def asked_a_person(self) -> bool:
        return self.pushed.await_count > 0 or any(
            kind == events.NEEDS_YOU or events._failed_for_good(kind, payload)
            for _at, kind, _id, payload in events._drain(1000))

    # --- one of the two downloads -------------------------------------------

    def test_a_copy_that_downloads_meanwhile_is_the_only_one(self) -> None:
        async def go():
            a = await self.waiting(due=False)
            b = await self.add()
            self.released = {a, b}
            await pipeline.process_item(b)
            await self.work()
            self.assertEqual(self.downloads, [b])
            await self.day_later(a)
            await self.work()
            self.assertEqual(self.downloads, [b])
            row = await self.row(a)
            self.assertEqual(row.status, S.NO_MATCH)
            self.assertIn(FILM, row.error_message)
            self.assertIsNotNone(row.retry_after)
            # The copy arrives: the question is settled, and nothing asks again.
            await self.write(b, status=S.COMPLETED)
            await self.day_later(a)
            row = await self.row(a)
            self.assertEqual((row.status, row.retry_after, row.retry_count), (S.NO_MATCH, None, None))
            self.assertIn("Approve", row.error_message)
            await self.day_later(a)
            await self.work()
            self.assertEqual(self.downloads, [b])
            self.assertFalse(self.asked_a_person())

        asyncio.run(go())

    def test_the_post_that_waited_downloads_and_its_copy_is_held(self) -> None:
        async def go():
            a = await self.waiting()
            self.released = {a}
            await delivery.ask_for_releases()
            b = await self.add()
            self.released.add(b)
            await pipeline.process_item(b)
            await self.work()
            self.assertEqual(self.downloads, [a])
            self.assertEqual(await self.statuses(a, b), [S.DOWNLOADING, S.PENDING_REVIEW])

        asyncio.run(go())

    def test_a_copy_that_fails_leaves_the_first_to_be_asked_for(self) -> None:
        """Neither waits for a copy that never comes: it failed, was rejected, or found no release itself."""
        async def go(status):
            a, b = await self.waiting(), await self.add(status=S.DOWNLOADING, reviewed_at=now())
            self.released, self.downloads = {a}, []
            await delivery.ask_for_releases()
            self.assertEqual(await self.statuses(a), [S.NO_MATCH])
            await self.write(b, status=status)
            await self.day_later(a)
            await self.work()
            self.assertEqual(self.downloads, [a])
            # It downloads, so its page no longer says that it is a copy.
            self.assertNotIn("_duplicate", (await self.row(a)).signals)
            await self.write(a, status=S.REJECTED)

        for status in (S.ERROR, S.REJECTED, S.NO_MATCH):
            with self.subTest(status=status.value):
                asyncio.run(go(status))

    def test_a_copy_that_downloads_for_ever_ends_the_asking_too(self) -> None:
        async def go():
            a = await self.waiting()
            await self.add(status=S.DOWNLOADING, reviewed_at=now())
            days = 0
            while (await self.row(a)).retry_after is not None:
                days += 1
                self.assertLess(days, 40)
                await self.day_later(a)
            row = await self.row(a)
            self.assertEqual((row.status, days), (S.NO_MATCH, retry.ASKS - 1))
            self.assertIn("Approve", row.error_message)

        asyncio.run(go())

    def test_of_two_that_wait_one_is_asked_for_at_a_time(self) -> None:
        async def go():
            a, b = await self.waiting(), await self.waiting()
            self.released = {a, b}
            self.assertEqual(await delivery.ask_for_releases(), 1)
            await self.work()
            await self.day_later(a, b)
            await self.work()
            self.assertEqual(len(self.downloads), 1)
            self.assertFalse(self.asked_a_person())

        asyncio.run(go())

    def test_neither_of_two_that_wait_is_left_out(self) -> None:
        """The second carries a link of its own that may answer when the first still has nothing."""
        async def go():
            a, b = await self.waiting(), await self.waiting()
            self.released = {b}
            for _ in range(3):
                await self.day_later(a, b)
                await self.work()
            self.assertEqual(self.downloads, [b])

        asyncio.run(go())

    def test_one_a_person_rejected_is_out_of_the_way(self) -> None:
        async def go():
            a = await self.waiting()
            await self.write(a, status=S.REJECTED)
            b = await self.add()
            self.released = {a, b}
            await pipeline.process_item(b)
            self.assertEqual(await delivery.ask_for_releases(), 0)
            await self.work()
            self.assertEqual(self.downloads, [b])
            self.assertEqual(await self.statuses(a, b), [S.REJECTED, S.DOWNLOADING])

        asyncio.run(go())

    def test_a_rejection_after_the_copy_was_found_stands(self) -> None:
        async def go():
            a = await self.waiting()
            b = await self.add()
            await pipeline.process_item(b)
            await delivery.ask_for_releases()
            await self.write(a, status=S.REJECTED)
            await self.day_later(a)
            self.assertEqual(await self.statuses(a, b), [S.REJECTED, S.APPROVED])

        asyncio.run(go())

    # --- at the same moment -------------------------------------------------

    @contextlib.contextmanager
    def stops_at(self, module, name, before: bool):
        """Whoever comes to this function waits there for ``go_on``, before it runs or after it."""
        reached, go_on, real = asyncio.Event(), asyncio.Event(), getattr(module, name)

        async def stopped(*args, **kwargs):
            if before:
                reached.set()
                await go_on.wait()
                return await real(*args, **kwargs)
            answer = await real(*args, **kwargs)
            reached.set()
            await go_on.wait()
            return answer

        with mock.patch.object(module, name, stopped):
            yield reached, go_on

    def test_asked_for_while_its_copy_is_being_approved(self) -> None:
        """The copy has looked, and its approval is not written yet: it cannot be seen."""
        async def go():
            a, b = await self.waiting(), await self.add()
            self.released = {a, b}
            with self.stops_at(pipeline, "_last_look", before=False) as (looked, go_on):
                deciding = asyncio.create_task(pipeline.process_item(b))
                await asyncio.wait_for(looked.wait(), 10)
                asking = asyncio.create_task(delivery.ask_for_releases())
                await asyncio.sleep(0.5)
                go_on.set()
                await asyncio.wait_for(asyncio.gather(deciding, asking), 20)
            await self.work()
            self.assertEqual(self.downloads, [b])
            self.assertEqual(await self.statuses(a, b), [S.NO_MATCH, S.DOWNLOADING])
            self.assertFalse(self.asked_a_person())

        asyncio.run(go())

    def test_a_copy_approved_while_the_first_is_asked_for(self) -> None:
        """The first has looked, and is not written yet: the copy waits for it, sees it and is held."""
        async def go():
            a, b = await self.waiting(), await self.add()
            self.released = {a, b}
            with self.stops_at(pipeline, "copy_of_waiting", before=False) as (looked, go_on):
                asking = asyncio.create_task(delivery.ask_for_releases())
                await asyncio.wait_for(looked.wait(), 10)
                deciding = asyncio.create_task(pipeline.process_item(b))
                await asyncio.sleep(0.5)
                go_on.set()
                await asyncio.wait_for(asyncio.gather(deciding, asking), 20)
            await self.work()
            self.assertEqual(self.downloads, [a])
            self.assertEqual(await self.statuses(a, b), [S.DOWNLOADING, S.PENDING_REVIEW])

        asyncio.run(go())

    def test_left_to_themselves_one_downloads(self) -> None:
        async def go():
            for _ in range(5):
                a, b = await self.waiting(), await self.add()
                self.released, self.downloads = {a, b}, []
                await asyncio.gather(pipeline.process_item(b), delivery.ask_for_releases(), delivery.ask_for_releases())
                await self.work()
                await self.day_later(a)
                await self.work()
                self.assertEqual(len(self.downloads), 1, await self.statuses(a, b))
                for item_id in (a, b):
                    await self.write(item_id, status=S.REJECTED)

        asyncio.run(go())

    # --- what counts as a copy ----------------------------------------------

    async def asked_beside(self, waits: dict, other: dict) -> ItemStatus:
        """What becomes of an item that waits, beside this copy that is there."""
        a = await self.waiting(**waits)
        b = await self.add(**{"status": S.COMPLETED, "reviewed_at": now(), **other})
        await delivery.ask_for_releases()
        status = (await self.row(a)).status
        for item_id in (a, b):
            await self.write(item_id, status=S.REJECTED)
        return status

    def test_the_rule_is_the_one_every_duplicate_check_has(self) -> None:
        series = {"media_type": MediaType.SERIES, "title": "Harbor Watch"}
        checked = {"checked": 500, "signals": {"_identity": {"ok": True}}}
        for case, waits, other, expected in (
            ("a better resolution", {"quality": "720p"}, {"quality": "2160p"}, S.NO_MATCH),
            ("one that is being fetched", {}, {"status": S.SEARCHING, "error_message": OP_APPROVAL}, S.NO_MATCH),
            ("one somebody only searches for", {}, {"status": S.SEARCHING, "error_message": OP_MANUAL_SEARCH}, S.APPROVED),
            ("another film", {}, {"title": "Silver Orchard"}, S.APPROVED),
            ("a remake", {}, {"year": 1984}, S.APPROVED),
            ("the book of the film", {}, {"media_type": MediaType.EBOOK}, S.APPROVED),
            ("only the id says so", {"title": "Faro de Cobre", **checked}, {"named_tmdb_id": 500}, S.NO_MATCH),
            ("the same season", {**series, "season": "S02"}, {**series, "season": "S02"}, S.NO_MATCH),
            ("another season", {**series, "season": "S02"}, {**series, "season": "S03"}, S.APPROVED),
            ("a pack that has the season", {**series, "season": "S02"},
             {**series, "season": "S01", "raw_text": "Harbor Watch S01-S03"}, S.NO_MATCH),
            ("an episode of a season that is there", {**series, "season": "S02", "raw_text": "Harbor Watch S02E05"},
             {**series, "season": "S02"}, S.NO_MATCH),
            ("the same episode", {**series, "season": "S02", "raw_text": "Harbor Watch S02E05"},
             {**series, "season": "S02", "raw_text": "Harbor Watch S02E05"}, S.NO_MATCH),
        ):
            with self.subTest(case):
                self.assertEqual(asyncio.run(self.asked_beside(waits, other)), expected)
        self.assertFalse(self.asked_a_person())

    def test_a_season_beside_one_of_its_episodes_is_a_person_s(self) -> None:
        """It is a copy by the rule, and not all of it is there: dropped in silence, the season would be lost."""
        async def go():
            a = await self.waiting("Harbor Watch", media_type=MediaType.SERIES, season="S02")
            await self.add("Harbor Watch", MediaType.SERIES, season="S02", raw_text="Harbor Watch S02E05",
                           status=S.DOWNLOADING, reviewed_at=now())
            await delivery.ask_for_releases()
            row = await self.row(a)
            self.assertEqual((row.status, row.retry_after, row.retry_count), (S.PENDING_REVIEW, None, None))
            self.assertIn("duplicate", [r["kind"] for r in row.reasons])
            self.assertEqual(row.error_message, "Already approved in vettarr: Harbor Watch")
            self.pushed.assert_awaited_once_with(a)
            # Approved by a person who saw that, it is asked for like any other.
            await self.write(a, status=S.NO_MATCH, reviewed_at=now(), retry_count=100, retry_after=now() - timedelta(seconds=1))
            self.assertEqual(await delivery.ask_for_releases(), 1)

        asyncio.run(go())

    def test_a_second_copy_a_person_asked_for_is_still_asked_for(self) -> None:
        async def go(signals, expected):
            a = await self.waiting(person=True, signals=signals)
            b = await self.add(status=S.COMPLETED, reviewed_at=now())
            await delivery.ask_for_releases()
            self.assertEqual(await self.statuses(a), [expected])
            for item_id in (a, b):
                await self.write(item_id, status=S.REJECTED)

        for case, signals, expected in (
            ("saw the copy", {"_duplicate": f"Already approved in vettarr: {FILM}"}, S.APPROVED),
            ("saw one nobody had decided", {"_duplicate": pipeline.CONCURRENT_DUPLICATE}, S.NO_MATCH),
            ("saw none", {}, S.NO_MATCH),
        ):
            with self.subTest(case):
                asyncio.run(go(signals, expected))

    def test_an_approval_from_before_the_copy_was_found_did_not_see_it(self) -> None:
        """Day two asked for it, because day one had noted the copy on an item a person had approved."""
        async def go():
            a = await self.waiting(person=True)
            b = await self.add(status=S.DOWNLOADING, reviewed_at=now())
            for _ in range(3):
                await self.day_later(a)
                self.assertEqual(await self.statuses(a), [S.NO_MATCH])
            # They approve it again, with the copy named on its page.
            await self.write(a, reviewed_at=now(), retry_count=100, retry_after=now() - timedelta(seconds=1))
            self.assertEqual(await delivery.ask_for_releases(), 1)
            self.assertEqual(await self.statuses(a, b), [S.APPROVED, S.DOWNLOADING])

        asyncio.run(go())

    def test_a_copy_that_is_gone_is_not_the_one_a_person_saw(self) -> None:
        """Its note stayed on the item, so an approval after it counted as made with the next copy in sight."""
        async def go():
            a = await self.waiting(person=True)
            b = await self.add(status=S.DOWNLOADING, reviewed_at=now())
            await delivery.ask_for_releases()
            await self.write(b, status=S.REJECTED)
            await self.day_later(a)
            row = await self.row(a)
            self.assertEqual((row.status, set(row.signals) & {"_duplicate", "_copy_since"}), (S.APPROVED, set()))
            await self.write(a, status=S.NO_MATCH, reviewed_at=now(), retry_count=100, retry_after=now() - timedelta(seconds=1))
            await self.add(status=S.COMPLETED, reviewed_at=now())
            self.assertEqual(await delivery.ask_for_releases(), 0)
            self.assertEqual(await self.statuses(a), [S.NO_MATCH])

        asyncio.run(go())

    def test_a_copy_that_never_arrives_is_said_to_a_person_and_one_that_did_is_not(self) -> None:
        async def go(copy, told):
            a = await self.waiting(retry_count=100 * (retry.ASKS - 1))
            b = await self.add(status=copy, reviewed_at=now())
            events._drain(1000)
            await delivery.ask_for_releases()
            row = await self.row(a)
            self.assertEqual((row.status, row.retry_after), (S.NO_MATCH, None))
            self.assertEqual(self.asked_a_person(), told)
            for item_id in (a, b):
                await self.write(item_id, status=S.REJECTED)

        for copy, told in (S.DOWNLOADING, True), (S.COMPLETED, False):
            with self.subTest(copy=copy.value):
                asyncio.run(go(copy, told))


if __name__ == "__main__":
    unittest.main()
