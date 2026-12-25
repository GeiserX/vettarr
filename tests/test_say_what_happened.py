"""The pages, the bot and the toasts say what happened to an item, and a search or a bulk click decides nothing."""

import asyncio
import datetime as dt
import inspect
import os
import re
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from test_actions import ActionTestCase, make_item
from test_bot_parity import BASE, BotCase
from test_web_inbox import FROM_INBOX, NOW, PageCase, counts, esc, toast

from vettarr import actions, dryrun, events, ingest
from vettarr.bot import handlers
from vettarr.config import runtime
from vettarr.config.schema import Config
from vettarr.models import (
    OP_APPROVAL,
    ContentCheck,
    ItemStatus,
    MediaItem,
    MediaType,
    TorrentSearch,
)
from vettarr.searcher.prowlarr_client import SearchResult
from vettarr.web import cards
from vettarr.web.routes import stats

_S = ItemStatus
AT = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
DOUBT = "the match is from 1987 and the post says 2024"


def doubted(**values) -> cards.Card:
    item = MediaItem(
        id=7, status=_S.PENDING_REVIEW, title="The Glass Harbour", year=2024, raw_text="The Glass Harbour 2024",
        media_type=MediaType.MOVIE, created_at=NOW, signals={"_identity": {"ok": False, "text": DOUBT}},
    )
    for name, value in values.items():
        setattr(item, name, value)
    return cards.Card(item, ContentCheck(media_item_id=7, tmdb_id=11, tmdb_title="Glass Harbor", plot="Another plot."))


# --- 1. a search decides nothing ---------------------------------------------------


class SearchLeavesTheDecisionTests(ActionTestCase):
    EMPTY = SearchResult(results=[])
    DOWN = SearchResult(error="ConnectError")

    def search(self, answer, **fields):
        self.prowlarr.search.return_value = answer
        item = make_item(self.store, 1, **fields)
        return item, self.run_(actions.search(1))

    def test_an_item_nobody_approved_stays_where_it_was(self) -> None:
        for status, error in (
            (_S.PENDING_REVIEW, None), (_S.PENDING_REVIEW, "Possible duplicate"), (_S.AWAITING_DATA, None),
            (_S.PARSE_FAILED, "No format read it"), (_S.ERROR, "Interrupted operation; recheck item"),
        ):
            for answer in (self.EMPTY, self.DOWN):
                with self.subTest(status=status, error=answer.error):
                    item, _ = self.search(answer, status=status, error_message=error)
                    self.assertEqual((item.status, item.error_message, item.reviewed_at), (status, error, None))

    def test_the_answer_says_so(self) -> None:
        _, result = self.search(self.EMPTY)
        self.assertEqual((result.ok, result.message), (True, "No releases found. The item is left as it was."))
        _, result = self.search(self.DOWN)
        self.assertEqual(
            (result.status, result.message),
            (actions.Status.FAILED, "Prowlarr search unavailable. The item is left as it was."),
        )

    def test_only_a_real_empty_answer_is_stored(self) -> None:
        self.search(self.DOWN)
        self.assertEqual(self.store.all(TorrentSearch), [])
        self.search(self.EMPTY)
        self.assertEqual([ts.result_count for ts in self.store.all(TorrentSearch)], [0])

    def test_an_approved_item_still_says_how_its_search_went(self) -> None:
        item, result = self.search(self.EMPTY, status=_S.NO_MATCH, reviewed_at=AT)
        self.assertEqual((item.status, result.message), (_S.NO_MATCH, "No releases found."))
        item, result = self.search(self.DOWN, status=_S.NO_MATCH, reviewed_at=AT)
        self.assertEqual((item.status, item.error_message), (_S.ERROR, "Prowlarr search unavailable"))

    def test_the_button_names_what_it_does(self) -> None:
        for status, reviewed, label in (
            (_S.ERROR, AT, "Retry"), (_S.ERROR, None, "Approve"),
            (_S.NO_MATCH, AT, "Search again"), (_S.NO_MATCH, None, "Approve"),
            (_S.PENDING_REVIEW, None, "Approve"),
        ):
            with self.subTest(status=status, reviewed=bool(reviewed)):
                card = cards.Card(MediaItem(id=1, status=status, title="A", reviewed_at=reviewed))
                self.assertEqual(card.approve_label, label)


# --- 2. bulk approve ----------------------------------------------------------------


