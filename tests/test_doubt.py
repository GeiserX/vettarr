"""When an answer is lost, what is there may be somebody else's, and a second try may be a second download.

What a try was about to make is this item's only while the request may have
been received and nobody gave up on it. A service that is known to be down
costs one item a try, not every item that waits for it.
"""

import asyncio
import itertools
import ssl
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import httpx
import test_keep_trying as kt
from sqlalchemy import select
from test_delivery import SERIES_TMDB_ID, TMDB_ID, config, drain, run
from test_wiring import _throwaway_postgres

import delivery_fakes as fakes

from vettarr import actions, delivery, events, ingest, pipeline, retry, review, scheduler, search_jobs
from vettarr.checker import jellyfin_client
from vettarr.config import settings
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_DOWNLOAD,
    OP_MANUAL_SEARCH,
    OP_RECHECK,
    OP_REPARSE,
    ContentCheck,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    MediaType,
    TorrentSearch,
    record_delivery,
)
from vettarr.searcher.qbittorrent_client import QBittorrentClient
from vettarr.searcher.unit3d_client import Unit3dClient


def certificate_error(why: str = "certificate has expired") -> httpx.ConnectError:
    """What httpx raises for a certificate it does not accept."""
    cause = ssl.SSLCertVerificationError(1, f"certificate verify failed: {why}")
    cause.verify_message = why
    error = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")
    error.__cause__ = cause
    return error


# ---------------------------------------------------------------------------
# Whose is it
# ---------------------------------------------------------------------------


