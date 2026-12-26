"""Rule-by-rule explanations on the item page and named-rule leads in the inbox.

Tests ``policy.explain`` against ``policy.evaluate`` across every condition kind
in the schema, checks that the item page shows every rule that applied (or
refuses to show today's limits when the policy changed), checks HTML escaping
and list shortening, and checks that the inbox leads with a rule's own name.
"""

import unittest
from datetime import datetime, timedelta, timezone

from test_web_foundation import WebCase  # sets required env vars first

import policy_fixture
import test_policy_engine
from vettarr import demo
from vettarr.checker import policy as pol
from vettarr.config.schema import Policy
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
        if explained.rules:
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
        self.assertIn("ask you at severe, or when 40% of IMDb votes say severe", v.expects)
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
        # No US or GB rating: every operator lacks its data, and none of them says "Clear".
        explained = pol.explain(make_item(), {"certification": {"FR": "TP"}}, policy, now=NOW)
        kids, adults, allowed = explained.rules
        self.assertEqual(kids.outcome, pol.MISSING)
        self.assertEqual(adults.outcome, pol.MISSING)
        self.assertEqual(adults.verdict, "Missing data")
        self.assertEqual(adults.found, "No GB or US rating")
        self.assertEqual(allowed.outcome, pol.MISSING)
        self.assertNotEqual(allowed.verdict, "Clear")

        # US:R -> kids hits, adults is genuinely clear, allowed hits
        explained2 = pol.explain(make_item(), {"certification": {"US": "R"}}, policy, now=NOW)
        self.assertEqual([r.outcome for r in explained2.rules], [pol.HIT, pol.CLEAR, pol.HIT])
        self.assertEqual(explained2.rules[0].found, "Found US:R")
        self.assertEqual(explained2.rules[1].verdict, "Clear")

    def test_a_fallback_is_part_of_the_sentence_and_of_what_was_found(self) -> None:
        policy = make_policy({"id": "kids", "check": "certification", "at_least": "US:R",
                              "fallback": ["GB:15", "DE:16"], "on_hit": "reject"})
        for certification, outcome, found in (
            ({"US": "R"}, pol.HIT, "Found US:R"),
            ({"DE": "18"}, pol.HIT, "Found DE:18, with no US rating to compare"),
            ({"GB": "PG"}, pol.CLEAR, "Found GB:PG, with no US rating to compare"),
            ({"FR": "TP"}, pol.MISSING, "No US rating, nor one from GB, DE"),
        ):
            with self.subTest(certification=certification):
                explained = pol.explain(make_item(), {"certification": certification}, policy, now=NOW)
                [rule] = explained.rules
                self.assertEqual((rule.outcome, rule.found), (outcome, found))
                self.assertIn("US:R or above (with no US rating to compare: GB:15, then DE:16)", str(rule))

    def test_an_empty_list_that_is_missing_data_is_said(self) -> None:
        rule = {"check": "genre", "any_of": [27], "on_hit": "reject"}
        policy = make_policy({"id": "strict", **rule, "empty_is_missing": True}, {"id": "plain", **rule})
        strict, plain = pol.explain(make_item(), {"genre": []}, policy, now=NOW).rules
        self.assertEqual((strict.outcome, plain.outcome), (pol.MISSING, pol.SILENT))
        self.assertIn("an empty list on TMDB is missing data", strict.expects)
        self.assertNotIn("empty", plain.expects)

    def test_an_empty_list_of_resolutions_is_said(self) -> None:
        policy = make_policy(
            {"id": "res", "check": "resolution", "any_of": "none-yet", "on_hit": "review"}, lists={"none-yet": []})
        [rule] = pol.explain(make_item(), {"resolution": "1080p"}, policy, now=NOW).rules
        self.assertEqual(rule.found, "The list in this rule is empty")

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
            lists={"unwanted": [f"list-a-word-{n}" for n in range(1, 7)]},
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
            lists={"blocked-subjects": ["list-b-word-1", "list-b-word-2"]},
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
                {"check": "keyword", "any_of": ["list-a-word"]},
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
            pol.META_MIN_VOTES: 20,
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
        signals = {pol.META_MIN_VOTES: 20, "keyword": [f"<img src=x onerror=alert({i})>" for i in range(10)]}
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


