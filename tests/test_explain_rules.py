"""Rule-by-rule explanations on the item page and named-rule leads in the inbox.

Tests ``policy.explain`` against ``policy.evaluate`` across every condition kind
in the schema, checks that the item page shows every rule that applied (or
refuses to show today's limits when the policy changed), checks HTML escaping
and list shortening, and checks that the inbox leads with a rule's own name.
"""

import re
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from test_web_foundation import WebCase  # sets required env vars first

import policy_fixture
import test_policy_engine
from vettarr import demo
from vettarr.checker import policy as pol
from vettarr.config.schema import Policy, Rule
from vettarr.models import ItemStatus, MediaItem, MediaType
from vettarr.web import cards

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_S = ItemStatus


def make_policy(*rules, lists=None, types=None, scopes=None, **fields) -> Policy:
    return Policy.model_validate({
        "auto_approve": "on",
        "rules": list(rules),
        "lists": lists or {},
        "types": types or {},
        "scopes": list(scopes or []),
        **fields,
    })


def make_item(media_type: MediaType = MediaType.MOVIE, **fields) -> MediaItem:
    defaults = {
        "id": 42,
        "title": "The Glass Lantern",
        "media_type": media_type,
        "status": _S.PENDING_REVIEW,
        "raw_text": "The Glass Lantern (2024)",
        "created_at": NOW,
        "auto_decided_at": NOW,
    }
    defaults.update(fields)
    return MediaItem(**defaults)


