"""``vettarr library-check``: every title already in Jellyfin lands in the right group.

One local server stands in for Jellyfin and TMDB and records every request.
The guards: what nobody could check never reads as clear, a rule about the
release or the library is never checked, and Jellyfin sees nothing but GET.
"""

from __future__ import annotations

import contextlib
import http.server
import importlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx

from vettarr import __main__ as entry
from vettarr import library_check
from vettarr.checker import policy as engine
from vettarr.checker import tmdb_client
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.config import runtime
from vettarr.config.schema import Config
from vettarr.models import SeverityRating

JELLYFIN_KEY = "jellyfin-test-key"
TMDB_KEY = "tmdb-test-key"


def in_jellyfin(n: int, name: str, tmdb=None, *, year=2020, rating="PG", kind="Movie", original=None) -> dict:
    item = {"Id": f"id-{n}", "Name": name, "Type": kind, "ProviderIds": {"Imdb": f"tt{n}"}}
    if original:
        item["OriginalTitle"] = original
    if tmdb is not None:
        item["ProviderIds"]["Tmdb"] = str(tmdb)
    if year is not None:
        item["ProductionYear"] = year
    if rating:
        item["OfficialRating"] = rating
    return item


def film(title: str, *, year=2020, us=("PG",), keywords=("list-b-word",), **fields) -> dict:
    return {
        "title": title, "original_title": title, "release_date": f"{year}-05-01",
        "genres": [{"id": 18, "name": "Drama"}], "keywords": {"keywords": [{"name": k} for k in keywords]},
        "external_ids": {"imdb_id": "tt900"},
        "release_dates": {"results": [{"iso_3166_1": "US", "release_dates": [
            {"certification": r, "type": 3, "release_date": f"{year}-05-01T00:00:00.000Z"} for r in us]}]},
        **fields,
    }


def show(title: str, *, us="TV-G") -> dict:
    return {
        "name": title, "original_name": title, "first_air_date": "2020-05-01",
        "genres": [{"id": 18, "name": "Drama"}], "keywords": {"results": [{"name": "list-b-word"}]},
        "external_ids": {"imdb_id": "tt901"}, "content_ratings": {"results": [{"iso_3166_1": "US", "rating": us}]},
    }


LIBRARY = [
    in_jellyfin(1, "Harbor Lights", 11),
    in_jellyfin(2, "Paper Kites", 12),
    in_jellyfin(3, "Quiet Orchard", 13, rating=None),
    in_jellyfin(4, "Holiday Tape"),
    in_jellyfin(5, "Little Boats", 15),
    in_jellyfin(6, "Tall Grass", 16, kind="Series", rating="TV-G"),
]
RECORDS = {
    "/movie/11": film("Harbor Lights", us=("R",)),
    "/movie/12": film("Paper Kites", keywords=("list-a-word",)),
    "/movie/13": film("Quiet Orchard"),
    "/movie/15": film("Little Boats"),
    "/tv/16": show("Tall Grass"),
}
GROUPS = ("refused", "asked", "unchecked", "clear_without_guide", "clear")
RULES = [
    {"id": "too-old", "check": "certification", "at_least": "US:PG-13", "on_hit": "reject"},
    {"id": "words", "check": "keyword", "matches_any": ["list-a-word"], "on_hit": "review"},
]
GUIDE_RULE = {"id": "violence", "check": "imdb.violence", "at_least": "severe", "on_hit": "reject"}


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.library = list(LIBRARY)
        self.records = dict(RECORDS)
        self.list_status = 200
        #: What Jellyfin counts, in place of what it lists; None leaves the count out.
        self.count: object = "right"
        #: The library from the second request on.
        self.later: list | None = None
        self.seen: list[tuple[str, str, dict]] = []


class Handler(http.server.BaseHTTPRequestHandler):
    def _answer(self) -> None:
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.server.seen.append((self.command, url.path, query))
        status, body = 200, None
        if url.path == "/Items":
            start = int(query.get("StartIndex", 0))
            kinds = query["IncludeItemTypes"].split(",")
            # A broken item is listed whatever was asked for.
            items = [i for i in self.server.library
                     if not isinstance(i, dict) or i.get("Type") not in ("Movie", "Series") or i["Type"] in kinds]
            status = self.server.list_status
            body = {"Items": items[start:start + int(query.get("Limit", len(items)))]}
            if self.server.count is not None:
                body["TotalRecordCount"] = len(items) if self.server.count == "right" else self.server.count
            if self.server.later is not None:
                self.server.library = self.server.later
        else:
            body = self.server.records.get(url.path.removeprefix("/3"), 404)
            if isinstance(body, int):
                status, body = body, {}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _answer

    def log_message(self, *args) -> None:
        pass


