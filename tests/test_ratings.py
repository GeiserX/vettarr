"""Several ratings for one country: the rules read all of them."""

from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace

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

from vettarr.checker.gather import title_signals
from vettarr.checker.policy import APPROVE, REJECT, REVIEW, evaluate
from vettarr.checker.tmdb_client import TMDBClient
from vettarr.config.schema import Policy
from vettarr.config.signals import certification_rank


class _Http:
    def __init__(self, payload):
        self.payload = payload

    async def get(self, url, params=None):
        return SimpleNamespace(json=lambda: self.payload, raise_for_status=lambda: None)


def fetch(*ratings, series=False, country="US"):
    """The TMDB record of an invented title with these ratings, in this order."""
    client = TMDBClient()
    if series:
        client._client = _Http({
            "name": "Lumo", "first_air_date": "2020-01-01",
            "content_ratings": {"results": [{"iso_3166_1": country, "rating": r} for r in ratings]},
        })
        return asyncio.run(client._get_tv_details(1))
    client._client = _Http({
        "title": "Lumo", "release_date": "2020-01-01",
        "release_dates": {"results": [{"iso_3166_1": country, "release_dates": [
            {"certification": r, "type": 3, "release_date": f"2020-0{9 - n}-01T00:00:00.000Z"}
            for n, r in enumerate(ratings)
        ]}]},
    })
    return asyncio.run(client._get_movie_details(1))


def decide(signals, media_type="movie", **operator):
    policy = Policy.model_validate({
        "auto_approve": "on",
        "types": {media_type: {"when_data_missing": "review"}},
        "rules": [{"id": "r", "check": "certification", "on_hit": "reject", **operator}],
    })
    return evaluate(SimpleNamespace(media_type=media_type, created_at=None), signals, policy)


class ScaleTests(unittest.TestCase):
    """Orders taken from each country's rating body or TMDB's own list, mildest first."""

    def test_the_order_of_the_later_scales(self) -> None:
        for country, ratings in (
            ("US", ("TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G", "TV-PG", "TV-14", "TV-MA")),
            ("IT", ("T", "6+", "10+", "VM12", "VM14", "VM18")), ("IT", ("T", "6+", "14+", "18+")),
            ("SE", ("Btl", "7", "11", "15")), ("SE", ("Btl", "Från 7 år", "från 11 år", "FRÅN 15 ÅR")),
            ("NO", ("A", "6", "9", "12", "15", "18")), ("DK", ("A", "7", "11", "15")),
            ("FI", ("S", "K-7", "K-12", "K-16", "K-18")), ("FI", ("S", "K7", "K12", "K16", "K18")),
        ):
            with self.subTest(country=country, ratings=ratings):
                ranks = [certification_rank(country, r) for r in ratings]
                self.assertNotIn(None, ranks)
                self.assertEqual(ranks, sorted(set(ranks)))

    def test_two_spellings_of_one_rating_are_equal(self) -> None:
        for country, one, other in (("IT", "VM14", "14+"), ("IT", "vm18", "18+"), ("SE", "Från 15 år", "15"),
                                    ("FI", "K16", "K-16")):
            with self.subTest(one=one):
                self.assertEqual(certification_rank(country, one), certification_rank(country, other))
                self.assertIsNotNone(certification_rank(country, one))
                self.assertEqual(decide({"certification": {country: other}}, at_least=f"{country}:{one}").outcome, REJECT)

    def test_a_rating_whose_place_is_not_known_stays_off_the_scale(self) -> None:
        for country, rating in (("IT", "BA"), ("DK", "F"), ("FI", "KK"), ("NO", "7"), ("US", "VM14")):
            self.assertIsNone(certification_rank(country, rating), rating)