class SomebodyElsesTests(kt.KeepTryingCase):
    MOVIES, SERIES = "/api/v3/movie", "/api/v3/series"

    def test_a_lost_add_answer_does_not_claim_the_movie_found_immediately(self) -> None:
        movie = self.radarr.hold(has_file=False)
        self.radarr.hide_first_find = True
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.ReadTimeout]
        self.radarr.enqueue(501, movieId=movie["id"])
        item = self.approved()
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        result = run(actions.reject(item.id, self.posts))
        self.assertTrue(movie["monitored"])
        self.assertEqual(list(self.radarr.queue), [501])
        self.assertIn("left", result.message)
        self.assertIn("left", self.reasons(item)[-1])

    def test_a_lost_add_answer_does_not_claim_a_series_added_in_the_same_second(self) -> None:
        item = self.approved(media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02")
        self.sonarr.instead[("POST", self.SERIES)] = [httpx.ReadTimeout]
        self.turn()
        self.assert_waits(item, 30)
        series = self.sonarr.hold(monitored_seasons=(2,))
        series["added"] = kt.now().isoformat()
        result = run(actions.reject(item.id, self.posts))
        self.assertTrue(series["monitored"])
        self.assertTrue(series["seasons"][2]["monitored"])
        self.assertIn("left", result.message)
        self.assertIn("left", self.reasons(item)[-1])

    def test_a_lost_add_answer_does_not_claim_a_movie_on_retry_by_its_date(self) -> None:
        item = self.approved()
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.ReadTimeout]
        self.turn()
        movie = self.radarr.hold(has_file=False)
        movie["added"] = kt.now().isoformat()
        kt.due(item)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        run(actions.reject(item.id, self.posts))
        self.assertTrue(movie["monitored"])
        self.assertIn("left", self.reasons(item)[-1])

    def test_an_answered_add_needs_no_tag_to_stop_its_download(self) -> None:
        item = self.approved()
        self.turn()
        self.download().remote_changes = None  # A row from 1.6.
        self.radarr.movies[11]["tags"] = []
        self.radarr.enqueue(501, movieId=11)
        result = run(actions.reject(item.id, self.posts))
        self.assertFalse(self.radarr.movies[11]["monitored"])
        self.assertEqual(self.radarr.queue, {})
        self.assertIn("no longer monitors", result.message)

    def test_a_reused_movie_id_does_not_stop_a_different_movie(self) -> None:
        item = self.approved()
        self.turn()
        self.radarr.movies[11]["tmdbId"] = 604
        result = run(actions.reject(item.id, self.posts))
        self.assertTrue(self.radarr.movies[11]["monitored"])
        self.assertIn("left", result.message)
        self.assertEqual(self.radarr.sent("PUT"), [])

    def delivered_series(self, **fields) -> tuple[MediaItem, dict]:
        item = self.approved(media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02", **fields)
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.sonarr.enqueue(501, seriesId=21, seasonNumber=2)
        return item, self.sonarr.series[21]

    def assert_series_stopped(self, item: MediaItem, series: dict) -> None:
        result = run(actions.reject(item.id, self.posts))
        self.assertFalse(series["monitored"], result.message)
        self.assertFalse(series["seasons"][2]["monitored"])
        self.assertEqual(self.sonarr.queue, {})
        self.assertIn("no longer monitors", result.message)

    def test_a_series_sonarr_lists_under_another_tmdb_id_is_stopped(self) -> None:
        item, series = self.delivered_series()
        series["tmdbId"] = 9999
        self.assert_series_stopped(item, series)

    def test_a_reused_series_id_with_no_tmdb_id_stops_nothing(self) -> None:
        item, series = self.delivered_series()
        series["tvdbId"] = 70001
        del series["tmdbId"]
        result = run(actions.reject(item.id, self.posts))
        self.assertTrue(series["monitored"] and series["seasons"][2]["monitored"])
        self.assertEqual(list(self.sonarr.queue), [501])
        self.assertIn("a different title", result.message)
        self.assertIn("a different title", self.reasons(item)[-1])

    def test_a_movie_delivered_by_1_6_is_stopped_after_its_match_changed(self) -> None:
        item = self.approved()
        self.turn()
        self.download().remote_changes = None
        self.store.rows[ContentCheck][item.id].tmdb_id = 604
        self.radarr.enqueue(501, movieId=11)
        run(actions.reject(item.id, self.posts))
        self.assertFalse(self.radarr.movies[11]["monitored"])
        self.assertEqual(self.radarr.queue, {})

    def test_a_series_delivered_by_1_6_is_stopped_whatever_its_tmdb_id(self) -> None:
        item, series = self.delivered_series()
        self.download().remote_changes = {"series": True, "seasons": [2]}
        series["tmdbId"] = 9999
        self.assert_series_stopped(item, series)

    def test_a_second_hand_over_keeps_the_id_the_title_was_added_by(self) -> None:
        for first, then, kept in (
            ({"tvdbId": 1, "series": True, "seasons": [1]}, {"tvdbId": 1, "series": False, "seasons": [2]},
             {"tvdbId": 1, "series": True, "seasons": [1, 2]}),
            ({"series": True, "seasons": [1]}, {"tvdbId": 1, "series": False, "seasons": [2]},
             {"tvdbId": 1, "series": True, "seasons": [1, 2]}),
            ({"tmdbId": 1}, None, {"tmdbId": 1}),
            (None, {"tmdbId": 1}, {"tmdbId": 1}),
            # Another title under the id a rebuilt library used again: what was done to the first is not done to it.
            ({"tvdbId": 1, "series": True, "seasons": [1]}, {"tvdbId": 2, "series": False, "seasons": [2]},
             {"tvdbId": 2, "series": False, "seasons": [2]}),
        ):
            with self.subTest(first=first, then=then):
                dl = Download(media_item_id=1)
                record_delivery(dl, "sonarr", 21, True, first)
                record_delivery(dl, "sonarr", 21, then is not None, then)
                self.assertEqual((dl.created_torrent, dl.remote_changes), (True, kept))

    def test_another_title_under_the_same_id_ends_what_the_first_hand_over_claimed(self) -> None:
        """The match was corrected and the library rebuilt, and the new title was there already."""
        for target in ("radarr", "sonarr"):
            with self.subTest(target=target):
                self.setUp()
                if target == "radarr":
                    item = self.approved()
                    self.turn()
                    entry, key = self.radarr.movies[11], "tmdbId"
                else:
                    item, entry = self.delivered_series()
                    key = "tvdbId"
                # The row of the first title, and the entry that now has the id it had.
                self.download().remote_changes = {**self.download().remote_changes, key: 70001}
                item.status, self.download().status = ItemStatus.ERROR, DownloadStatus.ERROR
                self.assertTrue(run(actions.approve(item.id)).ok)
                kt.due(item)
                self.turn()
                self.assertEqual(item.status, ItemStatus.DOWNLOADING, item.error_message)
                self.assertEqual((self.download().created_torrent, self.download().remote_changes), (False, None))
                run(actions.reject(item.id, self.posts))
                self.assertTrue(entry["monitored"])

    def test_what_nothing_proves_is_said_in_words_that_fit_both_cases(self) -> None:
        said = "Radarr has it, but nothing shows that this item added it, so it is left as it is."
        self.radarr.hold(has_file=False)
        item = self.approved()
        self.turn()
        self.assertEqual(run(actions.reject(item.id, self.posts)).message.count(said), 1)
        self.setUp()
        self.radarr.instead[("GET", "/api/v3/tag")] = [httpx.ReadTimeout]
        self.radarr.lost.add(("POST", self.MOVIES))
        item = self.approved()
        self.turn()
        self.assertEqual(run(actions.reject(item.id, self.posts)).message.count(said), 1)

    def test_a_mark_from_before_tags_proves_nothing(self) -> None:
        item = self.approved()
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.ReadTimeout]
        self.turn()
        self.download().remote_changes = {"asked": kt.now().isoformat()}
        movie = self.radarr.hold(has_file=False)
        movie.update(added=kt.now().isoformat(), tags=[1])
        run(actions.reject(item.id, self.posts))
        self.assertTrue(movie["monitored"])
        self.assertIn("left", self.reasons(item)[-1])

    def test_one_tag_is_created_and_reused(self) -> None:
        self.radarr.catalog[604] = fakes.radarr_lookup(604, "Another Film")
        self.approved()
        self.approved(item_id=2, tmdb_id=604, title="Another Film")
        self.turn()
        self.assertEqual(self.radarr.tags, {1: "vettarr"})
        self.assertEqual(len(self.radarr.sent("POST", "/api/v3/tag")), 1)
        self.assertEqual([c.body["tags"] for c in self.radarr.sent("POST", self.MOVIES)], [[1], [1]])

    def test_a_concurrent_tag_creator_wins_and_the_add_uses_its_tag(self) -> None:
        self.sonarr.tags[12] = "vettarr"
        self.sonarr.instead[("GET", "/api/v3/tag")] = [httpx.Response(200, json=[])]
        self.sonarr.instead[("POST", "/api/v3/tag")] = [httpx.Response(400)]
        item = self.approved(media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02")
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertEqual(self.sonarr.series[21]["tags"], [12])

    def test_tag_failure_never_blocks_an_approved_add(self) -> None:
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                self.setUp()
                self.radarr.instead[(method, "/api/v3/tag")] = [httpx.Response(403)]
                item = self.approved()
                self.turn()
                self.assert_settled(item, ItemStatus.DOWNLOADING)
                self.assertEqual(self.radarr.movies[11]["tags"], [])
                self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
                self.assertFalse(self.radarr.movies[11]["monitored"])

    def test_a_lost_untagged_add_is_left_alone_and_explained(self) -> None:
        self.radarr.instead[("GET", "/api/v3/tag")] = [httpx.ReadTimeout]
        self.radarr.lost.add(("POST", self.MOVIES))
        item = self.approved()
        self.turn()
        self.assert_settled(item, ItemStatus.DOWNLOADING)
        self.assertFalse(self.download().created_torrent)
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertTrue(self.radarr.movies[11]["monitored"])
        self.assertIn("left", self.reasons(item)[-1])

    def give_up(self, item: MediaItem, server, call, answer) -> None:
        """All the tries of an item meet the same answer."""
        server.instead[call] = [answer] * retry.TRIES
        for _ in range(retry.TRIES):
            kt.due(item)
            self.turn()
        self.assertEqual(item.status, ItemStatus.ERROR, item.error_message)
        self.assertEqual(server.instead[call], [])

    def approve_and_reject(self, item: MediaItem):
        self.assertTrue(run(actions.approve(item.id)).ok)
        kt.due(item)
        self.turn()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING, item.error_message)
        self.assertIs(self.download().created_torrent, False)
        return run(actions.reject(item.id, self.posts))

    def test_a_movie_somebody_added_after_the_tries_ended_is_left_alone(self) -> None:
        for answer in (httpx.ConnectError, httpx.ConnectTimeout, httpx.Response(503), httpx.ReadTimeout):
            with self.subTest(answer=answer):
                self.radarr.movies.clear()
                self.store.rows[Download].clear()
                item = self.approved()
                self.give_up(item, self.radarr, ("POST", self.MOVIES), answer)
                movie = self.radarr.hold(has_file=False)
                self.radarr.enqueue(501, movieId=movie["id"])
                result = self.approve_and_reject(item)
                self.assertIs(movie["monitored"], True)
                self.assertEqual(list(self.radarr.queue), [501])
                self.assertIn("left as it is", result.message)

    def test_a_series_somebody_added_after_the_tries_ended_is_left_alone(self) -> None:
        item = self.approved(media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02")
        self.give_up(item, self.sonarr, ("POST", self.SERIES), httpx.ConnectError)
        series = self.sonarr.hold()
        self.approve_and_reject(item)
        self.assertTrue(all(s["monitored"] for s in series["seasons"] if s["seasonNumber"]))

    def test_a_movie_added_between_two_tries_is_not_ours_when_the_first_never_got_there(self) -> None:
        for answer in (httpx.ConnectError, httpx.Response(429), httpx.Response(503)):
            with self.subTest(answer=answer):
                self.radarr.movies.clear()
                self.store.rows[Download].clear()
                item = self.approved()
                self.radarr.instead[("POST", self.MOVIES)] = [answer]
                self.turn()
                self.assertEqual(item.status, ItemStatus.APPROVED)
                self.radarr.hold(has_file=False)
                kt.due(item)
                self.turn()
                self.assertIs(self.download().created_torrent, False)

    def test_a_first_try_that_was_seen_not_to_arrive_proves_nothing_later(self) -> None:
        # Lost, then seen absent, then never sent: nothing of this item's can be there.
        item = self.approved()
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.ReadTimeout, httpx.ConnectError]
        self.turn()
        kt.due(item)
        self.turn()
        self.radarr.hold(has_file=False)
        kt.due(item)
        self.turn()
        self.assertIs(self.download().created_torrent, False)

    def test_rejecting_after_the_tries_ended_leaves_the_target_alone_and_says_so(self) -> None:
        item = self.approved()
        self.give_up(item, self.radarr, ("POST", self.MOVIES), httpx.ReadTimeout)
        self.radarr.hold(has_file=False)
        result = run(actions.reject(item.id, self.posts))
        self.assertIs(self.radarr.movies[11]["monitored"], True)
        self.assertIn("Look in Radarr", result.message)

    def test_a_refusal_after_a_lost_answer_ends_the_doubt_too(self) -> None:
        item = self.approved()
        self.radarr.instead[("POST", self.MOVIES)] = [httpx.ReadTimeout]
        self.turn()
        kt.due(item)
        self.radarr.accepts = "another-key"
        self.turn()
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.radarr.accepts = fakes.API_KEY
        self.radarr.hold(has_file=False)
        self.approve_and_reject(item)
        self.assertIs(self.radarr.movies[11]["monitored"], True)

    def test_monitoring_that_may_not_have_been_turned_on_by_this_item_stays(self) -> None:
        movie = self.radarr.hold(has_file=False, monitored=False)
        item = self.approved()
        self.give_up(item, self.radarr, ("PUT", f"{self.MOVIES}/11"), httpx.ReadTimeout)
        movie["monitored"] = True
        self.approve_and_reject(item)
        self.assertIs(movie["monitored"], True)

    def test_monitoring_that_was_refused_is_not_this_item_s_when_somebody_turns_it_on(self) -> None:
        movie = self.radarr.hold(has_file=False, monitored=False)
        item = self.approved()
        self.radarr.instead[("PUT", f"{self.MOVIES}/11")] = [httpx.ConnectError]
        self.turn()
        movie["monitored"] = True
        kt.due(item)
        self.turn()
        self.assertEqual((item.status, self.download().created_torrent), (ItemStatus.DOWNLOADING, False))
        run(actions.reject(item.id, self.posts))
        self.assertIs(movie["monitored"], True)

    def test_a_later_try_claims_only_the_flags_it_turns_on_itself(self) -> None:
        series = self.sonarr.hold(monitored=False, monitored_seasons=())
        item = self.approved(media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02")
        self.sonarr.instead[("PUT", f"{self.SERIES}/{series['id']}")] = [httpx.ReadTimeout]
        self.turn()
        # Somebody turns the series on for another season.
        series["monitored"] = series["seasons"][1]["monitored"] = True
        kt.due(item)
        self.turn()
        self.assertEqual(self.download().remote_changes, {"tvdbId": fakes.TVDB_ID, "series": False, "seasons": [2]})
        run(actions.reject(item.id, self.posts))
        self.assertIs(series["monitored"], True)

    def test_an_approval_ends_a_mark_that_was_left_in_doubt(self) -> None:
        for approve in (lambda i: actions.approve(i), lambda i: actions.approve_many([i])):
            with self.subTest(approve=approve):
                self.setUp()
                item = self.approved(status=ItemStatus.ERROR)
                self.store.put(Download(
                    media_item_id=item.id, status=DownloadStatus.PENDING, delivery_target="radarr", created_torrent=True,
                ))
                movie = self.radarr.hold(has_file=False)
                self.assertTrue(run(approve(item.id)))
                self.turn()
                self.assertIs(self.download().created_torrent, False)
                run(actions.reject(item.id, self.posts))
                self.assertIs(movie["monitored"], True)

    def test_monitoring_this_item_did_turn_on_is_still_its_own_after_the_tries(self) -> None:
        movie = self.radarr.hold(has_file=False, monitored=False)
        item = self.approved()
        self.give_up(item, self.radarr, ("POST", "/api/v3/command"), httpx.ReadTimeout)
        self.assertNotIn("tried again", delivery.where(item, self.download()))
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertIs(movie["monitored"], False)

    def test_an_add_answered_with_a_page_is_looked_for(self) -> None:
        item = self.approved()
        self.radarr.garbled.add(("POST", self.MOVIES))
        self.turn()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING, item.error_message)
        self.assertIs(self.download().created_torrent, True)