class Screen(io.StringIO):
    terminal = False

    def isatty(self) -> bool:
        return self.terminal


class LibraryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = Server()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        previous = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, previous)
        for patch in (
            mock.patch.object(tmdb_client, "_BASE", f"{self.url}/3"),
            mock.patch.object(tmdb_client, "_RETRY_PAUSE", 0.0),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def config(self, *rules, integrations=None, **policy) -> Config:
        return Config.model_validate({
            "integrations": {
                "jellyfin": {"url": self.url, "api_key": JELLYFIN_KEY}, "tmdb": {"api_key": TMDB_KEY},
                **(integrations or {}),
            },
            "policy": {"rules": list(rules or RULES), **policy},
        })

    def command(self, *args: str, cfg: Config | None = None, terminal: bool = False) -> tuple[int, str, str]:
        """The exit code, stdout and stderr of ``vettarr library-check`` with these arguments."""
        out, err = Screen(), Screen()
        out.terminal = err.terminal = terminal
        with (
            mock.patch.object(runtime, "_config", cfg or self.config()),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit) as stopped,
        ):
            entry.main(["library-check", *args])
        return stopped.exception.code, out.getvalue(), err.getvalue()

    def report(self, *args: str, cfg: Config | None = None) -> tuple[int, dict]:
        code, out, _ = self.command("--json", *args, cfg=cfg)
        return code, json.loads(out)

    def titles(self, report: dict) -> dict[str, list[str]]:
        return {group: [row["title"] for row in report.get(group, ())] for group in GROUPS}

    def why(self, report: dict, group: str) -> list[str]:
        return [reason["text"] for row in report[group] for reason in row["reasons"]]


class GroupTests(LibraryCase):
    def test_each_title_lands_in_its_group(self) -> None:
        code, report = self.report()
        self.assertEqual(code, 0)
        self.assertEqual(self.titles(report), {
            "refused": ["Harbor Lights"], "asked": ["Paper Kites"], "unchecked": ["Holiday Tape"],
            "clear_without_guide": [], "clear": ["Little Boats", "Quiet Orchard", "Tall Grass"],
        })
        self.assertEqual(report["refused"][0]["reasons"], [{"rule": "too-old", "text": "certification: US:R"}])
        self.assertEqual(report["asked"][0]["reasons"], [{"rule": "words", "text": "keyword: list-a-word"}])
        self.assertEqual(self.why(report, "unchecked"), ["Jellyfin has no TMDB id for it"])
        self.assertEqual([row["title"] for name in ("refused", "asked", "unchecked", "clear")
                          for row in report[name] if row["unrated"]], ["Quiet Orchard"])
        self.assertTrue(report["complete"])

    def test_the_text_has_the_groups_in_order_and_the_reasons(self) -> None:
        code, out, err = self.command()
        self.assertEqual((code, err), (0, ""))
        counts = "1 refused, 1 asked about, 1 not checked, 0 clear so far, 3 clear"
        self.assertEqual((out.splitlines()[0], out.splitlines()[-1]), (counts, counts))
        marks = ["Would be refused (1)", "  Harbor Lights (2020) [film, PG in Jellyfin] too-old: certification: US:R",
                 "Would be asked about (1)", "Could not be checked (1)", "Holiday Tape",
                 "Clear so far, parents guide not asked (0)", "Clear (3)",
                 "  Quiet Orchard (2020) [film, no rating in Jellyfin] no rule hit (2 checked)",
                 "No rating in Jellyfin: 1."]
        places = [out.find(mark) for mark in marks]
        self.assertNotIn(-1, places, out)
        self.assertEqual(places, sorted(places))

    def test_jellyfin_and_tmdb_see_only_get(self) -> None:
        self.command()
        self.assertEqual({method for method, _, _ in self.server.seen}, {"GET"})
        self.assertEqual([path for _, path, _ in self.server.seen].count("/Items"), 1)

    def test_no_key_and_no_address_is_printed(self) -> None:
        self.server.records["/movie/11"] = 500
        self.server.records["/movie/12"] = 401
        for args in ((), ("--json",)):
            text = "".join(map(str, self.command(*args)))
            for secret in (JELLYFIN_KEY, TMDB_KEY, "127.0.0.1"):
                self.assertNotIn(secret, text)

    def test_one_type(self) -> None:
        _, report = self.report("--type", "series")
        self.assertEqual(self.titles(report), {
            "refused": [], "asked": [], "unchecked": [], "clear_without_guide": [], "clear": ["Tall Grass"]})

    def test_a_placeholder_rating_counts_as_unrated(self) -> None:
        self.server.library = [in_jellyfin(5, "Little Boats", 15, rating="nr")]
        self.assertTrue(self.report()[1]["clear"][0]["unrated"])

    def test_a_translated_title_is_checked_and_both_are_printed(self) -> None:
        self.server.library = [in_jellyfin(5, "Barquitos", 15, original="Little Boats")]
        for language, record in (("the original", film("Little Boats")),
                                 ("a third", film("Kleine Boote", original_title="Little Boats"))):
            with self.subTest(language=language):
                self.server.records["/movie/15"] = record
                _, out, _ = self.command()
                self.assertIn("Clear (1)", out)
                self.assertIn(f"[{record['title']} (2020) at TMDB]", out)
                self.server.records["/movie/15"] = {**record, "release_dates": RECORDS["/movie/11"]["release_dates"]}
                self.assertEqual(self.titles(self.report()[1])["refused"], ["Barquitos"])

    def test_the_same_title_is_printed_once(self) -> None:
        for name, year, differs in (("Little Boats", 2020, False), ("LITTLE BOATS!", 2020, False),
                                    ("Little Boats", None, False), ("Little Boats", 0, False),
                                    ("Little Boats", 2021, True)):
            with self.subTest(name=name, year=year):
                self.server.library = [in_jellyfin(5, name, 15, year=year)]
                _, out, _ = self.command()
                self.assertIn("Clear (1)", out)
                self.assertEqual("[Little Boats (2020) at TMDB]" in out, differs, out)

    def test_a_title_cannot_drive_the_terminal(self) -> None:
        self.server.library = [in_jellyfin(5, "Little\x1b[2J\nBoats\ud800", 15)]
        _, out, _ = self.command()
        self.assertIn("  Little [2J Boats (2020)", out)
        self.assertNotIn("\x1b", out)


