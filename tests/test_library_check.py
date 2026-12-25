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


def in_jellyfin(n: int, name: str, tmdb=None, *, year=2020, rating="PG", kind="Movie") -> dict:
    item = {"Id": f"id-{n}", "Name": name, "Type": kind, "ProviderIds": {"Imdb": f"tt{n}"}}
    if tmdb is not None:
        item["ProviderIds"]["Tmdb"] = str(tmdb)
    if year:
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
        self.page = 2
        #: StartIndex -> the status that page answers.
        self.bad_pages: dict[int, int] = {}
        #: What Jellyfin counts beyond what it lists.
        self.hidden = 0
        self.seen: list[tuple[str, str, dict]] = []


class Handler(http.server.BaseHTTPRequestHandler):
    def _answer(self) -> None:
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.server.seen.append((self.command, url.path, query))
        status, body = 200, None
        if url.path == "/Items":
            start = int(query["StartIndex"])
            kinds = query["IncludeItemTypes"].split(",")
            # A broken item is listed whatever was asked for.
            items = [i for i in self.server.library
                     if not isinstance(i, dict) or i.get("Type") not in ("Movie", "Series") or i["Type"] in kinds]
            status = self.server.bad_pages.get(start, 200)
            body = {"Items": items[start:start + self.server.page], "TotalRecordCount": len(items) + self.server.hidden}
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

    def command(self, *args: str, cfg: Config | None = None) -> tuple[int, str, str]:
        """The exit code, stdout and stderr of ``vettarr library-check`` with these arguments."""
        out, err = io.StringIO(), io.StringIO()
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
        return {group: [row["title"] for row in report[group]] for group in ("refused", "asked", "unchecked", "clear")}

    def why(self, report: dict, group: str) -> list[str]:
        return [reason["text"] for row in report[group] for reason in row["reasons"]]


