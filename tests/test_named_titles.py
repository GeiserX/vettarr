"""A link names its title: by its id, through an outage, and as it was sent.

TMDB is a table of paths here, asked by intake and by the content check alike,
so a test sees which record was judged and not which function was called.
"""

import asyncio
import contextlib
import logging
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
from telethon.extensions import markdown
from telethon.tl.types import (
    MessageEntityBold,
    MessageEntityCode,
    MessageEntityPre,
    MessageEntityTextUrl,
)

import policy_fixture
import test_actions
import test_pipeline_auto_approve as auto
import test_sources as sources
from test_sources import CLUB, GROUP, HASH, INBOX_USER_CHAT, REVIEWER, STRANGER

from vettarr import actions, ingest, pipeline, seerr_source
from vettarr.bot import handlers
from vettarr.checker import gather
from vettarr.checker.policy import APPROVE, IDENTITY, REVIEW, WAIT, evaluate, unread_torrent
from vettarr.checker.tmdb_client import TMDBClient, TMDBResult
from vettarr.config.schema import Policy
from vettarr.ingester import telegram_reader
from vettarr.models import ContentCheck, ItemStatus, MediaItem, MediaType
from vettarr.searcher import search_service
from vettarr.web import cards

logging.disable(logging.CRITICAL)

NAMED, NAMESAKE, SHOW = 22, 11, 33
WRONG_HOSTS = (
    "https://evil.example/themoviedb.org/movie/%d", "https://notthemoviedb.org/movie/%d",
    "https://not-themoviedb.org/movie/%d", "https://user@themoviedb.org/movie/%d",
    "https://evil.example/?u=themoviedb.org/movie/%d", "https://evil.example/#themoviedb.org/movie/%d",
    "https://evil.example/a,themoviedb.org/movie/%d", "evil.example?u=themoviedb.org/movie/%d",
    "https://evil.example/?url=https://www.themoviedb.org/movie/%d", "https://evil.example/https://themoviedb.org/movie/%d",
    "evil.example#themoviedb.org/movie/%d", "https://web.archive.org/web/2025/https://themoviedb.org/movie/%d",
    "redirect.example/?u=https://themoviedb.org/movie/%d", "redirect.example/https://themoviedb.org/movie/%d",
    "https://evil.example/a:https://themoviedb.org/movie/%d", "10.0.0.1/?u=https://themoviedb.org/movie/%d",
    "10.0.0.1:8080/https://themoviedb.org/movie/%d", "//10.0.0.1/https://themoviedb.org/movie/%d",
    "localhost:8080/https://themoviedb.org/movie/%d", "evil.xn--p1ai/?u=https://themoviedb.org/movie/%d",
    "https://evil.example/wiki/Foo_(bar)https://themoviedb.org/movie/%d",
)
FILM_LINK = f"https://www.themoviedb.org/movie/{NAMED}-harbour-light"
SHOW_LINK = f"https://www.themoviedb.org/tv/{SHOW}"
IMDB_LINK = "https://www.imdb.com/title/tt7654321/"
TRACKER_LINK = "https://tracker-a.example/details.php?id=42"
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Some.Film.2024.1080p.WEB-DL.x264-GRP"
CARD = "Some.Film.2024.1080p.WEB-DL.x264-GRP\n4.2 GB"


def film(tmdb_id: int, *keywords: str) -> dict:
    return {
        "id": tmdb_id, "title": "Harbour Light", "original_title": "Harbour Light", "release_date": "2024-05-01",
        "keywords": {"keywords": [{"name": k} for k in keywords]}, "external_ids": {"imdb_id": f"tt{tmdb_id:07d}"},
    }


RECORDS = {
    f"/movie/{NAMED}": film(NAMED, "list-a-word"),
    f"/movie/{NAMESAKE}": film(NAMESAKE, "sailing"),
    f"/tv/{SHOW}": {"id": SHOW, "name": "Harbour Watch", "original_name": "Harbour Watch", "first_air_date": "2020-01-01"},
    "/find/tt7654321": {"movie_results": [film(NAMED)], "tv_results": []},
    "/find/81189": {"movie_results": [], "tv_results": [{"id": SHOW, "name": "Harbour Watch", "first_air_date": "2020-01-01"}]},
    "/find/tt0000001": {"movie_results": [], "tv_results": []},
    # What a search by name answers: the namesake first.
    "/search/movie": {"results": [film(NAMESAKE)]},
    "/search/multi": {"results": [{"media_type": "movie", **film(NAMESAKE)}]},
}