class ScreenTests(LibraryCase):
    def test_progress_goes_to_a_terminal_only(self) -> None:
        _, out, err = self.command(terminal=True)
        self.assertIn("Checked 6 of 6", err)
        self.assertNotIn("of 6", out)
        self.assertEqual(self.command("--json", terminal=True)[2], "")
        self.assertEqual(self.command()[2], "")

    def test_an_interrupt_ends_in_one_line(self) -> None:
        with mock.patch.object(library_check, "run", side_effect=KeyboardInterrupt):
            code, out, err = self.command()
        self.assertEqual((code, out, err.count("\n")), (130, "", 1))


class RulesCheckedTests(LibraryCase):
    def test_a_rule_about_the_library_or_the_release_never_hits(self) -> None:
        others = [
            {"id": "owned", "check": "in_library", "is": True, "on_hit": "reject"},
            {"id": "big", "check": "size_gb", "at_least": 0, "on_hit": "review"},
            {"id": "mixed", "on_hit": "reject", "any": [
                {"check": "year", "at_least": 1900}, {"check": "seeders", "at_most": 1}]},
            {"id": "trusted", "check": "year", "at_least": 1900, "on_hit": "approve"},
            {"id": "tell", "check": "year", "at_least": 1900, "on_hit": "notify"},
        ]
        _, report = self.report(cfg=self.config(*others, *RULES))
        self.assertEqual(self.titles(report)["refused"], ["Harbor Lights"])
        self.assertEqual(self.titles(report)["clear"], ["Little Boats", "Quiet Orchard", "Tall Grass"])
        self.assertEqual({n["rule"]: n["why"] for n in report["not_checked_here"]}, {
            "owned": "reject on in_library", "big": "review on size_gb", "mixed": "reject on year, seeders",
            "trusted": "approve on year", "tell": "notify on year",
        })
        out = self.command(cfg=self.config(*others, *RULES))[1]
        self.assertEqual(out.count("in_library"), 1)

    def test_only_unchecked_rules_clear_nothing(self) -> None:
        _, report = self.report(cfg=self.config({"id": "owned", "check": "in_library", "is": True}))
        self.assertEqual(report["clear"], [])
        self.assertEqual(len(report["unchecked"]), len(LIBRARY))

    def test_the_mode_of_the_type_speaks_first(self) -> None:
        _, report = self.report("--type", "movie", cfg=self.config(types={"movie": {"mode": "never"}}))
        self.assertEqual(len(report["asked"]), 5)
        _, report = self.report("--type", "movie", cfg=self.config(types={"movie": {"mode": "always"}}))
        self.assertEqual(len(report["unchecked"]), 5)
        _, report = self.report("--type", "series", cfg=self.config({**RULES[0], "types": ["movie"]}))
        self.assertEqual(self.why(report, "asked"), ["no rule applies to series, so nothing was checked"])

    def test_tmdb_is_not_asked_when_no_rule_reads_it(self) -> None:
        """Its silence hid why nothing was checked, and stopped the run."""
        self.server.records = {path: 503 for path in self.server.records}
        for policy, group, why in (
            ({"types": {"movie": {"mode": "always"}}}, "unchecked", "movie is always approved, so no rule was checked"),
            ({"types": {"movie": {"mode": "never"}}}, "asked", "movie is always reviewed by hand"),
        ):
            with self.subTest(policy=policy):
                self.server.seen.clear()
                code, report = self.report("--type", "movie", cfg=self.config(**policy))
                self.assertEqual((code, self.why(report, group)), (0, [why] * 5))
                self.assertFalse([path for _, path, _ in self.server.seen if path.startswith("/3/")])

    def test_a_title_no_rule_asks_about_does_not_end_a_silence(self) -> None:
        self.server.library = [
            in_jellyfin(1, "Film 1", 1), in_jellyfin(2, "Film 2", 2), in_jellyfin(3, "Show", 3, kind="Series"),
            in_jellyfin(4, "Film 4", 4), in_jellyfin(5, "Film 5", 5)]
        self.server.records = {f"/movie/{n}": 503 for n in (1, 2, 4, 5)}
        code, report = self.report(cfg=self.config(types={"series": {"mode": "never"}}))
        self.assertEqual((code, report["checked"]), (1, 4))

    def test_a_scope_brings_its_rules_and_skips(self) -> None:
        cfg = self.config(scopes=[{
            "id": "kids", "name": "The small ones", "when": {"check": "sender", "any_of": [17]}, "skip": ["too-old"],
            "rules": [{"id": "kids-rating", "check": "certification", "at_least": "US:PG", "on_hit": "reject"}],
        }])
        for name in ("kids", "The small ones"):
            _, report = self.report("--scope", name, cfg=cfg)
            self.assertEqual(report["scope"], "kids")
            self.assertEqual(self.titles(report)["refused"], ["Harbor Lights", "Little Boats", "Paper Kites", "Quiet Orchard"])
            self.assertEqual({r["rule"] for row in report["refused"] for r in row["reasons"]}, {"kids-rating", "words"})
        code, out, err = self.command("--scope", "teens", cfg=cfg)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("kids (The small ones)", err)
        self.assertEqual(self.command("--scope", "teens")[0], 2)

    def test_a_name_two_scopes_share_picks_neither(self) -> None:
        when = {"check": "sender", "any_of": [17]}
        cfg = self.config(scopes=[{"id": n, "name": "The small ones", "when": when} for n in ("kids", "babies")])
        code, _, err = self.command("--scope", "The small ones", cfg=cfg)
        self.assertEqual(code, 2)
        self.assertIn("more than one scope is called 'The small ones', so use its id; scopes: kids (The small ones), babies", err)
        self.assertEqual(self.command("--scope", "babies", cfg=cfg)[0], 0)


