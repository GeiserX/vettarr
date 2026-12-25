"""A person says which TMDB title an item is, and the policy decides it again.

TMDB is a table of paths, so a test sees what was asked and can take it away
in the middle. The rows are real ones in PostgreSQL: that nothing changes on a
refusal, that one of two clicks acts, and that the new title lands with its
decision or not at all are questions only a database answers.
"""

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import httpx
import policy_fixture
import test_actions
import test_no_request_lost as lost
import test_web_foundation as web
from sqlalchemy import select, update

from vettarr import actions, delivery, events, ingest, pipeline, review, search_jobs
from vettarr.checker import gather
from vettarr.checker.content_rules import SET_BY_A_PERSON
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.checker.tmdb_client import TMDBClient, TMDBResult
from vettarr.config import runtime, settings
from vettarr.config.schema import Config
from vettarr.models import (
    OP_RECHECK,
    ContentCheck,
    Event,
    ItemStatus,
    MediaItem,
    MediaType,
    SeverityRating,
    TorrentSearch,
)
from vettarr.searcher import fits, search_service
from vettarr.web import cards
from vettarr.web.routes import stats

S = ItemStatus
REAL_CHECK = pipeline._run_content_check
WRONG, RIGHT, FLAGGED, SHOW = 11, 22, 44, 33
POST = "Harbour Light (2024) 1080p WEB-DL x264-GRP\n4.2 GB"
MAGNET = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Harbour.Light.2024.1080p.WEB-DL.x264-GRP"


def film(tmdb_id: int, title: str, year: int, *keywords: str) -> dict:
    return {
        "id": tmdb_id, "title": title, "original_title": title, "release_date": f"{year}-05-01",
        "overview": f"About {title}.", "poster_path": f"/{tmdb_id}.jpg",
        "keywords": {"keywords": [{"name": k} for k in keywords]}, "external_ids": {"imdb_id": f"tt{tmdb_id:07d}"},
    }


RECORDS = {
    f"/movie/{WRONG}": film(WRONG, "Harbour Lights Forever", 1999, "list-a-word"),
    f"/movie/{RIGHT}": film(RIGHT, "Copper Moon", 2019, "sailing"),
    f"/movie/{FLAGGED}": film(FLAGGED, "Amber Lantern", 2020, "list-a-word"),
    f"/tv/{SHOW}": {"id": SHOW, "name": "Harbour Watch", "original_name": "Harbour Watch", "first_air_date": "2020-01-01"},
    "/search/movie": {"results": [film(WRONG, "Harbour Lights Forever", 1999)]},
}


def config(outcome: str = "review", *, deliver: str = "qbittorrent", auto: str = "on") -> Config:
    return Config.model_validate({
        "sources": [{"key": "club", "kind": "userbot", "chat": -1, "direct_adds": "anyone"}],
        "integrations": {
            "tmdb": {"api_key": "k"},
            "prowlarr": {"enabled": "on", "url": "http://prowlarr.invalid", "api_key": "k"},
        },
        "deliver": {"movie": deliver, "series": deliver},
        "policy": {
            "auto_approve": auto,
            "types": {t: {"mode": "rules", "when_data_missing": "review"} for t in ("movie", "series")},
            "rules": [{"id": "words", "check": "keyword", "matches_any": ["list-a-word"], "on_hit": outcome}],
        },
    })