class Tmdb:
    """TMDB for intake and for the content check. ``down`` is what it answers instead, while set."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.down: int | type[Exception] | httpx.Response | None = None

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/3")
        self.paths.append(path)
        if isinstance(self.down, int):
            return httpx.Response(self.down)
        if isinstance(self.down, httpx.Response):
            return self.down
        if self.down is not None:
            raise self.down("no answer", request=request)
        return httpx.Response(200, json=RECORDS[path]) if path in RECORDS else httpx.Response(404)


class LinkCase(test_actions.ActionTestCase):
    """Intake and the pipeline over one store of rows and one TMDB."""

    def setUp(self) -> None:
        super().setUp()
        self.tmdb = Tmdb()
        real = httpx.AsyncClient

        def client(**kwargs):
            return real(**{**kwargs, "transport": httpx.MockTransport(self.tmdb.answer)})

        checker = TMDBClient()
        checker.__dict__["_api_key"] = "k"
        checker._client = client()
        self.cfg = sources.config(
            integrations={
                "prowlarr": {"enabled": "on", "url": "http://prowlarr.invalid", "api_key": "k"},
                "tmdb": {"api_key": "k"},
            },
            providers=[{
                "key": "tracker-a", "base_url": "https://tracker-a.example",
                "auth": {"from": "cookie_file", "cookie_file": "/nonexistent/cookies.txt"},
                "links": [{
                    "pattern": r"details\.php\?id=(?P<id>\d+)", "download_url": "{base}/download.php?id={id}",
                    "examples": [{"url": TRACKER_LINK, "id": "42"}],
                }],
            }],
        )
        #: What the tracker hands over; None is a session that is down.
        self.torrent: bytes | None = None
        tracker = mock.Mock(fetch_torrent=lambda _url: self.torrent)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            mock.patch.object(ingest, "TORRENTS_DIR", pathlib.Path(tmp.name)),
            mock.patch.object(ingest.settings, "_config", self.cfg),
            mock.patch.object(ingest.httpx, "AsyncClient", client),
            mock.patch.object(search_service, "_with_session", mock.AsyncMock(return_value=tracker)),
            mock.patch.object(pipeline, "async_session", self.store.session),
            mock.patch.object(pipeline, "tmdb_client", checker),
            mock.patch.object(pipeline, "fetch_parents_guide", mock.AsyncMock(side_effect=lambda _id: auto.full_guide())),
            mock.patch.object(pipeline, "_check_duplicate", mock.AsyncMock(return_value=None)),
            mock.patch.object(pipeline, "_check_in_flight_twin", mock.AsyncMock(return_value=None)),
            mock.patch.object(pipeline, "_now", lambda: auto.NOW),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def send(self, text: str, source: str = "inbox", **message) -> tuple[ingest.IngestResult, dict | None]:
        """What ``ingest`` answers and the row it writes."""
        chat = {"inbox": INBOX_USER_CHAT, "films": GROUP, "club": CLUB}[source]
        with sources.Harness(self.cfg) as h:
            result = h.run(source, ingest.Incoming(chat, 7, text, REVIEWER, **message))
            self.queued = not h.queue.empty()
        return result, (h.inserted[0] if h.inserted else None)

    def item(self, text: str) -> MediaItem:
        """The item a message became, in the store."""
        _result, values = self.send(text)
        return self.store.put(MediaItem(**{
            "id": 77, "created_at": auto.NOW, "media_type": MediaType.UNKNOWN, "external_links": [], **values,
        }))

    @contextlib.contextmanager
    def policy(self, missing: str = "review"):
        """One keyword rule that asks a person, so which record was read decides the outcome."""
        policy = Policy.model_validate({
            "auto_approve": "on",
            "types": {t: {"mode": "rules", "when_data_missing": missing} for t in ("movie", "series")},
            "rules": [{"id": "words", "check": "keyword", "matches_any": ["list-a-word"], "on_hit": "review"}],
        })
        with mock.patch.object(ingest.settings, "_config", self.cfg.model_copy(update={"policy": policy})):
            yield

    def process(self, item: MediaItem, missing: str = "review") -> MediaItem:
        with self.policy(missing):
            asyncio.run(pipeline.process_item(item.id))
        return item

    def reparse(self) -> int:
        with self.policy():
            return asyncio.run(pipeline.reprocess_failed())


class NamedByIdTests(LinkCase):
    def test_the_id_a_link_resolves_to_is_kept(self) -> None:
        for link, tmdb_id, kind in (
            (FILM_LINK, NAMED, MediaType.MOVIE),
            (SHOW_LINK, SHOW, MediaType.SERIES),
            (IMDB_LINK, NAMED, MediaType.MOVIE),
            ("https://thetvdb.com/?tab=series&id=81189", SHOW, MediaType.SERIES),
        ):
            with self.subTest(link=link):
                _result, values = self.send(link)
                self.assertEqual((values.get("named_tmdb_id"), values["media_type"]), (tmdb_id, kind))

    def test_a_title_that_was_searched_for_or_named_itself_keeps_no_id(self) -> None:
        async def fetch():
            return sources.torrent("Some.Film.2024.1080p.WEB-DL.x264-GRP")

        for what, text, sent in (
            ("tvdb slug", "https://thetvdb.com/series/harbour-light", {}),
            ("typed title", "Harbour Light 2024", {}),
            ("release card", f"{CARD}\n{FILM_LINK}", {}),
            ("magnet", f"{MAGNET}\n{FILM_LINK}", {}),
            ("torrent", FILM_LINK, {"document_name": "x.torrent", "fetch_document": fetch}),
        ):
            with self.subTest(what=what):
                result, values = self.send(text, **sent)
                self.assertEqual(result.outcome, "added")
                self.assertIsNone(values.get("named_tmdb_id"))

    def test_the_named_record_is_judged_and_not_its_namesake(self) -> None:
        """The search answers a clean film of the same name and year, which was approved."""
        for link in (FILM_LINK, IMDB_LINK):
            with self.subTest(link=link):
                item = self.process(self.item(link))
                self.assertEqual((item.status, item.policy_outcome), (ItemStatus.PENDING_REVIEW, REVIEW))
                self.assertEqual(self.store.all(ContentCheck)[-1].tmdb_id, NAMED)
                self.assertNotIn("/search/movie", self.tmdb.paths)

    def test_a_recheck_reads_the_same_record(self) -> None:
        item = self.item(FILM_LINK)
        self.process(item)
        item.status = ItemStatus.AWAITING_DATA
        self.tmdb.paths.clear()
        with self.policy():
            asyncio.run(pipeline.recheck_waiting_items())
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.assertEqual(self.tmdb.paths, [f"/movie/{NAMED}"])

    def test_a_searched_title_is_still_searched_for(self) -> None:
        self.process(self.item(CARD.replace("Some.Film", "Harbour.Light")))
        self.assertIn("/search/movie", self.tmdb.paths)

    def test_a_seerr_request_keeps_its_own_id(self) -> None:
        item = self.store.put(MediaItem(
            id=77, title="Harbour Light", year=2024, media_type=MediaType.MOVIE, raw_text=FILM_LINK,
            origin_key="seerr:requests:5", named_tmdb_id=NAMESAKE,
        ))
        with mock.patch.object(pipeline.seerr_api, "request_of", return_value=5), self.policy():
            asyncio.run(pipeline._run_content_check(self.store.session(), item))
        self.assertEqual(self.tmdb.paths, [f"/movie/{NAMED}"])

    def test_a_named_title_is_not_doubted(self) -> None:
        """TMDB may have renamed or redated it since: the id is what was asked for."""
        record = TMDBResult(tmdb_id=NAMED, title="Luz del Puerto", original_title="Luz del Puerto", year=2021, keywords=["x"])
        for named, outcome in ((NAMED, APPROVE), (None, REVIEW), (NAMESAKE, REVIEW)):
            with self.subTest(named=named), self.policy():
                cfg = ingest.settings.config
                item = policy_fixture.item(title="Harbour Light", year=2024, created_at=auto.NOW)
                item.named_tmdb_id = named
                snapshot = gather.base_signals(
                    item, cfg, tmdb=record, guide=None, book=None, book_looked_up=False,
                    duplicate_of=None, twin_of=None, now=auto.NOW,
                )
                decision = evaluate(item, snapshot, cfg.policy, now=auto.NOW)
                self.assertEqual(decision.outcome, outcome)
                self.assertEqual(IDENTITY in {r.kind for r in decision.reasons}, outcome == REVIEW)


class NoAnswerTests(LinkCase):
    def test_the_reason_says_tmdb_did_not_answer(self) -> None:
        item = policy_fixture.item(title="Harbour Light", year=None, media_type=MediaType.SERIES)
        for failed in (True, False):
            tmdb = TMDBResult(lookup_failed=failed)
            said = {
                **gather.title_signals(tmdb), **gather.guide_signals(None, tmdb), **gather.series_signals(tmdb, item),
            }
            why = {v["missing"] for k, v in said.items() if k != "season_complete"}
            with self.subTest(failed=failed):
                if failed:
                    self.assertEqual(why, {"TMDB did not answer"})
                else:
                    self.assertEqual(why, {"no TMDB match", "no TMDB match with an IMDb id"})

    def test_tmdb_switched_off_is_not_an_outage(self) -> None:
        cfg = sources.config()
        said = gather.base_signals(
            policy_fixture.item(year=None), cfg, tmdb=TMDBResult(lookup_failed=True), guide=None, book=None,
            book_looked_up=False, duplicate_of=None, twin_of=None, now=auto.NOW,
        )
        self.assertNotIn("TMDB did not answer", str(said))

    def test_the_policy_decides_as_configured_and_says_why(self) -> None:
        for missing, outcome in (("approve", APPROVE), ("review", REVIEW), ("wait", WAIT)):
            with self.subTest(when_data_missing=missing):
                item = self.item(CARD)
                broken = SimpleNamespace(search=mock.AsyncMock(side_effect=RuntimeError("broken")))
                with mock.patch.object(pipeline, "tmdb_client", broken):
                    self.process(item, missing)
                self.assertEqual(item.policy_outcome, outcome)
                self.assertIn("keyword: TMDB did not answer", item.auto_reasons)

    def test_a_rerun_does_not_claim_there_is_no_match(self) -> None:
        self.assertNotIn("no match", actions.RERUN_NO_MATCH)


class KeptLinkTests(LinkCase):
    """A link that could not be looked up for a moment is not chat."""

    def assert_kept(self, result, values) -> None:
        self.assertEqual((result.outcome, values["status"]), ("added", ItemStatus.PARSE_FAILED))
        self.assertIn("/reparse", values["error_message"])
        self.assertIn(values["error_message"], result.reply())
        self.assertNotIn("reading it now", result.reply())
        self.assertFalse(self.queued)

    def test_a_tmdb_failure_keeps_the_link(self) -> None:
        for down in (429, 503, 401, httpx.ConnectError, httpx.Response(200, text="<html>")):
            for link in (FILM_LINK, IMDB_LINK, "https://thetvdb.com/series/harbour-light"):
                with self.subTest(down=down, link=link):
                    self.tmdb.down = down
                    result, values = self.send(link)
                    self.assert_kept(result, values)
                    self.assertIn("TMDB did not answer", values["error_message"])

    def test_a_tracker_session_that_is_down_keeps_the_link(self) -> None:
        for source in ("inbox", "films"):
            with self.subTest(source=source):
                result, values = self.send(TRACKER_LINK, source)
                self.assert_kept(result, values)
                self.assertNotIn("tracker-a", values["error_message"])

    def test_the_item_page_says_it(self) -> None:
        self.tmdb.down = 429
        self.assertIn("TMDB did not answer", cards.Card(self.item(FILM_LINK)).failed)

    def test_what_was_no_title_before_is_none_now(self) -> None:
        for what, text in (
            ("an id TMDB does not know", "https://www.themoviedb.org/movie/999"),
            ("an id that finds nothing", "https://www.imdb.com/title/tt0000001/"),
            ("a link nothing reads", "https://elsewhere.example/page/1"),
            ("a page of the tracker that is no torrent", "https://tracker-a.example/forum.php?id=1"),
        ):
            with self.subTest(what=what):
                _result, values = self.send(text)
                self.assertEqual(values["status"], ItemStatus.PENDING_PARSE)
                self.assertNotIn("error_message", values)

    def test_with_tmdb_off_nothing_is_asked_or_kept(self) -> None:
        self.cfg = sources.config()
        with mock.patch.object(ingest.settings, "_config", self.cfg):
            _result, values = self.send(FILM_LINK)
        self.assertEqual((values["status"], self.tmdb.paths), (ItemStatus.PENDING_PARSE, []))

    def test_a_torrent_whose_type_tmdb_cannot_name_is_an_item_as_before(self) -> None:
        self.tmdb.down = 429
        self.torrent = sources.torrent("Harbour Light")
        _result, values = self.send(TRACKER_LINK)
        self.assertEqual((values["status"], values["title"]), (ItemStatus.PENDING_PARSE, "Harbour Light"))

    def test_seerr_still_waits_for_its_next_poll(self) -> None:
        self.tmdb.down = 429
        request = {"id": 5, "status": 1, "type": "movie", "media": {"tmdbId": NAMED}, "requestedBy": {"id": 1}}
        source = SimpleNamespace(key="requests")
        with (
            mock.patch.object(seerr_source.ingest, "sender_allowed", return_value=True),
            mock.patch.object(seerr_source, "_known", mock.AsyncMock(return_value=None)),
        ):
            self.assertEqual(asyncio.run(seerr_source.take(source, request, self.cfg)), "skipped")


class ReparseTests(LinkCase):
    def kept(self, link: str) -> MediaItem:
        self.tmdb.down = 429
        item = self.item(link)
        self.assertEqual(item.status, ItemStatus.PARSE_FAILED)
        return item

    def test_it_resolves_the_link_again(self) -> None:
        item = self.kept(FILM_LINK)
        self.tmdb.down = None
        self.assertEqual(self.reparse(), 1)
        self.assertEqual((item.title, item.year, item.named_tmdb_id), ("Harbour Light", 2024, NAMED))
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.assertNotIn("/search/movie", self.tmdb.paths)
        self.assertEqual(item.error_message, "keyword: list-a-word")

    def test_a_decision_taken_while_the_link_is_read_stands(self) -> None:
        """What the link brought was written over it, whatever the item had become."""
        for answer in ({"status": ItemStatus.PENDING_REVIEW}, {"title": "Harbour Light", "named_tmdb_id": NAMED}):
            with self.subTest(answer=answer):
                item = self.kept(FILM_LINK)

                async def read(*_args, **_kwargs):
                    item.status, item.error_message = ItemStatus.REJECTED, None
                    return answer

                with (
                    mock.patch.object(pipeline, "read_link_again", read),
                    mock.patch.object(pipeline, "held_for_review", mock.AsyncMock()) as push,
                ):
                    self.reparse()
                self.assertEqual((item.status, item.title), (ItemStatus.REJECTED, None))
                push.assert_not_awaited()

    def test_an_outage_that_lasts_keeps_it_with_its_reason(self) -> None:
        item = self.kept(FILM_LINK)
        said = item.error_message
        for _ in range(2):
            self.reparse()
            self.assertEqual((item.status, item.error_message), (ItemStatus.PARSE_FAILED, said))
        self.tmdb.down = None
        self.reparse()
        self.assertEqual(item.named_tmdb_id, NAMED)

    def test_a_tracker_link_is_fetched_again(self) -> None:
        item = self.kept(TRACKER_LINK)
        self.tmdb.down = None
        self.torrent = sources.torrent("Harbour.Light.2024.1080p.WEB-DL.x264-GRP")
        self.reparse()
        self.assertEqual((item.title, item.year, item.named_tmdb_id), ("Harbour Light", 2024, None))
        self.assertEqual(item.external_links, [TRACKER_LINK])
        self.assertTrue(item.raw_text.startswith("Harbour.Light.2024"))

    def test_a_torrent_too_large_to_check_still_waits_for_a_person(self) -> None:
        item = self.kept(TRACKER_LINK)
        self.torrent = sources.torrent("Some.Film.2024.1080p.WEB-DL.x264-GRP", ["a.mkv", "b.mkv"])
        with (
            mock.patch.object(ingest.bencode, "MAX_NODES", 10),
            mock.patch.object(pipeline, "held_for_review", mock.AsyncMock()) as push,
        ):
            self.reparse()
        self.assertEqual((item.status, item.title), (ItemStatus.PENDING_REVIEW, "Some Film"))
        self.assertIn("more entries", unread_torrent(item.reasons))
        self.assertEqual(item.external_links, [TRACKER_LINK])
        self.assertIsNone(item.error_message)
        push.assert_awaited_once_with(item.id)

    def test_a_dry_run_does_not_lose_it(self) -> None:
        item = self.kept(TRACKER_LINK)
        with mock.patch.object(search_service.dryrun, "active", return_value=True):
            self.reparse()
        self.assertEqual(item.status, ItemStatus.PARSE_FAILED)
        self.assertIn(item.error_message, ingest.LINK_NOT_READ)

    def test_another_unread_post_is_not_named_by_a_link_in_it(self) -> None:
        """A torrent's name with no type in it, posted beside a link: the name was the title."""
        item = self.store.put(MediaItem(
            id=77, created_at=auto.NOW, raw_text=f"Harbour\n{FILM_LINK}", media_type=MediaType.UNKNOWN,
            status=ItemStatus.PARSE_FAILED, source_key="inbox", telegram_chat_id=INBOX_USER_CHAT, telegram_message_id=7,
        ))
        self.reparse()
        self.assertEqual((item.status, item.named_tmdb_id), (ItemStatus.PARSE_FAILED, None))
        self.assertEqual(self.tmdb.paths, [])