class TargetChangedBetweenTriesTests(kt.KeepTryingCase):
    """``deliver`` was edited while an item waited for its next try."""

    def after_the_change(self, item: MediaItem, deliver: dict[str, str]) -> str:
        """The next try under the new map, and what the item page then says."""
        with mock.patch.dict(self.cfg.deliver, deliver, clear=True):
            kt.due(item)
            self.turn()
            said = delivery.where(item, self.download())
        self.assertNotIn("tried again", said)
        return said

    def test_a_lost_answer_is_said_and_its_mark_ends(self) -> None:
        for deliver, status in (
            ({"movie": "none"}, ItemStatus.COMPLETED), ({}, ItemStatus.ERROR), ({"movie": "seerr"}, ItemStatus.DOWNLOADING),
        ):
            with self.subTest(deliver=deliver):
                self.setUp()
                item = self.approved()
                self.radarr.instead[("POST", "/api/v3/movie")] = [httpx.ReadTimeout]
                self.turn()
                self.assertEqual((item.status, self.download().status), (ItemStatus.APPROVED, DownloadStatus.PENDING))
                said = self.after_the_change(item, deliver)
                self.assertEqual(item.status, status, item.error_message)
                self.assertNotEqual(self.download().status, DownloadStatus.PENDING)
                if status is not ItemStatus.DOWNLOADING:
                    self.assertIs(self.download().created_torrent, False)
                self.assertIn("Radarr was asked for it before and never answered, so it may have it", said)

    def test_a_lost_answer_is_still_said_after_the_tries_ran_out(self) -> None:
        item = self.approved()
        SomebodyElsesTests.give_up(self, item, self.radarr, ("POST", "/api/v3/movie"), httpx.ReadTimeout)
        self.assertTrue(run(actions.approve(item.id)).ok)
        said = self.after_the_change(item, {"movie": "none"})
        self.assertEqual(item.status, ItemStatus.COMPLETED, item.error_message)
        self.assertIn("Radarr was asked for it before and never answered, so it may have it", said)

    def test_what_a_try_did_turn_on_stays_this_item_s_to_take_back(self) -> None:
        movie = self.radarr.hold(has_file=False, monitored=False)
        item = self.approved()
        self.radarr.instead[("POST", "/api/v3/command")] = [httpx.ReadTimeout]
        self.turn()
        self.assertIn("Radarr has it from an earlier try", self.after_the_change(item, {}))
        self.assertEqual((item.status, self.download().status), (ItemStatus.ERROR, DownloadStatus.ERROR))
        self.assertTrue(run(actions.reject(item.id, self.posts)).ok)
        self.assertIs(movie["monitored"], False)

    def test_a_target_that_did_not_change_is_no_reason(self) -> None:
        item = self.approved()
        self.radarr.instead[("POST", "/api/v3/movie")] = [httpx.ReadTimeout]
        self.turn()
        kt.due(item)
        self.turn()
        self.assertEqual((item.status, self.reasons(item)), (ItemStatus.DOWNLOADING, []))