class SetMatchCase(lost.DatabaseCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.paths: list[str] = []
        #: What TMDB answers instead, while set: a status or an exception.
        self.down = None
        #: Run while TMDB is asked, before it answers.
        self.meanwhile = None

        async def answer(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/3")
            self.paths.append(path)
            if self.meanwhile is not None:
                await self.meanwhile()
            if isinstance(self.down, int):
                return httpx.Response(self.down)
            if self.down is not None:
                raise self.down("no answer", request=request)
            return httpx.Response(200, json=RECORDS[path]) if path in RECORDS else httpx.Response(404)

        client = TMDBClient()
        client.__dict__["_api_key"] = "k"
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        self.addAsyncCleanup(client.close)
        self.guide_of = mock.AsyncMock(return_value=ParentsGuide())
        for target, name, value in (
            (pipeline, "_run_content_check", REAL_CHECK), (pipeline, "tmdb_client", client),
            (pipeline, "settings", settings), (pipeline, "fetch_parents_guide", self.guide_of),
            (actions, "async_session", self.session),
        ):
            self.patch(target, name, value)
        self.use(config())

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, cfg: Config) -> None:
        self.patch(runtime, "_config", cfg)

    async def mismatched(self, status=S.PENDING_REVIEW, **values) -> int:
        """An item as the policy leaves it beside a wrong match, with all that came with that match."""
        values = {
            "title": "Harbour Light", "year": 2024, "media_type": MediaType.MOVIE, "source_key": "club",
            "raw_text": POST, "external_links": [], "policy_outcome": "review",
            "error_message": "Already in qBittorrent: Harbour Lights Forever",
            "reasons": [{"kind": "identity", "rule": None, "text": "could not confirm this is the same title"}],
            "signals": {
                "_identity": {"ok": False, "text": "only 74% alike"}, "_duplicate": "Already in qBittorrent: old",
                "keyword": ["list-a-word"], "file_count": 1, "file_extensions": ["mkv"], "size_gb": 4.2,
            }, **values,
        }
        item_id = await self.put(status, **values)
        async with self.session() as session:
            session.add(ContentCheck(
                media_item_id=item_id, tmdb_id=WRONG, tmdb_title="Harbour Lights Forever", imdb_id="tt0000011",
                tmdb_original_title="Harbour Lights Forever", poster_url="https://image/old.jpg", plot="Old plot.",
                genres=["Old"], keywords=["list-a-word"], certifications={"US": "R"},
                violence_rating=SeverityRating.SEVERE, guide_votes={"VIOLENCE": 40}, title_rule_hit=True,
            ))
            session.add(TorrentSearch(
                media_item_id=item_id, best_match_title="Harbour.Lights.Forever.1999.1080p-GRP", result_count=1,
                prowlarr_results=[{"title": "Harbour.Lights.Forever.1999.1080p-GRP"}],
                # Not the database's clock, which may be ahead of this one.
                searched_at=datetime.now(timezone.utc) - timedelta(hours=1),
            ))
            await session.commit()
        return item_id

    async def everything(self, item_id: int) -> list[dict]:
        """Every column of the item, its check and its searches."""
        async with self.session() as session:
            rows = [await session.get(MediaItem, item_id)]
            for model in (ContentCheck, TorrentSearch):
                rows += (await session.execute(select(model).where(model.media_item_id == item_id))).scalars().all()
        return [
            {c.key: getattr(row, c.key) for c in row.__mapper__.column_attrs if c.key != "updated_at"}
            for row in rows if row is not None
        ]

    async def delete(self, item_id: int) -> None:
        async with self.session() as session:
            await session.delete(await session.get(MediaItem, item_id))
            await session.commit()

    async def check(self, item_id: int) -> ContentCheck:
        async with self.session() as session:
            return (await session.execute(select(ContentCheck).where(ContentCheck.media_item_id == item_id))).scalar_one()

    async def assert_refused(self, item_id: int, text: str, *said: str, status=actions.Status.FAILED) -> None:
        before = await self.everything(item_id)
        lost.drain()
        result = await actions.set_match(item_id, text)
        self.assertEqual(result.status, status, result.message)
        for words in said:
            self.assertIn(words, result.message)
        self.assertEqual(await self.everything(item_id), before)
        self.assertEqual(lost.drain(), [])


class RefusalTests(SetMatchCase):
    DATABASE = "set_match_refusal_probe"

    async def test_what_is_not_the_id_of_such_a_title(self) -> None:
        item_id = await self.mismatched()
        for text, said in (
            ("", "not a TMDB link"), ("Copper Moon", "not a TMDB link"), ("-22", "not a TMDB link"), ("22.5", "not a TMDB link"),
            ("https://www.imdb.com/title/tt0000022/", "not a TMDB link"), ("\u0662\u0662", "not a TMDB link"),
            ("https://www.themoviedb.org/movie/" + "9" * 5000, "not a TMDB link"),
            (f"https://www.themoviedb.org/tv/{SHOW}", "That link is a series on TMDB, and this item is a film"),
            ("999", "TMDB knows no film with the id 999"), ("0", "TMDB knows no film"), (str(2**31), "TMDB knows no film"),
        ):
            with self.subTest(text=text[:60]):
                await self.assert_refused(item_id, text, said)
        self.assertEqual(self.paths, ["/movie/999"], "only an id that can exist is asked about")
        series = await self.mismatched(media_type=MediaType.SERIES)
        await self.assert_refused(series, f"https://www.themoviedb.org/movie/{RIGHT}", "a film on TMDB, and this item is a series")

    async def test_tmdb_down_or_off(self) -> None:
        item_id = await self.mismatched()
        for down in (503, 401, 429, httpx.ConnectError):
            with self.subTest(down=down), mock.patch("vettarr.checker.tmdb_client._RETRY_PAUSE", 0.0):
                self.down = down
                await self.assert_refused(item_id, str(RIGHT), "TMDB did not answer", "nothing was changed")
        cfg = config()
        cfg.integrations.tmdb.enabled = False
        self.use(cfg)
        await self.assert_refused(item_id, str(RIGHT), "switched off")

    async def test_an_item_that_is_decided_or_worked_on(self) -> None:
        for status, values in (
            (S.APPROVED, {}), (S.SEARCHING, {}), (S.DOWNLOADING, {}), (S.COMPLETED, {}), (S.CHECKING, {}), (S.IGNORED, {}),
            (S.ERROR, {}), (S.NO_MATCH, {}), (S.PARSE_FAILED, {}),
            (S.REJECTED, {"reviewed_at": lost.LONG_AGO, "policy_outcome": "reject"}), (S.REJECTED, {"policy_outcome": "review"}),
        ):
            with self.subTest(status=status.value):
                await self.assert_refused(await self.mismatched(status, **values), str(RIGHT), status=actions.Status.BUSY)
        self.assertEqual(self.paths, [])

    async def test_an_item_no_match_is_for(self) -> None:
        for values, said in (
            ({"origin_key": "seerr:requests:5", "raw_text": f"https://www.themoviedb.org/movie/{WRONG}"}, "the request itself names its title"),
            ({"origin_key": "abreq:books:B000000000"}, "the request itself names its title"),
            ({"media_type": MediaType.EBOOK}, "Only a film or a series"), ({"title": None}, "has no title"),
            ({"reasons": [{"kind": "unread", "rule": None, "text": "The .torrent was not read"}]}, "was not read"),
        ):
            with self.subTest(said=said, **{k: str(v) for k, v in values.items()}):
                await self.assert_refused(await self.mismatched(**values), str(RIGHT), said)
        self.assertEqual(self.paths, [])

    async def test_the_match_it_was_already_given(self) -> None:
        item_id = await self.mismatched()
        self.assertTrue((await actions.set_match(item_id, str(FLAGGED))).ok)
        await self.assert_refused(item_id, str(FLAGGED), "already matched to TMDB 44")

    async def test_a_missing_item_and_one_deleted_while_tmdb_answers(self) -> None:
        self.assertEqual((await actions.set_match(404, str(RIGHT))).status, actions.Status.NOT_FOUND)
        item_id = await self.mismatched()
        self.meanwhile = lambda: self.delete(item_id)
        self.assertEqual((await actions.set_match(item_id, str(RIGHT))).status, actions.Status.NOT_FOUND)
        self.assertEqual(await self.everything(item_id), [])
        self.assertEqual(lost.drain(), [])

    async def test_deleted_while_it_is_decided(self) -> None:
        item_id = await self.mismatched()

        async def delete(_imdb):
            await self.delete(item_id)
            return ParentsGuide()

        self.patch(pipeline, "_needed", lambda _item: {"imdb.violence"})
        self.guide_of.side_effect = delete
        self.assertEqual((await actions.set_match(item_id, str(RIGHT))).status, actions.Status.NOT_FOUND)
        self.assertEqual(await self.everything(item_id), [])


class ChosenTests(SetMatchCase):
    DATABASE = "set_match_chosen_probe"

    async def test_the_policy_decides_on_the_new_title(self) -> None:
        for tmdb_id, rule, status, said in (
            (RIGHT, "review", S.APPROVED, "The policy approved it"), (FLAGGED, "review", S.PENDING_REVIEW, "still leaves it to you"),
            (FLAGGED, "reject", S.REJECTED, "The policy rejected it"),
        ):
            for text in (str(tmdb_id), f" https://www.themoviedb.org/movie/{tmdb_id}-a-name?language=en "):
                with self.subTest(tmdb_id=tmdb_id, rule=rule, text=text):
                    self.use(config(rule))
                    item_id = await self.mismatched()
                    result = await actions.set_match(item_id, text)
                    self.assertTrue(result.ok, result.message)
                    self.assertIn(said, result.message)
                    item = await self.row(item_id)
                    self.assertEqual((item.status, item.named_tmdb_id), (status, tmdb_id))
                    await self.delete(item_id)

    async def test_a_waiting_item_and_one_the_policy_rejected_take_a_match(self) -> None:
        for status, values in ((S.AWAITING_DATA, {}), (S.REJECTED, {"policy_outcome": "reject"})):
            with self.subTest(status=status.value):
                item_id = await self.mismatched(status, **values)
                self.assertTrue((await actions.set_match(item_id, str(RIGHT))).ok)
                self.assertEqual((await self.row(item_id)).status, S.APPROVED)
                await self.delete(item_id)

    async def test_nothing_of_the_old_title_is_left(self) -> None:
        self.use(config("review"))
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(FLAGGED))
        item, check = await self.row(item_id), await self.check(item_id)
        self.assertEqual((item.title, item.year, item.named_tmdb_id), ("Amber Lantern", 2020, FLAGGED))
        self.assertEqual(
            (check.tmdb_id, check.tmdb_title, check.tmdb_original_title, check.imdb_id, check.plot),
            (FLAGGED, "Amber Lantern", "Amber Lantern", "tt0000044", "About Amber Lantern."),
        )
        self.assertTrue(check.poster_url.endswith("/44.jpg"))
        self.assertEqual((check.genres, check.certifications, check.violence_rating, check.guide_votes), ([], {}, None, {}))
        self.assertNotIn("_duplicate", item.signals)
        self.assertTrue(item.signals["_identity"]["ok"])
        self.assertEqual(item.signals["keyword"], ["list-a-word"])
        self.assertEqual([r["kind"] for r in item.reasons], ["rule"])
        self.assertNotIn("qBittorrent", item.error_message)
        self.assertEqual(len(await self.everything(item_id)), 2, "the search for the old title is gone")
        left = json.dumps([item.reasons, item.auto_reasons, item.signals, item.error_message])
        self.assertNotIn("Harbour Lights Forever", left)

    async def test_the_guide_of_the_new_title_is_read(self) -> None:
        self.patch(pipeline, "_needed", lambda _item: {"imdb.violence"})
        self.guide_of.return_value = ParentsGuide(violence_rating=SeverityRating.MILD, votes={"VIOLENCE": 9}, fetched=True)
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(RIGHT))
        self.guide_of.assert_awaited_once_with("tt0000022")
        check = await self.check(item_id)
        self.assertEqual((check.violence_rating, check.guide_votes), (SeverityRating.MILD, {"VIOLENCE": 9}))

    async def test_later_rechecks_keep_it_and_still_say_who_set_it(self) -> None:
        self.use(config(auto="shadow"))
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(RIGHT))
        chosen = (await self.row(item_id)).signals["_match_set"]
        self.paths.clear()
        self.assertTrue((await actions.rerun(item_id)).ok)
        await self.set(item_id, status=S.AWAITING_DATA)
        await pipeline.recheck_waiting_items()
        self.assertEqual(self.paths, [f"/movie/{RIGHT}"] * 2)
        # An outage in the hourly re-check empties the check, and not whose word the match is.
        self.down = 503
        await self.set(item_id, status=S.AWAITING_DATA)
        with mock.patch("vettarr.checker.tmdb_client._RETRY_PAUSE", 0.0):
            await pipeline.recheck_waiting_items()
        item = await self.row(item_id)
        self.assertEqual((item.named_tmdb_id, item.title, item.signals["_match_set"]), (RIGHT, "Copper Moon", chosen))

    async def test_a_second_correction_still_knows_what_the_post_said(self) -> None:
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(FLAGGED))
        await actions.set_match(item_id, str(RIGHT))
        chosen = (await self.row(item_id)).signals["_match_set"]
        self.assertEqual((chosen["was"], chosen["post_title"], chosen["post_year"]), (FLAGGED, "Harbour Light", 2024))

    async def test_the_event_log_has_both_ids(self) -> None:
        item_id = await self.mismatched()
        lost.drain()
        await actions.set_match(item_id, str(RIGHT))
        written = events._drain(10)
        self.assertEqual([kind for _at, kind, _id, _p in written], [events.MATCH_SET, events.DECISION])
        payload = written[0][3]
        self.assertEqual(
            (payload["old_tmdb_id"], payload["tmdb_id"], payload["title"], payload["post_title"]),
            (WRONG, RIGHT, "Copper Moon", "Harbour Light"),
        )
        self.assertEqual(
            cards.describe(events.MATCH_SET, payload),
            "A person set the TMDB match to \u201cCopper Moon\u201d (2019): TMDB 22, before TMDB 11",
        )
        row = Event(kind=events.MATCH_SET, at=lost.LONG_AGO, item_id=item_id, payload=payload)
        self.assertIn("TMDB 22, before TMDB 11.", stats.log_row(row).text)

    async def test_the_item_says_who_set_it_and_what_the_post_says(self) -> None:
        self.use(config(auto="shadow"))
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(RIGHT))
        item = await self.row(item_id)
        card = cards.Card(item, await self.check(item_id))
        self.assertEqual(
            card.match_set,
            "A person set the TMDB match to \u201cCopper Moon\u201d (2019), TMDB 22, instead of TMDB 11. "
            "The post was read as \u201cHarbour Light\u201d (2024).",
        )
        self.assertIsNone(card.doubted_match)
        self.assertIn("the post may name another title", " ".join(item.auto_reasons))

    async def test_a_duplicate_is_looked_for_under_the_new_id(self) -> None:
        await self.film(S.COMPLETED, title="Luna de Cobre", year=2019, named_tmdb_id=RIGHT)
        item_id = await self.mismatched()
        self.assertIn("still leaves it to you", (await actions.set_match(item_id, str(RIGHT))).message)
        item = await self.row(item_id)
        self.assertEqual((item.status, item.error_message), (S.PENDING_REVIEW, "Already approved in vettarr: Luna de Cobre"))

    async def test_a_copy_of_the_old_title_no_longer_holds_it(self) -> None:
        await self.film(S.COMPLETED, title="Harbour Light", year=2024)
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(RIGHT))
        self.assertEqual((await self.row(item_id)).status, S.APPROVED)

    async def test_the_search_and_the_delivery_get_the_new_title(self) -> None:
        item_id = await self.mismatched()
        await actions.set_match(item_id, str(RIGHT))
        [ref] = await search_jobs._claim_approved_items(5)
        self.assertEqual(
            (ref.title, ref.year, ref.tmdb_id, ref.imdb_id, ref.tmdb_title, ref.match_doubted),
            ("Copper Moon", 2019, RIGHT, "tt0000022", "Copper Moon", False),
        )
        self.assertIsNone(delivery._check_identity(await self.row(item_id), "Radarr"))
        self.assertTrue(fits.fits("Copper.Moon.2019.1080p.WEB-DL.x264-GRP", ref)[0])
        # The post's own words were never judged: a release of that name is not the title.
        self.assertFalse(fits.fits("Harbour.Light.2024.1080p.WEB-DL.x264-GRP", ref)[0])

    async def test_the_seeders_rule_reads_a_search_for_the_new_title(self) -> None:
        cfg = config()
        cfg = cfg.model_copy(update={"policy": cfg.policy.model_validate({
            **cfg.policy.model_dump(mode="json", exclude_unset=True),
            "rules": [
                {"id": "words", "check": "keyword", "matches_any": ["list-a-word"], "on_hit": "review"},
                {"id": "few", "check": "seeders", "at_most": 5, "on_hit": "review"},
            ],
        })})
        self.use(cfg)
        self.addCleanup(gather.forget_kept)
        found = SimpleNamespace(title="Copper.Moon.2019.1080p-GRP", size=4 * 1024**3, seeders=50, guid="g")
        search = mock.AsyncMock(return_value=search_service.SearchResult(results=[found], query="q"))
        item_id = await self.mismatched()
        gather._keep(("search", item_id), (1, True, 1, 4 * 1024**3), 60)
        with mock.patch.object(search_service, "search_for", search):
            await actions.set_match(item_id, str(RIGHT))
        self.assertEqual(search.await_args.args[0].title, "Copper Moon")
        self.assertEqual((await self.row(item_id)).signals["seeders"], 50)

    async def test_the_posts_own_torrent_is_not_downloaded_as_another_title_unseen(self) -> None:
        item_id = await self.mismatched(raw_text=MAGNET)
        await actions.set_match(item_id, str(RIGHT))
        item = await self.row(item_id)
        self.assertEqual(item.status, S.PENDING_REVIEW)
        self.assertIn("the magnet this post carries is downloaded as it is", " ".join(item.auto_reasons))
        # Radarr is given the id and picks its own release: nothing of the post's is downloaded.
        self.use(config(deliver="radarr"))
        item_id = await self.mismatched(raw_text=MAGNET)
        await actions.set_match(item_id, str(RIGHT))
        self.assertEqual((await self.row(item_id)).status, S.APPROVED)

    async def test_the_words_of_the_post_are_read_without_its_own_title(self) -> None:
        self.use(config(auto="shadow"))
        item_id = await self.mismatched(title="Cam", year=2018, raw_text="Cam (2018) 1080p WEB-DL x264-GRP")
        await actions.set_match(item_id, str(RIGHT))
        self.assertEqual((await self.row(item_id)).signals["release_source"], ["WEB-DL"])


