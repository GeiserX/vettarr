"""The policy version of an existing config moves only when its rules read the same data otherwise.

``policy_version`` is a hash of the policy block. Items keep the version they
were decided under, so a hash that moves with a release reads as a changed
policy. That is right for a policy the release does decide otherwise, and
wrong for every other.
"""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from vettarr.checker.policy import policy_version
from vettarr.config.loader import load
from vettarr.config.schema import Policy

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"

NESTED = {
    "auto_approve": "on",
    "min_votes": 12,
    "types": {"movie": {"mode": "rules", "when_data_missing": "review"}, "ebook": {"mode": "never"}},
    "lists": {"words": ["list-a-word", "слово", "言葉"], "ratings": ["US:R", "ES:18"], "empty": []},
    "rules": [
        {"id": "nested", "on_hit": "reject", "all": [
            {"check": "certification", "at_least": "US:R"},
            {"any": [{"not": {"check": "keyword", "matches_any": "words"}},
                     {"check": "imdb.violence", "at_least": "severe", "split_vote": 0.4, "min_votes": 9}]},
        ]},
        {"id": "listed", "check": "certification", "none_of": "ratings", "when_missing": "approve"},
    ],
    "scopes": [{
        "id": "kids", "when": {"check": "sender", "any_of": [17]},
        "types": {"movie": {"max_wait_hours": 3}},
        "rules": [{"id": "kids-rating", "check": "certification", "at_least": "GB:12", "on_hit": "reject"}],
        "skip": ["listed"],
    }],
}


class PolicyVersionPinTests(unittest.TestCase):
    def test_the_example_config(self) -> None:
        """Up to 1.6 it was b425faf8fd22, and a title with no age rating passed its rating rule."""
        self.assertEqual(policy_version(load(EXAMPLE, {}).policy), "58f11e1a5a05")

    def test_a_nested_policy_with_a_scope(self) -> None:
        self.assertEqual(policy_version(Policy.model_validate(NESTED)), "21efc967c0c8")

    def test_only_a_rule_that_reads_an_unrated_title_otherwise_moves_it(self) -> None:
        def moved(on_hit="review", scope=False, **when) -> bool:
            rule = {"id": "r", "on_hit": on_hit, **when}
            lists = {"none": [], "some": ["US:X"]}
            policy = Policy.model_validate(
                {"lists": lists, "scopes": [{"id": "s", "when": {"check": "sender", "any_of": [1]}, "rules": [rule]}]} if scope
                else {"lists": lists, "rules": [rule]})
            block = json.dumps(policy.model_dump(mode="json", by_alias=True), sort_keys=True,
                               separators=(",", ":"), ensure_ascii=False)
            # The fields that came later are not in the hash of a rule that does not use them.
            for unset in ('"fallback":null,', '"empty_is_missing":false,'):
                block = block.replace(unset, "")
            return policy_version(policy) != hashlib.sha256(block.encode()).hexdigest()[:12]

        listed = {"check": "certification", "any_of": ["US:X"]}
        others = {"check": "certification", "none_of": ["US:G"]}
        for expected, case in (
            (True, listed), (True, {"not": listed}), (True, {"scope": True, **listed}),
            (True, {"on_hit": "approve", **others}), (True, {"not": others}),
            (True, {"on_hit": "approve", "not": others}), (False, others),
            (False, {"check": "certification", "at_least": "US:R"}),
            (False, {"check": "genre", "any_of": [27]}),
            (False, {"check": "certification", "any_of": "none"}), (False, {"not": {"check": "certification", "any_of": "none"}}),
            (True, {"check": "certification", "any_of": "some"}),
        ):
            with self.subTest(case=case):
                self.assertEqual(moved(**case), expected)


    def test_only_a_list_of_resolutions_in_capitals_moves_it(self) -> None:
        def reads(check: str, *words: str) -> bool:
            policy = Policy.model_validate({"lists": {"l": list(words)}, "rules": [{"id": "r", "check": check, "any_of": "l"}]})
            block = json.dumps(policy.model_dump(mode="json", by_alias=True), sort_keys=True,
                               separators=(",", ":"), ensure_ascii=False).replace('"fallback":null,', "").replace('"empty_is_missing":false,', "")
            return policy_version(policy) != hashlib.sha256(block.encode()).hexdigest()[:12]

        self.assertEqual([reads("resolution", "1080P"), reads("resolution", "1080p", "4k"), reads("keyword", "1080P")],
                         [True, False, False])

    def test_empty_is_missing_counts_only_when_it_is_on(self) -> None:
        def version(**extra) -> str:
            return policy_version(Policy.model_validate(
                {"rules": [{"id": "r", "check": "genre", "any_of": [27], **extra}]}))

        self.assertEqual(version(), "784902476563")
        self.assertEqual(version(empty_is_missing=False), version())
        self.assertNotEqual(version(empty_is_missing=True), version())

    def test_a_fallback_is_part_of_the_policy_once_written(self) -> None:
        def version(**extra) -> str:
            return policy_version(Policy.model_validate(
                {"rules": [{"id": "r", "check": "certification", "at_least": "US:R", **extra}]}))

        self.assertEqual(len({version(), version(fallback=["GB:18"]), version(fallback=["GB:15"])}), 3)


if __name__ == "__main__":
    unittest.main()