class SeerrLostAnswerTests(kt.KeepTryingCase):
    DELIVER = {"movie": "seerr"}
    REQUEST = ("POST", "/api/v1/request")

    def lost_twice(self) -> MediaItem:
        """Seerr makes the request, its answer is lost, and it does not answer the look after it."""
        item = self.approved()
        self.seerr.lost.add(self.REQUEST)
        real, asked = self.clients["seerr"].media, []

        async def media(*args):
            asked.append(args)
            if len(asked) == 2:
                raise delivery.DeliveryError("Seerr did not answer in time", unanswered=True)
            return await real(*args)

        with mock.patch.object(self.clients["seerr"], "media", media):
            self.turn()
        self.assertEqual(item.status, ItemStatus.APPROVED)
        return item

    def test_a_request_whose_answer_was_lost_is_withdrawn_by_a_rejection(self) -> None:
        item = self.approved()
        self.seerr.lost.add(self.REQUEST)
        self.turn()
        self.assertEqual((item.status, self.download().created_torrent), (ItemStatus.DOWNLOADING, True))
        run(actions.reject(item.id, self.posts))
        self.assertEqual(self.seerr.requests, {})

    def test_one_found_at_the_next_try_is_this_item_s_too(self) -> None:
        item = self.lost_twice()
        kt.due(item)
        self.turn()
        self.assertEqual((item.status, self.download().created_torrent), (ItemStatus.DOWNLOADING, True))
        self.assertEqual(list(self.seerr.requests), [31])

    def test_rejecting_while_it_waits_withdraws_it(self) -> None:
        item = self.lost_twice()
        run(actions.reject(item.id, self.posts))
        self.assertEqual(self.seerr.requests, {})

    def test_somebody_else_s_request_is_never_this_item_s(self) -> None:
        for answer, user in ((httpx.ConnectError, 2), (httpx.ReadTimeout, 7)):
            with self.subTest(answer=answer):
                self.seerr.requests.clear()
                self.seerr.media.clear()
                self.store.rows[Download].clear()
                item = self.approved()
                self.seerr.instead[self.REQUEST] = [answer]
                self.turn()
                self.assertEqual(item.status, ItemStatus.APPROVED)
                self.seerr.add_request("movie", TMDB_ID, user=user)
                kt.due(item)
                self.turn()
                self.assertIs(self.download().created_torrent, False)
                run(actions.reject(item.id, self.posts))
                self.assertEqual(len(self.seerr.requests), 1)

    def test_one_the_same_user_made_since_is_not(self) -> None:
        """Seerr was given this app its own user, or a person's: then only the date tells the two apart."""
        for rejected_first in (False, True):
            with self.subTest(rejected_first=rejected_first):
                self.setUp()
                item = self.approved()
                self.seerr.instead[self.REQUEST] = [httpx.ReadTimeout]
                self.turn()
                self.seerr.add_request("movie", TMDB_ID, user=2, created_at="2099-01-01T00:00:00.000Z")
                if not rejected_first:
                    kt.due(item)
                    self.turn()
                    self.assertIs(self.download().created_torrent, False)
                run(actions.reject(item.id, self.posts))
                self.assertEqual(len(self.seerr.requests), 1)

    def test_a_request_that_was_there_before_the_lost_answer_is_not(self) -> None:
        self.seerr.add_request("movie", TMDB_ID, user=2)
        item = self.approved()
        self.seerr.instead[self.REQUEST] = [httpx.ReadTimeout]
        self.turn()
        kt.due(item)
        self.turn()
        self.assertEqual((item.status, self.download().created_torrent), (ItemStatus.DOWNLOADING, False))

    def test_after_the_tries_a_request_there_is_not(self) -> None:
        item = self.approved()
        self.seerr.instead[self.REQUEST] = [httpx.ReadTimeout] * retry.TRIES
        for _ in range(retry.TRIES):
            kt.due(item)
            self.turn()
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.seerr.add_request("movie", TMDB_ID, user=2)
        run(actions.approve(item.id))
        kt.due(item)
        self.turn()
        self.assertIs(self.download().created_torrent, False)


# ---------------------------------------------------------------------------
# A rejection that lands while Seerr is asked again
# ---------------------------------------------------------------------------