class GroupTests(LibraryCase):
    def test_each_title_lands_in_its_group(self) -> None:
        code, report = self.report()
        self.assertEqual(code, 0)
        self.assertEqual(self.titles(report), {
            "refused": ["Harbor Lights"], "asked": ["Paper Kites"], "unchecked": ["Holiday Tape"],
            "clear": ["Little Boats", "Quiet Orchard", "Tall Grass"],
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
        marks = ["Would be refused (1)", "  Harbor Lights (2020) [film, PG in Jellyfin] too-old: certification: US:R",
                 "Would be asked about (1)", "Could not be checked (1)", "Holiday Tape", "Clear (3)",
                 "  Quiet Orchard (2020) [film, no rating in Jellyfin] no rule hit (2 checked)",
                 "No rating in Jellyfin: 1."]
        places = [out.find(mark) for mark in marks]
        self.assertNotIn(-1, places, out)
        self.assertEqual(places, sorted(places))

    def test_jellyfin_and_tmdb_see_only_get(self) -> None:
        self.command()
        self.assertEqual({method for method, _, _ in self.server.seen}, {"GET"})
        self.assertEqual([q["StartIndex"] for _, path, q in self.server.seen if path == "/Items"], ["0", "2", "4"])

    def test_no_key_and_no_address_is_printed(self) -> None:
        self.server.records["/movie/11"] = 500
        self.server.records["/movie/12"] = 401
        for args in ((), ("--json",)):
            text = "".join(map(str, self.command(*args)))
            for secret in (JELLYFIN_KEY, TMDB_KEY, "127.0.0.1"):
                self.assertNotIn(secret, text)

    def test_one_type(self) -> None:
        _, report = self.report("--type", "series")
        self.assertEqual(self.titles(report), {"refused": [], "asked": [], "unchecked": [], "clear": ["Tall Grass"]})

    def test_a_placeholder_rating_counts_as_unrated(self) -> None:
        self.server.library = [in_jellyfin(5, "Little Boats", 15, rating="nr")]
        self.assertTrue(self.report()[1]["clear"][0]["unrated"])

    def test_another_title_or_year_at_tmdb_prints_both(self) -> None:
        for name, year, differs in (("Little Boats", 2020, False), ("LITTLE BOATS!", 2020, False),
                                    ("Little Boats", 1987, True), ("Big Boats", 2020, True), ("Little Boats", None, False)):
            with self.subTest(name=name, year=year):
                self.server.library = [in_jellyfin(5, name, 15, year=year)]
                _, out, _ = self.command()
                self.assertEqual("[id 15 is Little Boats (2020) at TMDB]" in out, differs, out)

    def test_a_title_cannot_drive_the_terminal(self) -> None:
        self.server.library = [in_jellyfin(5, "Little\x1b[2J\nBoats\ud800", 15)]
        _, out, _ = self.command()
        self.assertIn("  Little [2J Boats (2020)", out)
        self.assertNotIn("\x1b", out)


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

    def test_without_the_guide_its_rules_are_not_checked(self) -> None:
        with mock.patch.object(library_check, "fetch_parents_guide") as fetch:
            code, report = self.only(film("Little Boats"), GUIDE_RULE)
            self.assertEqual((code, report["clear"]), (0, []))
            self.assertEqual(self.why(report, "unchecked"), ["imdb.violence: not checked (no --with-guide)"])
            self.assertIn("not checked: violence. Add --with-guide.", self.command(cfg=self.config(GUIDE_RULE))[1])
        fetch.assert_not_called()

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
    def test_a_failed_page_checks_nothing(self) -> None:
        for start, why in ((0, "stopped after 0 of an unknown number of titles"), (2, "stopped after 2 of 6 titles")):
            with self.subTest(start=start):
                self.server.bad_pages = {start: 500}
                code, out, err = self.command()
                self.assertEqual(code, 1)
                self.assertIn(f"{why}: Jellyfin could not be read (HTTP 500)", out)
                self.assertIn(why, err)
                self.assertIn("Clear (0)", out)
                code, report = self.report()
                self.assertEqual((code, report["complete"], report["clear"]), (1, False, []))

    def test_a_library_that_lists_less_than_it_counts(self) -> None:
        self.server.hidden = 1
        code, report = self.report()
        self.assertEqual((code, report["clear"]), (1, []))
        self.assertIn("stopped after 6 of 7 titles", report["problem"])

    def test_a_page_that_is_not_a_list_of_titles(self) -> None:
        for broken in ({"Name": "No id", "Type": "Movie"}, {"Id": "1", "Type": "Book"}, "x"):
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
    def test_it_needs_no_database_no_telegram_and_no_web_app(self) -> None:
        config = json.dumps(self.config().model_dump(mode="json", by_alias=True, exclude_none=True, include={"policy"}))
        document = {**json.loads(config), "integrations": {
            "jellyfin": {"url": self.url, "api_key": JELLYFIN_KEY}, "tmdb": {"api_key": TMDB_KEY}}}
        script = (
            "import sys\n"
            "from vettarr.checker import tmdb_client\n"
            f"tmdb_client._BASE = {self.url + '/3'!r}\n"
            "from vettarr.__main__ import main\n"
            "try:\n    main(['library-check', '--json'])\n"
            "finally:\n"
            "    print([m for m in ('telethon', 'telegram', 'vettarr.web.app', 'vettarr.pipeline') if m in sys.modules],"
            " file=sys.stderr)\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "config.yaml")
            path.write_text(json.dumps(document))
            done = subprocess.run(
                [sys.executable, "-c", script], cwd=folder, capture_output=True, text=True, timeout=120,
                # Nothing listens on port 1.
                env={**os.environ, "CONFIG_PATH": str(path), "POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "1"},
            )
            self.assertEqual(os.listdir(folder), ["config.yaml"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr.splitlines()[-1], "[]")
        self.assertEqual(self.titles(json.loads(done.stdout))["refused"], ["Harbor Lights"])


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
            unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertEqual(differing, [])
        self.assertGreater(compared, 100)
        self.assertGreater(hits, 30)


if __name__ == "__main__":
    unittest.main()
