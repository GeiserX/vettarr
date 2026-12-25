"""A .torrent that was not read is a person's to decide, and they see why every time."""
from __future__ import annotations

import asyncio
import contextlib
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import policy_fixture
import test_actions
import test_pipeline_auto_approve as auto
import test_sources as sources

from vettarr import actions, ingest, pipeline, search_jobs
from vettarr.bot import handlers
from vettarr.checker import gather
from vettarr.checker.policy import act, evaluate, unread_reason, unread_torrent
from vettarr.config.schema import Policy
from vettarr.models import ItemStatus, MediaItem, MediaType, Recommendation
from vettarr.searcher import search_service
from vettarr.searcher.prowlarr_client import SearchResult
from vettarr.web import cards

WHY = "Nothing in it was checked."


class UnreadCase(test_actions.ActionTestCase):
    """An unread torrent as ``ingest`` stores it, sent by a reviewer whose file is kept."""

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            mock.patch.object(ingest, "TORRENTS_DIR", pathlib.Path(tmp.name)),
            mock.patch.object(ingest.settings, "_config", sources.config(
                integrations={"prowlarr": {"enabled": "on", "url": "http://prowlarr.invalid", "api_key": "k"}},
            )),
            mock.patch.object(pipeline, "async_session", self.store.session),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def unread(self, name: str = "Some.Film.2024.1080p.torrent", text: str = "") -> MediaItem:
        data = sources.torrent("Some.Film.2024.1080p.WEB-DL.x264-GRP", ["a.mkv", "setup.exe"])
        tmdb, _calls = sources.tmdb_answers({})
        with mock.patch.object(ingest.bencode, "MAX_NODES", 10), sources.Harness() as h, tmdb:
            h.run("club", ingest.Incoming(
                sources.CLUB, 7, text, sources.REVIEWER, document_name=name,
                fetch_document=mock.AsyncMock(return_value=data),
            ))
        fields = {"media_type": MediaType.UNKNOWN, "auto_recommendation": Recommendation.NEUTRAL, **h.inserted[0]}
        item = self.store.put(MediaItem(id=h.new_id, created_at=test_actions.T0, external_links=[], **fields))
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.assertTrue(ingest.own_torrent(item.id))
        return item

    @contextlib.contextmanager
    def policy_that_approves(self):
        """Auto-approval on, and lookups that answer with nothing to object to."""
        async def check(_session, item, **_kwargs):
            if item.status is ItemStatus.PARSED:
                item.status = ItemStatus.CHECKING
            return auto.matched_tmdb(), auto.full_guide()

        with (
            mock.patch.object(pipeline, "settings", auto.settings_stub()),
            mock.patch.object(pipeline, "_check_content", check),
            mock.patch.object(pipeline, "_run_content_check", check),
            mock.patch.object(pipeline, "_check_duplicate", mock.AsyncMock(return_value=None)),
            mock.patch.object(pipeline, "_check_in_flight_twin", mock.AsyncMock(return_value=None)),
            auto.example_formats(),
        ):
            yield

    def bot_says(self, item: MediaItem) -> str:
        bot = SimpleNamespace(send_message=mock.AsyncMock(), send_photo=mock.AsyncMock())
        with (
            mock.patch.object(handlers, "async_session", self.store.session),
            mock.patch.object(handlers, "_bot_app", SimpleNamespace(bot=bot)),
        ):
            asyncio.run(handlers._send_review(77, item))
        return bot.send_message.await_args.kwargs["text"]

    def assert_seen(self, item: MediaItem) -> None:
        """Every place that offers Approve says, once, that nothing was checked."""
        card = cards.Card(item, direct_add=ingest.direct_add_of(item))
        self.assertTrue(card.can_approve)
        self.assertEqual(self.bot_says(item).count(WHY), 1)
        # A row shows `failed`, else the lead reason; the card and the panel show both.
        self.assertIn(WHY, card.failed or card.lead.text)
        self.assertEqual(" ".join([card.failed or "", *(r.text for r in card.reasons)]).count(WHY), 1)


class NoTitleTests(UnreadCase):
    def test_every_place_says_what_a_person_can_do_with_it(self) -> None:
        """Its name could not be read either: there is no title to approve, and no format to teach."""
        item = test_actions.make_item(
            self.store, 1, title=None, raw_text="https://tracker-a.example/details.php?id=1",
            media_type=MediaType.UNKNOWN, status=ItemStatus.PENDING_REVIEW,
            reasons=[unread_reason("it holds too many entries").to_json()],
        )
        card = cards.Card(item)
        self.assertFalse(card.can_approve)
        self.assertTrue(card.can_reject)
        result = self.run_(actions.approve(item.id))
        self.assertFalse(result.ok)
        for said in (card.failed, self.bot_says(item), result.message):
            self.assertIn(actions.NO_TITLE_UNREAD, said)

    def test_the_link_with_a_title_reads_the_same_torrent_and_the_title_alone_does_not(self) -> None:
        """Why the advice is to send the title without the link."""
        link = "https://tracker-a.example/details.php?id=42"
        film = {"results": [{"id": 9, "media_type": "movie", "title": "Some Film", "release_date": "2024-03-01"}]}
        for text, title in ((f"Some Film 2024\n{link}", None), ("Some Film 2024", "Some Film")):
            tmdb, _calls = sources.tmdb_answers({"/search/multi": film})
            with self.subTest(text=text), sources.Harness() as h, tmdb, \
                    mock.patch.object(search_service, "fetch_linked_torrent", mock.AsyncMock(
                        return_value=SimpleNamespace(data=sources.torrent("x" * 5000)))), \
                    mock.patch.object(ingest.bencode, "name_of", return_value=None), \
                    mock.patch.object(ingest, "held_for_review", mock.AsyncMock()):
                self.assertEqual(h.run("films", ingest.Incoming(sources.GROUP, 12, text)).title, title)