class RejectedWhileADeliveryIsAskedForAgainTests(kt.KeepTryingCase):
    DELIVER = {"movie": "seerr"}

    def rejected_in_between(self, *, ours: bool, answer: Exception | None = None) -> MediaItem:
        """Seerr is asked again for a request that failed, and the item is rejected before it answers."""
        if not ours:
            self.seerr.add_request("movie", TMDB_ID, user=7, status=fakes.REQUEST_APPROVED)
        item = self.approved()
        self.turn()
        self.assertEqual((item.status, self.download().created_torrent), (ItemStatus.DOWNLOADING, ours))
        self.seerr.set_request(31, fakes.REQUEST_FAILED)
        real = self.clients["seerr"].retry

        async def slow(asked):
            self.assertTrue((await actions.reject(item.id, None)).ok)
            await real(asked)
            if answer is not None:
                raise answer

        with mock.patch.object(self.clients["seerr"], "retry", slow):
            self.poll()
        self.assertEqual(item.status, ItemStatus.REJECTED)
        return item

    LOST = delivery.DeliveryError("Seerr did not answer in time", unanswered=True, maybe=True)

    def test_a_request_this_item_made_is_removed(self) -> None:
        for answer in (None, self.LOST):
            with self.subTest(answer=answer):
                self.setUp()
                item = self.rejected_in_between(ours=True, answer=answer)
                self.assertEqual(self.seerr.requests, {})
                self.assertIn("was removed", self.reasons(item)[-1])
                self.assertFalse([r for r in self.reasons(item) if "stays" in r], self.reasons(item))

    def test_one_that_cannot_be_removed_is_said(self) -> None:
        with mock.patch.object(
            self.clients["seerr"], "remove", mock.AsyncMock(side_effect=delivery.DeliveryError("no", 500)),
        ):
            item = self.rejected_in_between(ours=True)
        self.assertIn(events.DELIVERY_FAILED, kt.kinds())
        self.assertIn("Delete it in Seerr", self.reasons(item)[-1])

    def test_somebody_else_s_request_stays_and_the_item_says_it_was_asked_again(self) -> None:
        for answer in (None, self.LOST):
            with self.subTest(answer=answer):
                self.setUp()
                item = self.rejected_in_between(ours=False, answer=answer)
                self.assertEqual(list(self.seerr.requests), [31])
                self.assertFalse([c for c in self.seerr.writes() if c.method == "DELETE"])
                left, again = [r for r in self.reasons(item) if r.startswith("rejected: ")]
                self.assertIn("left as it is", left)
                self.assertIn("a download may have started", again)
                self.assertNotIn("removed", again)

    def test_an_item_that_is_gone_when_seerr_answers_ends_quietly(self) -> None:
        item = self.approved()
        self.turn()
        self.seerr.set_request(31, fakes.REQUEST_FAILED)

        async def slow(_asked):
            self.store.rows[MediaItem].pop(item.id)

        with mock.patch.object(self.clients["seerr"], "retry", slow):
            state = run(delivery.ask_seerr_again(self.download(), delivery.RemoteState(problem="no", failed_request=31)))
        self.assertEqual(state, delivery.RemoteState())


class RejectedWhileSeerrIsAskedTests(kt.FailedRequestCase):
    def rejected_in_between(self) -> tuple[int, MediaItem]:
        """The item is rejected after the poll read it and before Seerr is asked again."""
        request_id, item = self.failed()
        real = self.client.retry

        async def slow(asked):
            self.assertTrue((await actions.reject(item.id, None)).ok)
            await real(asked)

        with mock.patch.object(self.client, "retry", slow):
            self.check_downloads()
        self.assertEqual(item.status, ItemStatus.REJECTED)
        return request_id, item

    def test_the_request_the_item_is_was_made_by_a_person_and_stays(self) -> None:
        request_id, item = self.rejected_in_between()
        self.assertEqual(self.status(request_id), fakes.REQUEST_APPROVED)
        self.assertIn("a download may have started", self.reasons(item)[-1])


# ---------------------------------------------------------------------------
# The download client
# ---------------------------------------------------------------------------


class LinkWithNoHashTests(kt.DownloadClientCase):
    def sent(self, answer) -> MediaItem:
        self.store.rows[Download].clear()
        self.client.calls.clear()
        self.prowlarr.releases[0] |= {"magnetUrl": None, "downloadUrl": "http://prowlarr:9696/dl/1"}
        item = self.approved()
        self.client.instead[("POST", self.ADD)] = [answer]
        with (
            mock.patch.object(QBittorrentClient, "_fetch_torrent_file", mock.AsyncMock(return_value=None)),
            mock.patch.object(QBittorrentClient, "_wait_for_pending_torrent", mock.AsyncMock(return_value=None)),
        ):
            self.turn()
        return item

    def test_an_answer_after_which_it_may_be_there_goes_to_a_person(self) -> None:
        for answer in (
            httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError,
            httpx.Response(500), httpx.Response(502), httpx.Response(504), httpx.Response(202, json={}),
        ):
            with self.subTest(answer=answer):
                item = self.sent(answer)
                self.assert_settled(item, ItemStatus.ERROR)
                self.assertIn("Look in qBittorrent", item.error_message)
                self.assertEqual(len(self.client.adds()), 1)

    def test_one_that_never_got_there_is_tried_again(self) -> None:
        for answer in (httpx.ConnectError, httpx.ConnectTimeout, httpx.Response(503), httpx.Response(429)):
            with self.subTest(answer=answer):
                self.assert_waits(self.sent(answer), 30)