class NeverClearTests(LibraryCase):
    """What nobody could check never reads as clear."""

    def only(self, record, *rules, item=None, args=()):
        self.server.library = [item or in_jellyfin(5, "Little Boats", 15)]
        self.server.records["/movie/15"] = record
        return self.report(*args, cfg=self.config(*rules))

    def test_silence_in_the_record(self) -> None:
        listed = {"id": "adults", "check": "certification", "any_of": ["US:NC-17", "GB:18"]}
        cases = [
            (listed, {"us": ()}, "certification: none for GB, US"),
            (listed, {"us": ("NR",)}, "certification: none for GB, US"),
            (RULES[0], {"us": ()}, "certification: none for US"),
            (RULES[1], {"keywords": ()}, "keyword: TMDB lists no keywords"),
            ({"id": "g", "check": "genre", "any_of": [27]}, {"genres": []}, "genre: TMDB lists none"),
            ({"id": "c", "check": "cast", "matches_any": ["Ana Ejemplo"]}, {}, "cast: TMDB lists none"),
            ({"id": "c", "check": "cast", "matches_any": ["Ana Ejemplo"]}, {"credits": {"cast": [{"name": "???"}]}},
             "cast: TMDB lists none"),
            ({"id": "n", "any": [{"check": "studio", "any_of": ["Lumo"]}, {"check": "year", "at_most": 1950}]}, {},
             "studio: TMDB lists none"),
            ({"id": "w", "check": "runtime_minutes", "at_least": 200, "when_missing": "approve"}, {},
             "runtime_minutes: no runtime"),
        ]
        for rule, fields, why in cases:
            with self.subTest(rule=rule, fields=fields):
                code, report = self.only(film("Little Boats", **fields), rule)
                self.assertEqual((code, report["clear"]), (0, []))
                self.assertEqual(self.why(report, "unchecked"), [why])

    def test_a_record_that_answers_is_clear(self) -> None:
        listed = {"id": "adults", "check": "certification", "any_of": ["US:NC-17", "GB:18"]}
        settled = {"id": "s", "all": [{"check": "year", "at_most": 1950}, {"check": "cast", "any_of": ["Ana Ejemplo"]}]}
        _, report = self.only(film("Little Boats"), listed, settled)
        self.assertEqual(self.titles(report)["clear"], ["Little Boats"])

    def test_no_usable_id_and_an_unknown_id(self) -> None:
        old = {"id": "new", "check": "year", "at_most": 1950}
        for tmdb, why in ((None, "Jellyfin has no TMDB id for it"), ("abc", "Jellyfin has no TMDB id for it"),
                          (0, "Jellyfin has no TMDB id for it"), (77, "TMDB has no record with its id, 77")):
            with self.subTest(tmdb=tmdb):
                code, report = self.only(film("x"), old, item=in_jellyfin(5, "Little Boats", tmdb))
                self.assertEqual((code, self.why(report, "unchecked"), report["clear"]), (0, [why], []))

    def test_an_id_that_is_another_title_answers_nothing(self) -> None:
        for name, year, original in (
            ("Violent Show", 2008, None), ("Violent Show", 2008, "Violent Show"),
            ("Art of Travel", 1987, None), ("Art of Travel", 1987, "Art of Travel"), ("Art", None, None),
        ):
            for ratings in (("PG",), ("R",)):
                with self.subTest(name=name, year=year, original=original, ratings=ratings):
                    item = in_jellyfin(5, name, 15, year=year, original=original)
                    code, report = self.only(film("Art of Travel", year=2008, us=ratings), RULES[0], item=item)
                    self.assertEqual((code, self.titles(report)["unchecked"]), (0, [name]))
                    self.assertEqual(self.why(report, "unchecked"), ["its id, 15, is Art of Travel (2008) at TMDB"])
        self.assertEqual(self.command()[1].count("Art of Travel"), 1)
        with mock.patch.object(library_check, "fetch_parents_guide") as fetch:
            self.only(film("Art of Travel", year=2008), GUIDE_RULE, args=("--with-guide",))
        fetch.assert_not_called()

    def test_without_the_guide_a_title_is_clear_so_far(self) -> None:
        both = [RULES[0], GUIDE_RULE, {"id": "gore", "all": [{"check": "imdb.violence", "at_least": "mild"},
                                                             {"check": "year", "at_least": 1900}]}]
        with mock.patch.object(library_check, "fetch_parents_guide") as fetch:
            code, report = self.only(film("Little Boats"), *both)
            _, out, _ = self.command(cfg=self.config(*both))
        fetch.assert_not_called()
        self.assertEqual((code, self.titles(report)["clear_without_guide"], report["clear"]), (0, ["Little Boats"], []))
        self.assertEqual(self.why(report, "clear_without_guide"), ["no rule hit (1 of 3 checked)"])
        self.assertIn("Clear so far, parents guide not asked (1)", out)
        self.assertIn("not checked: violence, gore. Add --with-guide.", out)
        self.assertEqual(out.count("--with-guide"), 1)

    def test_a_hit_that_only_an_empty_list_makes_is_a_gap(self) -> None:
        family = {"check": "genre", "any_of": ["Family"]}
        for rule in ({"id": "f", "on_hit": "reject", "not": family},
                     {"id": "f", "on_hit": "review", "all": [{"not": family}, {"check": "year", "at_least": 1950}]}):
            with self.subTest(rule=rule):
                _, report = self.only(film("Little Boats", genres=[]), rule)
                self.assertEqual(self.why(report, "unchecked"), ["genre: TMDB lists none"])
                _, report = self.only(film("Little Boats"), rule)
                self.assertEqual(report["unchecked"], [])
                self.assertEqual(len(report["refused"] + report["asked"]), 1)
        # What hits on data that is there is a hit, whatever else is empty.
        _, report = self.only(film("Little Boats", genres=[]), {
            "id": "f", "on_hit": "reject", "any": [{"not": family}, {"check": "year", "at_least": 1950}]})
        self.assertEqual(self.titles(report)["refused"], ["Little Boats"])

    def test_another_gap_beside_the_guide_is_not_clear_so_far(self) -> None:
        guide = {"check": "imdb.violence", "at_least": "severe"}
        silent = {"check": "cast", "any_of": ["Ana Ejemplo"]}
        for rules in ([GUIDE_RULE, {"id": "c", **silent}], [{"id": "a", "any": [guide, silent]}],
                      [{"id": "a", "all": [guide, {"not": silent}]}]):
            with self.subTest(rules=rules):
                _, report = self.only(film("Little Boats"), *rules)
                self.assertEqual(self.titles(report)["unchecked"], ["Little Boats"])
        settled = {"id": "a", "any": [guide, {"all": [silent, {"check": "year", "at_most": 1950}]}]}
        self.assertEqual(self.titles(self.only(film("Little Boats"), settled)[1])["clear_without_guide"], ["Little Boats"])

    def test_a_guide_nobody_can_read_is_not_clear_so_far(self) -> None:
        _, report = self.only(film("Little Boats", external_ids={}), GUIDE_RULE)
        self.assertEqual(self.why(report, "unchecked"), ["imdb.violence: no TMDB match with an IMDb id"])
        self.server.records["/movie/15"] = film("Little Boats")
        off = self.config(GUIDE_RULE, integrations={"imdb_guide": {"enabled": False}})
        self.assertEqual(self.why(self.report(cfg=off)[1], "unchecked"), ["imdb.violence: integrations.imdb_guide is not enabled"])
        self.assertNotIn("--with-guide", self.command(cfg=off)[1])

    def test_with_the_guide(self) -> None:
        def guide(rating, votes=50):
            return ParentsGuide(violence_rating=rating, fetched=True, votes={"VIOLENCE": votes})

        for found, group, code in (
            (guide(SeverityRating.SEVERE), "refused", 0), (guide(SeverityRating.MILD), "clear", 0),
            (guide(SeverityRating.SEVERE, 3), "unchecked", 0), (ParentsGuide(error="title not found"), "unchecked", 0),
            (ParentsGuide(error="http 403"), "unchecked", 1),
        ):
            with self.subTest(found=found), mock.patch.object(
                library_check, "fetch_parents_guide", mock.AsyncMock(return_value=found)
            ):
                got, report = self.only(film("Little Boats"), GUIDE_RULE, args=("--with-guide",))
                self.assertEqual((got, self.titles(report)[group]), (code, ["Little Boats"]))

    def test_the_guide_is_not_asked_for_when_no_rule_reads_it(self) -> None:
        with mock.patch.object(library_check, "fetch_parents_guide") as fetch:
            self.report("--with-guide")
        fetch.assert_not_called()

    def test_votes_before_the_release_do_not_count(self) -> None:
        severe = {"severity": "mild", "votes": 90, "breakdown": {}}
        policy = self.config(GUIDE_RULE).policy
        signals = {"imdb.violence": severe, "_released_on": "2026-10-11"}
        for day, group in ((11, engine.UNCHECKED), (12, engine.CLEAR)):
            now = datetime(2026, 10, day, 12, tzinfo=timezone.utc)
            self.assertEqual(engine.check_title("movie", signals, policy, now=now)[0], group)


