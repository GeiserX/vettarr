"""One failed TMDB request is not "no such title".

A rate limit, a server error or a dropped connection gets one more attempt
inside a short deadline. When that fails too the data is missing, and the
policy decides what missing data means, once, as it always did.

The event loop here runs on a clock of its own: a wait moves the clock and
takes no time.
"""

import asyncio
import logging
import os
import unittest
from datetime import datetime, timezone
from unittest import mock

logging.disable(logging.CRITICAL)

for name, value in {
    "TELEGRAM_API_ID": "1",
    "TELEGRAM_API_HASH": "test",
    "TELEGRAM_PHONE": "+10000000000",
    "TELEGRAM_GROUP_ID": "-1",
    "TELEGRAM_BOT_TOKEN": "test",
    "TELEGRAM_OWNER_ID": "1",
    "TMDB_API_KEY": "test",
    "PROWLARR_URL": "http://prowlarr",
    "PROWLARR_API_KEY": "test",
    "QBITTORRENT_URL": "http://qbittorrent",
}.items():
    os.environ.setdefault(name, value)

import httpx

import policy_fixture
from vettarr import pipeline
from vettarr.checker import tmdb_client
from vettarr.checker.gather import base_signals
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.checker.policy import APPROVE, MISSING, REVIEW, WAIT, evaluate
from vettarr.checker.tmdb_client import MATCH_WITH_YEAR, MATCH_YEAR_DROPPED, TMDBClient
from vettarr.config.schema import Policy
from vettarr.models import ContentCheck, MediaItem, MediaType

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
KEY = "SECRETKEY123"
#: The most a retry may add to a lookup, its wait and its request together.
EXTRA_SECONDS = 3.0

FOUND = {"results": [{"id": 5, "title": "Example", "original_title": "Example",
                      "name": "Example", "original_name": "Example",
                      "release_date": "2024-05-01", "first_air_date": "2024-05-01"}]}
NOTHING = {"results": []}
FILM = {
    "title": "Example", "original_title": "Example", "release_date": "2024-05-01",
    "keywords": {"keywords": [{"name": "list-a-word"}]}, "external_ids": {"imdb_id": "tt5"},
}
SERIES = {
    "name": "Example", "original_name": "Example", "first_air_date": "2024-05-01",
    "keywords": {"results": [{"name": "list-a-word"}]}, "external_ids": {"imdb_id": "tt5"},
}


class FakeClockLoop(asyncio.SelectorEventLoop):
    """An event loop whose waits move its own clock instead of taking time."""

    def __init__(self) -> None:
        self.now = 0.0
        super().__init__()
        select = self._selector.select

        def skip(timeout=None):
            if timeout is None:
                raise AssertionError("the loop would wait for ever")
            self.now += max(0.0, timeout)
            return select(0)

        self._selector.select = skip

    def time(self) -> float:
        return self.now


class Tmdb:
    """Answers from a script, in order: a payload, a status, a response, an error, or a slow answer."""

    def __init__(self, *script) -> None:
        self.script = list(script)
        self.paths: list[str] = []
        self.params: list[dict] = []
        self.elapsed = None

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path.removeprefix("/3"))
        self.params.append(dict(request.url.params))
        step = self.script.pop(0)
        if isinstance(step, tuple):
            seconds, step = step
            await asyncio.sleep(seconds)
        if step is RuntimeError:
            raise step("broken")
        if isinstance(step, type) and issubclass(step, httpx.TransportError):
            raise step(f"could not reach {request.url}", request=request)
        if isinstance(step, int):
            return httpx.Response(step)
        return step if isinstance(step, httpx.Response) else httpx.Response(200, json=step)

    def client(self) -> TMDBClient:
        client = TMDBClient()
        client.__dict__["_api_key"] = KEY
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        return client

    def run(self, ask):
        """What ``ask(client)`` returns, with the seconds it took in ``elapsed``."""
        async def timed():
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                return await ask(self.client())
            finally:
                self.elapsed = loop.time() - started

        return asyncio.run(timed(), loop_factory=FakeClockLoop)

    def search(self, year=2024, media_type=MediaType.MOVIE):
        return self.run(lambda client: client.search("Example", year, media_type))

    def by_id(self, media_type=MediaType.MOVIE):
        return self.run(lambda client: client.by_id(5, media_type))


