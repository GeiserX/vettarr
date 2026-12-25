"""What a file rule let through is what downloads.

The policy reads the files of the torrent a post links to, and the worker
fetches it again when it is added. Between the two the tracker can go away
and the link can serve something else.
"""

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from test_vetted_download import CONFIG, GIB, LINK, MAGNET, WorkerCase, hit, run
from test_wiring import _throwaway_postgres

from vettarr import delivery, dryrun, ingest, pipeline, retry, search_jobs
from vettarr.checker import gather
from vettarr.config import settings
from vettarr.config.schema import Policy
from vettarr.models import AutoDecision, ItemStatus, MediaItem, MediaType
from vettarr.searcher import search_service
from vettarr.searcher.prowlarr_client import SearchResult
from vettarr.searcher.qbittorrent_client import torrent_info_hash

NAME = "Some.Film.2024.1080p.WEB-DL-KITE"


def pack(*files: str, name: str = NAME) -> bytes:
    """A torrent of several files, one of them large enough to be the film."""
    listed = b"".join(b"d6:lengthi%de4:pathl%d:%bee" % (4 * GIB, len(f), f.encode()) for f in files)
    return b"d4:infod5:filesl%be4:name%d:%b12:piece lengthi1e6:pieces0:ee" % (listed, len(name), name.encode())


CLEAN, OTHER_CLEAN = pack("film.mkv"), pack("film.mkv", "film.nfo")
LOADED, OTHER_LOADED = pack("film.mkv", "setup.exe"), pack("film.mkv", "setup.exe", "readme.txt")
NO_EXE = {"id": "no-exe", "check": "file_extensions", "any_of": ["exe"], "on_hit": "reject"}


def policy(*rules: dict, mode: str = "rules", **fields) -> Policy:
    return Policy.model_validate({
        "auto_approve": "on", "types": {"movie": {"mode": mode, **fields}, "series": {"mode": mode, **fields}},
        "rules": list(rules),
    })