class TransferTests(LinkCase):
    def test_a_failed_download_is_raised_and_the_caption_is_not_searched(self) -> None:
        for fetch in (mock.AsyncMock(side_effect=ConnectionError("cut")), mock.AsyncMock(return_value=None)):
            for text in ("", "Harbour Light 2024"):
                with self.subTest(text=text), self.assertRaises(ingest.TransferFailed):
                    self.send(text, document_name="x.torrent", fetch_document=fetch)
        self.assertEqual(self.tmdb.paths, [])

    def test_a_file_that_arrives_and_is_no_torrent_stays_ignored(self) -> None:
        fetch = mock.AsyncMock(return_value=b"<html>")
        result, values = self.send("", document_name="x.torrent", fetch_document=fetch)
        self.assertEqual((result.outcome, values), ("skipped", None))

    def test_the_reader_tries_again_before_the_next_message(self) -> None:
        """Were message 6 an item while 5 is lost, the next start would begin after both."""
        def message(message_id, document=None):
            return SimpleNamespace(
                chat_id=GROUP, id=message_id, text="" if document else CARD, entities=None, sender_id=REVIEWER,
                fwd_from=None, document=document, file=SimpleNamespace(name="x.torrent", size=99), photo=None,
            )

        client = mock.MagicMock()
        client.download_media = mock.AsyncMock(side_effect=[
            ConnectionError("cut"), sources.torrent("Harbour.Light.2024.1080p.WEB-DL.x264-GRP"),
        ])
        with mock.patch.object(telegram_reader, "TelegramClient", return_value=client):
            reader = telegram_reader.TelegramIngester([])
        reader.client = client

        async def read(source):
            for msg in (message(5, object()), message(6)):
                await reader._handle_or_skip(source, msg)

        with (
            sources.Harness(self.cfg) as h,
            mock.patch.object(telegram_reader.asyncio, "sleep", mock.AsyncMock()) as pause,
        ):
            asyncio.run(read(h.source("films")))
        pause.assert_awaited_once()
        self.assertEqual([v["telegram_message_id"] for v in h.inserted], [5, 6])

    def _bot_gets(self, chat_type: str, chat_id: int, text: str | None = None, **outcome):
        message = SimpleNamespace(
            text=text, caption=None, entities=None, caption_entities=None, forward_origin=None,
            document=None, chat_id=chat_id, message_id=3, reply_text=mock.AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message, effective_user=SimpleNamespace(id=REVIEWER),
            effective_chat=SimpleNamespace(id=chat_id, type=chat_type, username=None),
        )
        with mock.patch.object(ingest, "ingest", mock.AsyncMock(**outcome)):
            asyncio.run(handlers.on_message(update, None))
        return message.reply_text

    def test_the_bot_asks_for_the_file_again_in_private_only(self) -> None:
        failed = {"side_effect": ingest.TransferFailed("cut")}
        reply = self._bot_gets("private", INBOX_USER_CHAT, **failed)
        self.assertIn("send it again", reply.await_args.args[0])
        self._bot_gets("supergroup", CLUB, **failed).assert_not_awaited()

    def test_the_reply_says_when_only_one_of_several_was_taken(self) -> None:
        added = {"return_value": ingest.IngestResult("added", "id_link", item_id=4, title="Harbour Light")}
        other = MAGNET.replace("a" * 40, "b" * 40)
        for text, several in (
            (f"{FILM_LINK}\nhttps://www.themoviedb.org/movie/{NAMESAKE}", True),
            (f"{MAGNET}\n{other}", True),
            (f"{FILM_LINK}\n{FILM_LINK}", False),
            (f"{FILM_LINK}\n{IMDB_LINK}", False),  # one title on two sites
            (MAGNET, False),
            (f"{MAGNET}\n{MAGNET.replace('magnet:', 'MAGNET:')}", False),
            ("https://www.imdb.com/title/tt7654321/ https://www.IMDB.com/es-es/title/tt7654321/", False),
            ("https://thetvdb.com/?tab=series&id=81189 https://thetvdb.com/series/81189", False),
            ("https://thetvdb.com/series/show-a https://thetvdb.com/series/show-b", True),
            (f"{TRACKER_LINK} {TRACKER_LINK}", False),
            (f"{TRACKER_LINK} {TRACKER_LINK}7", True),
        ):
            with self.subTest(text=text):
                said = self._bot_gets("private", INBOX_USER_CHAT, text, **added).await_args.args[0]
                self.assertTrue(said.startswith("Added: Harbour Light"))
                self.assertEqual("Only one item" in said, several)


