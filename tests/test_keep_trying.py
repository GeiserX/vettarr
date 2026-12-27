"""An approved title keeps trying, a bounded number of times, and never downloads twice.

The worker, the scheduler and a person's actions are driven against fake
servers that can refuse, go silent, or do the work and lose the answer. The
wait before the next try is on the item (``retry_count``, ``retry_after``), so
nothing here lives in the process.
"""

import asyncio
import itertools
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import test_abreq_source as abreq_tests
import test_seerr_source as seerr_tests
from test_actions import Store, make_item
from test_delivery import (
    SERIES_TMDB_ID,
    TMDB_ID,
    DeliveryCase,
    config,
    drain,
    run,
)
from test_wiring import _throwaway_postgres

import delivery_fakes as fakes
import httpx

from vettarr import actions, delivery, events, notify, retry, scheduler, search_jobs
from vettarr.bot import handlers
from vettarr.config import settings
from vettarr.models import (
    OP_MANUAL_DOWNLOAD,
    ContentCheck,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    MediaType,
    TorrentSearch,
)
from vettarr.searcher import search_service
from vettarr.searcher.prowlarr_client import ProwlarrClient, TorrentResult
from vettarr.searcher.qbittorrent_client import QBittorrentClient
from vettarr.web import cards

HASH = "0123456789abcdef0123456789abcdef01234567"
#: A post number of its own for each stored item.
_POSTS = itertools.count(1000)
OTHER_HASH = "89abcdef0123456789abcdef0123456789abcdef"


def now() -> datetime:
    return datetime.now(timezone.utc)


def wait_of(item: MediaItem) -> float:
    """Seconds until the item is tried again."""
    return (item.retry_after - now()).total_seconds()


def due(item: MediaItem) -> None:
    """The wait is over, and so is the moment its service is known to be down."""
    retry._down.clear()
    item.retry_after = now() - timedelta(seconds=1)


def kinds() -> list[str]:
    return [kind for kind, _id, _payload in drain()]


class KeepTryingCase(DeliveryCase):
    """A ``DeliveryCase`` whose items go through the worker's own claim."""

    def approved(self, **fields) -> MediaItem:
        retry._down.clear()
        item, _ref = self.claimed(
            **{"status": ItemStatus.APPROVED, "error_message": None, "reviewed_at": now(), **fields},
        )
        return item

    def turn(self) -> int:
        """One turn of the search worker. How many items it took."""
        refs = run(search_jobs._claim_approved_items(3))
        for ref in refs:
            self.work(ref)
        return len(refs)

    def assert_waits(self, item: MediaItem, seconds: float, tries: int = 1) -> None:
        self.assertEqual((item.status, item.retry_count), (ItemStatus.APPROVED, tries), item.error_message)
        self.assertAlmostEqual(wait_of(item), seconds, delta=5)

    def assert_settled(self, item: MediaItem, status: ItemStatus) -> None:
        self.assertEqual(item.status, status, item.error_message)
        self.assertEqual((item.retry_count, item.retry_after), (None, None))


# ---------------------------------------------------------------------------
# Radarr and Sonarr
# ---------------------------------------------------------------------------