def limited(retry_after: str) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": retry_after})


def decide(result, when_data_missing: str):
    """The decision on a film under one keyword rule that asks for review."""
    policy = Policy.model_validate({
        "auto_approve": "on",
        "types": {"movie": {"mode": "rules", "when_data_missing": when_data_missing}},
        "rules": [{"id": "words", "check": "keyword", "matches_any": ["list-a-word"], "on_hit": "review"}],
    })
    cfg = policy_fixture.config().model_copy(update={"policy": policy})
    item = policy_fixture.item(created_at=NOW)
    snapshot = base_signals(
        item, cfg, tmdb=result, guide=None, book=None, book_looked_up=False,
        duplicate_of=None, twin_of=None, now=NOW,
    )
    return evaluate(item, snapshot, policy, now=NOW)


class RetryTests(unittest.TestCase):
    def test_a_rate_limited_film_is_still_held_by_its_keyword_rule(self) -> None:
        """Where missing data approves, one 429 used to approve the film."""
        tmdb = Tmdb(429, FOUND, FILM)
        decision = decide(tmdb.search(), "approve")
        self.assertEqual(decision.outcome, REVIEW)
        self.assertEqual([r.rule for r in decision.hits], ["words"])
        self.assertEqual(tmdb.paths, ["/search/movie", "/search/movie", "/movie/5"])

    def test_every_passing_failure_gets_a_second_attempt(self) -> None:
        for failure in (429, 500, 502, 503, 504, httpx.ReadTimeout, httpx.ConnectError,
                        httpx.RemoteProtocolError):
            with self.subTest(failure=failure):
                tmdb = Tmdb(failure, FOUND, FILM)
                result = tmdb.search()
                self.assertEqual((result.tmdb_id, result.match_mode), (5, MATCH_WITH_YEAR))
                self.assertFalse(result.lookup_failed)
                self.assertGreater(tmdb.elapsed, 0, "the second attempt follows a pause")
                self.assertLess(tmdb.elapsed, EXTRA_SECONDS)

    def test_a_failed_details_request_is_asked_again_and_the_search_is_not(self) -> None:
        for media_type, payload, kind in ((MediaType.MOVIE, FILM, "movie"), (MediaType.SERIES, SERIES, "tv")):
            with self.subTest(media_type=media_type):
                tmdb = Tmdb(FOUND, 503, payload)
                result = tmdb.search(media_type=media_type)
                self.assertEqual(result.keywords, ["list-a-word"])
                self.assertEqual(result.exact_title_hits, 1)
                self.assertEqual(tmdb.paths, [f"/search/{kind}", f"/{kind}/5", f"/{kind}/5"])

    def test_a_lookup_by_id_is_asked_again(self) -> None:
        for media_type, payload, kind in ((MediaType.MOVIE, FILM, "movie"), (MediaType.SERIES, SERIES, "tv")):
            with self.subTest(media_type=media_type):
                tmdb = Tmdb(429, payload)
                result = tmdb.by_id(media_type)
                self.assertEqual((result.tmdb_id, result.match_mode), (5, MATCH_WITH_YEAR))
                self.assertFalse(result.lookup_failed)
                self.assertEqual(tmdb.paths, [f"/{kind}/5"] * 2)

    def test_the_search_without_the_year_is_asked_again_as_it_was(self) -> None:
        for media_type, payload, year in (
            (MediaType.MOVIE, FILM, "year"), (MediaType.SERIES, SERIES, "first_air_date_year"),
        ):
            with self.subTest(media_type=media_type):
                tmdb = Tmdb(NOTHING, 502, FOUND, payload)
                result = tmdb.search(media_type=media_type)
                self.assertEqual((result.tmdb_id, result.match_mode), (5, MATCH_YEAR_DROPPED))
                self.assertEqual([year in params for params in tmdb.params], [True, False, False, False])

    def test_a_lookup_has_one_retry_and_not_one_per_request(self) -> None:
        tmdb = Tmdb(429, FOUND, 429, FILM)
        result = tmdb.search()
        self.assertIsNone(result.tmdb_id)
        self.assertTrue(result.lookup_failed)
        self.assertEqual(len(tmdb.paths), 3)

    def test_the_next_lookup_has_a_retry_of_its_own(self) -> None:
        tmdb = Tmdb(429, FILM, 429, FILM)

        async def twice(client):
            return [await client.by_id(5, MediaType.MOVIE) for _ in range(2)]

        self.assertEqual([r.tmdb_id for r in tmdb.run(twice)], [5, 5])