class MagnetTextTests(unittest.TestCase):
    """Telethon renders a message as Markdown; its delimiters are not part of a magnet."""

    def read(self, raw: str, entities) -> str:
        message = SimpleNamespace(
            chat_id=GROUP, id=9, raw_text=raw, text=markdown.unparse(raw, entities), entities=entities,
            sender_id=STRANGER, fwd_from=None, document=None,
        )
        return telegram_reader.incoming(message, client=None).text

    def magnets(self, text: str) -> list[str]:
        return ingest._MAGNET.findall(text)

    def test_formatting_adds_nothing_to_a_magnet(self) -> None:
        for before in ("", "\U0001f3ac "):  # an emoji counts twice in Telegram's offsets
            raw = f"{before}Take this\n{MAGNET}\nThanks"
            start = len((before + "Take this\n").encode("utf-16-le")) // 2
            whole = len(raw.encode("utf-16-le")) // 2
            for what, entities in (
                ("code", [MessageEntityCode(start, len(MAGNET))]),
                ("block", [MessageEntityPre(start, len(MAGNET), "")]),
                ("bold", [MessageEntityBold(start, len(MAGNET))]),
                ("bold over the whole post", [MessageEntityBold(0, whole)]),
                ("bold inside it", [MessageEntityBold(start + 8, 12)]),
                ("bold and code", [MessageEntityBold(start, len(MAGNET)), MessageEntityCode(start, len(MAGNET))]),
                ("bold right after it", [MessageEntityBold(start + len(MAGNET), 7)]),
            ):
                with self.subTest(what=what, before=before):
                    self.assertEqual(self.magnets(self.read(raw, entities)), [MAGNET])

    def test_two_magnets_and_the_characters_a_person_typed_stay(self) -> None:
        odd = f"magnet:?xt=urn:btih:{HASH}&dn=Some_Film_*`"
        raw = f"{odd} {MAGNET}"
        text = self.read(raw, [MessageEntityCode(0, len(raw))])
        self.assertEqual(self.magnets(text), [odd, MAGNET])

    def test_a_magnet_behind_a_word_is_the_one_that_was_linked(self) -> None:
        hidden = MAGNET.replace("a" * 40, "b" * 40)
        self.assertEqual(self.read("Get it here", [MessageEntityTextUrl(0, 6, hidden)]), f"Get it here\n{hidden}")
        text = self.read(f"Get it here\n{MAGNET}", [MessageEntityTextUrl(0, 6, hidden), MessageEntityBold(7, 4)])
        self.assertEqual(self.magnets(text), [MAGNET, hidden])
        self.assertIn("**here**", text)

    def test_a_magnet_that_labels_a_link_keeps_the_link(self) -> None:
        text = self.read(MAGNET, [MessageEntityTextUrl(0, len(MAGNET), TRACKER_LINK)])
        self.assertEqual(text, f"{MAGNET}\n{TRACKER_LINK}")

    def test_the_rest_of_the_post_is_as_it_was(self) -> None:
        raw = f"Some Film (2024)\nDetails\n{MAGNET}"
        entities = [
            MessageEntityBold(0, 16), MessageEntityTextUrl(17, 7, TRACKER_LINK), MessageEntityCode(25, len(MAGNET)),
        ]
        self.assertEqual(
            self.read(raw, entities), f"**Some Film (2024)**\n[Details]({TRACKER_LINK})\n{MAGNET}",
        )
        card = "Some Film (2024)\nDetails"
        self.assertEqual(self.read(card, entities[:2]), markdown.unparse(card, entities[:2]))