class BulkApproveTests(ActionTestCase):
    def test_what_the_policy_rejected_takes_a_person_s_own_click(self) -> None:
        make_item(self.store, 1)
        no = make_item(self.store, 2, status=_S.REJECTED, policy_outcome="reject")
        make_item(self.store, 3, status=_S.AWAITING_DATA)
        self.assertEqual(sorted(self.run_(actions.approve_many([1, 2, 3]))), [1, 3])
        self.assertEqual((no.status, no.reviewed_at), (_S.REJECTED, None))
        self.assertTrue(self.run_(actions.approve(2)).ok)
        self.assertEqual(no.status, _S.APPROVED)


class BulkPageTests(PageCase):
    def approve(self, items, done) -> dict:
        self.load_rows.return_value = ([self.rows.card(i) for i in items], counts())
        with mock.patch.object(actions, "approve_many", mock.AsyncMock(return_value=[i.id for i in done])):
            return toast(self.post("/bulk/approve", data={"ids": [str(i.id) for i in items]}, headers=FROM_INBOX))

    def test_the_reply_says_how_many_were_left_out_and_why(self) -> None:
        held, no, busy = self.rows.violent, self.rows.rejected_by_policy, self.rows.downloading
        untitled = self.rows.one(_S.PARSE_FAILED)
        self.assertEqual(self.approve([held, no], [held])["text"], (
            "Queued 1 for download. 1 left out: rejected by the policy. Use Approve anyway on the item itself."
        ))
        self.assertEqual(self.approve([held, no, untitled, busy], [held])["text"], (
            "Queued 1 for download. 1 left out: rejected by the policy. Use Approve anyway on the item itself. "
            "1 left out: no title to search for. 1 was left as it is: already decided or being processed."
        ))

    def test_the_page_marks_what_an_approval_has_to_ask_about(self) -> None:
        wait, no, held = self.rows.one(_S.AWAITING_DATA), self.rows.rejected_by_policy, self.rows.violent
        self.inbox([wait, no, held])
        page = self.get("/?tab=all").text
        self.assertIn('data-held="wait"', self.row_of(page, wait.id))
        self.assertIn('data-held="reject"', self.row_of(page, no.id))
        self.assertNotIn("data-held", self.row_of(page, held.id))
        button = re.search(r'<button[^>]*hx-post="/bulk/approve"[^>]*>', page).group(0)
        # One click until the script finds a marked row among the ticked ones.
        self.assertIn('data-confirm=""', button)
        self.assertRegex(button, r'data-wait="[^"]*#')
        self.assertRegex(button, r'data-reject="[^"]*#')


# --- 3. and 9. the item's History and Activity --------------------------------------


class OneEventOneSentenceTests(unittest.TestCase):
    def test_history_says_what_activity_says(self) -> None:
        for kind, payload, text in (
            (events.DELIVERY_FAILED, {"target": "radarr", "reason": "HTTP 400"}, "Radarr did not take it: HTTP 400"),
            (events.DELIVERY_FAILED, {"target": "seerr", "reason": "timed out", "retrying": True},
             "Seerr could not be asked: timed out. It is tried again"),
            (events.DELIVERY_FAILED, {"target": "radarr", "rejected": True,
                                      "reason": "Radarr could not be told, and still has it: timed out."},
             "Radarr could not be told, and still has it: timed out"),
            (events.DELIVERED, {"target": "radarr"}, "Handed to Radarr"),
            (events.COMPLETED, {"target": "radarr"}, "Radarr has it"),
            (events.DECLINED, {"target": "seerr"}, "Its Seerr request was declined"),
        ):
            with self.subTest(kind=kind, payload=payload):
                self.assertEqual(cards.describe(kind, payload), text)
                row = SimpleNamespace(at=AT, kind=kind, item_id=7, payload=payload)
                self.assertEqual(stats.log_row(row).text, f"{text}.")

    def test_both_read_the_server_s_clock(self) -> None:
        with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
            time.tzset()
            try:
                self.assertEqual(cards.stamp(AT), "1 Oct 2026, 21:00")
                row = SimpleNamespace(at=AT, kind=events.DELIVERED, item_id=7, payload={})
                self.assertEqual(stats.log_row(row).when, "1 Oct 21:00")
            finally:
                os.environ.pop("TZ", None)
        time.tzset()