class RadarrOutageTests(KeepTryingCase):
    MOVIES = "/api/v3/movie"

    def test_a_timeout_keeps_the_item_approved_and_the_next_try_delivers_it(self) -> None:
        item = self.approved()
        self.radarr.down = httpx.ReadTimeout
        self.assertEqual(self.turn(), 1)
        self.assert_waits(item, 30)
        self.assertIn("Radarr did not answer in time", item.error_message)
        # Nobody is called for a wait that may end by itself.
        self.assertEqual(kinds(), [])
        # The claim leaves it alone until the wait is over, restart or not.
        self.radarr.down = None
        self.assertEqual(self.turn(), 0)
        due(item)
        self.assertEqual(self.turn(), 1)
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertIsNone(item.error_message)

    def test_the_wait_doubles_and_the_eighth_try_tells_a_person(self) -> None:
        item = self.approved()
        self.radarr.down = httpx.ConnectError
        waits = []
        for _ in range(7):
            self.turn()
            self.assertEqual(item.status, ItemStatus.APPROVED)
            waits.append(round(wait_of(item) / 10) * 10)
            due(item)
        self.assertEqual(waits, [30, 60, 120, 240, 480, 960, 1800])
        self.assertEqual(kinds(), [])
        self.turn()
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertIn("could not be reached", item.error_message)
        said = drain()
        self.assertEqual([kind for kind, _id, _p in said], [events.DELIVERY_FAILED, events.NEEDS_YOU])
        self.assertIn("could not be reached", said[0][2]["reason"])
        self.assertEqual(said[1][2]["reasons"], [item.error_message])
        # Approving it again starts the count again.
        self.assertTrue(run(actions.approve(item.id)).ok)
        self.turn()
        self.assert_waits(item, 30)

    def test_a_busy_server_is_asked_again_and_its_own_wait_is_kept_when_longer(self) -> None:
        for answer, seconds in (
            (httpx.Response(503, json={"message": "Starting"}), 30),
            (httpx.Response(429, headers={"Retry-After": "3600"}), 3600),
            (httpx.Response(429, headers={"Retry-After": "5"}), 30),
        ):
            with self.subTest(answer=answer):
                item = self.approved()
                self.radarr.instead[("GET", self.MOVIES)] = [answer]
                self.turn()
                self.assert_waits(item, seconds)

    def test_an_answer_that_will_not_change_is_not_asked_twice(self) -> None:
        for answer in (httpx.Response(403), httpx.Response(404)):
            with self.subTest(status=answer.status_code):
                item = self.approved()
                self.radarr.instead[("GET", self.MOVIES)] = [answer]
                self.turn()
                self.assert_settled(item, ItemStatus.ERROR)
                self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_a_setting_that_is_missing_is_not_asked_twice(self) -> None:
        self.cfg.integrations.radarr.root_folder = None
        item = self.approved()
        self.turn()
        self.assert_settled(item, ItemStatus.ERROR)

    def test_a_lost_answer_to_the_add_finds_the_movie_and_knows_it_as_its_own(self) -> None:
        item = self.approved()
        self.radarr.lost.add(("POST", self.MOVIES))
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        dl = self.download()
        self.assertEqual((dl.remote_id, dl.created_torrent, dl.status), ("11", True, DownloadStatus.DOWNLOADING))
        self.assertEqual(len(self.radarr.sent("POST", self.MOVIES)), 1)
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertIs(self.radarr.movies[11]["monitored"], False)

    def lose_the_add_and_the_look(self) -> MediaItem:
        """Radarr adds the movie, its answer is lost, and it does not answer the look after it."""
        item = self.approved()
        self.radarr.lost.add(("POST", self.MOVIES))
        with mock.patch.object(
            self.clients["radarr"], "find",
            mock.AsyncMock(side_effect=[None, delivery.DeliveryError("Radarr did not answer in time", unanswered=True)]),
        ):
            self.turn()
        self.assert_waits(item, 30)
        return item

    def test_a_movie_found_at_the_next_try_is_still_this_item_s(self) -> None:
        item = self.lose_the_add_and_the_look()
        due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertIs(self.download().created_torrent, True)
        self.assertEqual(len(self.radarr.sent("POST", self.MOVIES)), 1)

    def test_rejecting_while_it_waits_takes_the_movie_back(self) -> None:
        item = self.lose_the_add_and_the_look()
        result = run(actions.reject(item.id, self.posts))
        self.assertTrue(result.ok)
        self.assertIn("no longer monitors", result.message)
        self.assertIs(self.radarr.movies[11]["monitored"], False)
        self.assert_settled(item, ItemStatus.REJECTED)

    def somebody_adds_it_after_the_lost_try(self) -> MediaItem:
        """The add never got there, and a person added the movie in Radarr an hour later."""
        item = self.approved()
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.ReadTimeout]
        self.turn()
        self.assert_waits(item, 30)
        self.radarr.hold(has_file=False)["added"] = (
            datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return item

    def test_a_movie_somebody_added_since_is_not_this_item_s(self) -> None:
        item = self.somebody_adds_it_after_the_lost_try()
        due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertIs(self.download().created_torrent, False)
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertIs(self.radarr.movies[11]["monitored"], True)

    def test_one_somebody_adds_during_the_next_try_is_not_this_item_s(self) -> None:
        """Nothing was there when the next try looked, so the lost add made nothing: what the arr then refuses is theirs."""
        cases = (
            (self.radarr, self.MOVIES, self.approved, lambda: self.radarr.hold(has_file=False)),
            (self.sonarr, SonarrOutageTests.SERIES, lambda: SonarrOutageTests.approved_series(self),
             lambda: self.sonarr.hold(monitored_seasons=(2,))),
        )
        for server, adds, approve, hold in cases:
            with self.subTest(adds=adds):
                self.store.rows[Download].clear()
                item = approve()
                server.instead[("POST", adds)] = [httpx.ReadTimeout]
                self.turn()
                self.assert_waits(item, 30)
                hold()["added"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                server.hide_first_find = True
                due(item)
                self.turn()
                self.assert_settled(item, ItemStatus.DOWNLOADING)
                self.assertIs(self.download().created_torrent, False)

    def test_rejecting_while_it_waits_leaves_somebody_else_s_movie_and_says_so(self) -> None:
        item = self.somebody_adds_it_after_the_lost_try()
        self.assertIn("may be somebody else's", run(actions.reject(item.id, self.posts)).message)
        self.assertIs(self.radarr.movies[11]["monitored"], True)

    def test_a_movie_turned_on_whose_search_was_not_answered_is_searched_at_the_next_try(self) -> None:
        self.radarr.hold(has_file=False, monitored=False)
        self.radarr.instead[("POST", "/api/v3/command")] = [httpx.ReadTimeout]
        item = self.approved()
        self.turn()
        self.assert_waits(item, 30)
        due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertEqual(len(self.radarr.sent("POST", "/api/v3/command")), 2)
        self.assertIs(self.download().created_torrent, True)

    def test_an_add_radarr_refused_leaves_nothing_to_take_back(self) -> None:
        item = self.approved()
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.Response(403)]
        self.turn()
        self.assert_settled(item, ItemStatus.ERROR)
        self.radarr.hold(has_file=False)
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertIs(self.radarr.movies[11]["monitored"], True)


class SonarrOutageTests(KeepTryingCase):
    SERIES = "/api/v3/series"

    def approved_series(self) -> MediaItem:
        return self.approved(
            media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02",
        )

    def test_a_lost_answer_to_the_add_records_the_seasons_it_turned_on(self) -> None:
        item = self.approved_series()
        self.sonarr.lost.add(("POST", self.SERIES))
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        dl = self.download()
        self.assertEqual((dl.created_torrent, dl.remote_changes), (True, {"tvdbId": fakes.TVDB_ID, "series": True, "seasons": [2]}))
        self.assertEqual(len(self.sonarr.sent("POST", self.SERIES)), 1)

    def test_a_season_sonarr_lists_since_the_lost_add_does_not_shrink_the_record(self) -> None:
        for refused in (False, True):
            with self.subTest(refused=refused):
                self.setUp()
                item = self.approved_series()
                item.season, item.raw_text = None, "Some Show 1080p WEB-DL"
                self.sonarr.lost.add(("POST", self.SERIES))
                silence = delivery.DeliveryError("Sonarr did not answer in time", unanswered=True)
                with mock.patch.object(self.clients["sonarr"], "find", mock.AsyncMock(side_effect=[None, silence])):
                    self.turn()
                self.assert_waits(item, 30)
                series = self.sonarr.series[21]
                series["seasons"].append({"seasonNumber": 4, "monitored": False})
                if refused:
                    self.sonarr.instead[("PUT", f"{self.SERIES}/21")] = [httpx.ConnectError]
                    due(item)
                    self.turn()
                due(item)
                self.turn()
                self.assert_settled(item, ItemStatus.DOWNLOADING)
                self.assertTrue(series["seasons"][4]["monitored"])
                self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
                self.assertFalse(series["monitored"])
                self.assertEqual([s["seasonNumber"] for s in series["seasons"] if s["monitored"]], [])

    def test_the_date_of_a_series_never_proves_ownership(self) -> None:
        for hours in (0, 1):
            with self.subTest(hours=hours):
                self.setUp()
                item = self.approved_series()
                self.sonarr.instead[("POST", self.SERIES)] = [httpx.ReadTimeout]
                self.turn()
                self.assert_waits(item, 30)
                self.sonarr.hold(monitored_seasons=(2,))["added"] = (
                    datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
                due(item)
                self.turn()
                dl = self.download()
                self.assertEqual((dl.created_torrent, dl.remote_changes), (False, None))

    def test_seasons_turned_on_before_the_silence_stay_this_item_s(self) -> None:
        self.sonarr.hold(monitored_seasons=(1,))
        self.sonarr.instead[("POST", "/api/v3/command")] = [httpx.ReadTimeout]
        item = self.approved_series()
        self.turn()
        self.assert_waits(item, 30)
        due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertEqual(self.download().remote_changes, {"tvdbId": fakes.TVDB_ID, "series": False, "seasons": [2]})
        self.assertEqual(len(self.sonarr.sent("POST", "/api/v3/command")), 2)

    def test_a_search_sonarr_refuses_leaves_the_seasons_on_record(self) -> None:
        self.sonarr.hold(monitored_seasons=(1,))
        self.sonarr.instead[("POST", "/api/v3/command")] = [httpx.Response(403)]
        item = self.approved_series()
        self.turn()
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertEqual([s["seasonNumber"] for s in self.sonarr.series[21]["seasons"] if s["monitored"]], [1])

    def test_tmdb_not_answering_is_asked_again(self) -> None:
        item = self.approved_series()
        tmdb = SimpleNamespace(tvdb_id=mock.AsyncMock(side_effect=httpx.ConnectError("down")))
        with mock.patch.object(delivery, "_tvdb_id", _REAL_TVDB_ID), mock.patch.object(delivery, "_tmdb", tmdb):
            self.turn()
        self.assert_waits(item, 30)


_REAL_TVDB_ID = delivery._tvdb_id


# ---------------------------------------------------------------------------
# The download client, Prowlarr and the trackers
# ---------------------------------------------------------------------------


class FakeProwlarr(fakes.FakeServer):
    def __init__(self) -> None:
        super().__init__()
        self.releases: list[dict] = []

    def offer(self, info_hash: str, title: str = "Some.Film.1999.1080p") -> None:
        self.releases = [{
            "guid": info_hash, "title": title, "size": 4_000_000_000, "seeders": 5, "indexer": "tracker-a",
            "magnetUrl": f"magnet:?xt=urn:btih:{info_hash}&dn=Some.Film",
        }]

    def route(self, method, path, params, body, request) -> httpx.Response:
        return httpx.Response(200, json=self.releases)


class DownloadClientCase(KeepTryingCase):
    """The real search and the real clients, against a fake Prowlarr and a fake qBittorrent."""

    DELIVER = {"movie": "qbittorrent"}
    SEARCH = "/api/v1/search"
    ADD = "/api/v2/torrents/add"

    def setUp(self) -> None:
        real_search = search_service.search_and_download
        super().setUp()
        self.cfg = config(self.DELIVER)
        self.cfg = self.cfg.model_validate({
            **self.cfg.model_dump(),
            "integrations": {
                "qbittorrent": {"url": "http://qbittorrent:8080", "username": "admin", "password": "p"},
                "prowlarr": {"url": "http://prowlarr:9696", "api_key": fakes.API_KEY},
            },
        })
        self.prowlarr, self.client = FakeProwlarr(), fakes.FakeQbittorrent()
        self.prowlarr.offer(HASH)
        prowlarr, qbt = ProwlarrClient(), QBittorrentClient()
        prowlarr._client, qbt._client = self.prowlarr.http(), self.client.http()
        prowlarr.__dict__.update(_base="http://prowlarr:9696", _key=fakes.API_KEY)
        qbt.__dict__.update(_base="http://qbittorrent:8080", _user="admin", _pass="p")
        # One client across event loops: every run() here is its own.
        qbt._auth_lock = _Unlocked()
        for patcher in (
            mock.patch.object(settings, "_config", self.cfg),
            mock.patch.object(search_service, "async_session", self.store.session),
            mock.patch.object(search_service, "prowlarr", prowlarr),
            mock.patch.object(search_service, "_trackers", []),
            mock.patch("vettarr.searcher.qbittorrent_client._ADD_LOCK", _Unlocked()),
            mock.patch.object(search_jobs, "search_and_download", real_search),
            *(mock.patch.object(module, "qbittorrent", qbt) for module in (search_jobs, search_service)),
            mock.patch.object(scheduler, "qbt", qbt),
            # What the post waits for has its own tests, and real seconds.
            mock.patch.object(search_jobs, "_download_confirmed", mock.AsyncMock(side_effect=lambda item_id: next(
                d.qbittorrent_hash for d in self.store.all(Download) if d.media_item_id == item_id
            ))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def searches(self) -> int:
        return len(self.prowlarr.sent("GET", self.SEARCH))


class _Unlocked:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class NoSecondDownloadTests(DownloadClientCase):
    def test_a_lost_answer_to_the_add_finds_the_torrent_and_owns_it(self) -> None:
        item = self.approved()
        self.client.lost.add(("POST", self.ADD))
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        dl = self.download()
        self.assertEqual((dl.qbittorrent_hash, dl.created_torrent), (HASH, True))
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertEqual(self.client.torrents, {})

    def test_a_torrent_the_client_held_before_is_not_this_item_s(self) -> None:
        self.client.hold(HASH)
        item = self.approved()
        self.client.lost.add(("POST", self.ADD))
        self.turn()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.assertIs(self.download().created_torrent, False)

    def lose_the_add_and_go_down(self) -> MediaItem:
        """The torrent arrives, its answer is lost, and the client is silent after it."""
        item = self.approved()
        real = self.client.route

        def route(method, path, *rest):
            answer = real(method, path, *rest)
            if path == self.ADD:
                self.client.down = httpx.ConnectError
                raise httpx.ReadTimeout("the answer was lost")
            return answer

        with mock.patch.object(self.client, "route", route):
            self.turn()
        self.client.down = None
        self.assert_waits(item, 30)
        return item

    def test_the_next_try_attaches_to_the_torrent_instead_of_choosing_again(self) -> None:
        item = self.lose_the_add_and_go_down()
        dl = self.download()
        self.assertEqual((dl.status, dl.qbittorrent_hash, dl.created_torrent), (DownloadStatus.PENDING, HASH, True))
        # Prowlarr would now answer with another release.
        self.prowlarr.offer(OTHER_HASH)
        due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertEqual(list(self.client.torrents), [HASH])
        self.assertEqual((self.searches(), len(self.client.adds())), (1, 1))
        dl = self.download()
        self.assertEqual((dl.status, dl.qbittorrent_hash, dl.created_torrent), (DownloadStatus.DOWNLOADING, HASH, True))
        self.assertEqual(dl.torrent_search_id, self.store.all(TorrentSearch)[0].id)

    def test_a_torrent_that_never_arrived_is_searched_for_again(self) -> None:
        item = self.approved()
        self.client.instead[("POST", self.ADD)] = [httpx.ReadTimeout]
        self.turn()
        self.assert_waits(item, 30)
        self.prowlarr.offer(OTHER_HASH)
        due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertEqual(list(self.client.torrents), [OTHER_HASH])
        self.assertEqual(self.download().qbittorrent_hash, OTHER_HASH)

    def test_a_client_that_cannot_say_is_not_added_to_again(self) -> None:
        item = self.lose_the_add_and_go_down()
        self.client.down = httpx.ReadTimeout
        due(item)
        self.turn()
        self.assert_waits(item, 60, tries=2)
        self.assertEqual((self.searches(), len(self.client.adds())), (1, 1))

    def test_a_stop_between_the_add_and_its_record_attaches_after_the_start(self) -> None:
        item = self.approved()
        with (
            mock.patch.object(search_service, "record_download", mock.AsyncMock(side_effect=asyncio.CancelledError)),
            self.assertRaises(asyncio.CancelledError),
        ):
            self.turn()
        self.assertEqual(item.status, ItemStatus.SEARCHING)
        run(search_jobs._recover_interrupted_jobs())
        self.prowlarr.offer(OTHER_HASH)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertEqual((list(self.client.torrents), self.download().created_torrent), ([HASH], True))

    def test_rejecting_while_it_waits_removes_the_torrent(self) -> None:
        item = self.lose_the_add_and_go_down()
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertEqual(self.client.torrents, {})
        self.assertEqual(self.download().status, DownloadStatus.CANCELLED)

    def test_a_link_with_no_hash_is_never_sent_twice_after_a_lost_answer(self) -> None:
        self.prowlarr.releases[0] |= {"magnetUrl": None, "downloadUrl": "http://prowlarr:9696/dl/1"}
        item = self.approved()
        self.client.instead[("POST", self.ADD)] = [httpx.ReadTimeout]
        with mock.patch.object(QBittorrentClient, "_fetch_torrent_file", mock.AsyncMock(return_value=None)):
            self.turn()
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertIn("Look in qBittorrent", item.error_message)
        self.assertEqual(len(self.client.adds()), 1)


class DownloadClientOutageTests(DownloadClientCase):
    def test_a_silent_or_failing_client_is_tried_again(self) -> None:
        for answer in (httpx.ConnectError, httpx.Response(503)):
            with self.subTest(answer=answer):
                item = self.approved()
                self.client.instead[("GET", "/api/v2/torrents/info")] = [answer]
                self.turn()
                self.assert_waits(item, 30)
                self.assertIn("qBittorrent", item.error_message)
                due(item)
                self.turn()
                self.assert_settled(item, ItemStatus.DOWNLOADING)
                self.client.torrents.clear()
                self.store.rows[Download].clear()

    def test_a_refused_login_is_not(self) -> None:
        self.client.password_ok = False
        item = self.approved()
        self.turn()
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertIn("login failed", item.error_message)
        self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_a_torrent_the_client_refuses_is_an_event_with_its_reason(self) -> None:
        item = self.approved()
        self.client.instead[("POST", self.ADD)] = [httpx.Response(415)]
        self.turn()
        self.assert_settled(item, ItemStatus.ERROR)
        said = drain()
        self.assertEqual([kind for kind, _id, _p in said], [events.DELIVERY_FAILED, events.NEEDS_YOU])
        self.assertEqual(said[0][2]["reason"], search_service.CLIENT_REFUSED)

    def test_prowlarr_s_failures_are_told_apart(self) -> None:
        for answer, seconds in (
            (httpx.ReadTimeout, 30), (httpx.Response(502), 30),
            (httpx.Response(429, headers={"Retry-After": "900"}), 900),
        ):
            with self.subTest(answer=answer):
                item = self.approved()
                self.prowlarr.instead[("GET", self.SEARCH)] = [answer]
                self.turn()
                self.assert_waits(item, seconds)
                self.assertIn("Prowlarr", item.error_message)
        self.assertEqual(kinds(), [])
        for status in (401, 403, 404):
            with self.subTest(status=status):
                item = self.approved()
                self.prowlarr.instead[("GET", self.SEARCH)] = [httpx.Response(status)]
                self.turn()
                self.assert_settled(item, ItemStatus.ERROR)
                self.assertIn(str(status), item.error_message)
                self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_a_tracker_that_is_down_is_tried_again_and_one_that_refuses_is_not(self) -> None:
        release = TorrentResult(
            provider="tracker-a", provider_id="1", title="Some Film", download_url="http://tracker-a.example/1",
        )
        provider = SimpleNamespace(
            key="tracker-a", auth=SimpleNamespace(from_="login"), thank=SimpleNamespace(enabled=False),
        )
        for outage, status in ((120.0, ItemStatus.APPROVED), (None, ItemStatus.ERROR)):
            tracker = SimpleNamespace(fetch_torrent=mock.Mock(return_value=None), outage=lambda o=outage: o)
            with (
                self.subTest(outage=outage),
                mock.patch.object(search_service, "_origin", lambda _r: (provider, "1")),
                mock.patch.object(search_service, "_with_session", mock.AsyncMock(return_value=tracker)),
                mock.patch.object(search_service, "search_for", mock.AsyncMock(
                    return_value=search_service.SearchResult(results=[release], query="q"),
                )),
            ):
                item = self.approved()
                self.turn()
                self.assertEqual(item.status, status)
                if outage:
                    self.assert_waits(item, 120)


class TrackerOutageTests(unittest.TestCase):
    """What the tracker's client remembers of its last request."""

    def client(self, answer):
        import requests

        from vettarr.searcher.unit3d_client import Unit3dClient

        client = Unit3dClient("https://tracker-a.example", "", name="tracker-a")

        def send(_session, request, **_kwargs):
            if isinstance(answer, Exception):
                raise answer
            resp = requests.Response()
            resp.status_code, resp.request, resp.url, resp._content = answer, request, request.url, b""
            resp.headers["Retry-After"] = "90"
            return resp

        with mock.patch.object(requests.Session, "send", send):
            try:
                client.session.get("https://tracker-a.example/x")
            except requests.RequestException:
                pass
        return client

    def test_silence_a_limit_and_a_server_error_are_outages(self) -> None:
        import requests

        self.assertEqual(self.client(requests.ConnectionError()).outage(), 0.0)
        self.assertEqual(self.client(requests.Timeout()).outage(), 0.0)
        self.assertEqual(self.client(requests.exceptions.ChunkedEncodingError()).outage(), 0.0)
        for status in (429, 503):
            limited = self.client(status)
            self.assertAlmostEqual(limited.outage(), 90.0, delta=2)
            # What is left of it, not the whole of it again.
            limited.session.outage -= 60
            self.assertAlmostEqual(limited.outage(), 30.0, delta=2)
            limited.session.outage -= 60
            self.assertEqual(limited.outage(), 0.0)

    def test_a_shorter_outage_does_not_end_a_longer_wait(self) -> None:
        with mock.patch.object(retry, "_down", {}):
            retry.note_down("service", 1800)
            retry.note_down("service")
            self.assertGreater(retry.down_for("service"), 1700)

    def test_an_answer_is_none(self) -> None:
        for status in (200, 401, 403, 404):
            self.assertIsNone(self.client(status).outage())


# ---------------------------------------------------------------------------
# No release: once a day
# ---------------------------------------------------------------------------


class NoReleaseTests(DownloadClientCase):
    def test_an_approved_item_with_no_release_is_searched_for_every_day(self) -> None:
        self.prowlarr.releases = []
        item = self.approved()
        self.turn()
        self.assertEqual(item.status, ItemStatus.NO_MATCH)
        self.assertAlmostEqual(wait_of(item), 86_400, delta=5)
        # The policy's own word on it: no person has to do anything.
        self.assertEqual(kinds(), [events.DELIVERY_FAILED])
        run(scheduler._ask_for_releases())
        self.assertEqual(item.status, ItemStatus.NO_MATCH)
        due(item)
        run(scheduler._ask_for_releases())
        self.assertEqual(item.status, ItemStatus.APPROVED)
        self.prowlarr.offer(HASH)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)

    def test_the_thirtieth_ask_is_the_last(self) -> None:
        self.prowlarr.releases = []
        item = self.approved()
        asks = 0
        for _ in range(40):
            asks += self.turn()
            if item.retry_after is None:
                break
            due(item)
            run(scheduler._ask_for_releases())
        self.assertEqual((asks, item.status), (30, ItemStatus.NO_MATCH))
        told = [(kind, payload) for _at, kind, _item, payload in events._drain(100)]
        self.assertEqual([kind for kind, _payload in told], [events.DELIVERY_FAILED] * 2)
        # The reviewers get a message for the last one only.
        self.assertEqual([events._failed_for_good(*event) for event in told], [False, True])
        self.assertEqual([cards.delivery_line(*event) for event in told], [
            "No release was found; it is asked for again in a day (try 1 of 30)",
            "No release was found; after 30 tries it is not asked for again by itself. Approve the item to ask again",
        ])

    def test_a_person_s_search_leaves_the_daily_asking_alone(self) -> None:
        self.prowlarr.releases = []
        item = self.approved()
        self.turn()
        count, after, said = item.retry_count, item.retry_after, item.error_message
        self.assertIn("asked for again in a day", said)
        run(actions.search(item.id))
        self.assertEqual((item.status, item.retry_count, item.retry_after), (ItemStatus.NO_MATCH, count, after))
        self.assertEqual(item.error_message, said)

    def test_a_day_that_is_being_waited_out_is_not_counted_again(self) -> None:
        self.prowlarr.releases = []
        item = self.approved()
        self.turn()
        count, after = item.retry_count, item.retry_after
        run(delivery.no_release(item.id))
        self.assertEqual((item.retry_count, item.retry_after), (count, after))

    def test_no_service_can_ask_for_more_than_a_day(self) -> None:
        item = self.approved()
        self.prowlarr.instead[("GET", self.SEARCH)] = [httpx.Response(429, headers={"Retry-After": "99999999"})]
        self.turn()
        self.assert_waits(item, 86_400)

    def test_a_retry_in_progress_is_told_to_nobody(self) -> None:
        self.prowlarr.instead[("GET", self.SEARCH)] = [httpx.ReadTimeout] * 3
        item = self.approved()
        for _ in range(3):
            self.turn()
            self.assertEqual(item.status, ItemStatus.APPROVED)
            due(item)
        self.assertFalse([e for e in events._drain(100) if events._failed_for_good(e[1], e[3])])

    def test_an_outage_on_the_second_day_keeps_the_count_of_days(self) -> None:
        self.prowlarr.releases = []
        item = self.approved()
        self.turn()
        due(item)
        run(scheduler._ask_for_releases())
        self.prowlarr.instead[("GET", self.SEARCH)] = [httpx.ReadTimeout]
        self.turn()
        self.assertEqual(item.status, ItemStatus.APPROVED)
        self.assertAlmostEqual(wait_of(item), 30, delta=5)
        due(item)
        self.turn()
        self.assertEqual(item.status, ItemStatus.NO_MATCH)
        self.assertEqual(item.retry_count // 100, 2)

    def test_an_item_nobody_approved_is_never_asked_for(self) -> None:
        for fields in ({"retry_after": now() - timedelta(hours=1)}, {"reviewed_at": now()}):
            with self.subTest(fields=list(fields)):
                item = self.approved(**{"reviewed_at": None, **fields, "status": ItemStatus.NO_MATCH})
                run(scheduler._ask_for_releases())
                self.assertEqual(item.status, ItemStatus.NO_MATCH)

    def test_the_hourly_job_is_registered(self) -> None:
        sched = scheduler.Scheduler()
        sched._scheduler = mock.MagicMock()
        sched.start()
        added = [call.kwargs.get("id") for call in sched._scheduler.add_job.call_args_list]
        self.assertIn("ask_for_releases", added)


class NoReleaseForABookTests(abreq_tests.SourceCase):
    def grabs(self) -> int:
        return len([c for c in self.abr.writes() if c.path.endswith("/auto-download")])

    def nothing_found(self) -> MediaItem:
        item = self.taken()
        drain()
        self.work()
        self.assertEqual(item.status, ItemStatus.NO_MATCH)
        return item

    def next_day(self, item: MediaItem) -> None:
        due(item)
        run(scheduler._ask_for_releases())
        self.assertEqual(item.status, ItemStatus.APPROVED)

    def test_the_book_is_asked_for_again_a_day_later(self) -> None:
        item = self.nothing_found()
        self.assertIn("found no release", item.error_message)
        self.assertAlmostEqual(wait_of(item), 86_400, delta=5)
        self.assertEqual(kinds(), [events.DELIVERY_FAILED])
        self.next_day(item)
        self.abr.releases.add(abreq_tests.BOOK)
        self.work()
        self.assertEqual((item.status, self.grabs()), (ItemStatus.DOWNLOADING, 2))
        self.assertIsNone(item.retry_count)

    def test_a_book_that_arrived_meanwhile_is_not_asked_for_again(self) -> None:
        item = self.nothing_found()
        self.next_day(item)
        self.abr.books[abreq_tests.BOOK]["downloaded"] = True
        self.work()
        self.assertEqual((item.status, self.grabs()), (ItemStatus.DOWNLOADING, 1))


# ---------------------------------------------------------------------------
# A request Seerr could not hand on
# ---------------------------------------------------------------------------


class FailedRequestCase(seerr_tests.SourceCase):
    def retries(self) -> list[fakes.Call]:
        return [c for c in self.seerr.writes() if c.path.endswith("/retry")]

    def failed(self) -> tuple[int, MediaItem]:
        """An approved request that Seerr then failed to hand on."""
        request_id = self.ask()
        item = self.taken(request_id)
        self.work()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.seerr.set_request(request_id, fakes.REQUEST_FAILED)
        drain()
        return request_id, item


class FailedSeerrRequestTests(FailedRequestCase):
    def test_it_is_asked_again_at_once_as_the_admin(self) -> None:
        request_id, item = self.failed()
        self.check_downloads()
        [retry] = self.retries()
        self.assertEqual(retry.path, f"/api/v1/request/{request_id}/retry")
        self.assertNotIn("x-api-user", retry.headers)
        self.assertEqual((item.status, self.status(request_id)), (ItemStatus.DOWNLOADING, fakes.REQUEST_APPROVED))
        self.assertEqual(kinds(), [])

    def test_three_tries_a_last_wait_and_then_a_person(self) -> None:
        self.seerr.keeps_failing = True
        _request_id, item = self.failed()
        waits = []
        for tries in (1, 2, 3):
            self.check_downloads()
            self.assertEqual(len(self.retries()), tries)
            waits.append(round(wait_of(item) / 60))
            # Not before the wait is over.
            self.check_downloads()
            self.assertEqual(len(self.retries()), tries)
            due(item)
        self.assertEqual(waits, [60, 360, 15])
        self.assertEqual((item.status, kinds()), (ItemStatus.DOWNLOADING, []))
        self.check_downloads()
        self.assertEqual((item.status, len(self.retries())), (ItemStatus.ERROR, 3))
        self.assertIn("could not hand the request on", item.error_message)
        self.assertEqual((item.retry_count, item.retry_after), (None, None))
        self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_a_silent_seerr_burns_no_try(self) -> None:
        request_id, item = self.failed()
        self.seerr.instead[("POST", f"/api/v1/request/{request_id}/retry")] = [httpx.ReadTimeout, httpx.Response(502)]
        self.check_downloads()
        self.check_downloads()
        self.assertEqual((item.status, item.retry_count), (ItemStatus.DOWNLOADING, None))
        self.check_downloads()
        self.assertEqual((item.retry_count, self.status(request_id)), (1, fakes.REQUEST_APPROVED))

    def test_a_seerr_whose_writes_fail_for_an_hour_still_reaches_a_person(self) -> None:
        request_id, item = self.failed()
        self.seerr.instead[("POST", f"/api/v1/request/{request_id}/retry")] = [httpx.ReadTimeout] * 12
        for _ in range(12):
            self.check_downloads()
        self.assertEqual(item.status, ItemStatus.ERROR)

    def test_a_request_somebody_retried_there_meanwhile_is_waited_on(self) -> None:
        request_id, item = self.failed()
        self.seerr.instead[("POST", f"/api/v1/request/{request_id}/retry")] = [httpx.Response(409)]
        self.check_downloads()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_approving_it_again_asks_seerr_again(self) -> None:
        request_id, item = self.failed()
        self.seerr.keeps_failing = True
        for _ in range(4):
            self.check_downloads()
            if item.retry_after:
                due(item)
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.seerr.keeps_failing = False
        before = len(self.retries())
        self.assertTrue(run(actions.approve(item.id)).ok)
        self.work()
        self.assertEqual(len(self.retries()), before + 1)
        self.assertEqual((item.status, self.status(request_id)), (ItemStatus.DOWNLOADING, fakes.REQUEST_APPROVED))
        self.assertTrue(any("asked again" in reason for reason in self.reasons(item)), self.reasons(item))
        # The next one waits its hour out.
        self.assertEqual(item.retry_count, 1)
        self.assertAlmostEqual(wait_of(item), 3600, delta=5)


class FailedSeerrDeliveryTests(KeepTryingCase):
    DELIVER = {"movie": "seerr"}

    def test_a_request_this_app_made_is_asked_again_too(self) -> None:
        item = self.approved()
        self.turn()
        self.seerr.set_request(31, fakes.REQUEST_FAILED)
        self.poll()
        self.assertEqual((item.status, self.seerr.requests[31]["status"]), (ItemStatus.DOWNLOADING, fakes.REQUEST_APPROVED))

    def test_approving_again_asks_the_failed_request_again_and_makes_no_other(self) -> None:
        self.seerr.add_request("movie", TMDB_ID, user=2, status=fakes.REQUEST_FAILED)
        item = self.approved()
        self.turn()
        self.assertEqual((item.status, self.download().remote_id), (ItemStatus.DOWNLOADING, "31"), item.error_message)
        self.assertEqual(item.retry_count, 1)
        self.assertAlmostEqual(wait_of(item), 3600, delta=5)
        self.assertEqual(list(self.seerr.requests), [31])
        self.assertEqual(self.seerr.requests[31]["status"], fakes.REQUEST_APPROVED)


# ---------------------------------------------------------------------------
# What a person is offered and told
# ---------------------------------------------------------------------------


class RequestsAreNotSearchedForTests(DownloadClientCase):
    def test_a_manual_search_is_refused_and_changes_nothing(self) -> None:
        for key, said in (("seerr:requests:31", "Seerr"), ("abreq:audiobooks:B0ABCDEF12", "AudioBookRequest")):
            with self.subTest(key=key):
                item = self.approved(status=ItemStatus.NO_MATCH, origin_key=key)
                result = run(actions.search(item.id))
                self.assertEqual(result.status, actions.Status.FAILED)
                self.assertIn(said, result.message)
                self.assertEqual((item.status, self.searches()), (ItemStatus.NO_MATCH, 0))


class RescanTests(unittest.TestCase):
    def test_rescan_leaves_requests_out_and_says_so(self) -> None:
        store = Store()
        make_item(store, 1, status=ItemStatus.NO_MATCH, origin_key="seerr:requests:31")
        make_item(store, 2, status=ItemStatus.NO_MATCH)
        message = SimpleNamespace(reply_text=mock.AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=handlers.settings.telegram_owner_id), message=message,
        )
        search = mock.AsyncMock(return_value=actions.SearchOutcome(2, actions.Status.OK, "No releases found."))
        with (
            mock.patch.object(handlers, "async_session", store.session),
            mock.patch.object(actions, "search", search),
        ):
            run(handlers.cmd_rescan(update, None))
        self.assertEqual([call.args[0] for call in search.await_args_list], [2])
        self.assertIn("Left out 1", message.reply_text.await_args_list[0].args[0])


class ToldTests(KeepTryingCase):
    def test_the_notification_carries_the_one_reason(self) -> None:
        body = notify._body({"kind": "delivery_failed", "payload": {
            "title": "Some Film", "target": "radarr", "reason": "Radarr did not answer in time",
        }})
        self.assertEqual(body, "Some Film - radarr - Radarr did not answer in time")

    def test_a_picked_release_a_restart_interrupted_is_told(self) -> None:
        item, _ref = self.claimed(error_message=OP_MANUAL_DOWNLOAD)
        run(search_jobs._recover_interrupted_jobs())
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_an_unexpected_failure_says_what_was_not_reached_and_what_to_press(self) -> None:
        item, ref = self.claimed()
        request = httpx.Request("GET", self.cfg.integrations.qbittorrent.url + "/api/v2/app/version")
        self.add_direct.side_effect = httpx.ConnectError("refused", request=request)
        self.cfg.deliver["movie"] = "qbittorrent"
        self.work(ref)
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertIn("qBittorrent could not be reached", item.error_message)
        self.assertIn("Approve", item.error_message)
        self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])


# ---------------------------------------------------------------------------
# Rejecting what is already downloading there
# ---------------------------------------------------------------------------


class CancelTheQueueTests(KeepTryingCase):
    CANCEL = {"removeFromClient": "true", "blocklist": "false", "skipRedownload": "true"}

    def deletes(self, server) -> list[fakes.Call]:
        return server.sent("DELETE")

    def test_radarr_s_running_download_is_cancelled(self) -> None:
        item = self.approved()
        self.turn()
        self.radarr.enqueue(501, movieId=11)
        self.radarr.enqueue(502, movieId=99)
        result = run(actions.reject(item.id, self.posts))
        [delete] = self.deletes(self.radarr)
        self.assertEqual((delete.path, delete.params), ("/api/v3/queue/501", self.CANCEL))
        self.assertEqual(list(self.radarr.queue), [502])
        self.assertIn("cancelled", result.message)

    def test_a_movie_that_was_there_before_keeps_its_download(self) -> None:
        self.radarr.hold(has_file=False)
        self.radarr.enqueue(501, movieId=11)
        item = self.approved()
        self.turn()
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertEqual(self.radarr.writes(), [])

    def test_a_cancel_that_fails_is_said_and_is_an_event(self) -> None:
        item = self.approved()
        self.turn()
        self.radarr.enqueue(501, movieId=11)
        self.radarr.instead[("DELETE", "/api/v3/queue/501")] = [httpx.Response(500)]
        drain()
        result = run(actions.reject(item.id, self.posts))
        self.assertTrue(result.remote_failed)
        self.assertIn("no longer monitors", result.message)
        self.assertIn("could not be cancelled", result.message)
        self.assertEqual(kinds(), [events.DELIVERY_FAILED])

    def test_sonarr_cancels_only_the_seasons_this_item_turned_on(self) -> None:
        self.sonarr.hold(monitored_seasons=(1,))
        item = self.approved(
            media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02",
        )
        self.turn()
        self.sonarr.enqueue(1, seriesId=21, seasonNumber=1)
        # One pack of the season: a row an episode, gone with the first delete.
        self.sonarr.enqueue(2, seriesId=21, seasonNumber=2, downloadId="PACK")
        self.sonarr.enqueue(3, seriesId=21, seasonNumber=2, downloadId="PACK")
        # A pack that also brings a season somebody else asked for.
        self.sonarr.enqueue(4, seriesId=21, seasonNumber=1, downloadId="BOTH")
        self.sonarr.enqueue(5, seriesId=21, seasonNumber=2, downloadId="BOTH")
        # One Sonarr could not place.
        self.sonarr.enqueue(6, seriesId=21, seasonNumber=None)
        result = run(actions.reject(item.id, self.posts))
        self.assertFalse(result.remote_failed, result.message)
        self.assertEqual(sorted(self.sonarr.queue), [1, 4, 5, 6])


# ---------------------------------------------------------------------------
# A torrent that disappears or breaks
# ---------------------------------------------------------------------------


class LostTorrentTests(DownloadClientCase):
    INFO = ("GET", "/api/v2/torrents/info")

    def downloading(self) -> MediaItem:
        item = self.approved()
        self.turn()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        drain()
        return item

    def test_three_empty_answers_in_a_row_tell_a_person(self) -> None:
        item = self.downloading()
        self.client.torrents.clear()
        self.poll()
        self.poll()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.poll()
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertIn("qBittorrent", item.error_message)
        self.assertEqual(self.download().status, DownloadStatus.ERROR)
        self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_an_error_is_not_an_empty_answer(self) -> None:
        item = self.downloading()
        self.client.torrents.clear()
        self.poll()
        self.poll()
        self.client.instead[self.INFO] = [httpx.Response(503)]
        self.poll()
        self.poll()
        self.poll()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.poll()
        self.assertEqual(item.status, ItemStatus.ERROR)

    def test_a_torrent_that_comes_back_starts_the_count_again(self) -> None:
        item = self.downloading()
        torrents = dict(self.client.torrents)
        for held in ({}, {}, torrents, {}, {}):
            self.client.torrents = dict(held)
            self.poll()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)

    def test_a_broken_torrent_tells_a_person_at_once(self) -> None:
        for state in ("error", "missingFiles"):
            with self.subTest(state=state):
                item = self.downloading()
                self.client.torrents[HASH]["state"] = state
                self.poll()
                self.assert_settled(item, ItemStatus.ERROR)
                self.assertIn(state, item.error_message)
                self.assertEqual(kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])
                self.client.torrents.clear()
                self.store.rows[Download].clear()

    def test_files_moved_after_the_end_are_a_finished_download(self) -> None:
        item = self.downloading()
        self.client.torrents[HASH] |= {"state": "missingFiles", "progress": 1.0}
        self.poll()
        self.assertEqual(item.status, ItemStatus.COMPLETED)