class FailureTests(LibraryCase):
    def test_a_list_that_fails_checks_nothing(self) -> None:
        self.server.list_status = 500
        why = "stopped after 0 of an unknown number of titles: Jellyfin could not be read (HTTP 500)"
        code, out, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn(why, out)
        self.assertIn(why, err)
        self.assertIn("Clear (0)", out)
        code, report = self.report()
        self.assertEqual((code, report["complete"], report["clear"]), (1, False, []))

    def test_a_connection_error_is_named_without_its_text(self) -> None:
        error = httpx.ConnectError(f"could not reach {self.url}")
        with mock.patch.object(httpx.AsyncClient, "get", side_effect=error):
            code, out, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("Jellyfin could not be read (ConnectError)", err)
        self.assertNotIn("127.0.0.1", out + err)

    def test_a_count_that_is_not_the_list_s(self) -> None:
        for count, of in ((7, "7"), (5, "5"), (-1, "an unknown number of"), (None, "an unknown number of"),
                          ("6", "an unknown number of")):
            with self.subTest(count=count):
                self.server.count = count
                code, report = self.report()
                self.assertEqual((code, report["clear"]), (1, []))
                self.assertIn(f"stopped after 6 of {of} titles", report["problem"])

    def test_a_library_that_changes_while_it_is_read_loses_no_title(self) -> None:
        before = [in_jellyfin(n, f"Film {n}") for n in range(1, 203)]
        self.server.library, self.server.later = before, [*before[1:], in_jellyfin(203, "Film 203")]
        code, report = self.report()
        self.assertEqual(code, 0)
        self.assertEqual({row["title"] for row in report["unchecked"]}, {item["Name"] for item in before})

    def test_an_item_that_cannot_be_read(self) -> None:
        for broken in ({"Name": "No id", "Type": "Movie"}, {"Id": "1", "Type": "Book"}, "x",
                       *({**LIBRARY[0], "Id": bad} for bad in (None, "", 7))):
            with self.subTest(broken=broken):
                self.server.library = [LIBRARY[4], broken]
                code, report = self.report()
                self.assertEqual((code, report["clear"]), (1, []))
                self.assertIn("its answer was not a list of titles", report["problem"])

    def test_an_outage_at_tmdb_stops_the_run(self) -> None:
        self.server.library = [in_jellyfin(n, f"Film {n}", n) for n in range(1, 9)]
        self.server.records = {"/movie/1": film("Film 1"), **{f"/movie/{n}": 503 for n in range(2, 9)}}
        code, out, err = self.command()
        self.assertEqual(code, 1)
        stopped = "stopped after 4 of 8 titles: TMDB did not answer 3 times in a row"
        self.assertIn(stopped, out)
        self.assertIn(stopped, err)
        self.assertIn("Clear (1)", out)
        self.assertIn("Could not be checked (3)", out)
        self.assertFalse(any(path == "/3/movie/5" for _, path, _ in self.server.seen))

    def test_only_lookups_without_an_answer_in_a_row_stop_the_run(self) -> None:
        self.server.records = {"/movie/3": film("Film 3")}
        self.server.records |= {f"/movie/{n}": 503 for n in (1, 2, 4, 5)}
        answered = [in_jellyfin(n, f"Film {n}", n) for n in range(1, 6)]
        # A title nobody was asked about is no answer.
        unasked = [answered[0], answered[1], in_jellyfin(9, "Holiday Tape"), answered[3], answered[4]]
        for library, checked in ((answered, 5), (unasked, 4)):
            with self.subTest(checked=checked):
                self.server.library = library
                code, report = self.report()
                self.assertEqual((code, report["checked"]), (1, checked))

    def test_one_lookup_without_an_answer_is_said_and_the_run_goes_on(self) -> None:
        self.server.records["/movie/15"] = 503
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(self.titles(report)["unchecked"], ["Holiday Tape", "Little Boats"])
        self.assertEqual(self.titles(report)["clear"], ["Quiet Orchard", "Tall Grass"])
        self.assertIn("1 of 6 titles got no answer", report["problem"])

    def test_not_configured(self) -> None:
        for name, label in (("jellyfin", "Jellyfin"), ("tmdb", "TMDB")):
            for args in ((), ("--json",)):
                code, out, err = self.command(*args, cfg=self.config(integrations={name: None}))
                self.assertEqual((code, out, err.count("\n")), (1, "", 1))
                self.assertIn(f"{label} is not configured", err)
        self.assertEqual(self.server.seen, [])