class RetryAfterTests(unittest.TestCase):
    def test_a_wait_that_fits_is_waited_out(self) -> None:
        tmdb = Tmdb(limited("2"), FOUND, FILM)
        self.assertEqual(tmdb.search().tmdb_id, 5)
        self.assertAlmostEqual(tmdb.elapsed, 2.0, places=2)

    def test_a_wait_that_does_not_fit_is_not_retried(self) -> None:
        for value in ("3", "60", "inf", "Fri, 31 Dec 9999 23:59:59 GMT"):
            with self.subTest(retry_after=value):
                tmdb = Tmdb(limited(value))
                result = tmdb.search()
                self.assertTrue(result.lookup_failed)
                self.assertEqual((len(tmdb.paths), tmdb.elapsed), (1, 0))

    def test_a_server_error_s_wait_is_honoured_too(self) -> None:
        tmdb = Tmdb(httpx.Response(503, headers={"Retry-After": "60"}))
        self.assertTrue(tmdb.search().lookup_failed)
        self.assertEqual(len(tmdb.paths), 1)

    def test_a_value_that_says_nothing_is_a_plain_retry(self) -> None:
        for value in ("soon", "0", "-5"):
            with self.subTest(retry_after=value):
                self.assertEqual(Tmdb(limited(value), FOUND, FILM).search().tmdb_id, 5)


class NoRetryTests(unittest.TestCase):
    def test_a_refusal_or_an_unknown_id_is_not_asked_again(self) -> None:
        for status in (400, 401, 403, 404, 501):
            with self.subTest(status=status):
                tmdb = Tmdb(status)
                self.assertIsNone(tmdb.by_id().tmdb_id)
                self.assertEqual((len(tmdb.paths), tmdb.elapsed), (1, 0))

    def test_no_match_is_an_answer(self) -> None:
        for year, asked in ((None, 1), (2024, 2)):
            for media_type in (MediaType.MOVIE, MediaType.SERIES):
                with self.subTest(year=year, media_type=media_type):
                    tmdb = Tmdb(*[NOTHING] * asked)
                    result = tmdb.search(year, media_type)
                    self.assertIsNone(result.tmdb_id)
                    self.assertFalse(result.lookup_failed)
                    self.assertEqual((len(tmdb.paths), tmdb.elapsed), (asked, 0))

    def test_only_an_unknown_id_counts_as_answered(self) -> None:
        self.assertFalse(Tmdb(404).by_id().lookup_failed)
        for status in (401, 403):
            with self.subTest(status=status):
                self.assertTrue(Tmdb(status).by_id().lookup_failed)
        self.assertTrue(Tmdb(httpx.Response(200, text="not json")).by_id().lookup_failed)

    def test_a_search_that_is_not_found_is_no_answer(self) -> None:
        """TMDB answers a search that finds nothing with an empty list, never a 404."""
        for media_type in (MediaType.MOVIE, MediaType.SERIES):
            with self.subTest(media_type=media_type):
                self.assertTrue(Tmdb(404).search(media_type=media_type).lookup_failed)

    def test_an_answer_without_results_still_searches_without_the_year(self) -> None:
        """A match found that way is never confirmed, so a person can still be asked."""
        for media_type, payload in ((MediaType.MOVIE, FILM), (MediaType.SERIES, SERIES)):
            for answer in ({}, {"results": None}):
                with self.subTest(media_type=media_type, answer=answer):
                    result = Tmdb(answer, FOUND, payload).search(media_type=media_type)
                    self.assertEqual((result.tmdb_id, result.match_mode), (5, MATCH_YEAR_DROPPED))

    def test_a_cancelled_lookup_stops_at_once(self) -> None:
        """During the first request, during the pause, and during the second request."""
        for label, script, after, asked in (
            ("first request", [(10, FOUND)], 1.0, 1),
            ("pause", [limited("2")], 1.0, 1),
            ("second request", [limited("1"), (10, FOUND)], 2.0, 2),
        ):
            with self.subTest(during=label):
                tmdb = Tmdb(*script)

                async def cancelled(client, after=after):
                    task = asyncio.ensure_future(client.search("Example", 2024, MediaType.MOVIE))
                    await asyncio.sleep(after)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                tmdb.run(cancelled)
                self.assertEqual(len(tmdb.paths), asked)
                self.assertAlmostEqual(tmdb.elapsed, after, places=2)