class PickedAfterTheTriesTests(kt.DownloadClientCase):
    def left_there(self) -> MediaItem:
        """Every try ended with the client silent, and the torrent of the first is in it."""
        item = kt.NoSecondDownloadTests.lose_the_add_and_go_down(self)
        self.client.down = httpx.ConnectError
        for _ in range(retry.TRIES - 1):
            kt.due(item)
            self.turn()
        self.client.down = None
        self.assertEqual(item.status, ItemStatus.ERROR)
        return item

    def pick(self, item: MediaItem, info_hash: str):
        search = self.store.put(TorrentSearch(media_item_id=item.id, prowlarr_results=[
            {"title": "Some.Film.1999.2160p", "magnet_url": f"magnet:?xt=urn:btih:{info_hash}"},
        ]))
        return run(actions.grab(item.id, search.id, 0))

    def test_another_release_replaces_the_torrent_an_earlier_try_left(self) -> None:
        item = self.left_there()
        self.assertTrue(self.pick(item, kt.OTHER_HASH).ok)
        self.assertEqual(list(self.client.torrents), [kt.OTHER_HASH])
        self.assertFalse([r for r in self.reasons(item) if "earlier torrent" in r])

    def test_a_pick_that_fails_does_not_lose_sight_of_that_torrent(self) -> None:
        item = self.left_there()
        self.client.instead[("POST", self.ADD)] = [httpx.Response(415)]
        self.assertFalse(self.pick(item, kt.OTHER_HASH).ok)
        self.prowlarr.offer(kt.OTHER_HASH)
        self.assertTrue(run(actions.approve(item.id)).ok)
        self.turn()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING)
        self.assertEqual(list(self.client.torrents), [kt.HASH])

    def test_one_that_cannot_be_removed_is_said(self) -> None:
        item = self.left_there()
        with mock.patch.object(QBittorrentClient, "remove_torrent", mock.AsyncMock(return_value=False)):
            self.assertIn("Look in qBittorrent", self.pick(item, kt.OTHER_HASH).message)
        self.assertIn(f"an earlier torrent of it (hash {kt.HASH[:16]}) may still be in qBittorrent", self.reasons(item)[-1])

    def test_the_same_release_is_kept_and_stays_this_item_s(self) -> None:
        item = self.left_there()
        self.assertTrue(self.pick(item, kt.HASH).ok)
        self.assertEqual(list(self.client.torrents), [kt.HASH])
        self.assertIs(self.download().created_torrent, True)

    def test_a_torrent_somebody_added_after_an_add_that_never_got_there_stays(self) -> None:
        item = self.approved()
        self.client.instead[("POST", self.ADD)] = [httpx.ConnectError]
        self.turn()
        self.client.hold(kt.HASH)
        kt.due(item)
        self.turn()
        self.assertEqual((item.status, self.download().created_torrent), (ItemStatus.DOWNLOADING, False))
        run(actions.reject(item.id, self.posts))
        self.assertEqual(list(self.client.torrents), [kt.HASH])


class BrokenAfterASilenceTests(kt.DownloadClientCase):
    def test_a_broken_torrent_ends_the_count_of_the_silence_before_it(self) -> None:
        item = self.approved()
        self.turn()
        self.client.down = httpx.ConnectError
        self.poll()
        self.assertEqual(self.download().unanswered_checks, 1)
        self.client.down = None
        with mock.patch.object(scheduler.qbt, "get_torrent_progress", mock.AsyncMock(side_effect=scheduler.BrokenTorrent("it stopped"))):
            self.poll()
        self.assert_settled(item, ItemStatus.ERROR)
        self.assertIsNone(self.download().unanswered_checks)


class FinishedAndRemovedTests(kt.DownloadClientCase):
    def gone(self, answer, **fields) -> MediaItem:
        """A torrent that left the client, and what the library says about its title."""
        self.store.rows[Download].clear()
        item = self.approved(**fields)
        self.turn()
        self.assertEqual(item.status, ItemStatus.DOWNLOADING, item.error_message)
        drain()
        self.client.torrents.clear()
        self.library = SimpleNamespace(has_tmdb_id=mock.AsyncMock(return_value=answer))
        with mock.patch.object(jellyfin_client, "client_for", lambda _cfg: self.library if answer != "off" else None):
            for _ in range(3):
                self.poll()
        return item

    def test_a_film_the_library_has_is_complete(self) -> None:
        item = self.gone(True)
        self.assert_settled(item, ItemStatus.COMPLETED)
        self.assertTrue(any("library" in r for r in self.reasons(item)), self.reasons(item))
        self.assertEqual(kt.kinds(), [events.COMPLETED])
        self.library.has_tmdb_id.assert_awaited_once()

    def test_otherwise_a_person_reads_both_ways_it_can_have_gone(self) -> None:
        for answer in (False, None, "off"):
            with self.subTest(answer=answer):
                item = self.gone(answer)
                self.assert_settled(item, ItemStatus.ERROR)
                for words in ("seeding rule", "somebody removed it", "library before you approve"):
                    self.assertIn(words, item.error_message)

    def test_a_library_that_cannot_prove_it_is_not_believed(self) -> None:
        self.prowlarr.offer(kt.HASH, "Some.Show.S02.1080p")
        cases = {
            # It has the series, which says nothing about the season.
            "season": {"media_type": MediaType.SERIES, "title": "Some Show", "season": "S02", "year": None},
        }
        self.cfg.deliver["series"] = "qbittorrent"
        for name, fields in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.gone(True, **fields).status, ItemStatus.ERROR)
        self.prowlarr.offer(kt.HASH)
        for signals in ({"in_library": True}, {"_identity": {"ok": False, "text": "the year differs"}}):
            with self.subTest(signals=signals):
                self.assertEqual(self.gone(True, signals=signals).status, ItemStatus.ERROR)


# ---------------------------------------------------------------------------
# A certificate
# ---------------------------------------------------------------------------


class EveryTargetCase(kt.DownloadClientCase):
    """The download client's path, with Radarr, Sonarr and Seerr set up beside it."""

    def setUp(self) -> None:
        super().setUp()
        others = config({}).integrations
        for name in ("radarr", "sonarr", "seerr"):
            setattr(self.cfg.integrations, name, getattr(others, name))


class CertificateTests(EveryTargetCase):
    def test_every_service_s_certificate_goes_to_a_person_at_once(self) -> None:
        for name, server, target in (
            ("Radarr", self.radarr, "radarr"), ("Seerr", self.seerr, "seerr"),
            ("qBittorrent", self.client, "qbittorrent"), ("Prowlarr", self.prowlarr, "qbittorrent"),
        ):
            with self.subTest(service=name), mock.patch.object(server, "_answer", side_effect=certificate_error()):
                self.cfg.deliver["movie"] = target
                item = self.approved()
                drain()
                self.turn()
                self.assert_settled(item, ItemStatus.ERROR)
                self.assertIn(f"certificate of {name}", item.error_message)
                self.assertIn("has expired", item.error_message)
                self.assertEqual(kt.kinds(), [events.DELIVERY_FAILED, events.NEEDS_YOU])

    def test_a_tracker_s_certificate_is_no_outage_and_is_named(self) -> None:
        import requests

        from vettarr.searcher import search_service

        client = Unit3dClient("https://tracker-a.example", "", name="tracker-a")
        inner = ssl.SSLCertVerificationError(1, "certificate verify failed")
        inner.verify_message = "certificate has expired"
        with mock.patch.object(
            requests.Session, "send", side_effect=requests.exceptions.SSLError(inner),
        ), self.assertRaises(requests.RequestException):
            client.session.get("https://tracker-a.example/x")
        self.assertIsNone(client.outage())
        provider = SimpleNamespace(key="tracker-a", auth=SimpleNamespace(from_="login"), thank=SimpleNamespace(enabled=False))
        with (
            mock.patch.object(search_service, "_origin", lambda _r: (provider, "1")),
            mock.patch.object(search_service, "_with_session", mock.AsyncMock(return_value=client)),
            mock.patch.object(client, "fetch_torrent", lambda _url: None),
        ):
            refused = run(search_service.add_release({"provider": "tracker-a", "title": "Some Film"}, MediaType.MOVIE))
        self.assertFalse(refused.again)
        self.assertIn("certificate of tracker-a", refused.reason)