class AloneTests(LibraryCase):
    def alone(self, *args: str, **how) -> subprocess.CompletedProcess:
        """The command in a process of its own, with no database to reach."""
        config = json.dumps(self.config().model_dump(mode="json", by_alias=True, exclude_none=True, include={"policy"}))
        document = {**json.loads(config), "integrations": {
            "jellyfin": {"url": self.url, "api_key": JELLYFIN_KEY}, "tmdb": {"api_key": TMDB_KEY}}}
        script = (
            "import sys\n"
            "from vettarr.checker import tmdb_client\n"
            f"tmdb_client._BASE = {self.url + '/3'!r}\n"
            "from vettarr.__main__ import main\n"
            f"try:\n    main(['library-check', *{args!r}])\n"
            "finally:\n"
            "    print([m for m in ('telethon', 'telegram', 'vettarr.web.app', 'vettarr.pipeline') if m in sys.modules],"
            " file=sys.stderr)\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "config.yaml")
            path.write_text(json.dumps(document))
            done = subprocess.run(
                [sys.executable, "-c", script], cwd=folder, text=True, timeout=120, stderr=subprocess.PIPE, **how,
                # Nothing listens on port 1.
                env={**os.environ, "CONFIG_PATH": str(path), "POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "1",
                     "LOG_LEVEL": "WARNING"},
            )
            self.assertEqual(os.listdir(folder), ["config.yaml"])
        return done

    def test_it_needs_no_database_no_telegram_and_no_web_app(self) -> None:
        done = self.alone("--json", stdout=subprocess.PIPE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr.splitlines()[-1], "[]")
        self.assertEqual(self.titles(json.loads(done.stdout))["refused"], ["Harbor Lights"])

    def test_a_reader_that_left_ends_it_quietly(self) -> None:
        for args in ((), ("--json",)):
            with self.subTest(args=args):
                read, write = os.pipe()
                os.close(read)
                try:
                    done = self.alone(*args, stdout=write)
                finally:
                    os.close(write)
                self.assertEqual((done.returncode, done.stderr), (1, "[]\n"))


# The classes of the policy tests that decide items; the others start servers and take time.
_DECIDING = {
    "test_auto_approve_policy": None,
    "test_policy_engine": (
        "SeverityOperatorTests", "DecisionOrderTests", "CombinedConditionTests", "ScopeTests",
        "MissingDataPerRuleTests", "ReasonTests", "VotesAfterReleaseTests", "TitleAndGuideSignalTests",
    ),
    "test_policy_review": (
        "OneFailedLookupTests", "UncheckedTypeTests", "OffAndMissingDataTests", "CertificationCountryTests",
        "InLibraryTypesTests", "WrongMatchTests",
    ),
    "test_ratings": None,
}


class AgreementTests(unittest.TestCase):
    """On every case the policy tests decide, the hits are ``evaluate``'s."""

    def test_the_hits_are_the_ones_evaluate_finds(self) -> None:
        evaluate, compared, hits = engine.evaluate, 0, 0
        differing: list[tuple] = []

        def both(item, signals, policy, *, now=None, default_min_votes=20):
            nonlocal compared, hits
            decision = evaluate(item, signals, policy, now=now, default_min_votes=default_min_votes)
            media_type = engine._media_type(item)
            scope = engine.applying_scope(policy, signals)
            checked = {rule.id for rule in engine.title_rules(policy, media_type, scope)[0]}
            before_the_rules = {engine.DUPLICATE, engine.IDENTITY, engine.TYPE} & {r.kind for r in decision.reasons}
            # An approve rule that hit ended the walk: the rules after it were not read.
            if before_the_rules or not checked or (decision.outcome == engine.APPROVE and decision.hits):
                return decision
            _, reasons = engine.check_title(
                media_type, signals, policy, scope, now=now, default_min_votes=default_min_votes)
            ours = [r for r in reasons if r.kind == engine.RULE]
            theirs = [r for r in decision.hits if r.rule in checked]
            compared, hits = compared + 1, hits + bool(theirs)
            if ours != theirs:
                differing.append((signals, theirs, ours))
            return decision

        suite, loader = unittest.TestSuite(), unittest.TestLoader()
        with mock.patch.object(engine, "evaluate", both), contextlib.ExitStack() as patches:
            for name, classes in _DECIDING.items():
                module = importlib.import_module(name)
                if hasattr(module, "evaluate"):
                    patches.enter_context(mock.patch.object(module, "evaluate", both))
                if classes is None:
                    suite.addTests(loader.loadTestsFromModule(module))
                for cls in classes or ():
                    suite.addTests(loader.loadTestsFromTestCase(getattr(module, cls)))
            ran = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertTrue(ran.wasSuccessful(), [str(case) for case, _ in (*ran.failures, *ran.errors)])
        self.assertEqual(differing, [])
        self.assertGreater(compared, 100)
        self.assertGreater(hits, 30)


if __name__ == "__main__":
    unittest.main()