class NeverDecidedTests(UnreadCase):
    def reparse(self) -> int:
        with self.policy_that_approves():
            return self.run_(pipeline.reprocess_failed())

    def test_reparse_leaves_it_alone(self) -> None:
        """It carries a title from its file name, so the policy approved a file nobody had read."""
        cases = {"named": {}, "no title": {"name": ".torrent", "text": auto.MOVIE_POST}}
        for what, sent in cases.items():
            with self.subTest(what=what):
                item = self.unread(**sent)
                self.assertEqual(self.reparse(), 0)
                self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)

    def test_reparse_still_takes_a_post_no_format_read(self) -> None:
        self.unread()
        post = test_actions.make_item(
            self.store, 1, title=None, raw_text=auto.MOVIE_POST, media_type=MediaType.UNKNOWN,
            status=ItemStatus.PARSE_FAILED,
        )
        self.assertEqual(self.reparse(), 1)
        self.assertEqual(post.status, ItemStatus.APPROVED)

    def test_a_search_does_not_open_the_way_to_the_policy(self) -> None:
        """Searched, it waits in the review queue, where a rerun would have the policy decide it."""
        item = self.unread()
        self.run_(actions.search(item.id))
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        with self.policy_that_approves():
            result = self.run_(actions.rerun(item.id))
            self.run_(pipeline.rerun_pending_reviews())
        self.assertEqual(result.status, actions.Status.FAILED)
        self.assertIn("not read", result.message)
        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
        self.assertFalse(cards.Card(item).can_rerun)

    def test_a_restart_in_the_middle_of_a_search_does_not_either(self) -> None:
        item = self.unread()
        item.status, item.error_message = ItemStatus.SEARCHING, "operation:manual-search"
        with mock.patch.object(search_jobs, "async_session", self.store.session):
            self.run_(search_jobs._recover_interrupted_jobs())
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.assertEqual(self.reparse(), 0)
        self.assertEqual(item.status, ItemStatus.ERROR)
        self.assert_seen(item)


class RefusedWhileDecidingTests(unittest.TestCase):
    """A linked torrent the post's own text named is first read when a rule asks for its files."""

    def decide(self, *, when_missing: str = "approve", nodes: int = 10):
        cfg = policy_fixture.config()
        policy = Policy.model_validate({
            "auto_approve": "on", "types": {"movie": {"when_data_missing": when_missing}},
            "rules": [{"id": "no-exe", "check": "file_extensions", "any_of": ["exe"], "on_hit": "reject"}],
        })
        fetched = SimpleNamespace(data=sources.torrent("Some.Film.2024", ["a.mkv", "setup.exe"]))
        item = SimpleNamespace(
            id=7, media_type=MediaType.MOVIE, created_at=test_actions.T0, signals=None, raw_text="",
            external_links=["https://tracker-a.example/details.php?id=1"], source_key=None, telegram_chat_id=1,
        )
        with (
            mock.patch.object(gather.bencode, "MAX_NODES", nodes),
            mock.patch("vettarr.searcher.search_service.fetch_linked_torrent", mock.AsyncMock(return_value=fetched)),
        ):
            signals = asyncio.run(gather._torrent_signals(item, cfg))
        return evaluate(item, signals, policy, now=test_actions.T0)

    def test_missing_data_that_approves_does_not_approve_it(self) -> None:
        for when_missing in ("approve", "wait", "review"):
            with self.subTest(when_missing=when_missing):
                decision = self.decide(when_missing=when_missing)
                self.assertEqual(decision.outcome, "review")
                self.assertIn(WHY, unread_torrent([r.to_json() for r in decision.reasons]))

    def test_it_is_a_finding_and_not_the_switch_s_doing(self) -> None:
        """Else turning auto-approval on would decide it again."""
        applied = act(self.decide(), "off")
        self.assertIsNotNone(unread_torrent([applied.reasons[0].to_json()]))

    def test_one_that_is_read_is_decided_on_its_files(self) -> None:
        self.assertEqual(self.decide(nodes=1000).outcome, "reject")


class AlwaysSeenTests(UnreadCase):
    """The file stays for the person to approve; what they were told about it stays too."""

    def test_as_it_arrives(self) -> None:
        self.assert_seen(self.unread())

    def test_after_a_search_however_it_ends(self) -> None:
        for what, answer, status in (
            ("found", None, ItemStatus.PENDING_REVIEW),
            ("nothing", SearchResult(results=[]), ItemStatus.PENDING_REVIEW),
            ("failed", SearchResult(results=[], error="Prowlarr did not answer"), ItemStatus.PENDING_REVIEW),
        ):
            with self.subTest(what=what):
                item = self.unread()
                if answer is not None:
                    self.prowlarr.search.return_value = answer
                self.run_(actions.search(item.id))
                self.assertEqual(item.status, status)
                self.assertEqual(ingest.direct_add_of(item), "torrent file")
                self.assert_seen(item)

    def test_a_failure_s_own_words_are_not_lost(self) -> None:
        item = self.unread()
        item.status, item.error_message = ItemStatus.ERROR, "The download client did not answer"
        self.assertIn("The download client did not answer", cards.Card(item).failed)
        self.assert_seen(item)


if __name__ == "__main__":
    unittest.main()
