"""The pages, the bot and the toasts say what happened to an item, and a search or a bulk click decides nothing."""

import asyncio
import datetime as dt
import inspect
import logging
import os
import re
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from test_actions import ActionTestCase, make_item, release
from test_bot_parity import BASE, BotCase
from test_web_inbox import FROM_INBOX, NOW, PageCase, counts, esc, toast

from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut

from vettarr import __main__ as main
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
    FOUND = SearchResult(results=[release(1)])
    DOWN = SearchResult(error="ConnectError")

    def search(self, answer, **fields):
        self.prowlarr.search = mock.AsyncMock(side_effect=[answer] * 9)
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

    def test_one_waiting_for_a_person_goes_on_waiting_though_it_was_approved_once(self) -> None:
        """An approved item whose releases did not fit comes back to a person with `reviewed_at` still set."""
        for status, error in ((_S.PENDING_REVIEW, None), (_S.AWAITING_DATA, None), (_S.ERROR, "Download failed")):
            for answer in (self.EMPTY, self.DOWN, RuntimeError("no answer")):
                with self.subTest(status=status, answer=answer):
                    item, _ = self.search(answer, status=status, error_message=error, reviewed_at=AT)
                    self.assertEqual((item.status, item.error_message, item.reviewed_at), (status, error, AT))

    def test_a_no_release_item_searched_with_and_then_without_results_stays_with_the_person(self) -> None:
        item, _ = self.search(self.FOUND, status=_S.NO_MATCH, reviewed_at=AT)
        self.assertEqual(item.status, _S.PENDING_REVIEW)
        self.prowlarr.search = mock.AsyncMock(return_value=self.EMPTY)
        self.run_(actions.search(1))
        self.assertEqual(item.status, _S.PENDING_REVIEW)

    def test_a_search_that_raises_is_a_search_that_failed(self) -> None:
        item, result = self.search(RuntimeError("no answer"), status=_S.PENDING_REVIEW, error_message="Possible duplicate")
        self.assertEqual((item.status, item.error_message), (_S.PENDING_REVIEW, "Possible duplicate"))
        self.assertEqual(result.status, actions.Status.FAILED)
        item, _ = self.search(RuntimeError("no answer"), status=_S.NO_MATCH, reviewed_at=AT)
        self.assertEqual((item.status, item.error_message), (_S.ERROR, "Prowlarr search unavailable"))

    def test_found_releases_decide_nothing_and_are_on_offer(self) -> None:
        for status, error in (
            (_S.AWAITING_DATA, None), (_S.AWAITING_DATA, "Possible duplicate"), (_S.PENDING_REVIEW, "Possible duplicate"),
            (_S.PARSE_FAILED, "No format read it"), (_S.ERROR, "Interrupted operation; recheck item"), (_S.NO_MATCH, None),
        ):
            with self.subTest(status=status, error=error):
                item, result = self.search(self.FOUND, status=status, error_message=error)
                self.assertEqual((item.status, item.error_message, item.reviewed_at), (status, error, None))
                self.assertEqual((result.message, len(result.releases)), ("Found 1 release.", 1))
                card = cards.Card(item)
                self.assertTrue(card.can_grab and card.can_approve)
                self.assertTrue(self.run_(actions.grab(1, result.search_id, 0)).ok)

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


class FoundOnTheItemPageTests(PageCase):
    def test_every_undecided_state_offers_the_releases_and_approve_and_keeps_the_warning(self) -> None:
        warning = "Already in qBittorrent: Some Film 2024"
        for status in (_S.PENDING_REVIEW, _S.AWAITING_DATA, _S.NO_MATCH, _S.ERROR, _S.PARSE_FAILED):
            with self.subTest(status=status):
                item = doubted(
                    status=status, signals=None, error_message=warning, policy_outcome="review",
                    reasons=[{"kind": "duplicate", "rule": None, "text": warning}],
                ).item
                found = TorrentSearch(
                    id=3, media_item_id=7, result_count=1, searched_at=NOW,
                    prowlarr_results=[{"title": "The.Glass.Harbour.2024", "size": 1, "seeders": 2, "indexer": "x"}],
                )
                self.load_detail.return_value = cards.Detail(cards.Card(item), searches=[found])
                page = self.get("/item/7").text
                self.assertIn("The.Glass.Harbour.2024", page)
                self.assertIn("/item/7/download/3/0", page)
                self.assertIn("/item/7/approve", page)
                self.assertIn(warning, page)