class BothFailTests(unittest.TestCase):
    def test_the_policy_decides_on_the_missing_data(self) -> None:
        for says, outcome in (("approve", APPROVE), ("review", REVIEW), ("wait", WAIT)):
            with self.subTest(when_data_missing=says):
                tmdb = Tmdb(429, 503)
                result = tmdb.search()
                self.assertTrue(result.lookup_failed)
                self.assertEqual(len(tmdb.paths), 2)
                decision = decide(result, says)
                self.assertEqual(decision.outcome, outcome)
                self.assertEqual([r.rule for r in decision.reasons if r.kind == MISSING], ["words"])

    def test_a_second_attempt_that_hangs_ends_at_the_deadline(self) -> None:
        for retry_after in (None, "2"):
            with self.subTest(retry_after=retry_after):
                first = 429 if retry_after is None else limited(retry_after)
                tmdb = Tmdb(first, (60, FOUND))
                self.assertTrue(tmdb.search().lookup_failed)
                self.assertAlmostEqual(tmdb.elapsed, EXTRA_SECONDS, places=2)

    def test_a_kept_match_survives_a_lookup_that_failed_twice(self) -> None:
        tmdb = Tmdb(429, 429)
        stored = ContentCheck(media_item_id=1, tmdb_id=603, imdb_id="tt603")
        item = MediaItem(id=1, title="Example", year=2024, media_type=MediaType.MOVIE, raw_text="Example (2024)")
        session = mock.Mock(
            execute=mock.AsyncMock(return_value=mock.Mock(scalar_one_or_none=lambda: stored)),
            commit=mock.AsyncMock(),
        )

        async def recheck(client):
            with (
                mock.patch.object(pipeline, "tmdb_client", client),
                mock.patch.object(pipeline, "fetch_parents_guide", mock.AsyncMock(return_value=ParentsGuide())),
            ):
                await pipeline._run_content_check(session, item, keep_match=True)

        with self.assertRaises(pipeline.LookupMissed):
            tmdb.run(recheck)
        self.assertEqual((stored.tmdb_id, stored.imdb_id), (603, "tt603"))
        self.assertEqual(len(tmdb.paths), 2)
        session.commit.assert_not_awaited()


class KeyTests(unittest.TestCase):
    def test_the_second_failure_does_not_carry_the_first(self) -> None:
        """A chained error would bring the first address, and the key in it, into a traceback."""
        for second in (503, httpx.ReadTimeout, RuntimeError, (60, FOUND)):
            with self.subTest(second=second):
                async def ask(client):
                    with self.assertRaises(Exception) as caught:
                        await client._get("/movie/5", {"api_key": KEY})
                    return caught.exception

                error = Tmdb(429, second).run(ask)
                while error is not None:
                    self.assertNotIsInstance(error.__context__, (httpx.HTTPStatusError, TimeoutError))
                    error = error.__context__

    def test_no_failure_puts_the_key_in_the_log(self) -> None:
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        for label, script, says in (
            ("two answers", [429, 503], "HTTP 503"),
            ("two dropped connections", [httpx.ConnectError, httpx.ReadTimeout], "ReadTimeout"),
            ("a hang", [429, (60, FOUND)], "HTTP 429"),
            ("a second attempt that breaks", [429, RuntimeError], "failed"),
            ("an unreadable second answer", [429, httpx.Response(200, text="not json")], "failed"),
        ):
            for ask in (Tmdb.search, Tmdb.by_id):
                with self.subTest(label, ask=ask.__name__):
                    with self.assertLogs(tmdb_client.log, level="DEBUG") as logs:
                        ask(Tmdb(*script))
                    formatter = logging.Formatter()
                    text = "\n".join(formatter.format(record) for record in logs.records)
                    self.assertNotIn(KEY, text)
                    self.assertIn(says, text)
                    self.assertEqual(len(logs.records), 1)


if __name__ == "__main__":
    unittest.main()
