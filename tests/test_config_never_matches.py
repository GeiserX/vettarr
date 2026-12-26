"""``config check`` says which rule values can never match, and what an empty list does."""

from __future__ import annotations

import textwrap
import unittest

from vettarr.checker.policy import check_condition
from vettarr.config.loader import load_text, yaml
from vettarr.config.schema import Condition, warnings


def said(policy: str, env: dict | None = None) -> dict:
    """location -> message of the warnings about the policy's values."""
    text = "integrations:\n  tmdb: {api_key: k}\npolicy:\n" + textwrap.indent(textwrap.dedent(policy), "  ")
    return {loc: message for loc, message in warnings(load_text(text, "c.yaml", env or {})) if loc[0] == "policy"}


class NeverMatchesTests(unittest.TestCase):
    def test_a_threshold_the_app_cannot_order(self) -> None:
        found = said("""
            rules:
              - {id: a, check: certification, at_least: 'US:PG13'}
              - {id: b, all: [{not: {check: certification, at_least: 'ZZ:12'}}, {check: size_gb, at_least: 1}]}
              - {id: ok, check: certification, at_least: 'US:pg-13'}
            scopes:
              - id: kids
                when: {check: sender, any_of: [1]}
                rules: [{id: c, any: [{check: certification, at_least: 'GB:99'}]}]
        """)
        self.assertEqual(set(found), {
            ("policy", "rules", 0, "at_least"),
            ("policy", "rules", 1, "all", 0, "not", "at_least"),
            ("policy", "scopes", 0, "rules", 0, "any", 0, "at_least"),
        })
        self.assertIn("rule a", found["policy", "rules", 0, "at_least"])
        self.assertIn("PG-13", found["policy", "rules", 0, "at_least"], "the scale says how to write it")

    def test_a_fallback_the_app_cannot_order(self) -> None:
        found = said("""
            rules:
              - {id: a, check: certification, at_least: 'US:R', fallback: ['GB:15', 'DE:15', 'ZZ:1']}
              - {id: b, check: certification, at_least: 'US:PG13', fallback: ['GB:15']}
        """)
        self.assertEqual(set(found), {("policy", "rules", 0, "fallback", 1), ("policy", "rules", 0, "fallback", 2),
                                      ("policy", "rules", 1, "at_least")})
        self.assertIn("the scale of DE is", found["policy", "rules", 0, "fallback", 1])

    def test_a_listed_rating_without_its_country(self) -> None:
        found = said("""
            lists: {ratings: ['18', 'US:R', 'us:R', 'ZZ:anything', 'USA:R', 'US:']}
            rules:
              - {id: a, check: certification, any_of: ratings}
              - {id: b, not: {check: certification, none_of: ratings}}
        """)
        self.assertEqual(set(found), {("policy", "lists", "ratings", n) for n in (0, 4, 5)})

    def test_a_listed_resolution_the_app_does_not_store(self) -> None:
        found = said("""
            lists: {sizes: ['1080P', '1080p', '4k']}
            rules: [{id: a, all: [{check: resolution, none_of: sizes}]}]
        """)
        self.assertEqual(set(found), {("policy", "lists", "sizes", 0), ("policy", "lists", "sizes", 2)})
        self.assertIn("1080p", found["policy", "lists", "sizes", 0])

    def test_a_list_of_words_is_left_alone(self) -> None:
        self.assertEqual(said("""
            lists: {words: ['18', '1080P']}
            rules: [{id: a, check: keyword, matches_any: words}]
        """), {})

    def test_a_value_from_the_environment_is_never_printed(self) -> None:
        env = {"TOKEN": "QX:SUPERSECRET"}
        found = said("""
            lists: {ratings: ['x${TOKEN}'], sizes: ['${TOKEN}']}
            rules:
              - {id: a, check: certification, at_least: '${TOKEN}'}
              - {id: b, check: certification, any_of: ratings}
              - {id: c, check: resolution, any_of: sizes}
        """, env)
        self.assertEqual(len(found), 3)
        self.assertNotIn("SUPERSECRET", str(found))
        self.assertNotIn("QX", str(found))


class EmptyListTests(unittest.TestCase):
    CASES = {
        "{check: keyword, any_of: empty}": ("it never hits", False),
        "{not: {check: keyword, any_of: empty}}": ("`not` around it holds", True),
        "{all: [{check: keyword, any_of: empty}, {check: size_gb, at_least: 1}]}": ("`all` around it never holds", False),
        "{any: [{check: keyword, any_of: empty}, {check: size_gb, at_least: 1}]}": ("once its data is in, the `any` around it reads only its other conditions", True),
    }

    def test_the_warning_says_what_the_check_does(self) -> None:
        for body, (words, holds) in self.CASES.items():
            with self.subTest(body=body):
                found = said(f"lists: {{empty: []}}\nrules: [{{id: r, {body[1:]}]\n")
                [message] = found.values()
                self.assertIn(words, message)
                condition = Condition.model_validate(yaml().load(body))
                signals = {"keyword": ["a word"], "size_gb": 5}
                self.assertIs(check_condition(condition, signals, {"empty": []}, 0)[0], holds)

    def test_a_scope_says_the_same(self) -> None:
        found = said("""
            lists: {empty: []}
            scopes:
              - {id: a, when: {check: sender, any_of: empty}}
              - {id: b, when: {not: {check: sender, any_of: empty}}}
        """)
        self.assertIn("it never applies", found["policy", "scopes", 0, "when", "any_of"])
        self.assertIn("`not` around it holds", found["policy", "scopes", 1, "when", "not", "any_of"])


if __name__ == "__main__":
    unittest.main()
