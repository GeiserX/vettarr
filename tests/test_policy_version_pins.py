"""The policy version of an existing config never moves.

``policy_version`` is a hash of the policy block. Items keep the version they
were decided under, so a hash that moves with a release would read as a
changed policy.
"""

from __future__ import annotations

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
        self.assertEqual(policy_version(load(EXAMPLE, {}).policy), "b425faf8fd22")

    def test_a_nested_policy_with_a_scope(self) -> None:
        self.assertEqual(policy_version(Policy.model_validate(NESTED)), "21efc967c0c8")


if __name__ == "__main__":
    unittest.main()