class SeveralRatingsTests(unittest.TestCase):
    def test_the_order_of_the_releases_does_not_matter(self) -> None:
        for series, high, low, media_type in ((False, "R", "PG-13", "movie"), (True, "TV-MA", "TV-14", "series")):
            for ratings in ((high, low), (low, high)):
                with self.subTest(ratings=ratings):
                    found = fetch(*ratings, series=series)
                    self.assertEqual(found.certifications, {"US": high})
                    self.assertEqual(found.all_certifications, {"US": list(ratings)})
                    signals = title_signals(found)
                    self.assertEqual(signals["certification"], {"US": high})
                    self.assertEqual(signals["_certifications"], {"US": list(ratings)})
                    decision = decide(signals, media_type, at_least=f"US:{high}")
                    self.assertEqual((decision.outcome, decision.texts), (REJECT, [f"certification: US:{high}"]))

    def test_a_rule_that_stops_reads_every_rating(self) -> None:
        signals = title_signals(fetch("R", "PG-13"))
        for listed in ("US:R", "US:PG-13"):
            with self.subTest(listed=listed):
                decision = decide(signals, any_of=[listed])
                self.assertEqual((decision.outcome, decision.texts), (REJECT, [f"certification: {listed}"]))
        decision = decide(signals, none_of=["US:G"])
        self.assertEqual(decision.outcome, REJECT)
        self.assertEqual(decision.texts, ["certification: US:R, US:PG-13 is none of the listed"])

    def test_a_mild_release_never_lets_a_strict_one_through(self) -> None:
        mild, strict = ["US:G", "US:PG-13"], ["US:R", "US:NC-17"]
        for ratings, passes in ((("R", "PG-13"), False), (("PG-13", "R"), False), (("PG-13", "PG"), True),
                                (("PG-13", "NR"), True), (("PG-13",), True), (("R",), False),
                                (("PG-13", "Unrated"), None), (("Unrated", "PG-13"), None), (("PG-13", "Not Rated"), True)):
            with self.subTest(ratings=ratings):
                signals = title_signals(fetch(*ratings))
                # "Nothing past this list", three ways to write it.
                self.assertEqual(decide(signals, none_of=mild).outcome == REJECT, not passes)
                self.assertEqual(decide(signals, any_of=strict).outcome == REJECT, passes is False)
                self.assertEqual(decide(signals, at_least="US:R").outcome,
                                 {True: APPROVE, False: REJECT, None: REVIEW}[passes])
                self.assertEqual(self.rule(signals, "reject", {"not": {"check": "certification", "any_of": mild}})
                                 == REJECT, not passes)
                # A rule that approves, over a default that asks a person.
                for when in ({"check": "certification", "any_of": mild},
                             {"not": {"check": "certification", "at_least": "US:R"}},
                             {"all": [{"check": "certification", "any_of": mild}]}):
                    self.assertEqual(self.rule(signals, "approve", when) == APPROVE, passes is True, when)
                for when in ({"check": "certification", "none_of": strict},
                             {"not": {"check": "certification", "any_of": strict}}):
                    self.assertEqual(self.rule(signals, "approve", when) == APPROVE, passes is not False, when)

    def test_the_reason_names_only_what_is_not_listed(self) -> None:
        decision = decide(title_signals(fetch("PG-13", "R")), none_of=["US:PG-13"])
        self.assertEqual(decision.texts, ["certification: US:R is none of the listed"])

    def rule(self, signals, on_hit, when):
        """The outcome under one rule, where a title no rule decides waits for a person."""
        rules = [{"id": "r", "on_hit": on_hit, **when}]
        if on_hit == "approve":
            rules.append({"id": "rest", "check": "certification", "none_of": ["US:nothing"], "on_hit": "review"})
        policy = Policy.model_validate({"auto_approve": "on", "rules": rules})
        return evaluate(SimpleNamespace(media_type="movie", created_at=None), signals, policy).outcome

    def test_an_unordered_rating_does_not_hide_one_that_can_be_ordered(self) -> None:
        for ratings in (("NR", "R"), ("R", "NR")):
            with self.subTest(ratings=ratings):
                found = fetch(*ratings)
                self.assertEqual(found.certifications, {"US": "R"})
                self.assertEqual(decide(title_signals(found), at_least="US:R").outcome, REJECT)
                self.assertEqual(decide(title_signals(found), any_of=["US:NR"]).outcome, REJECT)

    def test_with_none_to_order_the_last_one_stands(self) -> None:
        self.assertEqual(fetch("NR", "Unrated", " ").certifications, {"US": "Unrated"})
        self.assertEqual(fetch("NR", "Unrated", "NR").certifications, {"US": "NR"})
        self.assertEqual(fetch("B", "A", country="ZZ", series=True).certifications, {"ZZ": "A"})
        decision = decide(title_signals(fetch("NR", "Unrated")), at_least="US:R")
        self.assertEqual(decision.texts, ["certification: US:Unrated cannot be ordered against R"])

    def test_a_repeated_rating_is_kept_once_and_a_blank_one_never(self) -> None:
        found = fetch("R", " R ", "", None, "PG")
        self.assertEqual(found.all_certifications, {"US": ["R", "PG"]})

    def test_the_first_release_date_is_still_the_earliest_of_all(self) -> None:
        self.assertEqual(fetch("R", "PG", "").released_on, "2020-07-01")

    def test_a_stored_snapshot_without_the_field_reads_as_before(self) -> None:
        self.assertNotEqual(decide({"certification": {"US": "PG-13"}}, at_least="US:R").outcome, REJECT)
        self.assertEqual(decide({"certification": {"US": "R"}}, at_least="US:R").texts, ["certification: US:R"])
        self.assertEqual(
            decide({"certification": {"us": "18 "}}, any_of=["US:18"]).outcome, "approve", "the stored spelling is kept",
        )
        self.assertEqual(decide({"certification": {"missing": "no TMDB match"}}, at_least="US:R").texts,
                         ["certification: no TMDB match"])


if __name__ == "__main__":
    unittest.main()