class ReviewFindingsRegressionTests(WebCase):
    """Reproduce every fault from the review of bf7216a (points 1–10 and guards)."""

    def setUp(self) -> None:
        super().setUp()
        self.sign_in()

    # --- Point 1a, 1b, 1c: page never contradicts stored decision ------------

    def test_1a_min_votes_changed_after_decision_uses_stored_min_votes_or_hides_rules(self) -> None:
        policy = make_policy(
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
        )
        # Decided at min_votes=10 with 15 votes -> approved.
        signals = {"imdb.violence": {"severity": "mild", "votes": 15, "breakdown": {"mild": 15}}}
        item = make_item(status=_S.APPROVED, signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW, default_min_votes=10)
        self.assertEqual(decision.outcome, pol.APPROVE)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()

        # Without _min_votes in snapshot, viewing at min_votes=20 must NOT show "Missing data" beside "Policy: approve".
        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        page = self.get(f"/item/{item.id}").text
        self.assertNotIn("Missing data", page)
        self.assertIn("cannot be shown as they were", page)

        # With _min_votes recorded in snapshot, viewing at min_votes=20 replays at 10 and shows Clear!
        signals_with_min = {**signals, pol.META_MIN_VOTES: 10}
        item2 = make_item(status=_S.APPROVED, signals=signals_with_min)
        item2.policy_outcome = decision.outcome
        item2.policy_version = decision.policy_version
        item2.reasons = decision.reasons_json()
        self.load_detail.return_value = cards.detail_of(item2, policy=policy)
        page2 = self.get(f"/item/{item2.id}").text
        self.assertIn("Clear", page2)
        self.assertNotIn("Missing data", page2)

    def test_1b_engine_upgrade_disagreement_hides_rule_list_and_keeps_stored_reasons(self) -> None:
        policy = make_policy(
            {"id": "kw", "name": "Blocked word", "check": "keyword",
             "matches_any": ["война"], "on_hit": "reject"},
        )
        signals = {"keyword": ["война"]}
        item = make_item(
            status=_S.APPROVED,
            signals=signals,
            policy_outcome=pol.APPROVE,
            policy_version=pol.policy_version(policy),
            reasons=[{"kind": "clear", "rule": None, "text": "no rule hit (1 checked)"}],
        )
        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        page = self.get(f"/item/{item.id}").text
        self.assertIn("cannot be shown as they were", page)
        self.assertIn("no rule hit (1 checked)", page)
        self.assertNotIn('class="rule-checks"', page)

    def test_1c_identity_updated_after_decision_does_not_show_unevaluated_rules(self) -> None:
        policy = make_policy(
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
        )
        # Item was held on doubtful identity, then _identity in signals was overwritten with ok=True.
        signals = {
            "_identity": {"ok": True, "text": "same title and year"},
            "imdb.violence": {"severity": "mild", "votes": 100, "breakdown": {"mild": 100}},
        }
        item = make_item(
            status=_S.PENDING_REVIEW,
            signals=signals,
            policy_outcome=pol.REVIEW,
            policy_version=pol.policy_version(policy),
            reasons=[
                {"kind": "identity", "rule": None, "text": "could not confirm this is the same title"},
                {"kind": "identity", "rule": None, "text": "TMDB matched another year"},
            ],
        )
        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        page = self.get(f"/item/{item.id}").text
        self.assertIn("cannot be shown as they were", page)
        self.assertNotIn('class="rule-checks"', page)

    def test_1_shadow_setting_and_delivery_reasons_still_allow_rule_list(self) -> None:
        policy = make_policy(
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
        )
        signals = {pol.META_MIN_VOTES: 20, "imdb.violence": {"severity": "mild", "votes": 100, "breakdown": {"mild": 100}}}
        item = make_item(status=_S.COMPLETED, signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW)
        applied = pol.act(decision, "shadow")
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = [
            *(r.to_json() for r in applied.reasons),
            {"kind": "delivery", "rule": None, "text": "delivered by title: Radarr picks its own release"},
        ]
        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        page = self.get(f"/item/{item.id}").text
        self.assertIn('class="rule-checks"', page)
        self.assertIn("Violence is severe", page)
        self.assertIn("delivered by title", page)
        self.assertNotIn("cannot be shown as they were", page)

    def test_1_base_signals_records_effective_min_votes(self) -> None:
        from vettarr.checker import gather
        cfg = policy_fixture.config()
        snapshot = gather.base_signals(
            make_item(), cfg, tmdb=None, guide=None, book=None, book_looked_up=False,
            duplicate_of=None, twin_of=None, now=NOW,
        )
        expected = cfg.policy.min_votes if cfg.policy.min_votes is not None else cfg.integrations.imdb_guide.min_votes
        self.assertEqual(snapshot.get(pol.META_MIN_VOTES), expected)

    def _page_of(self, policy, stored, *, decided_at, now_stored=None, **fields) -> str:
        """The item page of an item decided on ``stored`` with ``decided_at`` votes needed."""
        item = make_item(signals=stored if now_stored is None else now_stored, **fields)
        decision = pol.evaluate(item, stored, policy, now=NOW, default_min_votes=decided_at)
        item.policy_outcome, item.policy_version = decision.outcome, decision.policy_version
        item.reasons = decision.reasons_json()
        self.load_detail.return_value = cards.detail_of(item, policy=policy)
        return self.get(f"/item/{item.id}").text

    def test_1d_a_row_from_before_the_vote_limit_was_kept_shows_its_stored_reasons_only(self) -> None:
        """A hit stores nothing about the rules that lacked votes, so the replay agrees whatever the limit was."""
        policy = make_policy(
            {"id": "c", "name": "Adults", "check": "certification", "at_least": "US:R", "on_hit": "reject"},
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
        )
        signals = {"certification": {"US": "R"}, "imdb.violence": {"severity": "mild", "votes": 15}}
        for kept in ({}, {pol.META_MIN_VOTES: True}, {pol.META_MIN_VOTES: "10"}, {pol.META_MIN_VOTES: -1}):
            with self.subTest(kept=kept):
                page = self._page_of(policy, {**signals, **kept}, decided_at=10)
                self.assertIn("cannot be shown as they were", page)
                self.assertNotIn("Violence is severe", page)
                self.assertIn("US:R", page)
        self.assertIn("Violence is severe", self._page_of(policy, {**signals, pol.META_MIN_VOTES: 10}, decided_at=10))

    def test_1e_the_same_outcome_for_another_reason_is_not_the_same_decision(self) -> None:
        policy = make_policy(
            {"id": "a", "check": "keyword", "any_of": ["fog"], "on_hit": "review"},
            {"id": "b", "check": "keyword", "any_of": ["rain"], "on_hit": "review"},
        )
        page = self._page_of(policy, {pol.META_MIN_VOTES: 20, "keyword": ["fog"]}, decided_at=20,
                             now_stored={pol.META_MIN_VOTES: 20, "keyword": ["rain"]})
        self.assertIn("cannot be shown as they were", page)

    def test_a_not_puts_what_made_the_rule_hit_first(self) -> None:
        guide = [{"check": f"imdb.{name}", "at_least": "severe"}
                 for name in ("violence", "nudity", "profanity", "frightening")]
        french = {"check": "original_language", "any_of": ["en"]}
        signals = {f"imdb.{name}": {"severity": "mild", "votes": 90}
                   for name in ("violence", "nudity", "profanity", "frightening")} | {"original_language": ["fr"]}
        for last in ({"not": french}, {"not": {"any": [french]}}, {"not": {"not": {"not": french}}}):
            with self.subTest(last=last):
                policy = make_policy({"id": "g", "any": [*guide, last], "on_hit": "review"})
                (rule,) = pol.explain(make_item(), signals, policy, now=NOW).rules
                self.assertEqual(rule.verdict, "Hit")
                self.assertTrue(rule.found.startswith("Original language: Found fr"), rule.found)

    def test_a_list_with_nothing_in_it_is_never_clear_under_a_not(self) -> None:
        policy = make_policy(
            {"id": "n", "not": {"not": {"check": "keyword", "any_of": "blank"}}, "on_hit": "review"},
            {"id": "m", "not": {"check": "keyword", "none_of": ["fog"]}, "on_hit": "review"},
            lists={"blank": []},
        )
        rules = pol.explain(make_item(), {"keyword": ["rain"]}, policy, now=NOW).rules
        self.assertEqual([r.verdict for r in rules], ["Clear, but nothing to read", "Clear"])

    def test_a_word_list_reads_any_value_as_text(self) -> None:
        rule = make_policy({"id": "g", "check": "release_group", "matches_any": ["None"], "on_hit": "review"})
        self.assertEqual(pol.evaluate(make_item(), {"release_group": [None]}, rule, now=NOW).outcome, pol.REVIEW)

    # --- Point 2: plain Clear when nothing was read (explain only) -----------

    def test_2_empty_list_in_all_and_inline_unreadable_list_never_plain_clear(self) -> None:
        policy = make_policy(
            {
                "id": "all-empty",
                "all": [
                    {"check": "keyword", "any_of": "empty"},
                    {"check": "year", "at_least": 2000},
                ],
                "on_hit": "review",
            },
            {
                "id": "punct-only",
                "check": "source",
                "none_of": ["!!!"],
                "on_hit": "review",
            },
            lists={"empty": []},
        )
        signals = {"keyword": ["drama"], "source": {"partial": []}}
        explained = pol.explain(make_item(), signals, policy, now=NOW)
        by_id = {r.rule_id: r for r in explained.rules}
        self.assertEqual(by_id["all-empty"].outcome, pol.SILENT)
        self.assertNotEqual(by_id["all-empty"].verdict, "Clear")
        self.assertEqual(by_id["punct-only"].outcome, pol.SILENT)
        self.assertNotEqual(by_id["punct-only"].verdict, "Clear")

    # --- Point 3: malformed imdb signals & non-mapping breakdown never crash -

    def test_3_malformed_imdb_signals_and_breakdown_never_crash_page(self) -> None:
        policy = make_policy(
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
        )
        bad_values = [
            {"votes": "many"},
            {"votes": [1]},
            {"severity": ["x"], "votes": 90},
            {"severity": {"a": 1}, "votes": 90},
            {"severity": "mild", "votes": 90, "breakdown": [1]},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                item = make_item(
                    status=_S.PENDING_REVIEW,
                    signals={"imdb.violence": bad},
                    policy_outcome=pol.REVIEW,
                    policy_version=pol.policy_version(policy),
                    reasons=[{"kind": "rule", "rule": "v", "text": "imdb.violence: severe"}],
                )
                self.load_detail.return_value = cards.detail_of(item, policy=policy)
                resp = self.get(f"/item/{item.id}")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("cannot be shown as they were", resp.text)
                self.assertIn("Violence is severe", resp.text)

    # --- Point 4: Hit beside "No US rating" on Unrated / NR ------------------

    def test_4_certification_hit_on_unrated_or_nr_shows_the_rating_that_hit(self) -> None:
        policy = make_policy(
            {"id": "u", "check": "certification", "any_of": ["US:Unrated"], "on_hit": "review"},
            {"id": "n", "check": "certification", "none_of": ["US:G", "US:PG"], "on_hit": "review"},
        )
        ex1 = pol.explain(make_item(), {"certification": {"US": "Unrated"}}, policy, now=NOW)
        self.assertEqual(ex1.rules[0].outcome, pol.HIT)
        self.assertIn("US:Unrated", ex1.rules[0].found)
        self.assertNotIn("No US rating", ex1.rules[0].found)

        ex2 = pol.explain(make_item(), {"certification": {"US": "NR"}}, policy, now=NOW)
        self.assertEqual(ex2.rules[1].outcome, pol.HIT)
        self.assertIn("US:NR", ex2.rules[1].found)
        self.assertNotIn("No US rating", ex2.rules[1].found)

    # --- Point 5: What hit comes first, never hidden behind (+N more) --------

    def test_5_matching_rating_and_matching_any_branch_come_first(self) -> None:
        policy = make_policy(
            {"id": "cert", "check": "certification", "any_of": ["US:NC-17"], "on_hit": "reject"},
            {
                "id": "five-any",
                "any": [
                    {"check": "year", "at_most": 1950},
                    {"check": "size_gb", "at_least": 100},
                    {"check": "seeders", "at_most": 1},
                    {"check": "file_count", "at_least": 500},
                    {"check": "runtime_minutes", "at_least": 200},
                ],
                "on_hit": "review",
            },
        )
        signals = {
            "certification": {"US": "NC-17"},
            "_certifications": {"US": ["G", "PG", "PG-13", "R", "NC-17"]},
            "year": 2024,
            "size_gb": 5,
            "seeders": 50,
            "file_count": 1,
            "runtime_minutes": 240,
        }
        explained = pol.explain(make_item(), signals, policy, now=NOW)
        self.assertIn("US:NC-17", explained.rules[0].found)
        self.assertEqual(explained.rules[1].outcome, pol.HIT)
        self.assertIn("240", explained.rules[1].found)

    # --- Point 6: Row without policy_version says so accurately --------------

    def test_6_row_without_policy_version_says_before_rule_versions_recorded(self) -> None:
        from vettarr.models import AutoDecision
        policy = make_policy(
            {"id": "v", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
        )
        old = make_item(
            status=_S.PENDING_REVIEW,
            policy_version=None,
            policy_outcome=None,
            auto_decision=AutoDecision.NEEDS_REVIEW,
            auto_reasons=["sex rated moderate"],
        )
        self.load_detail.return_value = cards.detail_of(old, policy=policy)
        page = self.get(f"/item/{old.id}").text
        self.assertIn("before rule versions were recorded", page)
        self.assertNotIn("The rules have changed since this decision", page)

    # --- Point 7: Long scope name wraps cleanly without horizontal overflow --

    def test_7_verdict_summary_allows_wrapping_long_scope_name(self) -> None:
        css = (cards.__file__ and (
            __import__("pathlib").Path(cards.__file__).parent / "static" / "src" / "app.css"
        ).read_text())
        self.assertIn(".verdict-summary", css)
        self.assertIn("overflow-wrap: anywhere", css)

    # --- Point 8: Clearer words for non-config readers -----------------------

    def test_8_words_approve_did_not_apply_ask_you_nested_groups_integrations_inbox_missing(self) -> None:
        policy = make_policy(
            {"id": "trust", "name": "Trusted studio", "check": "studio",
             "any_of": ["Northwind"], "on_hit": "approve"},
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "split_vote": 0.40, "on_hit": "review"},
            {
                "id": "nested",
                "all": [
                    {"check": "year", "at_least": 2000},
                    {"any": [
                        {"check": "size_gb", "at_least": 20},
                        {"check": "runtime_minutes", "at_least": 180},
                    ]},
                ],
                "on_hit": "review",
            },
            {"id": "off", "check": "imdb.nudity", "at_least": "moderate", "on_hit": "review"},
        )
        signals = {
            "studio": ["Harbor"],
            "imdb.violence": {"severity": "mild", "votes": 5, "breakdown": {"mild": 5}},
            "year": 2024,
            "size_gb": 5,
            "runtime_minutes": 90,
            "imdb.nudity": {"unavailable": "imdb_guide"},
        }
        explained = pol.explain(make_item(), signals, policy, now=NOW, default_min_votes=20)
        by_id = {r.rule_id: r for r in explained.rules}
        # Approve rule that didn't hit says "Did not apply", not "Clear".
        self.assertEqual(by_id["trust"].verdict, "Did not apply")
        # Voted review rule says who is asked and what the votes are about.
        self.assertIn("ask you", by_id["v"].expects)
        self.assertIn("IMDb votes", by_id["v"].expects)
        # Nested groups are parenthesized so all-of and any-of stay distinct.
        self.assertIn("all of (", by_id["nested"].expects)
        self.assertIn("any of (", by_id["nested"].expects)
        # Human integration name, not raw config key.
        self.assertIn("IMDb parents guide", by_id["off"].found)
        self.assertNotIn("imdb_guide", by_id["off"].found)

        # Inbox missing reason must NOT state "Violence is severe: only 5 votes".
        item = make_item(status=_S.AWAITING_DATA, signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW, default_min_votes=20)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()
        card = cards.Card(item, policy=policy)
        self.assertNotIn("Violence is severe", card.lead.text)
        self.assertIn("Violence (IMDb)", card.lead.text)

    # --- Early-stop items (duplicate / no title / doubtful match) ------------

    def test_early_stop_items_show_rules_were_not_reached_sentence(self) -> None:
        policy = make_policy(
            {"id": "v", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
        )
        for signals in (
            {"_duplicate": "duplicate of 7"},
            {"_no_title": True},
            {"_identity": {"ok": False, "text": "TMDB matched another year"}},
        ):
            with self.subTest(signals=signals):
                item = make_item(status=_S.PENDING_REVIEW, signals=signals)
                decision = pol.evaluate(item, signals, policy, now=NOW)
                item.policy_outcome = decision.outcome
                item.policy_version = decision.policy_version
                item.reasons = decision.reasons_json()
                self.load_detail.return_value = cards.detail_of(item, policy=policy)
                page = self.get(f"/item/{item.id}").text
                self.assertIn("No rule was checked, for this reason:", page)
                self.assertNotIn('class="rule-checks"', page)

    # --- Point 9: policy_version computed once per inbox request -------------

    def test_9_inbox_does_not_rehash_policy_per_card(self) -> None:
        from unittest import mock
        policy = make_policy(
            {"id": "v", "name": "Violence is severe", "check": "imdb.violence",
             "at_least": "severe", "on_hit": "review"},
        )
        signals = {"imdb.violence": {"severity": "severe", "votes": 100, "breakdown": {"severe": 100}}}
        item = make_item(signals=signals)
        d = pol.evaluate(item, signals, policy, now=NOW)
        item.policy_outcome, item.policy_version, item.reasons = d.outcome, d.policy_version, d.reasons_json()
        ver = pol.policy_version(policy)
        with mock.patch.object(pol, "policy_version", wraps=pol.policy_version) as spy:
            for _ in range(10):
                c = cards.Card(item, policy=policy, policy_version=ver)
                _ = c.row_reasons
                _ = c.lead
            self.assertEqual(spy.call_count, 0)

    # --- Point 10: Unused attributes removed ---------------------------------

    def test_10_unused_explanation_attributes_removed(self) -> None:
        policy = make_policy(
            {"id": "v", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
        )
        ex = pol.explain(make_item(), {"imdb.violence": {"severity": "none", "votes": 50, "breakdown": {"none": 50}}}, policy, now=NOW)
        self.assertFalse(hasattr(ex, "note"))
        self.assertFalse(hasattr(ex, "hits"))
        self.assertFalse(hasattr(ex, "mode"))


class GuardCoverageTests(unittest.TestCase):
    """Cover every guard branch in explain, cards, and real routes + DB loaders."""

    def test_load_detail_and_cards_pass_the_policy_through_real_routes(self) -> None:
        from unittest import mock
        from fastapi.testclient import TestClient
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from sqlalchemy.pool import StaticPool
        import test_web_readers
        from vettarr.config.schema import Config
        from vettarr.models import Base
        from vettarr.web import app as web_app, shell

        cfg = Config.model_validate({
            "integrations": {"imdb_guide": {"min_votes": 15}},
            "policy": {
                "auto_approve": "on",
                "rules": [{
                    "id": "v",
                    "name": "Violence is severe",
                    "check": "imdb.violence",
                    "at_least": "severe",
                    "on_hit": "review",
                }],
            },
        })
        signals = {pol.META_MIN_VOTES: 15, "imdb.violence": {"severity": "severe", "votes": 15, "breakdown": {"severe": 15}}}
        item = make_item(
            id=1, status=_S.PENDING_REVIEW, signals=signals,
            telegram_message_id=101, telegram_chat_id=-1001,
        )
        decision = pol.evaluate(item, signals, cfg.policy, now=NOW, default_min_votes=15)
        item.policy_outcome = decision.outcome
        item.policy_version = decision.policy_version
        item.reasons = decision.reasons_json()

        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(item)
            session.commit()
        self.addCleanup(engine.dispose)

        app = web_app.create_web_app(None, cfg)
        client = TestClient(app, base_url="http://testserver")

        with mock.patch.object(cards, "async_session", lambda: test_web_readers._AsyncSession(engine)), \
             mock.patch.object(cards, "get_config", return_value=cfg), \
             mock.patch.object(cards.ingest, "source_for", return_value=None), \
             mock.patch.object(cards.delivery, "target_for", return_value=cards.delivery.QBITTORRENT), \
             mock.patch.object(cards.delivery, "where", return_value=None), \
             mock.patch.object(cards.search_service, "has_search", return_value=False), \
             mock.patch.object(shell, "failing", mock.AsyncMock(return_value=[])), \
             mock.patch.object(shell, "needs_you", mock.AsyncMock(return_value=1)):
            item_page = client.get("/item/1")
            self.assertEqual(item_page.status_code, 200)
            self.assertIn('class="rule-checks"', item_page.text)
            self.assertIn("Violence is severe", item_page.text)
            self.assertIn("Found severe, 15 votes", item_page.text)
            self.assertIn("Hit", item_page.text)

            inbox_page = client.get("/")
            self.assertEqual(inbox_page.status_code, 200)
            self.assertIn("Violence is severe", inbox_page.text)
            self.assertNotIn("Violence (IMDb): severe", inbox_page.text)

    def test_describe_found_leaf_every_cannot_read_branch(self) -> None:
        policy = make_policy(
            {"id": "v-str", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
            {"id": "v-nosev", "check": "imdb.nudity", "at_least": "severe", "on_hit": "review"},
            {"id": "c-bad", "check": "certification", "at_least": "US:R", "on_hit": "review"},
            {"id": "c-unord", "check": "certification", "at_least": "US:R", "on_hit": "review"},
            {"id": "r-bad", "check": "resolution", "at_least": "1080p", "on_hit": "review"},
            {"id": "n-bad", "check": "year", "at_least": 2000, "on_hit": "review"},
            {"id": "b-bad", "check": "adult", "is": True, "on_hit": "review"},
            {"id": "t-bad", "check": "time_window", "between": ["22:00", "06:00"], "on_hit": "review"},
            {"id": "w-bad", "check": "keyword", "any_of": ["list-a-word"], "on_hit": "review"},
            {"id": "w-none", "check": "genre", "any_of": ["Genre A"], "on_hit": "review"},
            {"id": "w-miss", "check": "studio", "any_of": ["Northwind"], "on_hit": "review"},
            {"id": "w-unav", "check": "cast", "any_of": ["Ana"], "on_hit": "review"},
        )
        signals = {
            "imdb.violence": "not-a-mapping",
            "imdb.nudity": {"severity": None, "votes": 50},
            "certification": "not-a-mapping",
            "resolution": "4k-bogus",
            "year": True,
            "adult": "yes",
            "time_window": "99:99:99",
            "keyword": "not-a-list",
            "genre": None,
            "studio": {"missing": "TMDB did not answer"},
            "cast": {"unavailable": "tmdb", "why": "TMDB key not set"},
        }
        explained = pol.explain(make_item(), signals, policy, now=NOW)
        by_id = {r.rule_id: r for r in explained.rules}
        self.assertEqual(by_id["v-str"].found, "No parents guide")
        self.assertIn("No severity recorded", by_id["v-nosev"].found)
        self.assertEqual(by_id["c-bad"].found, "No certification data")
        self.assertEqual(by_id["r-bad"].found, "No resolution data")
        self.assertEqual(by_id["n-bad"].found, "No data")
        self.assertEqual(by_id["b-bad"].found, "No data")
        self.assertEqual(by_id["t-bad"].found, "No clock")
        self.assertEqual(by_id["w-bad"].found, "No data")
        self.assertEqual(by_id["w-none"].found, "No data")
        self.assertEqual(by_id["w-miss"].found, "TMDB did not answer")
        self.assertEqual(by_id["w-unav"].found, "TMDB key not set")

        # Every reason for a missing or thin value is said, and none of them reads as an answer.
        thin = {r.rule_id: r.found for r in pol.explain(make_item(), {
            "imdb.violence": {"severity": "severe", "votes": 1},
            "certification": {},
            "keyword": {"partial": ["fog", "rain"]},
            "genre": [],
        }, policy, now=NOW).rules}
        self.assertEqual(thin["v-str"], "Only 1 vote, need 20")
        self.assertEqual(thin["v-nosev"], "No data")
        self.assertEqual(thin["c-bad"], "No US rating")
        self.assertEqual(thin["w-bad"], "Only 2 known (fog, rain), too few to clear")
        self.assertEqual(thin["w-none"], "Nothing listed")
        more = make_policy(
            {"id": "split", "check": "imdb.violence", "at_least": "severe", "split_vote": 0.4, "on_hit": "review"},
            {"id": "unrated", "check": "certification", "any_of": ["US:NC-17"], "on_hit": "review"},
            {"id": "blank", "check": "keyword", "any_of": ["!!!"], "on_hit": "review"},
            {"id": "word", "check": "genre", "any_of": ["Genre A"], "on_hit": "review"},
        )
        said = {r.rule_id: r.found for r in pol.explain(make_item(), {
            "imdb.violence": {"severity": "mild", "votes": 90},
            "certification": {"US": "Unrated"},
            "keyword": ["fog"],
            "genre": ["Drama"],
        }, more, now=NOW).rules}
        self.assertEqual(said, {"split": "Found mild, 90 votes", "unrated": "No US rating",
                                "blank": "The list in this rule is empty", "word": "Found Drama"})

        # Unordered certification
        ex_unord = pol.explain(make_item(), {"certification": {"US": "Unrated"}}, policy, now=NOW)
        self.assertIn("cannot be ordered", {r.rule_id: r for r in ex_unord.rules}["c-unord"].found)

    def test_scope_rule_name_in_card_and_no_verdict_and_non_mapping_signals(self) -> None:
        policy = make_policy(
            {"id": "base-v", "name": "Base rule", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"},
            scopes=[{
                "id": "kids",
                "name": "Kids room",
                "when": {"check": "source", "any_of": ["kids-group"]},
                "rules": [{"id": "kids-cert", "name": "Kids' rating", "check": "certification",
                           "at_least": "US:PG-13", "on_hit": "reject"}],
            }],
        )
        signals = {"source": ["kids-group"], "certification": {"US": "R"}}
        item = make_item(signals=signals)
        decision = pol.evaluate(item, signals, policy, now=NOW)
        item.policy_outcome, item.policy_version, item.reasons = decision.outcome, decision.policy_version, decision.reasons_json()
        self.assertEqual(cards.Card(item, policy=policy).lead.text, "Kids' rating: US:R")

        # No verdict -> no explanation, no notice
        undecided = make_item(status=_S.CHECKING, policy_outcome=None, policy_version=None, signals=signals)
        d_undecided = cards.detail_of(undecided, policy=policy)
        self.assertIsNone(d_undecided.explanation)
        self.assertIsNone(d_undecided.rules_notice)

        # Non-mapping signals -> no explanation, safe fallback
        bad_sig = make_item(status=_S.PENDING_REVIEW, policy_outcome=pol.REVIEW,
                            policy_version=pol.policy_version(policy), signals=["not", "a", "dict"])
        d_bad = cards.detail_of(bad_sig, policy=policy)
        self.assertIsNone(d_bad.explanation)

        # Decision time `now` used for pre-release vote masking
        p_vote = make_policy({"id": "v", "check": "imdb.violence", "at_least": "severe", "on_hit": "review"})
        pre_signals = {
            pol.META_MIN_VOTES: 20,
            "_released_on": "2026-10-12",
            "imdb.violence": {"severity": "none", "votes": 100, "breakdown": {"none": 100}},
        }
        pre_item = make_item(status=_S.AWAITING_DATA, auto_decided_at=NOW, signals=pre_signals)
        pre_dec = pol.evaluate(pre_item, pre_signals, p_vote, now=NOW)
        pre_item.policy_outcome, pre_item.policy_version, pre_item.reasons = pre_dec.outcome, pre_dec.policy_version, pre_dec.reasons_json()
        d_pre = cards.detail_of(pre_item, policy=p_vote)
        self.assertIsNotNone(d_pre.explanation)
        self.assertEqual(d_pre.explanation.rules[0].outcome, pol.MISSING)


if __name__ == "__main__":
    unittest.main()