class WrongHostTests(unittest.TestCase):
    def test_only_tmdb_s_own_address_names_a_title(self) -> None:
        """An address that only ends in the name, or has it in its path, is somebody else's page."""
        for link in WRONG_HOSTS:
            with self.subTest(link=link):
                self.assertIsNone(ingest._id_link(link % NAMED))
                self.assertIsNone(ingest.tmdb_link(link % NAMED))
                self.assertFalse(ingest.names_several(f"{link % NAMED}\n{FILM_LINK}"))
        for link in WRONG_HOSTS:
            for page in ("imdb.com/title/tt7654321/", "thetvdb.com/series/12345", "thetvdb.com/series/some-show"):
                text = link.replace("themoviedb.org/movie/%d", page)
                with self.subTest(text=text):
                    self.assertIsNone(ingest._id_link(text))
        for text in (
            FILM_LINK, f"themoviedb.org/movie/{NAMED}", f"TMDB:themoviedb.org/movie/{NAMED}", f"(www.themoviedb.org/movie/{NAMED})",
            f"IMDb/TMDB:https://themoviedb.org/movie/{NAMED}", f"<https://other.example/x><https://themoviedb.org/movie/{NAMED}>",
            f"[Other](https://other.example/x)[TMDB](https://www.themoviedb.org/movie/{NAMED})",
            f"Harbour Light\nhttp://themoviedb.org/movie/{NAMED}?language=en",
            *(f"https://other.example/x{sep}https://themoviedb.org/movie/{NAMED}" for sep in (",", ";", ")(")),
            f"(https://other.example/x_(y))https://themoviedb.org/movie/{NAMED}",
            *(f"{lead}https://themoviedb.org/movie/{NAMED}" for lead in ("8.5/10:", "#movie:", "Seen?", "tmdb/imdb:")),
        ):
            with self.subTest(text=text):
                self.assertEqual(ingest._id_link(text), ("movie", str(NAMED)))
        for text, named in (
            ("https://m.imdb.com/title/tt7654321/", ("imdb", "tt7654321")), ("IMDb:imdb.com/es/title/tt7654321", ("imdb", "tt7654321")),
            ("[IMDb](https://www.imdb.com/title/tt7654321/)", ("imdb", "tt7654321")),
            ("https://evil.example/imdb.com/title/tt0000022 https://imdb.com/title/tt7654321", ("imdb", "tt7654321")),
            ("https://www.thetvdb.com/?tab=series&id=12345", ("tvdb", "12345")),
            ("https://thetvdb.com/dereferrer/series/12345", ("tvdb", "12345")), ("thetvdb.com/series/some-show", ("tvdb_slug", "some-show")),
        ):
            with self.subTest(text=text):
                self.assertEqual(ingest._id_link(text), named)


if __name__ == "__main__":
    unittest.main()