class ExplainParityTests(unittest.TestCase):
    """``explain`` shares the rule walk with ``evaluate``, so its hits never disagree."""

    def assert_matches_evaluate(self, item: MediaItem, signals: dict, policy: Policy, *, now=NOW) -> pol.Explanation:
        decision = pol.evaluate(item, signals, policy, now=now)
        explained = pol.explain(item, signals, policy, now=now)
        self.assertEqual(explained.policy_version, decision.policy_version)

        eval_hit_ids = [r.rule for r in decision.hits]
        eval_notify_ids = [r.rule for r in decision.reasons if r.kind == pol.NOTIFY]
        eval_missing_ids = [r.rule for r in decision.reasons if r.kind in (pol.MISSING, pol.UNAVAILABLE)]

        explain_blocking_hits = [
            r.rule_id for r in explained.rules if r.outcome == pol.HIT and r.on_hit in (pol.REJECT, pol.REVIEW)
        ]
        explain_approve_hits = [
            r.rule_id for r in explained.rules if r.outcome == pol.HIT and r.on_hit == pol.APPROVE and r.decided
        ]
        explain_notify_hits = [
            r.rule_id for r in explained.rules if r.outcome == pol.HIT and r.on_hit == pol.NOTIFY
        ]
        explain_missing = [r.rule_id for r in explained.rules if r.outcome == pol.MISSING]

        self.assertEqual(set(eval_hit_ids), set(explain_blocking_hits + explain_approve_hits))
        self.assertEqual(set(eval_notify_ids), set(explain_notify_hits))
        self.assertEqual(set(eval_missing_ids), set(explain_missing))

        # Every applicable rule appears once when the rule loop ran.
        if explained.mode == "rules":
            scope = pol.applying_scope(policy, signals)
            expected_ids = [r.id for r in pol.applicable_rules(policy, item.media_type.value, scope)]
            self.assertEqual([r.rule_id for r in explained.rules], expected_ids)
        return explained

    def test_parity_across_existing_before_scopes_cases(self) -> None:
        cfg = policy_fixture.config()
        for media_type, signals, hours, _expected in test_policy_engine.BEFORE_SCOPES:
            with self.subTest(media_type=media_type, hours=hours):
                item = make_item(media_type=MediaType(media_type), created_at=NOW)
                at = NOW + timedelta(hours=hours)
                self.assert_matches_evaluate(item, signals, cfg.policy, now=at)

    def test_parity_across_all_demo_seed_items(self) -> None:
        seed = demo.build(NOW)
        policy = Policy.model_validate(demo.POLICY)
        checked = 0
        for item in seed.items:
            if not isinstance(item.signals, dict) or item.policy_outcome is None:
                continue
            self.assert_matches_evaluate(item, item.signals, policy, now=item.auto_decided_at)
            checked += 1
        self.assertGreaterEqual(checked, 20)

    def test_early_approve_marks_following_rules_not_reached(self) -> None:
        policy = make_policy(
            {"id": "trusted-studio", "name": "Trusted studio", "check": "studio",
             "any_of": ["Northwind Pictures"], "on_hit": "approve"},
            {"id": "violence", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
            {"id": "adult-cert", "name": "Adults only", "check": "certification",
             "any_of": ["US:NC-17"], "on_hit": "reject"},
        )
        signals = {
            "studio": ["Northwind Pictures"],
            "imdb.violence": {"severity": "severe", "votes": 100, "breakdown": {"severe": 90, "none": 10}},
            "certification": {"US": "NC-17"},
        }
        explained = self.assert_matches_evaluate(make_item(), signals, policy)
        self.assertEqual(
            [(r.rule_id, r.outcome, r.verdict) for r in explained.rules],
            [
                ("trusted-studio", pol.HIT, "Hit"),
                ("violence", pol.NOT_REACHED, "Not reached"),
                ("adult-cert", pol.NOT_REACHED, "Not reached"),
            ],
        )

    def test_approve_after_a_hit_does_not_stop_remaining_rules(self) -> None:
        policy = make_policy(
            {"id": "violence", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
            {"id": "trusted-studio", "check": "studio", "any_of": ["Northwind Pictures"], "on_hit": "approve"},
            {"id": "adult-cert", "check": "certification", "any_of": ["US:NC-17"], "on_hit": "reject"},
        )
        signals = {
            "studio": ["Northwind Pictures"],
            "imdb.violence": {"severity": "severe", "votes": 100, "breakdown": {"severe": 90, "none": 10}},
            "certification": {"US": "NC-17"},
        }
        explained = self.assert_matches_evaluate(make_item(), signals, policy)
        self.assertEqual([r.outcome for r in explained.rules], [pol.HIT, pol.HIT, pol.HIT])
        self.assertFalse(explained.rules[1].decided)

    def test_scope_is_read_from_stored_snapshot(self) -> None:
        policy = make_policy(
            {"id": "base-violence", "name": "Base violence", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
            {"id": "base-cert", "name": "Base cert", "check": "certification",
             "at_least": "US:R", "on_hit": "review"},
            scopes=[{
                "id": "kids-room",
                "name": "Kids room",
                "when": {"check": "source", "any_of": ["kids-group"]},
                "skip": ["base-cert"],
                "rules": [{
                    "id": "kids-rating",
                    "name": "Kids' rating",
                    "check": "certification",
                    "at_least": "US:PG-13",
                    "on_hit": "reject",
                }],
            }],
        )
        signals = {
            "source": ["kids-group"],
            "certification": {"US": "R"},
            "imdb.violence": {"severity": "mild", "votes": 212, "breakdown": {"none": 100, "mild": 100, "moderate": 6, "severe": 6}},
        }
        explained = self.assert_matches_evaluate(make_item(), signals, policy)
        self.assertIsNotNone(explained.scope)
        self.assertEqual(explained.scope.id, "kids-room")
        self.assertEqual([r.rule_id for r in explained.rules], ["kids-rating", "base-violence"])
        self.assertEqual(explained.rules[0].outcome, pol.HIT)
        self.assertIn("refuse at US:PG-13 or above", explained.rules[0].expects)
        self.assertIn("Found US:R", explained.rules[0].found)


class EveryConditionKindTests(unittest.TestCase):
    """Cover every condition kind in the schema, plus books, named lists, and silent/missing data."""

    def test_voted_severity_hit_clear_split_vote_and_missing(self) -> None:
        policy = make_policy(
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "split_vote": 0.40, "on_hit": "review"},
            {"id": "p", "name": "Profanity low", "check": "imdb.profanity",
             "at_most": "mild", "on_hit": "notify"},
        )
        signals = {
            "imdb.violence": {
                "severity": "mild",
                "votes": 212,
                "breakdown": {"none": 50, "mild": 140, "moderate": 16, "severe": 6},
            },
            "imdb.profanity": {"severity": "mild", "votes": 5, "breakdown": {"mild": 5}},
        }
        explained = pol.explain(make_item(), signals, policy, now=NOW, default_min_votes=20)
        v, p = explained.rules
        self.assertEqual(v.outcome, pol.CLEAR)
        self.assertEqual(v.verdict, "Clear")
        self.assertIn("ask at severe, or when 40% vote so", v.expects)
        self.assertEqual(v.found, "Found mild, 212 votes, 3% severe")
        self.assertEqual(p.outcome, pol.MISSING)
        self.assertNotEqual(p.verdict, "Clear")
        self.assertIn("5 votes", p.found)

    def test_certification_at_least_any_of_none_of_and_silent(self) -> None:
        policy = make_policy(
            {"id": "kids", "name": "Kids' rating", "check": "certification",
             "at_least": "US:PG-13", "on_hit": "reject"},
            {"id": "adults", "name": "Adults only", "check": "certification",
             "any_of": ["US:NC-17", "GB:18"], "on_hit": "review"},
            {"id": "allowed", "name": "Not family", "check": "certification",
             "none_of": ["US:G", "US:PG"], "on_hit": "review"},
        )
        # No US or GB rating -> at_least is missing, any_of is silent ("Clear, but nothing to read"), none_of is missing
        explained = pol.explain(make_item(), {"certification": {"FR": "TP"}}, policy, now=NOW)
        kids, adults, allowed = explained.rules
        self.assertEqual(kids.outcome, pol.MISSING)
        self.assertEqual(adults.outcome, pol.SILENT)
        self.assertEqual(adults.verdict, "Clear, but nothing to read")
        self.assertEqual(adults.found, "No GB or US rating")
        self.assertEqual(allowed.outcome, pol.MISSING)
        self.assertNotEqual(allowed.verdict, "Clear")

        # US:R -> kids hits, adults is genuinely clear, allowed hits
        explained2 = pol.explain(make_item(), {"certification": {"US": "R"}}, policy, now=NOW)
        self.assertEqual([r.outcome for r in explained2.rules], [pol.HIT, pol.CLEAR, pol.HIT])
        self.assertEqual(explained2.rules[0].found, "Found US:R")
        self.assertEqual(explained2.rules[1].verdict, "Clear")

    def test_resolution_number_bool_time_and_terms(self) -> None:
        policy = make_policy(
            {"id": "res-hi", "check": "resolution", "at_least": "2160p", "on_hit": "review"},
            {"id": "res-set", "check": "resolution", "none_of": ["720p", "1080p"], "on_hit": "notify"},
            {"id": "big", "check": "size_gb", "at_least": 20, "on_hit": "review"},
            {"id": "mid-year", "check": "year", "between": [1990, 2010], "on_hit": "notify"},
            {"id": "is-adult", "check": "adult", "is": True, "on_hit": "reject"},
            {"id": "night", "check": "time_window", "between": ["22:00", "06:00"], "on_hit": "review"},
            {"id": "kw", "check": "keyword", "matches_any": "unwanted", "on_hit": "reject"},
            {"id": "lang", "check": "original_language", "none_of": ["en", "es"], "on_hit": "review"},
            lists={"unwanted": ["spiders", "snakes", "clowns", "zombies", "sharks", "wasps"]},
        )
        signals = {
            "resolution": "1080p",
            "size_gb": 14.5,
            "year": 2004,
            "adult": False,
            "time_window": "23:15",
            "keyword": [],
            "original_language": ["en"],
        }
        explained = pol.explain(make_item(), signals, policy, now=NOW)
        by_id = {r.rule_id: r for r in explained.rules}
        self.assertEqual(by_id["res-hi"].outcome, pol.CLEAR)
        self.assertEqual(by_id["res-set"].outcome, pol.CLEAR)
        self.assertEqual(by_id["big"].outcome, pol.CLEAR)
        self.assertIn("14.5", by_id["big"].found)
        self.assertEqual(by_id["mid-year"].outcome, pol.HIT)
        self.assertEqual(by_id["is-adult"].outcome, pol.CLEAR)
        self.assertIn("no", by_id["is-adult"].found)
        self.assertEqual(by_id["night"].outcome, pol.HIT)
        self.assertIn("23:15", by_id["night"].found)
        # Empty keyword list -> silent ("Clear, but nothing to read"), NEVER plain "Clear"
        self.assertEqual(by_id["kw"].outcome, pol.SILENT)
        self.assertEqual(by_id["kw"].verdict, "Clear, but nothing to read")
        # Named list shortened with count
        self.assertIn("unwanted", by_id["kw"].expects)
        self.assertIn("+2 more", by_id["kw"].expects)
        self.assertEqual(by_id["lang"].outcome, pol.CLEAR)

    def test_compound_all_any_not_conditions(self) -> None:
        policy = make_policy(
            {
                "id": "combo",
                "name": "Foreign and long",
                "all": [
                    {"not": {"check": "original_language", "any_of": ["en"]}},
                    {"any": [
                        {"check": "runtime_minutes", "at_least": 150},
                        {"check": "size_gb", "at_least": 30},
                    ]},
                ],
                "on_hit": "review",
            },
        )
        signals = {"original_language": ["fr"], "runtime_minutes": 162, "size_gb": 8.0}
        explained = pol.explain(make_item(), signals, policy, now=NOW)
        self.assertEqual(len(explained.rules), 1)
        r = explained.rules[0]
        self.assertEqual(r.outcome, pol.HIT)
        self.assertIn("not", r.expects)
        self.assertIn("162", r.found)
        self.assertIn("fr", r.found)

    def test_book_signals_including_partial_subjects(self) -> None:
        policy = make_policy(
            {"id": "subj", "name": "Blocked subject", "check": "subject",
             "matches_any": "blocked-subjects", "on_hit": "reject"},
            {"id": "lang", "name": "Book language", "check": "language",
             "none_of": ["en", "es"], "on_hit": "review"},
            {"id": "pub", "name": "Publisher", "check": "publisher",
             "any_of": ["Northwind Press"], "on_hit": "notify"},
            {"id": "fmt", "name": "Format", "check": "format",
             "any_of": ["epub", "pdf"], "on_hit": "notify"},
            {"id": "pages", "name": "Long book", "check": "pages",
             "at_least": 600, "on_hit": "review"},
            lists={"blocked-subjects": ["alchemy", "astrology"]},
        )
        book = make_item(media_type=MediaType.EBOOK)
        signals = {
            "subject": {"partial": ["History", "Maps"]},
            "language": ["en"],
            "publisher": ["Harbor Books"],
            "format": ["epub"],
            "pages": 320,
        }
        explained = pol.explain(book, signals, policy, now=NOW)
        by_id = {r.rule_id: r for r in explained.rules}
        # Partial list with no match is missing, never plain Clear
        self.assertEqual(by_id["subj"].outcome, pol.MISSING)
        self.assertNotEqual(by_id["subj"].verdict, "Clear")
        self.assertEqual(by_id["lang"].outcome, pol.CLEAR)
        self.assertEqual(by_id["pub"].outcome, pol.CLEAR)
        self.assertEqual(by_id["fmt"].outcome, pol.HIT)
        self.assertEqual(by_id["pages"].outcome, pol.CLEAR)

    def test_magazine_issue_newer_than_owned(self) -> None:
        policy = make_policy(
            {"id": "newer", "name": "Newer issue", "check": "issue_newer_than_owned",
             "is": True, "on_hit": "approve"},
        )
        mag = make_item(media_type=MediaType.MAGAZINE)
        explained = pol.explain(mag, {"issue_newer_than_owned": True}, policy, now=NOW)
        self.assertEqual(explained.rules[0].outcome, pol.HIT)
        self.assertIn("yes", explained.rules[0].found)

    def test_empty_named_list_and_prerelease_votes_never_show_plain_clear(self) -> None:
        policy = make_policy(
            {"id": "empty-kw", "name": "Empty list", "check": "keyword",
             "matches_any": "blank", "on_hit": "review"},
            {"id": "early-v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
            lists={"blank": []},
        )
        signals = {
            "keyword": ["drama"],
            "imdb.violence": {"severity": "none", "votes": 100, "breakdown": {"none": 100}},
            "_released_on": "2026-10-12",  # same day as NOW -> votes count from 2026-10-13
        }
        explained = pol.explain(make_item(), signals, policy, now=NOW)
        empty_kw, early_v = explained.rules
        self.assertEqual(empty_kw.outcome, pol.SILENT)
        self.assertEqual(empty_kw.verdict, "Clear, but nothing to read")
        self.assertEqual(early_v.outcome, pol.MISSING)
        self.assertNotEqual(early_v.verdict, "Clear")
        self.assertIn("2026-10-13", early_v.found)

    def test_compound_all_settled_by_false_is_clear_but_unsettled_silence_is_not(self) -> None:
        policy = make_policy({
            "id": "combo",
            "all": [
                {"check": "keyword", "any_of": ["spiders"]},
                {"check": "year", "at_least": 2000},
            ],
            "on_hit": "review",
        })
        unsettled = pol.explain(make_item(), {"keyword": [], "year": 2024}, policy, now=NOW)
        self.assertEqual(unsettled.rules[0].outcome, pol.SILENT)
        self.assertEqual(unsettled.rules[0].verdict, "Clear, but nothing to read")

        settled = pol.explain(make_item(), {"keyword": [], "year": 1995}, policy, now=NOW)
        self.assertEqual(settled.rules[0].outcome, pol.CLEAR)
        self.assertEqual(settled.rules[0].verdict, "Clear")


class ItemPageAndInboxRenderingTests(WebCase):
    """Web rendering: item page shows every rule, stale policy shows notice only, escaping, inbox uses rule name."""

    def setUp(self) -> None:
        super().setUp()
        self.sign_in()

    def test_item_page_shows_every_rule_when_policy_matches(self) -> None:
        policy = make_policy(
            {"id": "kids-rating", "name": "Kids' rating", "check": "certification",
             "at_least": "US:PG-13", "on_hit": "reject"},
            {"id": "violence", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "split_vote": 0.40, "on_hit": "review"},
            {"id": "adults-only", "name": "Adults only", "check": "certification",
             "any_of": ["US:NC-17", "GB:18"], "on_hit": "review"},
        )
        signals = {
            "certification": {"US": "R"},
            "imdb.violence": {
                "severity": "mild", "votes": 212,
                "breakdown": {"none": 50, "mild": 140, "moderate": 16, "severe": 6},
            },
        }
        item = make_item(signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()

        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        page = self.get(f"/item/{item.id}").text
        self.assertIn("Kids&#39; rating", page)
        self.assertIn("refuse at US:PG-13 or above", page)
        self.assertIn("Found US:R", page)
        self.assertIn("Violence is severe", page)
        self.assertIn("Found mild, 212 votes, 3% severe", page)
        self.assertIn("Adults only", page)
        self.assertNotIn("The rules have changed since this decision", page)

    def test_stale_policy_version_never_shows_todays_limits(self) -> None:
        old_policy = make_policy(
            {"id": "kids-rating", "name": "Old limit", "check": "certification",
             "at_least": "US:R", "on_hit": "review"},
        )
        new_policy = make_policy(
            {"id": "kids-rating", "name": "Todays brand new limit", "check": "certification",
             "at_least": "US:PG", "on_hit": "reject"},
        )
        signals = {"certification": {"US": "R"}}
        item = make_item(signals=signals)
        decision = pol.evaluate(item, signals, old_policy, now=NOW)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()

        self.load_detail.return_value = cards.detail_of(item, policy=new_policy)
        page = self.get(f"/item/{item.id}").text
        self.assertIn("The rules have changed since this decision", page)
        self.assertNotIn("Todays brand new limit", page)
        self.assertNotIn("US:PG", page)
        self.assertIn("Certification: US:R", page)

    def test_untrusted_text_is_escaped_and_long_lists_are_shortened(self) -> None:
        policy = make_policy(
            {"id": "xss-rule", "name": '<script>alert("rule")</script>',
             "check": "keyword", "matches_any": "xss-list", "on_hit": "review"},
            lists={"xss-list": [f"<b>word-{i}</b>" for i in range(10)]},
        )
        signals = {"keyword": [f"<img src=x onerror=alert({i})>" for i in range(10)]}
        item = make_item(signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()

        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        page = self.get(f"/item/{item.id}").text
        self.assertNotIn('<script>alert("rule")</script>', page)
        self.assertNotIn("<img src=x onerror=alert(0)>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("&lt;img src=x", page)
        self.assertIn("+6 more", page)

    def test_inbox_keeps_single_leading_reason_and_uses_rule_name(self) -> None:
        policy = make_policy(
            {"id": "kids-rating", "name": "Kids' rating", "check": "certification",
             "at_least": "US:PG-13", "on_hit": "reject"},
            {"id": "violence", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
        )
        signals = {
            "certification": {"US": "R"},
            "imdb.violence": {"severity": "severe", "votes": 100, "breakdown": {"severe": 90, "none": 10}},
        }
        item = make_item(signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()

        card = cards.Card(item, policy=policy)
        self.load_inbox.return_value = cards.Inbox(
            [card], {tab.key: 1 for tab in cards.TABS}, 1, 1, 1, [],
        )
        page = self.get("/").text
        self.assertIn("Kids&#39; rating: US:R", page)
        self.assertIn("+1 more", page)
        self.assertNotIn("refuse at US:PG-13 or above", page)


if __name__ == "__main__":
    unittest.main()