class JudgedCase(WorkerCase):
    RULES = (NO_EXE,)

    def setUp(self) -> None:
        super().setUp()
        self.use(policy(*self.RULES))
        patcher = mock.patch.object(retry, "_down", {})
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, rules: Policy, **config) -> None:
        self.config = CONFIG.model_copy(update={"policy": rules, **config})
        patcher = mock.patch.object(settings, "_config", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def decide(self, item) -> str:
        """The policy's own decision, from what it gathers itself."""
        async def go():
            now = datetime.now(timezone.utc)
            async with self.store.session() as session:
                verdict = await pipeline._decide(session, item, None, None, None, None, now)
            pipeline.apply_decision(item, verdict, now)
            return verdict.applied.outcome
        return run(go())

    def approved(self, linked: bytes | None = CLEAN, **fields):
        """An item the policy approved by itself after it read this torrent."""
        self.linked = linked
        item = self.film(**{"external_links": [LINK], **fields})
        self.assertEqual(self.decide(item), "approve", item.reasons)
        self.assertEqual(item.status, ItemStatus.APPROVED)
        return item

    def turn(self) -> None:
        for ref in run(search_jobs._claim_approved_items(1)):
            run(search_jobs._process_item(ref, None))

    def due(self, item) -> None:
        retry._down.clear()
        item.retry_after = None

    def file_added(self) -> bytes:
        self.qbt.add_torrent_file.assert_awaited_once()
        return self.qbt.add_torrent_file.await_args.args[0]


class LinkTests(JudgedCase):
    def test_the_torrent_that_was_judged_is_added_without_a_word(self) -> None:
        item = self.approved()
        self.turn()
        self.assertEqual(self.file_added(), CLEAN)
        self.assertEqual((item.status, self.held_reasons(item)), (ItemStatus.DOWNLOADING, []))
        self.pushed.assert_not_awaited()

    def test_another_torrent_with_a_file_the_rules_reject_is_held(self) -> None:
        item = self.approved()
        self.linked = LOADED
        self.turn()
        self.assert_held(item, NAME, "exe")
        self.search.assert_not_awaited()
        # The page shows the files the reason is about.
        self.assertEqual(item.signals["file_extensions"], ["exe", "mkv"])

    def test_another_torrent_the_rules_let_through_is_added(self) -> None:
        item = self.approved()
        self.linked = OTHER_CLEAN
        self.turn()
        self.assertEqual(self.file_added(), OTHER_CLEAN)
        self.assertEqual(item.signals["file_count"], 2)
        self.pushed.assert_not_awaited()

    def test_another_torrent_whose_files_cannot_be_read_is_held(self) -> None:
        item = self.approved()
        self.linked = b"d4:infod6:lengthi1eee"
        self.turn()
        self.assert_held(item, "could not be read")

    def test_a_rule_edited_since_does_not_ask_about_the_torrent_it_let_through(self) -> None:
        self.approved()
        self.use(policy({"id": "few", "check": "file_count", "at_least": 1, "on_hit": "review"}))
        self.turn()
        self.assertEqual(self.file_added(), CLEAN)

    def test_a_rule_that_combines_conditions_is_judged_whole(self) -> None:
        """Only an exe beside 1080p is stopped, and 1080p is in the post, not in the torrent."""
        for resolution, held in (("1080p", True), ("720p", False)):
            with self.subTest(resolution=resolution):
                self.setUp()
                self.use(policy({"id": "both", "on_hit": "review", "all": [
                    {"check": "file_extensions", "any_of": ["exe"]}, {"check": "resolution", "any_of": [resolution]}]}))
                item = self.approved()
                self.linked = LOADED
                self.turn()
                self.assertEqual(item.status, ItemStatus.PENDING_REVIEW if held else ItemStatus.DOWNLOADING)

    def test_a_silent_tracker_is_asked_again_and_nothing_else_is_searched_for(self) -> None:
        item = self.approved()
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        self.linked = None
        self.turn()
        self.search.assert_not_awaited()
        self.qbt.add_torrent.assert_not_awaited()
        self.assertEqual((item.status, item.retry_count), (ItemStatus.APPROVED, 1))
        self.assertGreater(item.retry_after, retry.now())
        self.assertIn("tracker-a", item.error_message)
        self.pushed.assert_not_awaited()
        self.due(item)
        self.linked = CLEAN
        self.turn()
        self.assertEqual(self.file_added(), CLEAN)
        self.assertEqual((item.status, item.retry_count), (ItemStatus.DOWNLOADING, None))

    def test_a_tracker_that_stays_silent_ends_with_a_person(self) -> None:
        item = self.approved()
        self.linked = None
        for left in reversed(range(retry.TRIES)):
            self.turn()
            if left:
                self.assertEqual(item.status, ItemStatus.APPROVED, item.error_message)
                self.due(item)
        self.search.assert_not_awaited()
        self.assert_held(item, "tracker-a", f"{retry.TRIES} times")
        self.assertEqual((item.retry_count, item.retry_after), (None, None))

    def test_a_person_who_was_told_it_cannot_be_had_takes_another_release(self) -> None:
        item = self.approved()
        self.linked = None
        item.retry_count = retry.TRIES - 1
        self.turn()
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        self.approve(item)
        self.assertEqual(self.added(), "Some.Film.2024.1080p")
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.assertTrue(any("were not checked" in r for r in self.held_reasons(item)), item.reasons)
        self.assertNotIn("_torrent_hash", item.signals)

    def test_a_refused_certificate_is_a_person_s_at_once(self) -> None:
        tracker = SimpleNamespace(
            name="tracker-a", outage=lambda: None, session=SimpleNamespace(certificate="self-signed certificate"))
        item = self.approved()
        self.linked = None
        with mock.patch.object(search_service, "_trackers", [tracker]):
            self.turn()
        self.search.assert_not_awaited()
        self.assert_held(item, "certificate of")
        self.assertEqual((item.retry_count, item.retry_after), (None, None))

    def test_a_tracker_known_to_be_down_uses_up_no_try(self) -> None:
        tracker = SimpleNamespace(name="tracker-a", outage=lambda: 120.0, session=None)
        item = self.approved()
        self.linked = None
        with mock.patch.object(search_service, "_trackers", [tracker]):
            self.turn()
        self.assertEqual(item.retry_count, 1)
        self.assertGreater(retry.down_for("tracker-a"), 60)
        self.assertGreater((item.retry_after - retry.now()).total_seconds(), 110)

    def test_a_link_that_was_never_read_is_judged_when_it_answers(self) -> None:
        self.use(policy(NO_EXE, when_data_missing="approve"))
        item = self.approved(linked=None)
        self.linked = LOADED
        self.turn()
        self.assert_held(item, "exe")

    def test_a_link_that_never_answers_is_searched_for_and_the_item_says_what_was_not_checked(self) -> None:
        """`when_missing: approve` decided it without the files, as it always could."""
        self.use(policy(NO_EXE, when_data_missing="approve"))
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        item = self.approved(linked=None)
        self.turn()
        self.assertEqual(self.added(), "Some.Film.2024.1080p")
        [note] = self.held_reasons(item)
        self.assertIn("no-exe", note)
        self.assertIn("not checked", note)

    def test_a_rejection_while_the_link_is_fetched_stands(self) -> None:
        item = self.approved()
        before = dict(item.signals)

        async def rejected_meanwhile(_links):
            item.status = ItemStatus.REJECTED
            return search_service.LinkedFetch(LOADED, LINK, CONFIG.providers[0], "1")

        with mock.patch.object(search_service, "fetch_linked_torrent", rejected_meanwhile):
            self.turn()
        self.assertEqual((item.status, item.signals), (ItemStatus.REJECTED, before))
        self.pushed.assert_not_awaited()


class DecidedAgainTests(JudgedCase):
    def test_the_next_decision_keeps_which_torrent_was_read(self) -> None:
        """The hourly re-check does not fetch again: it reads the list an earlier decision stored."""
        item = self.approved()
        first = item.signals["_torrent_hash"]
        self.assertEqual(first, torrent_info_hash(CLEAN))
        self.linked = LOADED
        self.assertEqual(self.decide(item), "approve")
        self.assertEqual(item.signals["_torrent_hash"], first)
        self.turn()
        self.assert_held(item, "exe")


class OlderItemTests(JudgedCase):
    """Decided before the hash was kept."""

    def older(self, item):
        item.signals = {k: v for k, v in item.signals.items() if k != "_torrent_hash"}
        return item

    def test_its_torrent_is_judged_when_it_is_added(self) -> None:
        for served, status in ((CLEAN, ItemStatus.DOWNLOADING), (LOADED, ItemStatus.PENDING_REVIEW)):
            with self.subTest(status=status.value):
                self.setUp()
                item = self.older(self.approved())
                self.linked = served
                self.turn()
                self.assertEqual(item.status, status)

    def test_a_person_is_not_asked_again_about_what_they_saw(self) -> None:
        self.linked = LOADED
        item = self.film(external_links=[LINK])
        self.decide(item)
        self.older(item)
        self.approve(item)
        self.assertEqual(self.file_added(), LOADED)

    def test_an_item_with_no_signals_at_all_is_delivered_as_before(self) -> None:
        for signals in (None, {}):
            with self.subTest(signals=signals):
                self.setUp()
                item = self.approved()
                item.signals = signals
                self.linked = LOADED
                self.turn()
                self.assertEqual(self.file_added(), LOADED)


class PersonTests(JudgedCase):
    RULES = ({**NO_EXE, "on_hit": "review"},)

    def held_by_rule(self):
        self.linked = LOADED
        item = self.film(external_links=[LINK])
        self.assertEqual(self.decide(item), "review")
        return item

    def test_the_torrent_a_person_saw_the_files_of_is_added(self) -> None:
        item = self.held_by_rule()
        self.approve(item)
        self.assertEqual(self.file_added(), LOADED)
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_another_one_with_such_a_file_is_not_the_one_they_saw(self) -> None:
        item = self.held_by_rule()
        self.linked = OTHER_LOADED
        self.approve(item)
        self.assert_held(item, "exe")
        self.approve(item)
        self.assertEqual(self.file_added(), OTHER_LOADED)

    def test_what_the_worker_held_is_asked_once_and_only_for_that_torrent(self) -> None:
        item = self.approved()
        self.linked = LOADED
        self.turn()
        self.assert_held(item, "exe")
        self.linked = OTHER_LOADED
        self.approve(item)
        self.qbt.add_torrent_file.assert_not_awaited()
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.approve(item)
        self.assertEqual(self.file_added(), OTHER_LOADED)

    def test_a_name_and_a_file_that_are_wrong_are_one_question(self) -> None:
        item = self.approved()
        self.linked = pack("film.mkv", "setup.exe", name="Some.Other.Film.2019.1080p")
        self.turn()
        self.assert_held(item, "it is another title", "exe")
        self.approve(item)
        self.file_added()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_nothing_else_is_searched_for_after_a_person_saw_the_files(self) -> None:
        item = self.held_by_rule()
        self.linked = None
        self.approve(item)
        self.search.assert_not_awaited()
        self.assertEqual((item.status, item.retry_count), (ItemStatus.APPROVED, 1))

    def test_a_rule_about_something_else_is_not_asked_twice(self) -> None:
        """The person overruled the resolution. The torrent that came in its place has clean files."""
        self.use(policy(NO_EXE, {"id": "hd", "check": "resolution", "any_of": ["1080p"], "on_hit": "review"}))
        self.linked = CLEAN
        item = self.film(external_links=[LINK])
        self.assertEqual(self.decide(item), "review")
        self.linked = OTHER_CLEAN
        self.approve(item)
        self.assertEqual(self.file_added(), OTHER_CLEAN)

    def overruled(self, *rules):
        """Approved by a person who saw clean files and another rule's objection."""
        self.use(policy(*rules, {"id": "hd", "check": "resolution", "any_of": ["1080p"], "on_hit": "review"}))
        self.linked = CLEAN
        item = self.film(external_links=[LINK])
        self.assertEqual(self.decide(item), "review")
        return item

    def test_files_nobody_could_read_are_not_lost_behind_what_the_person_overruled(self) -> None:
        item = self.overruled(NO_EXE)
        self.linked = LOADED
        unread = mock.AsyncMock(return_value=gather.files_unread("it lists too many files"))
        with mock.patch.object(gather, "_listed", unread):
            self.approve(item)
        self.assert_held(item, "it lists too many files")

    def test_a_copy_a_person_wanted_is_still_judged_by_its_files(self) -> None:
        """A duplicate ends the decision before any rule, so the rules are read without it."""
        item = self.held_by_rule()
        item.signals = {**item.signals, "_duplicate": "Already approved in vettarr: Some Film"}
        self.linked = OTHER_LOADED
        self.approve(item)
        self.assert_held(item, "exe")


class OwnTorrentTests(JudgedCase):
    """A posted .torrent, and a magnet."""

    def posted(self, data: bytes):
        ingest._save_torrent(1, data)
        item = self.film(sender_id=1)
        self.assertEqual(self.decide(item), "approve", item.reasons)
        return item

    def test_the_posted_file_is_added(self) -> None:
        item = self.posted(CLEAN)
        self.turn()
        self.assertEqual(self.file_added(), CLEAN)
        self.assertEqual((item.status, self.held_reasons(item)), (ItemStatus.DOWNLOADING, []))

    def test_a_posted_file_that_is_gone_is_not_swapped_for_a_search(self) -> None:
        item = self.posted(CLEAN)
        ingest.forget_torrent(1)
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        self.turn()
        self.search.assert_not_awaited()
        self.assert_held(item, "no longer there")

    def test_a_file_put_in_its_place_is_judged(self) -> None:
        item = self.posted(CLEAN)
        ingest._save_torrent(1, LOADED)
        self.turn()
        self.assert_held(item, "exe")

    def test_a_file_put_in_its_place_is_added_once_a_person_saw_that_one(self) -> None:
        item = self.posted(CLEAN)
        ingest._save_torrent(1, LOADED)
        self.turn()
        self.assert_held(item, "exe", torrent_info_hash(LOADED)[:16])
        ingest._save_torrent(1, OTHER_LOADED)
        self.approve(item)
        self.qbt.add_torrent_file.assert_not_awaited()
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.approve(item)
        self.assertEqual(self.file_added(), OTHER_LOADED)

    def test_an_item_with_no_title_is_judged_by_its_files_and_not_by_that(self) -> None:
        item = self.posted(CLEAN)
        item.signals = {**item.signals, "_no_title": True}
        ingest._save_torrent(1, OTHER_CLEAN)
        self.turn()
        self.assertEqual(self.file_added(), OTHER_CLEAN)

    def test_file_rules_are_none_where_the_type_reads_no_rules(self) -> None:
        item = self.posted(CLEAN)
        for mode, rules in ("rules", ["no-exe"]), ("always", []), ("never", []):
            with self.subTest(mode=mode):
                self.use(policy(NO_EXE, mode=mode))
                self.assertEqual(gather.file_rules(item, self.config), rules)

    def test_a_magnet_of_another_torrent_does_not_stand_in_for_the_file(self) -> None:
        for magnet, status in (
            (MAGNET, ItemStatus.PENDING_REVIEW),
            (f"magnet:?xt=urn:btih:{torrent_info_hash(CLEAN)}", ItemStatus.DOWNLOADING),
        ):
            with self.subTest(status=status.value):
                self.setUp()
                item = self.posted(CLEAN)
                item.raw_text = f"Some Film (2024) {magnet}"
                ingest.forget_torrent(1)
                self.turn()
                self.assertEqual(item.status, status)

    def test_a_magnet_is_added_as_when_missing_says_and_the_item_tells_it(self) -> None:
        self.use(policy({**NO_EXE, "when_missing": "approve"}))
        item = self.film(raw_text=f"Some Film (2024) {MAGNET}", sender_id=1)
        self.assertEqual(self.decide(item), "approve")
        self.turn()
        self.qbt.add_torrent.assert_awaited_once()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        [note] = self.held_reasons(item)
        self.assertIn("no-exe", note)

    def test_a_magnet_waits_when_the_rule_says_so(self) -> None:
        item = self.film(raw_text=f"Some Film (2024) {MAGNET}", sender_id=1, created_at=datetime.now(timezone.utc))
        self.assertEqual(self.decide(item), "wait")


class SearchedTests(JudgedCase):
    def test_a_release_a_search_found_says_which_rule_was_never_answered(self) -> None:
        self.use(policy({**NO_EXE, "when_missing": "approve"}))
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        item = self.approved(external_links=[])
        self.turn()
        self.assertEqual(self.added(), "Some.Film.2024.1080p")
        [note] = self.held_reasons(item)
        self.assertIn("no-exe", note)
        self.pushed.assert_not_awaited()

    def test_nothing_is_said_where_no_rule_reads_files(self) -> None:
        self.use(policy({"id": "sd", "check": "resolution", "any_of": ["480p"], "on_hit": "review"}))
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        item = self.approved(external_links=[])
        self.turn()
        self.assertEqual((item.status, self.held_reasons(item)), (ItemStatus.DOWNLOADING, []))

    def test_a_note_that_cannot_be_written_fails_no_delivery(self) -> None:
        self.use(policy({**NO_EXE, "when_missing": "approve"}))
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        item = self.approved(external_links=[])
        posts, confirmed = mock.AsyncMock(), mock.AsyncMock(return_value="h")
        with mock.patch.object(search_service, "unchecked_files", side_effect=OSError("the database is away")), \
                mock.patch.object(search_jobs, "_download_confirmed", confirmed):
            [ref] = run(search_jobs._claim_approved_items(1))
            run(search_jobs._process_item(ref, posts))
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        posts.after.assert_awaited_once()

    def test_a_failed_add_is_not_said_to_be_unchecked(self) -> None:
        self.use(policy({**NO_EXE, "when_missing": "approve"}))
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        self.qbt.add_torrent.return_value = None
        item = self.approved(external_links=[])
        self.turn()
        self.assertEqual((item.status, self.held_reasons(item)), (ItemStatus.ERROR, []))


class UnjudgedTests(JudgedCase):
    def test_a_type_that_is_always_approved_is_delivered_as_before(self) -> None:
        self.use(policy(NO_EXE, mode="always"))
        item = self.approved()
        self.linked = LOADED
        self.turn()
        self.assertEqual(self.file_added(), LOADED)
        self.assertEqual(self.held_reasons(item), [])

        self.setUp()
        self.use(policy(NO_EXE, mode="always"))
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        item = self.approved()
        self.linked = None
        self.turn()
        self.assertEqual(self.added(), "Some.Film.2024.1080p")
        self.assertEqual(self.held_reasons(item), [])

    def test_a_dry_run_fetches_nothing_and_adds_nothing(self) -> None:
        item = self.approved()
        self.use(policy(NO_EXE), dry_run=True)
        self.linked = None
        self.turn()
        self.search.assert_not_awaited()
        self.qbt.add_torrent_file.assert_not_awaited()
        self.assertEqual((item.status, item.retry_after), (ItemStatus.ERROR, None))
        self.assertIn(dryrun.NOT_FETCHED.capitalize(), item.error_message)

    def test_what_a_dry_run_decided_is_judged_once_it_is_live(self) -> None:
        self.use(policy(NO_EXE, when_data_missing="approve"), dry_run=True)
        item = self.approved(linked=None)
        self.assertEqual(item.signals["file_count"]["unavailable"], "dry_run")
        self.use(policy(NO_EXE, when_data_missing="approve"))
        self.linked = LOADED
        self.turn()
        self.assert_held(item, "exe")


class ByTitleTests(JudgedCase):
    def test_radarr_picks_its_own_release_and_the_item_says_its_files_were_not_checked(self) -> None:
        self.use(policy(NO_EXE), deliver={"movie": "radarr"})
        item = self.approved()
        [ref] = run(search_jobs._claim_approved_items(1))
        ref.tmdb_id = 603
        handed = mock.AsyncMock(return_value=delivery.Handed(remote_id=1))
        with mock.patch.dict(delivery._HAND_OVER, {"radarr": handed}):
            run(search_jobs._process_item(ref, None))
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.assertTrue(any("no-exe" in r and "not checked" in r for r in self.held_reasons(item)), item.reasons)


@unittest.skipUnless(_throwaway_postgres(), "no throwaway PostgreSQL offered (set MIGRATION_TEST_DSN)")
class JudgedFilesAgainstPostgresTests(unittest.TestCase):
    """The hold writes the files it judged, and only onto an item its approval still holds."""

    DATABASE = "judged_files_probe"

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
        self.qbt = SimpleNamespace(add_torrent_file=mock.AsyncMock(), add_torrent=mock.AsyncMock())
        for patcher in (
            *(mock.patch.object(module, "async_session", self.session)
              for module in (delivery, search_jobs, ingest, search_service)),
            mock.patch.object(settings, "_config", CONFIG.model_copy(update={"policy": policy(NO_EXE)})),
            mock.patch.object(search_service, "_trackers_initialized", True),
            mock.patch.object(search_service, "qbittorrent", self.qbt),
            mock.patch.object(ingest, "held_for_review", self.pushed),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _drop(self) -> None:
        self.admin.execute(f"DROP DATABASE IF EXISTS {self.DATABASE} WITH (FORCE)")

    def test_a_hold_lands_only_while_the_approval_stands(self) -> None:
        async def go(rejected: bool) -> MediaItem:
            now = datetime.now(timezone.utc)
            async with self.engine.begin() as conn:
                await conn.run_sync(MediaItem.metadata.create_all)
            async with self.session() as session:
                item = MediaItem(
                    telegram_message_id=int(rejected), telegram_chat_id=-100, raw_text="Some Film (2024) 1080p",
                    title="Some Film", year=2024, media_type=MediaType.MOVIE, status=ItemStatus.APPROVED,
                    source_key="inbox", external_links=[LINK], auto_decision=AutoDecision.AUTO_APPROVE,
                    auto_decided_at=now, reviewed_at=now, reasons=[],
                    signals={**gather.file_signals(["film.mkv"]), "_torrent_hash": torrent_info_hash(CLEAN), "year": 2024},
                )
                session.add(item)
                await session.commit()

            async def fetch(_links):
                if rejected:
                    async with self.session() as session:
                        (await session.get(MediaItem, item.id)).status = ItemStatus.REJECTED
                        await session.commit()
                return search_service.LinkedFetch(LOADED, LINK, CONFIG.providers[0], "1")

            with mock.patch.object(search_service, "fetch_linked_torrent", fetch):
                [ref] = await search_jobs._claim_approved_items(1)
                await search_jobs._process_item(ref, None)
            async with self.session() as session:
                return await session.get(MediaItem, item.id)

        held = asyncio.run(go(False))
        self.assertEqual((held.status, held.signals["file_extensions"], held.signals["year"]),
                         (ItemStatus.PENDING_REVIEW, ["exe", "mkv"], 2024))
        self.pushed.assert_awaited_once()
        gone = asyncio.run(go(True))
        self.assertEqual((gone.status, gone.signals["file_extensions"], gone.reasons), (ItemStatus.REJECTED, ["mkv"], []))
        self.pushed.assert_awaited_once()
        self.qbt.add_torrent_file.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