# ---------------------------------------------------------------------------
# The claim and the daily job, on a real database
# ---------------------------------------------------------------------------


@unittest.skipUnless(_throwaway_postgres(), "set MIGRATION_TEST_DSN to run this against a throwaway PostgreSQL")
class RetryAgainstPostgresTests(unittest.TestCase):
    DATABASE = "keep_trying_probe"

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
        for module in (delivery, search_jobs, search_service):
            patcher = mock.patch.object(module, "async_session", self.session)
            patcher.start()
            self.addCleanup(patcher.stop)
        drain()
        self.addCleanup(drain)

    def _drop(self) -> None:
        self.admin.execute(f"DROP DATABASE IF EXISTS {self.DATABASE} WITH (FORCE)")

    async def put(self, **fields) -> int:
        async with self.engine.begin() as conn:
            await conn.run_sync(MediaItem.metadata.create_all)
        async with self.session() as session:
            item = MediaItem(**{
                "telegram_message_id": next(_POSTS), "telegram_chat_id": -1, "raw_text": "Some Film", "title": "Some Film",
                "media_type": MediaType.MOVIE, "status": ItemStatus.APPROVED, "reviewed_at": now(), **fields,
            })
            item.content_check = ContentCheck(tmdb_id=TMDB_ID)
            session.add(item)
            await session.commit()
            return item.id

    async def get(self, item_id: int) -> MediaItem:
        async with self.session() as session:
            return await session.get(MediaItem, item_id)

    def test_the_claim_takes_what_is_due_and_leaves_what_waits(self) -> None:
        async def go():
            never = await self.put()
            over = await self.put(retry_count=2, retry_after=now() - timedelta(seconds=1))
            waits = await self.put(retry_count=2, retry_after=now() + timedelta(minutes=5))
            refs = await search_jobs._claim_approved_items(10)
            self.assertEqual({ref.id for ref in refs}, {never, over})
            self.assertEqual((await self.get(waits)).status, ItemStatus.APPROVED)
            # A stop in the middle: the count goes on where it was.
            self.assertEqual(await search_jobs._recover_interrupted_jobs(), 2)
            self.assertEqual((await self.get(over)).retry_count, 2)

        run(go())

    def test_a_try_that_fails_is_written_and_filtered_by_the_next_claim(self) -> None:
        async def go():
            item_id = await self.put()
            [ref] = await search_jobs._claim_approved_items(10)
            silent = mock.AsyncMock(side_effect=delivery.DeliveryError("Radarr did not answer in time", unanswered=True))
            with (
                mock.patch.object(settings, "_config", config({"movie": "radarr"})),
                mock.patch.dict(delivery._HAND_OVER, {"radarr": silent}),
            ):
                self.assertEqual(await delivery.deliver(ref, download_client=None), delivery.RETRY_LATER)
            item = await self.get(item_id)
            self.assertEqual((item.status, item.retry_count), (ItemStatus.APPROVED, 1))
            self.assertAlmostEqual(wait_of(item), 30, delta=5)
            self.assertEqual(await search_jobs._claim_approved_items(10), [])

        run(go())

    def test_the_daily_ask_takes_only_what_was_approved_and_is_due(self) -> None:
        async def go():
            past = now() - timedelta(hours=1)
            asked = await self.put(status=ItemStatus.NO_MATCH, retry_count=100, retry_after=past)
            others = [
                await self.put(status=ItemStatus.NO_MATCH, retry_count=100, retry_after=now() + timedelta(hours=1)),
                await self.put(status=ItemStatus.NO_MATCH, retry_count=100, retry_after=past, reviewed_at=None),
                await self.put(status=ItemStatus.NO_MATCH),
            ]
            self.assertEqual(await delivery.ask_for_releases(), 1)
            item = await self.get(asked)
            self.assertEqual((item.status, item.retry_count, item.retry_after), (ItemStatus.APPROVED, 100, None))
            for other in others:
                self.assertEqual((await self.get(other)).status, ItemStatus.NO_MATCH)

        run(go())

    def test_a_pending_row_is_written_before_the_add_and_found_again(self) -> None:
        async def go():
            await self.put()
            [ref] = await search_jobs._claim_approved_items(10)
            await search_jobs._remember_add(ref.id, HASH, False)
            held = SimpleNamespace(holds=mock.AsyncMock(return_value=True))
            with mock.patch.object(search_jobs, "qbittorrent", held):
                self.assertTrue(await search_jobs._attach(ref))
            async with self.session() as session:
                item = await session.get(MediaItem, ref.id)
                dl = (await session.execute(Download.__table__.select())).one()
            self.assertEqual(item.status, ItemStatus.DOWNLOADING)
            self.assertEqual((dl.qbittorrent_hash, dl.created_torrent), (HASH, True))

        run(go())


if __name__ == "__main__":
    unittest.main()