# --- 2. bulk approve ----------------------------------------------------------------


class BulkApproveTests(ActionTestCase):
    def test_what_the_policy_rejected_takes_a_person_s_own_click(self) -> None:
        make_item(self.store, 1)
        no = make_item(self.store, 2, status=_S.REJECTED, policy_outcome="reject")
        make_item(self.store, 3, status=_S.AWAITING_DATA)
        self.assertEqual(sorted(self.run_(actions.approve_many([1, 2, 3], waiting=[3]))), [1, 3])
        self.assertEqual((no.status, no.reviewed_at), (_S.REJECTED, None))
        self.assertTrue(self.run_(actions.approve(2)).ok)
        self.assertEqual(no.status, _S.APPROVED)


    def test_what_waits_for_data_takes_a_confirmation_of_that_item(self) -> None:
        drawn, since = (make_item(self.store, i, status=_S.AWAITING_DATA) for i in (1, 2))
        self.assertEqual(self.run_(actions.approve_many([1, 2], waiting=[1])), [1])
        self.assertEqual((since.status, since.reviewed_at), (_S.AWAITING_DATA, None))
        self.assertEqual(self.run_(actions.approve_many([2])), [])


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

    def test_an_approved_item_that_waits_for_a_service_says_why(self) -> None:
        why = "Not delivered yet: qBittorrent could not be reached. This is tried again (try 2 of 8)"
        later = datetime.now(timezone.utc)
        for status, message, after, shown in (
            (_S.APPROVED, why, later, True), (_S.APPROVED, why, None, False), (_S.APPROVED, None, later, False),
            (_S.SEARCHING, "operation:approval", later, False), (_S.REJECTED, why, later, False),
        ):
            with self.subTest(status=status, message=message, after=after):
                card = cards.Card(MediaItem(
                    id=1, status=status, title="A", media_type=MediaType.MOVIE, error_message=message, retry_after=after))
                self.assertEqual(card.delayed, why if shown else None)
                for name, given in ("inbox_row", {"card": card}), ("item_panel", {"d": cards.Detail(card)}):
                    self.assertEqual(why in cards.render(f"partials/{name}.html", **given), shown, name)

    def test_a_stale_page_does_not_approve_what_waits_for_data_since(self) -> None:
        held, wait = self.rows.violent, self.rows.one(_S.AWAITING_DATA)
        self.load_rows.return_value = ([self.rows.card(i) for i in (held, wait)], counts())
        ids = [held.id, wait.id]
        with mock.patch.object(actions, "approve_many", mock.AsyncMock(return_value=[held.id])) as ran:
            said = toast(self.post("/bulk/approve", data={"ids": ids}, headers=FROM_INBOX))["text"]
            self.assertEqual(ran.await_args, mock.call(ids, waiting=[], shown={}))
            self.assertEqual(said, (
                "Queued 1 for download. 1 left out: waiting for data since this page was drawn. "
                "Use Approve on the item itself to go on without that data."
            ))
            self.post("/bulk/approve", data={"ids": ids, "waiting": [wait.id]}, headers=FROM_INBOX)
            self.assertEqual(ran.await_args, mock.call(ids, waiting=[wait.id], shown={}))

    def test_the_page_sends_which_ticked_rows_it_said_were_waiting(self) -> None:
        wait, held = self.rows.one(_S.AWAITING_DATA), self.rows.violent
        self.inbox([wait, held])
        page = self.get("/?tab=all").text
        self.assertIn(f'<input type="hidden" name="waiting" value="{wait.id}">', self.row_of(page, wait.id))
        self.assertNotIn('name="waiting"', self.row_of(page, held.id))
        button = re.search(r'<button[^>]*hx-post="/bulk/approve"[^>]*>', page).group(0)
        self.assertIn("[name='waiting']", button)
        self.assertIn("[name='shown']", button)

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
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)
        events._drain(10_000)
        events.set_failure_pusher(handlers._failure_to_tell)
        self.addCleanup(events.set_failure_pusher, None)
        for patcher in (
            mock.patch("vettarr.database.async_session", _Session),
            mock.patch("vettarr.notify.send", mock.AsyncMock()),
            mock.patch.object(ingest, "reviewers", return_value=[501, 502]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def flushed(self) -> None:
        """The flush, which waits for no push, and then the pushes."""
        await asyncio.wait_for(events.flush(), 1)
        await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()})

    def failed(self, **payload) -> list:
        values = {"title": "The Lantern <Keeper>", "target": "radarr", "reason": "HTTP 400", **payload}
        events.emit(events.DELIVERY_FAILED, 7, **values)
        asyncio.run(self.flushed())
        return self.bot.send_message.await_args_list

    def test_each_reviewer_gets_one_line(self) -> None:
        sent = self.failed()
        self.assertEqual([c.kwargs["chat_id"] for c in sent], [501, 502])
        text = sent[0].kwargs["text"]
        self.assertIn("<b>The Lantern &lt;Keeper&gt;</b>: Radarr did not take it: HTTP 400.", text)
        self.assertIn(f'<a href="{BASE}/item/7">Open in vettarr</a>', text)
        self.assertNotIn("\n", text)

    def test_the_reason_is_escaped_and_cut(self) -> None:
        self.assertIn("take it: &lt;b&gt;no &amp; no.", self.failed(reason="<b>no & no")[0].kwargs["text"])
        self.bot.send_message.reset_mock()
        room = 500 - len("Radarr did not take it: ")
        self.assertIn(f"take it: {'x' * room}\u2026.", self.failed(reason="x" * 600)[0].kwargs["text"])

    def test_a_telegram_that_does_not_answer_holds_up_nothing(self) -> None:
        async def hang(**_) -> None:
            await asyncio.sleep(3600)

        self.bot.send_message.side_effect = hang

        async def go() -> None:
            for item_id in (7, 8):
                events.emit(events.DELIVERY_FAILED, item_id, title="A", target="radarr", reason="HTTP 400")
            self.assertEqual(await asyncio.wait_for(events.flush(), 1), 2)
            await asyncio.sleep(0)
            with self.assertLogs("vettarr", "WARNING") as logs:
                await asyncio.wait_for(handlers.stop_telling(0.01), 1)
                # The last flush comes after the bot has stopped.
                events.emit(events.DELIVERY_FAILED, 9, title="A", target="radarr", reason="HTTP 400")
                await asyncio.wait_for(events.flush(), 1)
            for item_id in (7, 8, 9):
                self.assertEqual(sum(f"item {item_id} failed" in line for line in logs.output), 1, logs.output)

        asyncio.run(go())
        self.assertEqual(self.bot.send_message.await_count, 1)

    def test_after_no_answer_it_pauses_and_then_goes_on(self) -> None:
        for exc, paused in (
            (TimedOut(), True), (NetworkError("down"), True), (BadRequest("chat not found"), False), (Forbidden("no"), False),
        ):
            with self.subTest(exc=exc), mock.patch("asyncio.sleep", mock.AsyncMock()) as slept, \
                    mock.patch.object(handlers, "_silent_until", 0.0), self.assertLogs("vettarr", "WARNING") as logs:
                self.bot.send_message.reset_mock()
                self.bot.send_message.side_effect = [exc, None]
                self.assertEqual([c.kwargs["chat_id"] for c in self.failed()], [501, 502])
                self.assertEqual(any(c.args[0] > 200 for c in slept.await_args_list), paused)
                self.assertEqual(len(logs.output), 1)

    def test_a_full_line_is_a_log_line_and_no_bot_is_nothing(self) -> None:
        with mock.patch.object(handlers, "_FAILURES_MAX", 0), self.assertLogs("vettarr", "WARNING") as logs:
            self.assertEqual(self.failed(), [])
        self.assertIn("item 7 failed", logs.output[0])
        with mock.patch.object(handlers, "_bot_app", None), self.assertNoLogs("vettarr", "WARNING"):
            self.assertEqual(self.failed(), [])

    def test_the_bot_stops_telling_before_it_closes(self) -> None:
        order = []

        def step(name):
            async def run(*_):
                order.append(name)
            return run

        bot = SimpleNamespace(updater=None, running=True, **{n: step(n) for n in ("initialize", "start", "stop", "shutdown")})

        async def go() -> None:
            stop = asyncio.Event()
            stop.set()
            await main.run_bot(bot, None, stop)

        with mock.patch.object(handlers, "stop_telling", step("telling")):
            asyncio.run(go())
        self.assertEqual(order, ["initialize", "start", "telling", "stop", "shutdown"])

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
        self.assertIn("events.set_failure_pusher(_failure_to_tell)", inspect.getsource(handlers.create_bot_app))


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
        words = SimpleNamespace(title="Salt", reject_label="Reject", reject_confirm="Its post in <A & B> goes.")
        self.assertEqual(self.asked(words), "Reject <b>Salt</b>? Its post in &lt;A &amp; B&gt; goes.")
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