class SeerrRequestCertificateTests(kt.seerr_tests.SourceCase):
    def test_an_approval_is_not_repeated_for_ever(self) -> None:
        request_id = self.ask()
        item = self.taken(request_id)
        with mock.patch.object(self.seerr, "_answer", side_effect=certificate_error()):
            self.work()
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.assertIn("certificate of Seerr", item.error_message)


class AbreqCertificateTests(kt.abreq_tests.SourceCase):
    def test_an_approval_is_not_repeated_for_ever(self) -> None:
        item = self.taken()
        with mock.patch.object(self.abr, "_answer", side_effect=certificate_error()):
            self.work()
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.assertIn("certificate of AudioBookRequest", item.error_message)


# ---------------------------------------------------------------------------
# Many items at once
# ---------------------------------------------------------------------------


class ManyWaitTests(EveryTargetCase):
    def waiting(self, count: int, target: str) -> list[MediaItem]:
        self.cfg.deliver["movie"] = target
        items = [self.approved(item_id=n) for n in range(1, count + 1)]
        return items

    def all_turns(self) -> int:
        """The worker, until nothing is due. Three at a time, as it runs them."""
        turns = 0
        while refs := run(search_jobs._claim_approved_items(3)):
            async def together(refs=refs):
                await asyncio.gather(*(search_jobs._process_item(ref, self.posts) for ref in refs))

            run(together())
            turns += 1
        return turns

    def test_a_service_that_is_down_costs_one_item_a_try(self) -> None:
        for target, server in (("radarr", self.radarr), ("qbittorrent", self.client), ("qbittorrent", self.prowlarr)):
            with self.subTest(target=target, server=type(server).__name__):
                server.down = httpx.ConnectError
                items = self.waiting(8, target)
                server.calls.clear()
                self.all_turns()
                self.assertEqual([i.status for i in items], [ItemStatus.APPROVED] * 8)
                self.assertEqual(sum(retry.counts(i)[1] for i in items), 1)
                self.assertTrue(all(kt.wait_of(i) >= 25 for i in items))
                # Only what was under way when the first one failed asked at all.
                self.assertLessEqual(len(server.calls), 3)
                server.down = None

    def test_the_others_go_on_when_it_answers_and_other_targets_never_stopped(self) -> None:
        self.radarr.down = httpx.ConnectError
        items = self.waiting(4, "radarr")
        show = self.approved(item_id=9, media_type=MediaType.SERIES, tmdb_id=SERIES_TMDB_ID, title="Some Show", season="S02")
        self.cfg.deliver["series"] = "sonarr"
        retry._down.clear()
        self.all_turns()
        self.assertEqual(show.status, ItemStatus.DOWNLOADING)
        self.radarr.down = None
        for item in items:
            kt.due(item)
        self.all_turns()
        self.assertEqual([i.status for i in items], [ItemStatus.DOWNLOADING] * 4)

    def test_a_long_outage_still_reaches_a_person_for_every_item(self) -> None:
        self.radarr.down = httpx.ConnectError
        items = self.waiting(4, "radarr")
        for _ in range(4 * retry.TRIES + 1):
            for item in items:
                if item.status is ItemStatus.APPROVED:
                    kt.due(item)
            self.all_turns()
        self.assertEqual([i.status for i in items], [ItemStatus.ERROR] * 4)

    def test_an_error_about_one_title_is_not_an_outage(self) -> None:
        self.radarr.instead[("POST", "/api/v3/movie")] = [httpx.Response(500)]
        [first, second] = self.waiting(2, "radarr")
        self.all_turns()
        self.assertEqual((first.status, second.status), (ItemStatus.APPROVED, ItemStatus.DOWNLOADING))

    def test_waits_are_not_all_the_same(self) -> None:
        import random

        with mock.patch.object(retry, "uniform", random.Random(7).uniform):
            items = self.waiting(1, "radarr")
            waits = {round((retry.try_again(items[0])["retry_after"] - retry.now()).total_seconds(), 2) for _ in range(20)}
        self.assertGreater(len(waits), 10)
        self.assertTrue(all(29.9 <= wait <= 33.1 for wait in waits), waits)

    def test_the_daily_asks_come_a_few_at_a_time_the_oldest_first(self) -> None:
        items = [
            # Each another film: of two copies only one is asked for.
            self.approved(item_id=n, year=1900 + 3 * n, status=ItemStatus.NO_MATCH, retry_count=100,
                          retry_after=kt.now() - timedelta(hours=n))
            for n in range(1, 26)
        ]
        run(scheduler._ask_for_releases())
        self.assertEqual({i.id for i in items if i.status is ItemStatus.APPROVED}, set(range(16, 26)))


# ---------------------------------------------------------------------------
# On a real database
# ---------------------------------------------------------------------------