class RaceTests(SetMatchCase):
    DATABASE = "set_match_race_probe"

    async def test_of_two_clicks_one_acts(self) -> None:
        for ids in ((RIGHT, RIGHT), (RIGHT, FLAGGED)):
            for shadow in (False, True):
                with self.subTest(ids=ids, shadow=shadow):
                    self.use(config(auto="shadow" if shadow else "on"))
                    item_id = await self.mismatched()
                    lost.drain()
                    both = asyncio.Barrier(2)

                    async def together():
                        await both.wait()  # Both have read the item before either claims it.

                    self.meanwhile = together
                    results = await asyncio.gather(*(actions.set_match(item_id, str(i)) for i in ids))
                    self.meanwhile = None
                    self.assertEqual(sorted(r.status.value for r in results), ["busy", "ok"])
                    self.assertEqual([k for k, _ in lost.drain()].count(events.MATCH_SET), 1)
                    won = ids[[r.ok for r in results].index(True)]
                    self.assertEqual((await self.row(item_id)).named_tmdb_id, won)
                    self.assertEqual((await self.check(item_id)).tmdb_id, won)

    async def test_the_second_of_two_clicks_in_a_row_comes_too_late(self) -> None:
        """The first is done, and held the item again, before the second claims."""
        item_id = await self.mismatched()
        first = []

        async def other():
            self.meanwhile = None
            first.append(await actions.set_match(item_id, str(FLAGGED)))

        self.meanwhile = other
        second = await actions.set_match(item_id, str(RIGHT))
        self.assertTrue(first[0].ok)
        self.assertEqual((second.status, second.message), (actions.Status.BUSY, actions.MATCH_MOVED))
        self.assertEqual((await self.row(item_id)).named_tmdb_id, FLAGGED)

    async def test_a_decision_a_person_took_while_tmdb_answered_stands(self) -> None:
        for act, status in ((lambda i: actions.approve(i), S.APPROVED), (lambda i: actions.reject(i, None), S.REJECTED)):
            with self.subTest(status=status.value):
                item_id = await self.mismatched()
                self.meanwhile = lambda act=act, i=item_id: act(i)
                result = await actions.set_match(item_id, str(RIGHT))
                self.assertEqual(result.status, actions.Status.BUSY)
                self.assertEqual((await self.row(item_id)).status, status)
                self.assertEqual((await self.check(item_id)).tmdb_id, WRONG)

    async def test_an_item_that_moved_while_tmdb_answered_is_left_where_it_went(self) -> None:
        """A re-check held it, or a person confirmed the policy's rejection: neither is what was read."""
        for status, values, moved in (
            (S.AWAITING_DATA, {}, {"status": S.PENDING_REVIEW}),
            (S.REJECTED, {"policy_outcome": "reject"}, {"reviewed_at": datetime.now(timezone.utc)}),
        ):
            with self.subTest(status=status.value):
                item_id = await self.mismatched(status, **values)

                async def move(item_id=item_id, moved=moved):
                    async with self.session() as session:
                        await session.execute(update(MediaItem).where(MediaItem.id == item_id).values(**moved))
                        await session.commit()
                    self.then = await self.everything(item_id)

                self.meanwhile = move
                result = await actions.set_match(item_id, str(RIGHT))
                self.assertEqual(result.status, actions.Status.BUSY)
                self.assertEqual(await self.everything(item_id), self.then)

    async def test_deleting_the_item_while_it_is_decided_waits_for_nothing(self) -> None:
        item_id = await self.mismatched()
        real = pipeline._last_look

        async def deleted(*args, **kwargs):
            await asyncio.wait_for(self.delete(item_id), 5)
            return await real(*args, **kwargs)

        self.patch(pipeline, "_last_look", deleted)
        result = await actions.set_match(item_id, str(RIGHT))
        self.assertEqual(result.status, actions.Status.NOT_FOUND)
        self.assertEqual(await self.everything(item_id), [])

    async def test_a_rejection_while_it_is_decided_stands_at_once_with_nothing_of_the_new_title(self) -> None:
        item_id = await self.mismatched()
        real = pipeline._check_duplicate

        async def rejected(session, item, **kwargs):
            # It must not wait for a lock this run holds.
            done = await asyncio.wait_for(actions.reject(item_id, None), 5)
            self.assertTrue(done.ok)
            return await real(session, item, **kwargs)

        self.patch(pipeline, "_check_duplicate", rejected)
        before = await self.everything(item_id)
        result = await actions.set_match(item_id, str(RIGHT))
        self.assertEqual(result.status, actions.Status.BUSY)
        after = await self.everything(item_id)
        self.assertEqual(after[0]["status"], S.REJECTED)
        self.assertEqual(after[1:], before[1:])
        for column in ("title", "year", "named_tmdb_id", "signals", "reasons"):
            self.assertEqual(after[0][column], before[0][column])

    async def test_a_run_that_breaks_off_leaves_the_item_as_it_was(self) -> None:
        for step in ("_check_duplicate", "_decide", "_last_look", "_write_recheck_result"):
            for status, values in ((S.PENDING_REVIEW, {}), (S.REJECTED, {"policy_outcome": "reject"})):
                with self.subTest(step=step, status=status.value):
                    item_id = await self.mismatched(status, **values)
                    with mock.patch.object(pipeline, step, mock.AsyncMock(side_effect=ConnectionError("gone"))):
                        await self.assert_refused(item_id, str(RIGHT), "Nothing was changed")

    async def test_tmdb_is_asked_once_so_it_cannot_fail_halfway(self) -> None:
        item_id = await self.mismatched()

        async def goes_down():
            if len(self.paths) > 1:
                self.down = 503

        self.meanwhile = goes_down
        self.assertTrue((await actions.set_match(item_id, str(RIGHT))).ok)
        self.assertEqual(self.paths, [f"/movie/{RIGHT}"])

    async def test_a_restart_in_the_middle_leaves_the_old_title_whole(self) -> None:
        item_id = await self.mismatched()
        before = await self.everything(item_id)
        with (
            mock.patch.object(pipeline, "_check_duplicate", mock.AsyncMock(side_effect=asyncio.CancelledError)),
            self.assertRaises(asyncio.CancelledError),
        ):
            await actions.set_match(item_id, str(RIGHT))
        self.assertEqual((await self.row(item_id)).error_message, OP_RECHECK)
        await pipeline.recover_stranded_rechecks()
        after = await self.everything(item_id)
        self.assertEqual(after[0]["status"], S.AWAITING_DATA)
        self.assertEqual(after[1:], before[1:])
        self.assertEqual((after[0]["title"], after[0]["named_tmdb_id"], after[0]["signals"]),
                         (before[0]["title"], None, before[0]["signals"]))