# --- 4. the reviewers hear of a failure -----------------------------------------------


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def add_all(self, rows):
        pass

    async def commit(self):
        pass


class FailurePushTests(BotCase):
    def setUp(self) -> None:
        super().setUp()
        events._drain(10_000)
        events.set_failure_pusher(handlers._push_failure)
        self.addCleanup(events.set_failure_pusher, None)
        for patcher in (
            mock.patch("vettarr.database.async_session", _Session),
            mock.patch("vettarr.notify.send", mock.AsyncMock()),
            mock.patch.object(ingest, "reviewers", return_value=[501, 502]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def failed(self, **payload) -> list:
        values = {"title": "The Lantern <Keeper>", "target": "radarr", "reason": "HTTP 400", **payload}
        events.emit(events.DELIVERY_FAILED, 7, **values)
        self.assertEqual(asyncio.run(events.flush()), 1)
        return self.bot.send_message.await_args_list

    def test_each_reviewer_gets_one_line(self) -> None:
        sent = self.failed()
        self.assertEqual([c.kwargs["chat_id"] for c in sent], [501, 502])
        text = sent[0].kwargs["text"]
        self.assertIn("<b>The Lantern &lt;Keeper&gt;</b>: Radarr did not take it: HTTP 400.", text)
        self.assertIn(f'<a href="{BASE}/item/7">Open in vettarr</a>', text)
        self.assertNotIn("\n", text)

    def test_nothing_is_sent_while_it_is_retried_or_for_a_rejection(self) -> None:
        self.assertEqual(self.failed(retrying=True), [])
        self.assertEqual(self.failed(rejected=True), [])

    def test_an_event_with_no_reason_takes_the_item_s(self) -> None:
        self.held(7, status=_S.ERROR, error_message="The tracker refused the .torrent")
        text = self.failed(target="qbittorrent", reason=None)[0].kwargs["text"]
        self.assertIn("qBittorrent did not take it: The tracker refused the .torrent.", text)

    def test_one_reviewer_who_cannot_be_messaged_does_not_stop_the_others(self) -> None:
        self.bot.send_message.side_effect = [RuntimeError("Forbidden"), None]
        self.assertEqual([c.kwargs["chat_id"] for c in self.failed()], [501, 502])

    def test_a_flood_limit_is_waited_out_once(self) -> None:
        class Flood(Exception):
            retry_after = dt.timedelta(seconds=0)

        self.bot.send_message.side_effect = [Flood(), None, None]
        self.assertEqual([c.kwargs["chat_id"] for c in self.failed()], [501, 501, 502])

    def test_a_dry_run_s_would_have_names_the_item(self) -> None:
        seen = []
        self.bot.send_message.side_effect = lambda **_: seen.append(dryrun._item.get())
        self.failed()
        self.assertEqual(seen, [7, 7])

    def test_the_bot_registers_the_push(self) -> None:
        self.assertIn("events.set_failure_pusher(_push_failure)", inspect.getsource(handlers.create_bot_app))


# --- 5. and 7. what the bot asks and shows ------------------------------------------------


class BotWordsTests(BotCase):
    def asked(self, card) -> str:
        respond = mock.AsyncMock()
        detail = SimpleNamespace(card=card) if card else None
        with mock.patch.object(cards, "load_detail", mock.AsyncMock(return_value=detail)), \
                mock.patch.object(handlers, "_respond", respond):
            asyncio.run(handlers._handle_reject(self.query, 7))
        return respond.await_args.kwargs["text"]

    def test_the_reject_question_names_the_title_and_what_happens(self) -> None:
        post = cards.Card(MediaItem(id=7, status=_S.PENDING_REVIEW, title="Salt & Smoke"), on_reject="delete")
        self.assertEqual(self.asked(post), "Reject <b>Salt &amp; Smoke</b>? Its post will be deleted.")
        for origin, said in (
            ("seerr:requests:5", cards.REJECT_SEERR_REQUEST), ("abreq:books:B000000001", cards.REJECT_ABREQ_REQUEST),
        ):
            with self.subTest(origin=origin):
                card = cards.Card(MediaItem(id=7, status=_S.PENDING_REVIEW, title="Salt", origin_key=origin))
                self.assertEqual(self.asked(card), f"Reject <b>Salt</b>? {said}")
        self.assertEqual(self.asked(None), actions.NOT_FOUND_MESSAGE)

    def test_a_card_and_its_details_say_the_reason_in_words(self) -> None:
        text, _ = self.card(self.held(7))
        self.assertIn("Violence (IMDb): severe", text)
        self.assertNotIn("imdb.violence", text)

    def test_the_queue_counts_the_failed_items(self) -> None:
        update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=SimpleNamespace(reply_text=mock.AsyncMock()))
        asked = []

        class Session(_Session):
            async def execute(self, statement):
                asked.append(statement.compile().params["status_1"])
                return SimpleNamespace(scalar=lambda: 3 if asked[-1] is _S.ERROR else 0)

        with mock.patch.object(ingest, "reviewers", return_value=[1]), \
                mock.patch.object(handlers, "async_session", Session):
            asyncio.run(handlers.cmd_queue(update, None))
        self.assertIn("Failed: 3", update.message.reply_text.await_args.args[0])


# --- 6. approving what is finished ----------------------------------------------------------


class ApprovingAFinishedItemTests(ActionTestCase):
    def test_it_says_what_the_item_is(self) -> None:
        for fields, message in (
            ({"status": _S.REJECTED, "reviewed_at": AT}, "This item was already rejected by a person."),
            ({"status": _S.COMPLETED}, "This item is already downloaded."),
            ({"status": _S.IGNORED}, "This item was ignored: it is not media."),
            ({"status": _S.APPROVED}, "This item is already approved."),
            ({"status": _S.SEARCHING, "error_message": OP_APPROVAL}, "This item is already approved."),
            ({"status": _S.DOWNLOADING}, "This item is already downloading."),
            ({"status": _S.SEARCHING}, actions.BUSY_MESSAGE),
            ({"status": _S.CHECKING}, actions.BUSY_MESSAGE),
        ):
            with self.subTest(fields=fields):
                make_item(self.store, 1, **fields)
                result = self.run_(actions.approve(1))
                self.assertEqual((result.status, result.message), (actions.Status.BUSY, message))

    def test_a_type_that_is_only_decided_was_never_downloaded(self) -> None:
        make_item(self.store, 1, status=_S.COMPLETED)
        with mock.patch.object(runtime, "_config", Config.model_validate({"deliver": {"series": "none"}})):
            self.assertEqual(
                self.run_(actions.approve(1)).message, "This item is already approved, and nothing is fetched for its type.",
            )


# --- 8. a new install -----------------------------------------------------------------------


class NothingCanArriveTests(PageCase):
    def page(self, address="/", sources=(), **found) -> str:
        config = runtime.get_config().model_copy(update={"sources": list(sources)})
        self.inbox([], counts=counts(**found))
        with mock.patch.object(runtime, "_config", config):
            return self.get(address).text

    def test_with_no_source_and_no_item_the_inbox_says_where_to_start(self) -> None:
        page = self.page()
        self.assertIn("Nothing can arrive yet.", page)
        self.assertIn('href="/setup#sources"', page)
        self.assertNotIn("Nothing needs you.", page)

    def test_with_a_source_or_an_item_it_says_what_it_did(self) -> None:
        for page in (self.page(all=3), self.page(sources=[object()]), self.page("/?type=movie")):
            self.assertIn("Nothing needs you.", page)
            self.assertNotIn("Nothing can arrive yet.", page)


# --- 10. a doubted match --------------------------------------------------------------------


class DoubtedMatchTests(PageCase):
    def test_the_line_names_the_match(self) -> None:
        line = doubted().doubted_match
        self.assertIn("Glass Harbor", line)
        self.assertIn("may be another title", line)
        self.assertIn(DOUBT, line)

    def test_both_pages_show_it(self) -> None:
        card = doubted()
        self.load_detail.return_value = cards.Detail(card)
        self.load_review.return_value = cards.Review(card, 1, 1)
        for address in ("/item/7", "/review"):
            with self.subTest(page=address):
                self.assertIn(esc(card.doubted_match), self.get(address).text)

    def test_a_match_nothing_doubts_has_no_warning(self) -> None:
        self.assertIsNone(doubted(signals={"_identity": {"ok": True, "text": "x"}}).doubted_match)
        self.assertIsNone(doubted(signals=None).doubted_match)
        self.assertIsNone(cards.Card(doubted().item).doubted_match)


if __name__ == "__main__":
    unittest.main()
