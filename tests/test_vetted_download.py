"""What is downloaded is the title that was checked.

An item a person approves goes through the real approval, worker, search and
download-row code against an in-memory store; only Prowlarr, the tracker, the
download client and the reviewers' push are fakes.
"""

import asyncio
import pathlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from test_actions import Store, make_item

from vettarr import actions, delivery, events, ingest, pipeline, retry, review, search_jobs
from vettarr.checker import gather
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.checker.tmdb_client import TMDBResult
from vettarr.config import settings
from vettarr.config.schema import Config
from vettarr.models import ContentCheck, Download, ItemStatus, MediaType, TorrentSearch
from vettarr.searcher import search_service
from vettarr.searcher.prowlarr_client import ProwlarrClient, SearchResult, TorrentResult
from vettarr.searcher.qbittorrent_client import AddOutcome
from vettarr.web import cards

GIB = 1024 ** 3
MIB = 1024 ** 2
LINK = "https://tracker-a.example/details.php?id=1"
MAGNET = "magnet:?xt=urn:btih:" + "ab" * 20
CONFIG = Config.model_validate({
    "telegram": {"bot_token": "123456:fake", "reviewers": [1]},
    "sources": [{"key": "inbox", "kind": "bot", "chat": -100, "direct_adds": "anyone", "notify_on_review": True}],
    "integrations": {
        "qbittorrent": {"url": "http://qbittorrent:8080"},
        "prowlarr": {"url": "http://prowlarr", "api_key": "k"},
    },
    "providers": [{
        "key": "tracker-a", "base_url": "https://tracker-a.example",
        "links": [{
            "pattern": r"details\.php\?id=(?P<id>\d+)",
            "download_url": "{base}/download.php?id={id}",
            "examples": [{"url": LINK, "id": "1"}],
        }],
    }],
    "deliver": {"movie": "qbittorrent", "series": "qbittorrent"},
})


def run(coro):
    return asyncio.run(coro)


def torrent(name: str, size: int = 4 * GIB, utf8: str | None = None) -> bytes:
    raw, other = name.encode(), (utf8 or "").encode()
    second = b"10:name.utf-8%d:%b" % (len(other), other) if other else b""
    return b"d4:infod6:lengthi%de4:name%d:%b%b12:piece lengthi1e6:pieces0:ee" % (size, len(raw), raw, second)


def hit(title: str, size: int = 4 * GIB, n: int = 1) -> TorrentResult:
    return TorrentResult(
        guid=f"g-{title}", title=title, size=size, seeders=5, indexer="x", magnet_url=f"{MAGNET}{n}",
        download_url=f"http://indexer.invalid/{title}",
    )


class WorkerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store()
        self.search = mock.AsyncMock(return_value=SearchResult())
        self.linked = None
        self.qbt = SimpleNamespace(
            add_torrent=mock.AsyncMock(return_value=AddOutcome("h", True)),
            add_torrent_file=mock.AsyncMock(return_value=AddOutcome("h", True)),
        )
        self.pushed = mock.AsyncMock()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        async def fetch(links):
            [provider] = CONFIG.providers
            return search_service.LinkedFetch(self.linked, LINK, provider, "1") if self.linked and links else None

        for patcher in (
            *(mock.patch.object(module, "async_session", self.store.session)
              for module in (delivery, search_jobs, review, actions, ingest, search_service)),
            mock.patch.object(settings, "_config", CONFIG),
            mock.patch.object(search_service, "fetch_linked_torrent", fetch),
            mock.patch.object(search_service, "_trackers_initialized", True),
            mock.patch.object(search_service, "thank_after_download", mock.AsyncMock()),
            mock.patch.object(search_service, "qbittorrent", self.qbt),
            mock.patch.object(search_service, "prowlarr", SimpleNamespace(
                build_query=ProwlarrClient.build_query, search=self.search,
            )),
            mock.patch.object(ingest, "_review_pusher", self.pushed),
            mock.patch.object(ingest, "TORRENTS_DIR", pathlib.Path(tmp.name)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.drain()
        self.addCleanup(self.drain)
        # A search one test made is not the answer to another's.
        gather.forget_kept()
        self.addCleanup(gather.forget_kept)

    def drain(self) -> list[tuple[str, dict]]:
        out = []
        while events.pending():
            _at, kind, _item, payload = events._pending.get_nowait()
            out.append((kind, payload))
        return out

    def film(self, **fields):
        values = dict(
            media_type=MediaType.MOVIE, title="Some Film", year=2024, season=None,
            raw_text="Some Film (2024) 1080p", source_key="inbox", telegram_chat_id=-100, external_links=[],
        )
        return make_item(self.store, 1, **{**values, **fields})

    def show(self, **fields):
        return self.film(**{
            "media_type": MediaType.SERIES, "title": "Some Show", "season": "S02",
            "raw_text": "Some Show (2024) S02 1080p", **fields,
        })

    def approve(self, item) -> None:
        self.assertTrue(run(actions.approve(item.id)).ok)
        [ref] = run(search_jobs._claim_approved_items(1))
        run(search_jobs._process_item(ref, None))

    def held_reasons(self, item) -> list[str]:
        return [r["text"] for r in item.reasons or [] if r["kind"] == delivery.REASON_KIND]

    def assert_held(self, item, *said: str) -> None:
        """Nothing was added, and the item, an event and the reviewers all say why."""
        self.qbt.add_torrent.assert_not_awaited()
        self.qbt.add_torrent_file.assert_not_awaited()
        self.assertEqual(self.store.all(Download), [])
        self.assertEqual((item.status, item.error_message), (ItemStatus.PENDING_REVIEW, None))
        [reason] = self.held_reasons(item)
        for text in said:
            self.assertIn(text, reason)
        self.assertEqual([p["reasons"] for kind, p in self.drain() if kind == events.NEEDS_YOU], [[reason]])
        self.pushed.assert_awaited_once()

    def added(self) -> str:
        """The title of the one release that was added."""
        self.qbt.add_torrent.assert_awaited_once()
        return self.qbt.add_torrent.await_args.kwargs["expected_title"]


class LinkedTorrentTests(WorkerCase):
    def test_the_linked_torrent_of_the_title_is_added(self) -> None:
        self.linked = torrent("Some.Film.2024.1080p.WEB-DL-KITE")
        item = self.film(external_links=[LINK])
        self.approve(item)
        self.qbt.add_torrent_file.assert_awaited_once()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.pushed.assert_not_awaited()

    def test_a_linked_torrent_of_another_title_is_held(self) -> None:
        self.linked = torrent("Some.Other.Film.2019.1080p.WEB-DL")
        item = self.film(external_links=[LINK])
        self.approve(item)
        self.assert_held(item, "Some.Other.Film.2019.1080p.WEB-DL", "it is another title")
        self.search.assert_not_awaited()

    def test_approving_with_the_reason_in_sight_adds_it(self) -> None:
        """A person saw the name and said yes: no second question."""
        for body in (torrent("Some.Other.Film.2019.1080p"), b"d4:infod6:lengthi1eee"):
            with self.subTest(body=body):
                self.store.rows[Download].clear()
                self.qbt.add_torrent_file.reset_mock()
                self.linked = body
                item = self.film(external_links=[LINK])
                self.approve(item)
                self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
                self.approve(item)
                self.qbt.add_torrent_file.assert_awaited_once()
                self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_a_link_that_changed_since_is_asked_about_again(self) -> None:
        self.linked = torrent("Some.Other.Film.2019.1080p")
        item = self.film(external_links=[LINK])
        self.approve(item)
        self.linked = torrent("A.Third.Film.2001.1080p")
        self.approve(item)
        self.qbt.add_torrent_file.assert_not_awaited()
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        [reason] = self.held_reasons(item)
        self.assertIn("A.Third.Film", reason)

    def test_a_changed_torrent_is_asked_about_though_it_reads_the_same(self) -> None:
        """A name cut to fit, or the same name on other files, is not what the person approved."""
        long = "Some.Other.Film.2019." + "1080p." * 25
        for first, then in (
            (torrent(long + "one"), torrent(long + "two")),
            (torrent("Some.Other.Film.2019"), torrent("Some.Other.Film.2019", 5 * GIB)),
        ):
            with self.subTest(size=len(first)):
                item = self.film(external_links=[LINK])
                self.linked = first
                self.approve(item)
                self.linked = then
                self.approve(item)
                self.qbt.add_torrent_file.assert_not_awaited()
                self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
                self.approve(item)
                self.qbt.add_torrent_file.assert_awaited_once()
                self.qbt.add_torrent_file.reset_mock()

    def test_every_name_a_torrent_carries_has_to_fit(self) -> None:
        right, wrong = "Some.Film.2024.1080p", "Some.Other.Film.2019.1080p"
        for plain, utf8 in ((right, wrong), (wrong, right)):
            with self.subTest(plain=plain):
                self.setUp()
                self.linked = torrent(plain, utf8=utf8)
                item = self.film(external_links=[LINK])
                self.approve(item)
                self.assert_held(item, wrong, "it is another title")

    def test_a_linked_torrent_too_small_to_be_the_film_is_held(self) -> None:
        name = b"20:Some.Film.2024.1080p"
        files = b"5:filesl%se" % b"".join(b"d6:lengthi%de4:pathl1:%dee" % (MIB, n) for n in range(2))
        tree = b"9:file treed5:a.mkvd0:d6:lengthi%deeee" % (2 * MIB)
        for info in (b"6:lengthi%de4:name%b" % (2 * MIB, name), b"%b4:name%b" % (files, name), b"%b4:name%b" % (tree, name)):
            with self.subTest(info=info):
                self.setUp()
                self.linked = b"d4:infod%bee" % info
                item = self.film(external_links=[LINK])
                self.approve(item)
                self.assert_held(item, "Some.Film.2024.1080p", "it is only 2 MB")

    def test_the_torrent_a_person_approved_is_never_swapped_for_a_search(self) -> None:
        self.linked = body = torrent("Some.Other.Film.2019.1080p")
        item = self.film(external_links=[LINK])
        self.approve(item)
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        self.linked = None
        for _ in range(2):
            self.approve(item)
            self.search.assert_not_awaited()
            self.assertEqual(self.store.all(Download), [])
            self.assertEqual(item.status, ItemStatus.ERROR)
            self.assertIn("could not be fetched", item.error_message)
            # The reviewers are told, with the words of its page, where approving it again is a button.
            self.assertIn(events.DELIVERY_FAILED, [kind for kind, _payload in self.drain()])
            card = cards.Card(item)
            self.assertIn("could not be fetched", card.failed)
            self.assertEqual((card.can_approve, card.approve_label), (True, "Retry"))
        # The tracker is back: the approval still stands for that torrent.
        self.linked = body
        self.approve(item)
        self.qbt.add_torrent_file.assert_awaited_once()

    def test_the_approved_torrent_is_asked_for_again_when_its_tracker_was_down(self) -> None:
        for outage, certificate, status, said in (
            (120.0, None, ItemStatus.APPROVED, None),
            (None, "self-signed certificate", ItemStatus.ERROR, "certificate of"),
        ):
            with self.subTest(outage=outage):
                self.linked = torrent("Some.Other.Film.2019.1080p")
                item = self.film(external_links=[LINK])
                self.approve(item)
                self.linked = None
                tracker = SimpleNamespace(
                    name=CONFIG.providers[0].key, outage=lambda o=outage: o,
                    session=SimpleNamespace(certificate=certificate),
                )
                with mock.patch.object(search_service, "_trackers", [tracker]), mock.patch.object(retry, "_down", {}):
                    self.approve(item)
                self.search.assert_not_awaited()
                self.assertEqual(item.status, status)
                if said:
                    self.assertIn(said, item.error_message)
                    continue
                self.assertGreater(item.retry_after, retry.now())
                # The next try asks the link once more, and still no search.
                item.retry_after = None
                self.linked = torrent("Some.Other.Film.2019.1080p")
                [ref] = run(search_jobs._claim_approved_items(1))
                run(search_jobs._process_item(ref, None))
                self.search.assert_not_awaited()
                self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_a_link_nobody_was_asked_about_still_falls_back_to_the_search(self) -> None:
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p")])
        self.approve(self.film(external_links=[LINK]))
        self.assertEqual(self.added(), "Some.Film.2024.1080p")

    def test_a_torrent_with_no_name_to_read_is_held(self) -> None:
        self.linked = b"d4:infod6:lengthi1eee"
        item = self.film(external_links=[LINK])
        self.approve(item)
        self.assert_held(item, "its name could not be read")

    def test_a_person_who_was_told_it_was_not_read_is_not_asked_again(self) -> None:
        from vettarr.checker.policy import unread_reason

        self.linked = b"d4:infod6:lengthi1eee"
        item = self.film(external_links=[LINK], reasons=[unread_reason("it is over 20 MB").to_json()])
        self.approve(item)
        self.qbt.add_torrent_file.assert_awaited_once()

    def test_what_was_not_read_and_now_names_another_title_is_asked_about(self) -> None:
        """The person approved a torrent nobody could read, not this one."""
        from vettarr.checker.policy import unread_reason

        self.linked = torrent("Some.Other.Film.2019.1080p")
        item = self.film(external_links=[LINK], reasons=[unread_reason("it is over 20 MB").to_json()])
        self.approve(item)
        self.assert_held(item, "Some.Other.Film.2019.1080p", "it is another title")

    def test_an_episode_is_added_when_the_post_is_that_episode(self) -> None:
        self.linked = torrent("Some.Show.S02E05.1080p")
        item = self.show(raw_text="Some Show S02E05 1080p", external_links=[LINK])
        self.approve(item)
        self.qbt.add_torrent_file.assert_awaited_once()

    def test_an_episode_is_not_the_season_a_post_named(self) -> None:
        self.linked = torrent("Some.Show.S02E05.1080p")
        item = self.show(external_links=[LINK])
        self.approve(item)
        self.assert_held(item, "it is one episode (S02E05), not the season")

    def test_the_sender_s_own_torrent_is_not_compared(self) -> None:
        item = self.film(raw_text=f"Some Film (2024) {MAGNET}&dn=Whatever.2001", sender_id=1)
        self.approve(item)
        self.qbt.add_torrent.assert_awaited_once()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_a_release_a_person_picks_is_not_compared(self) -> None:
        self.search.return_value = SearchResult(results=[hit("Some.Other.Film.2019.1080p")])
        item = self.film()
        self.approve(item)
        [stored] = self.store.all(TorrentSearch)
        self.assertTrue(run(actions.grab(item.id, stored.id, 0)).ok)
        self.assertEqual(self.added(), "Some.Other.Film.2019.1080p")


class SearchChoiceTests(WorkerCase):
    def test_the_first_release_that_fits_is_taken(self) -> None:
        self.search.return_value = SearchResult(results=[
            hit("Some.Film.2.2024.1080p"), hit("Some.Film.1999.1080p"),
            hit("Some.Film.2024.1080p-A"), hit("Some.Film.2024.1080p-B"),
        ])
        item = self.film()
        self.approve(item)
        self.assertEqual(self.added(), "Some.Film.2024.1080p-A")
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        [stored] = self.store.all(TorrentSearch)
        self.assertEqual(len(stored.prowlarr_results), 4)
        # "Grab the best" picks the first stored one: the same release the row calls best.
        self.assertEqual(stored.best_match_title, "Some.Film.2024.1080p-A")
        self.assertEqual(stored.prowlarr_results[0]["title"], "Some.Film.2024.1080p-A")

    def test_a_season_is_not_filled_with_an_episode(self) -> None:
        self.search.return_value = SearchResult(results=[hit("Some.Show.S02E01.1080p"), hit("Some.Show.S02.1080p")])
        self.approve(self.show())
        self.assertEqual(self.added(), "Some.Show.S02.1080p")

    def test_a_fake_is_never_taken_unattended(self) -> None:
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p", 2 * MIB)])
        item = self.film()
        self.approve(item)
        self.assert_held(item, "Some.Film.2024.1080p", "only 2 MB")

    def test_the_rules_search_by_no_match_they_doubt_as_the_worker_does(self) -> None:
        """An id lends the search another title's releases, and the rule read the seeders of one of those."""
        from vettarr.checker.tmdb_client import TMDBResult

        item, asked = self.film(), []

        async def searched(what, _cfg=None):
            asked.append((what.tmdb_id, what.imdb_id, what.tmdb_title, what.tmdb_original_title))
            return SearchResult(results=[hit("Some.Film.2024.1080p")])

        for title, given in ("Another Work", (None,) * 4), ("Some Film", (7, "tt0000007", "Some Film", "Some Film")):
            match = TMDBResult(tmdb_id=7, imdb_id="tt0000007", title=title, original_title=title, year=2024)
            gather.forget_kept()
            with self.subTest(title=title), mock.patch.object(search_service, "search_for", searched):
                out = run(gather._search_signals(None, item, match, {"seeders"}, CONFIG, stored_search=False))
                self.assertEqual((asked.pop(), out), (given, {"seeders": 5}))

    def test_a_search_that_fails_after_a_rejection_is_told_to_nobody(self) -> None:
        item = self.film()

        async def rejected_meanwhile(*_a, **_k):
            item.status, item.error_message = ItemStatus.REJECTED, None
            return SearchResult(error=search_service.NO_SEARCH)

        with mock.patch.object(search_service, "search_for", rejected_meanwhile):
            self.approve(item)
        self.assertEqual((item.status, item.error_message), (ItemStatus.REJECTED, None))
        self.assertFalse({kind for kind, _ in self.drain()} & {events.DELIVERY_FAILED, events.NEEDS_YOU})

    def test_nothing_that_fits_goes_to_a_person_with_every_release(self) -> None:
        names = [f"Some.Other.Film.{n}.2019.1080p" for n in range(1, 13)]
        self.search.return_value = SearchResult(results=[hit(n) for n in names])
        item = self.film()
        self.approve(item)
        self.assert_held(item, "12 releases", names[0], "it is another title")
        [stored] = self.store.all(TorrentSearch)
        self.assertEqual([r["title"] for r in stored.prowlarr_results], names)
        # So there is no best one to grab, and the list is still there to pick from.
        self.assertEqual(
            (stored.best_match_guid, stored.best_match_title, stored.best_match_size,
             stored.best_match_seeders, stored.best_match_url), (None,) * 5)
        self.assertTrue(run(actions.grab(item.id, stored.id, 2)).ok)
        self.assertEqual(self.added(), names[2])

    def test_a_person_s_search_that_finds_only_other_titles_stores_no_best_one(self) -> None:
        self.search.return_value = SearchResult(results=[hit("Some.Other.Film.2019.1080p")])
        item = self.film()
        self.assertTrue(run(actions.search(item.id)).ok)
        [stored] = self.store.all(TorrentSearch)
        self.assertEqual(len(stored.prowlarr_results), 1)
        self.assertEqual((stored.best_match_guid, stored.best_match_title, stored.best_match_url), (None,) * 3)

    def test_the_best_release_of_an_older_search_is_checked_again(self) -> None:
        """Searches were stored with their first release as the best one, whatever its title."""
        for name, size, expected in (
            ("Some.Other.Film.2019.1080p", 4 * GIB, False), ("Some.Film.2024.1080p", 2 * MIB, False),
            ("Some.Film.2024.1080p", 4 * GIB, True),
        ):
            with self.subTest(name=name, size=size):
                self.setUp()
                item = self.film()
                stored = self.store.put(TorrentSearch(
                    media_item_id=item.id, result_count=1, best_match_title=name, best_match_size=size,
                    prowlarr_results=[{"title": name, "size": size, "magnet_url": f"{MAGNET}1"}],
                ))
                self.assertEqual(cards.Card(item, search=cards.search_summary(stored)).best is not None, expected)
                result = run(actions.grab_best(item.id))
                if expected:
                    self.assertTrue(result.ok)
                    self.assertEqual(self.added(), name)
                else:
                    self.assertIsNone(result)
                    self.qbt.add_torrent.assert_not_awaited()

    def test_a_prowlarr_that_failed_does_not_hide_what_a_tracker_answered(self) -> None:
        wrong = SimpleNamespace(
            name="Some.Other.Film.2019.1080p", size_bytes=4 * GIB, seeders=1, leechers=0, torrent_id="1",
            detail_url="d", download_url="u")
        client = SimpleNamespace(search_with_status=mock.Mock(return_value=([wrong], None)))
        config = CONFIG.model_copy(update={
            "providers": [CONFIG.providers[0].model_copy(update={"search": "nexusphp"})]})
        self.search.return_value = SearchResult(error="Prowlarr did not answer")
        item = search_service.SearchItem("Some Film", 2024, None, MediaType.MOVIE)
        with mock.patch.object(search_service, "_with_session", mock.AsyncMock(return_value=client)):
            result = run(search_service.search_for(item, config))
        self.assertEqual(([r.title for r in result.results], result.error), ([wrong.name], None))

    def test_a_list_where_nothing_fits_still_ends_with_what_is_too_small(self) -> None:
        small, large = hit("Some.Other.Film.2019.720p", 2 * MIB), hit("Some.Other.Film.2019.1080p")
        item = search_service.SearchItem("Some Film", 2024, None, MediaType.MOVIE, tmdb_title="The Invented Lighthouse")
        self.search.side_effect = [SearchResult(results=[small]), SearchResult(results=[large])]
        self.assertEqual(run(search_service.search_for(item, CONFIG)).results, [large, small])

        found = [SimpleNamespace(
            name=r.title, size_bytes=r.size, seeders=1, leechers=0, torrent_id=r.title, detail_url="d", download_url=r.title,
        ) for r in (small, large)]
        client = SimpleNamespace(search_with_status=mock.Mock(return_value=(found, None)))
        config = CONFIG.model_copy(update={
            "providers": [CONFIG.providers[0].model_copy(update={"search": "nexusphp"})]})
        self.search.side_effect = [SearchResult(), SearchResult()]
        with mock.patch.object(search_service, "_with_session", mock.AsyncMock(return_value=client)):
            result = run(search_service.search_for(item, config))
        self.assertEqual([r.title for r in result.results], [large.title, small.title])

    def test_a_release_that_does_not_fit_does_not_end_the_search(self) -> None:
        """TMDB's title, then each provider, are asked once each as when nothing was found."""
        wrong, right = hit("Some.Other.Film.2019.1080p"), hit("The.Invented.Lighthouse.2024.1080p")
        item = search_service.SearchItem("Some Film", 2024, None, MediaType.MOVIE, tmdb_title="The Invented Lighthouse")
        self.search.side_effect = [SearchResult(results=[wrong]), SearchResult(results=[right])]
        self.assertEqual(run(search_service.search_for(item, CONFIG)).results, [right])

        config = CONFIG.model_copy(update={"providers": [
            CONFIG.providers[0].model_copy(update={"key": key, "search": "nexusphp"}) for key in ("a", "b", "c")]})

        def tracker(*names):
            return SimpleNamespace(search_with_status=mock.Mock(return_value=([SimpleNamespace(
                name=n, size_bytes=4 * GIB, seeders=1, leechers=0, torrent_id=n, detail_url=n, download_url=n) for n in names], None)))

        for last, expected in (
            ("Some.Film.2024.720p", ["Some.Film.2024.720p"]),
            ("Third.Film.2001", ["Some.Other.Film.2019.1080p", "Second.Film.2001", "Third.Film.2001"]),
        ):
            with self.subTest(last=last):
                clients = {"a": tracker("Second.Film.2001"), "b": tracker(last), "c": tracker()}
                self.search.reset_mock(side_effect=True)
                self.search.side_effect = [SearchResult(results=[wrong]), SearchResult(results=[wrong])]
                with mock.patch.object(search_service, "_with_session", mock.AsyncMock(side_effect=lambda p: clients[p.key])):
                    result = run(search_service.search_for(item, config))
                self.assertEqual(([r.title for r in result.results], result.error), (expected, None))
                self.assertEqual(self.search.await_count, 2)
                self.assertEqual([c.search_with_status.call_count for c in clients.values()],
                                 [1, 1, 0 if len(expected) == 1 else 1])

    def test_approving_again_searches_again_and_says_only_the_last_answer(self) -> None:
        item = self.film(reasons=[{"kind": "rule", "rule": "r", "text": "a rule"}])
        for name in ("Some.Other.Film.2019", "Some.Third.Film.2019"):
            self.search.return_value = SearchResult(results=[hit(name)])
            self.approve(item)
            [reason] = self.held_reasons(item)
            self.assertIn(name, reason)
        self.assertEqual(item.reasons[0]["text"], "a rule")
        self.qbt.add_torrent.assert_not_awaited()

    def test_an_empty_search_is_still_no_match(self) -> None:
        item = self.film()
        self.approve(item)
        self.assertEqual(item.status, ItemStatus.NO_MATCH)
        self.pushed.assert_not_awaited()

    def test_a_rejection_during_the_search_stands(self) -> None:
        item = self.film()

        async def rejected_meanwhile(*_args):
            item.status = ItemStatus.REJECTED
            return SearchResult(results=[hit("Some.Other.Film.2019")])

        self.search.side_effect = rejected_meanwhile
        self.approve(item)
        self.assertEqual(item.status, ItemStatus.REJECTED)
        self.assertNotIn(events.NEEDS_YOU, [kind for kind, _ in self.drain()])
        self.pushed.assert_not_awaited()

    def test_the_policy_reads_the_seeders_of_the_release_that_would_download(self) -> None:
        wrong, right = hit("Some.Other.Film.2019"), hit("Some.Film.2024.1080p")
        wrong.seeders, right.seeders = 900, 1
        self.search.return_value = SearchResult(results=[wrong, right])
        found = run(gather._search_signals(self.store.session(), self.film(), None, {"seeders"}, CONFIG))
        self.assertEqual(found, {"seeders": 1})

    def test_the_policy_never_judges_a_title_on_another_one_s_numbers(self) -> None:
        needed = {"seeders", "size_gb"}
        self.search.return_value = SearchResult(results=[hit("Some.Other.Film.2019")])
        for stored in (
            None,
            TorrentSearch(id=1, media_item_id=1, result_count=1, searched_at=retry.now(), prowlarr_results=[{"title": "Some.Other.Film.2019"}]),
            # As an earlier version stored it.
            TorrentSearch(id=1, media_item_id=1, result_count=1, prowlarr_results=[{"title": "Some.Other.Film.2019"}],
                          best_match_title="Some.Other.Film.2019", best_match_size=GIB, best_match_seeders=9, searched_at=retry.now()),
        ):
            with self.subTest(stored=stored and stored.best_match_title):
                gather._kept.clear()
                with mock.patch.object(gather, "_latest_search", mock.AsyncMock(return_value=stored)):
                    found = run(gather._search_signals(self.store.session(), self.film(), None, needed, CONFIG))
                self.assertEqual(found, dict.fromkeys(needed, {"missing": "no release the search found is this title"}))

    def seeders(self, item, *, name="Some.Film.2024.1080p", size=4 * GIB, age=timedelta(minutes=5)) -> object:
        """What a rule reads as the seeders of an item that has this search with 500 of them stored."""
        self.store.rows[TorrentSearch].clear()
        self.store.put(TorrentSearch(
            media_item_id=item.id, result_count=1, searched_at=retry.now() - age, prowlarr_results=[{"title": name}],
            best_match_title=name, best_match_size=size, best_match_seeders=500,
        ))
        gather.forget_kept()
        return run(gather._search_signals(self.store.session(), item, None, {"seeders"}, CONFIG))["seeders"]

    def test_a_stored_search_answers_for_the_release_it_found(self) -> None:
        self.assertEqual(self.seeders(self.film()), 500)
        self.search.assert_not_awaited()

    def test_a_stored_search_says_nothing_about_the_torrent_a_post_brings(self) -> None:
        for name, item in (
            ("linked", self.film(external_links=[LINK])),
            ("a magnet", self.film(raw_text=f"Some Film (2024) {MAGNET}", sender_id=1)),
        ):
            with self.subTest(name):
                self.assertIn("own torrent", self.seeders(item)["missing"])

    def test_a_stored_release_the_worker_would_refuse_answers_nothing(self) -> None:
        for name, size in (("Some.Film.2024.1080p", 1024), ("Some.Other.Film.2019", 4 * GIB)):
            with self.subTest(name=name, size=size):
                self.assertIn("missing", self.seeders(self.film(), name=name, size=size))

    def test_a_stored_release_of_a_doubted_match_answers_nothing(self) -> None:
        """The worker leaves a match the policy doubts out of its search, so its title is not the item's."""
        wrong = TMDBResult(tmdb_id=603, title="The Wrong Film", original_title="The Wrong Film", year=1999)
        item = self.film()
        self.seeders(item, name="The.Wrong.Film.1080p")
        self.assertIs(gather.identity(wrong, item)["ok"], False)
        found = run(gather._search_signals(self.store.session(), item, wrong, {"seeders"}, CONFIG))
        self.assertIn("missing", found["seeders"])

    def test_an_old_search_is_made_again(self) -> None:
        """As long as the policy keeps one of its own, and no longer."""
        found = hit("Some.Film.2024.1080p")
        found.seeders = 1
        self.search.return_value = SearchResult(results=[found])
        self.assertEqual(self.seeders(self.film(), age=timedelta(seconds=gather.SEARCH_SECONDS - 60)), 500)
        self.assertEqual(self.seeders(self.film(), age=timedelta(seconds=gather.SEARCH_SECONDS + 60)), 1)
        self.assertEqual(self.seeders(self.film(), age=timedelta(days=900)), 1)

    def test_the_size_a_post_states_is_the_one_a_rule_reads(self) -> None:
        self.search.return_value = SearchResult(results=[hit("Some.Film.2024.1080p", 9 * GIB)])
        for known, expected in ((True, {"seeders": 5}), (False, {"seeders": 5, "size_gb": 9.0})):
            with self.subTest(known=known):
                gather._kept.clear()
                found = run(gather.costly_signals(
                    self.store.session(), self.film(), CONFIG, {"seeders", "size_gb"}, tmdb=None,
                    now=datetime.now(timezone.utc), size_known=known))
                self.assertEqual(found, expected)

    def test_whoever_searches_says_that_the_post_is_one_episode(self) -> None:
        for name, act in (
            ("a person's search", lambda item: run(actions.search(item.id))),
            ("the policy", lambda item: run(gather._search_signals(self.store.session(), item, None, {"seeders"}, CONFIG))),
        ):
            with self.subTest(by=name):
                gather._kept.clear()
                item = self.show(raw_text="Some Show S02E05 1080p")
                search_for = mock.AsyncMock(return_value=SearchResult())
                with mock.patch.object(search_service, "search_for", search_for):
                    act(item)
                self.assertEqual(search_for.await_args.args[0].episode, "S02E05")


class ProwlarrTests(unittest.TestCase):
    def found(self, media_type, *releases) -> list[str]:
        client = ProwlarrClient()
        data = [{"title": t, "size": s, "seeders": 5} for t, s in releases]
        response = SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)
        with mock.patch.object(client._client, "get", mock.AsyncMock(return_value=response)), \
                mock.patch.object(settings, "_config", CONFIG):
            return [r.title for r in run(client.search("q", media_type)).results]

    def test_an_implausibly_small_release_comes_last(self) -> None:
        releases = (("fake", 2 * MIB), ("remux REMUX", 30 * GIB), ("large", 8 * GIB), ("small", 2 * GIB))
        self.assertEqual(self.found(MediaType.MOVIE, *releases), ["small", "large", "remux REMUX", "fake"])
        # A book is small.
        self.assertEqual(self.found(MediaType.EBOOK, *releases)[0], "fake")

    def test_several_seasons_stay_out_of_the_query(self) -> None:
        for season, query in (
            ("S02", "Some Show 2024 S02"), ("S02E05", "Some Show 2024 S02E05"), (None, "Some Show 2024"),
            ("S01-S03 S05", "Some Show 2024"), ("S01-S03", "Some Show 2024"), ("S01 S03", "Some Show 2024"),
        ):
            with self.subTest(season=season):
                self.assertEqual(ProwlarrClient.build_query("Some Show", 2024, season), query)


class DoubtedMatchTests(WorkerCase):
    def doubted(self, ok: bool | None = False, **fields):
        item = self.film(signals={} if ok is None else {"_identity": {"ok": ok, "text": "t"}}, **fields)
        self.store.put(ContentCheck(
            id=1, media_item_id=1, tmdb_id=603, imdb_id="tt0133093",
            tmdb_title="The Wrong Film", tmdb_original_title="Le mauvais film",
        ))
        return item

    def searched_with(self, act) -> tuple:
        search_for = mock.AsyncMock(return_value=SearchResult())
        with mock.patch.object(search_service, "search_for", search_for):
            act()
        asked = search_for.await_args.args[0]
        return asked.tmdb_title, asked.tmdb_original_title, asked.tmdb_id, asked.imdb_id

    def test_a_doubted_match_is_not_searched_for(self) -> None:
        trusted = ("The Wrong Film", "Le mauvais film", 603, "tt0133093")
        for ok, expected in ((False, (None,) * 4), (True, trusted), (None, trusted)):
            for name, act in (
                ("worker", lambda item: self.approve(item)),
                ("a person's search", lambda item: run(actions.search(item.id))),
            ):
                with self.subTest(ok=ok, by=name):
                    item = self.doubted(ok)
                    self.assertEqual(self.searched_with(lambda i=item, a=act: a(i)), expected)

    def test_approving_a_doubted_match_never_fetches_the_doubted_title(self) -> None:
        self.search.side_effect = lambda query, _type: SearchResult(
            results=[hit("The.Wrong.Film.2024.1080p")] if "Wrong" in query else [])
        item = self.doubted()
        self.approve(item)
        self.assertEqual(item.status, ItemStatus.NO_MATCH)
        self.qbt.add_torrent.assert_not_awaited()

    def test_radarr_still_gets_the_id_a_person_approved(self) -> None:
        self.doubted()
        self.assertTrue(run(actions.approve(1)).ok)
        [ref] = run(search_jobs._claim_approved_items(1))
        self.assertEqual(ref.tmdb_id, 603)


class OriginalTitleTests(WorkerCase):
    def test_the_check_keeps_the_original_title_and_the_worker_reads_it(self) -> None:
        item = self.film(title="El faro inventado")
        found = TMDBResult(tmdb_id=1, title="The Invented Lighthouse", original_title="Der erfundene Turm", year=2024)
        with mock.patch.object(pipeline.tmdb_client, "search", mock.AsyncMock(return_value=found)), \
                mock.patch.object(pipeline, "fetch_parents_guide", mock.AsyncMock(return_value=ParentsGuide())):
            async def check():
                async with self.store.session() as session:
                    await pipeline._run_content_check(session, item)
            run(check())
        [stored] = self.store.all(ContentCheck)
        self.assertEqual(stored.tmdb_original_title, "Der erfundene Turm")
        self.search.return_value = SearchResult(results=[hit("Der.erfundene.Turm.2024.1080p")])
        self.approve(item)
        self.assertEqual(self.added(), "Der.erfundene.Turm.2024.1080p")


if __name__ == "__main__":
    unittest.main()