class PageTests(web.WebCase):
    def detail(self, **values) -> cards.Detail:
        item = test_actions.make_item(test_actions.Store(), 1, media_type=MediaType.MOVIE, title="Harbour Light", raw_text=POST)
        for name, value in values.items():
            setattr(item, name, value)
        return cards.detail_of(item)

    def page(self, **values) -> str:
        self.sign_in()
        self.load_detail.return_value = self.detail(**values)
        with mock.patch.object(runtime, "_config", config()):
            return self.get("/item/1").text

    def send(self, result, **headers):
        action = mock.AsyncMock(return_value=result)
        with mock.patch.object(actions, "set_match", action), mock.patch.object(runtime, "_config", config()):
            answer = self.post("/item/1/match", data={"tmdb": "22"}, headers={"HX-Request": "true", **headers})
        return answer, action

    def test_the_fold_is_offered_where_a_match_can_be_set(self) -> None:
        offered = "Wrong TMDB match? Set another"
        for values in (
            {}, {"media_type": MediaType.SERIES}, {"status": S.AWAITING_DATA},
            {"status": S.REJECTED, "policy_outcome": "reject", "reviewed_at": None},
        ):
            with self.subTest(**{k: str(v) for k, v in values.items()}):
                page = self.page(**values)
                self.assertIn(offered, page)
                self.assertIn('<label class="label" for="match-tmdb">', page)
                self.assertIn('hx-post="/item/1/match"', page)
        for values in (
            {"origin_key": "seerr:requests:5"}, {"media_type": MediaType.EBOOK}, {"title": None},
            *({"status": s} for s in (S.APPROVED, S.DOWNLOADING, S.COMPLETED, S.SEARCHING, S.ERROR, S.NO_MATCH, S.CHECKING)),
            {"status": S.REJECTED, "policy_outcome": "reject", "reviewed_at": lost.LONG_AGO},
        ):
            with self.subTest(**{k: str(v) for k, v in values.items()}):
                self.assertNotIn(offered, self.page(**values))

    def test_a_refusal_is_a_sentence_and_leaves_the_field_as_typed(self) -> None:
        self.sign_in()
        answer, _ = self.send(actions.ActionResult(1, actions.Status.FAILED, "TMDB <b>did not answer"))
        self.assertEqual((answer.status_code, answer.text), (422, "TMDB &lt;b&gt;did not answer"))
        answer, _ = self.send(actions.ActionResult(1, actions.Status.BUSY, "Moved."))
        self.assertEqual(answer.status_code, 409)

    def test_a_match_that_was_set_draws_the_item_again(self) -> None:
        self.sign_in()
        self.load_detail.return_value = self.detail()
        answer, action = self.send(actions.ActionResult(1, actions.Status.OK, "Matched to Copper Moon (2019)."))
        action.assert_awaited_once_with(1, "22")
        self.assertIn('<article id="item-panel"', answer.text)
        self.assertIn("item-1", json.loads(answer.headers["HX-Trigger"]))

    def test_only_a_signed_in_page_of_this_site_may_send_it(self) -> None:
        ok = actions.ActionResult(1, actions.Status.OK, "x")
        _answer, action = self.send(ok)
        action.assert_not_awaited()
        self.sign_in()
        answer, action = self.send(ok, Origin="https://elsewhere.example")
        self.assertEqual(answer.status_code, 403)
        action.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