@unittest.skipUnless(_throwaway_postgres(), "set MIGRATION_TEST_DSN to run this against a throwaway PostgreSQL")
class DoubtAgainstPostgresTests(unittest.TestCase):
    DATABASE = "doubt_probe"
    setUp, _drop = kt.RetryAgainstPostgresTests.setUp, kt.RetryAgainstPostgresTests._drop
    put, get = kt.RetryAgainstPostgresTests.put, kt.RetryAgainstPostgresTests.get

    async def failed(self) -> tuple[int, Download]:
        """An item whose Seerr request failed, and its live download."""
        item_id = await self.put(status=ItemStatus.DOWNLOADING)
        async with self.session() as session:
            dl = Download(
                media_item_id=item_id, status=DownloadStatus.DOWNLOADING, delivery_target="seerr", remote_id="31",
                created_torrent=True,
            )
            session.add(dl)
            await session.commit()
        return item_id, dl

    STATE = delivery.RemoteState(problem="Seerr could not hand the request on", failed_request=31)

    def test_two_at_once_ask_seerr_once(self) -> None:
        async def go():
            item_id, dl = await self.failed()
            asked = []

            async def slow(request_id):
                asked.append(request_id)
                await asyncio.sleep(0.3)

            with mock.patch.object(delivery, "client_for", lambda *_a: SimpleNamespace(retry=slow)):
                await asyncio.gather(*(delivery.ask_seerr_again(dl, self.STATE) for _ in range(5)))
            self.assertEqual(asked, [31])
            self.assertEqual((await self.get(item_id)).retry_count, 1)

        run(go())

    def test_a_silent_seerr_gives_the_try_back(self) -> None:
        async def go():
            item_id, dl = await self.failed()
            silent = SimpleNamespace(retry=mock.AsyncMock(
                side_effect=delivery.DeliveryError("Seerr did not answer in time", unanswered=True)))
            with mock.patch.object(delivery, "client_for", lambda *_a: silent), self.assertRaises(delivery.DeliveryError):
                await delivery.ask_seerr_again(dl, self.STATE)
            item = await self.get(item_id)
            self.assertEqual((item.retry_count, item.retry_after), (None, None))

        run(go())

    def test_a_person_can_reject_while_seerr_is_slow_and_the_request_goes(self) -> None:
        async def go():
            item_id, dl = await self.failed()
            started, answer = asyncio.Event(), asyncio.Event()

            async def slow(_request_id):
                started.set()
                await answer.wait()

            client = SimpleNamespace(retry=slow, remove=mock.AsyncMock())
            with (
                mock.patch.object(delivery, "client_for", lambda *_a: client),
                mock.patch.object(review, "async_session", self.session),
            ):
                asking = asyncio.create_task(delivery.ask_seerr_again(dl, self.STATE))
                await started.wait()
                # Seerr has not answered: the click does not wait for it.
                outcome = await asyncio.wait_for(review.reject_item(item_id), timeout=3)
                self.assertTrue(outcome.rejected)
                answer.set()
                await asking
            client.remove.assert_awaited_once_with(31)
            self.assertEqual((await self.get(item_id)).status, ItemStatus.REJECTED)

        run(go())

    def test_a_mark_at_a_target_the_type_left_ends(self) -> None:
        async def go():
            for started, kept in ((None, False), (kt.now(), True)):
                item_id = await self.put(title=f"Film {kept}")
                [ref] = await search_jobs._claim_approved_items(1)
                async with self.session() as session:
                    session.add(Download(
                        media_item_id=item_id, status=DownloadStatus.PENDING, delivery_target="radarr", remote_id="11",
                        created_torrent=True, started_at=started,
                    ))
                    await session.commit()
                with mock.patch.object(settings, "_config", config({"movie": "none"})):
                    self.assertEqual(await delivery.deliver(ref, download_client=None), delivery.NOT_DELIVERED)
                async with self.session() as session:
                    dl = (await session.execute(select(Download).where(Download.media_item_id == item_id))).scalar_one()
                self.assertEqual((dl.status, dl.created_torrent), (DownloadStatus.ERROR, kept))
                item = await self.get(item_id)
                self.assertEqual(item.status, ItemStatus.COMPLETED)
                self.assertEqual([r["text"].startswith("Radarr ") for r in item.reasons], [True, False])

        run(go())

    def test_an_item_deleted_while_seerr_is_slow_ends_quietly(self) -> None:
        async def go():
            item_id, dl = await self.failed()

            async def slow(_request_id):
                async with self.session() as session:
                    await session.delete(await session.get(MediaItem, item_id))
                    await session.commit()

            client = SimpleNamespace(retry=slow, remove=mock.AsyncMock())
            with mock.patch.object(delivery, "client_for", lambda *_a: client):
                self.assertEqual(await delivery.ask_seerr_again(dl, self.STATE), delivery.RemoteState())
            client.remove.assert_not_awaited()

        run(go())

    def test_the_daily_asks_are_capped_in_the_statement_too(self) -> None:
        async def go():
            for n in range(12):
                await self.put(
                    telegram_message_id=n, year=1900 + 3 * n, status=ItemStatus.NO_MATCH, retry_count=100,
                    retry_after=kt.now() - timedelta(hours=n + 1),
                )
            both = await asyncio.gather(delivery.ask_for_releases(), delivery.ask_for_releases())
            self.assertEqual(sum(both), 12)
            self.assertLessEqual(max(both), 10)

        run(go())

    def test_the_two_recoveries_at_start_never_take_the_same_item(self) -> None:
        async def go():
            markers = (None, OP_APPROVAL, OP_MANUAL_DOWNLOAD, OP_MANUAL_SEARCH, OP_RECHECK, OP_REPARSE, "Not delivered yet")
            await self.put()  # creates the tables
            async with self.session() as session:
                session.add_all(
                    MediaItem(
                        telegram_message_id=n, telegram_chat_id=-2, raw_text="Some Film", title="Some Film",
                        status=status, error_message=marker, reviewed_at=reviewed,
                    )
                    for n, (status, marker, reviewed) in enumerate(
                        itertools.product(ItemStatus, markers, (None, kt.now())))
                )
                await session.commit()

            async def rows():
                async with self.session() as session:
                    found = (await session.execute(MediaItem.__table__.select())).all()
                return {r.id: (r.status, r.error_message) for r in found}

            async def changed_by(step) -> set[int]:
                before = await rows()
                await step()
                return {i for i, row in (await rows()).items() if row != before[i]}

            queue: asyncio.Queue[int] = asyncio.Queue()
            ingest.set_queue(queue)
            self.addCleanup(ingest.set_queue, None)
            with mock.patch.object(pipeline, "async_session", self.session):
                async def requeue():
                    await pipeline.requeue_unfinished()

                async def recover():
                    await search_jobs._recover_interrupted_jobs()

                await requeue()
                queued = set(queue._queue)
                recovered = await changed_by(recover)
                again = await changed_by(requeue)
            self.assertTrue(queued and recovered)
            self.assertEqual(queued & recovered, set())
            # In the other order: nothing the worker recovered is taken by the pipeline either.
            self.assertEqual(again & recovered, set())

        run(go())


if __name__ == "__main__":
    unittest.main()
