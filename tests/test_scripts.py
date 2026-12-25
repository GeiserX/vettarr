"""Rule terms and titles in any script, compared the same way everywhere."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from vettarr import ingest
from vettarr.checker.content_rules import identity_problem, title_similarity
from vettarr.checker.gather import title_rule_hits, title_signals
from vettarr.checker.policy import APPROVE, REJECT, check_rule, evaluate, fold
from vettarr.checker.tmdb_client import MATCH_NO_YEAR, MATCH_WITH_YEAR, TMDBResult, _exact_title_hits, normalise
from vettarr.config.schema import Policy, Rule
from vettarr.models import MediaType
from vettarr.pipeline import titles_match


def check(value, lists=None, signal="keyword", **operator):
    rule = Rule.model_validate({"id": "r", "check": signal, **operator})
    return check_rule(rule, value, lists or {}, 0)[0]


class RuleTermTests(unittest.TestCase):
    def test_a_term_finds_its_own_value_in_any_script(self) -> None:
        for word in ("ужасы", "ホラー", "恐怖", "공포", "रहस्य", "สยองขวัญ", "τρόμος", "إثارة", "ø"):
            with self.subTest(word=word):
                self.assertIs(check([word], any_of=[word]), True)
                self.assertIs(check([word], matches_any=[word]), True)
                self.assertIs(check([word], none_of=[word]), False)

    def test_a_mixed_list_hits_only_what_it_lists(self) -> None:
        mixed = ["horror", "ужасы", "恐怖"]
        self.assertIs(check(["комедия"], any_of=mixed), False)
        self.assertIs(check(["喜劇"], any_of=mixed), False)
        self.assertIs(check(["комедия"], none_of=mixed), True)
        self.assertIs(check(["Ужасы"], none_of=mixed), False)

    def test_a_mark_that_makes_another_letter_counts(self) -> None:
        self.assertIs(check(["か"], any_of=["が"]), False)
        self.assertIs(check(["мои"], any_of=["мой"]), False)
        self.assertIs(check(["कि"], any_of=["की"]), False)
        self.assertIs(check(["か\u3099"], any_of=["が"]), True, "one letter however it is encoded")

    def test_case_accents_and_width_do_not_count(self) -> None:
        self.assertIs(check(["ДРАМА"], any_of=["драма"]), True)
        self.assertIs(check(["ΔΡΑΜΑ"], any_of=["δράμα"]), True)
        self.assertIs(check(["ΟΣ"], any_of=["οσ"]), True, "a last sigma is the same letter")
        self.assertIs(check(["οσ"], any_of=["ΟΣ"]), True)
        self.assertIs(check(["ＳＦ"], any_of=["sf"]), True)
        self.assertIs(check(["ﾎﾞｸｼﾝｸﾞ"], any_of=["ボクシング"]), True)
        self.assertEqual(fold("Música: C++ / Rock-'n'-Roll"), "musica: c++ rock- n -roll")

    def test_what_folds_to_nothing_is_dropped_on_both_sides(self) -> None:
        self.assertIs(check(["!!"], any_of=["drama", "★"]), False)
        self.assertIs(check(["comedy"], none_of=["drama", "★"]), True)
        self.assertIsNone(check(["!!"], none_of=["drama", "★"]), "nothing readable is no data")
        self.assertIs(check(["!!", "comedy"], none_of=["drama"]), True)
        self.assertIs(check(["!!"], any_of=["★"]), False)

    def test_punctuation_a_term_may_keep_is_not_a_term(self) -> None:
        for mark in ("---", "+", ". :"):
            with self.subTest(mark=mark):
                self.assertIs(check([mark], any_of=[mark]), False)
                self.assertIsNone(check([mark], none_of=["drama"]))
                self.assertIs(check({"partial": ["drama"]}, matches_any=[mark]), False)
        self.assertIs(check(["c++"], any_of=["c"]), False, "beside a letter it still counts")

    def test_a_sign_that_is_no_letter_is_not_read_as_one(self) -> None:
        self.assertIs(check(["映画\ufe0f"], any_of=["映画"]), True, "a variation selector only picks a glyph")
        self.assertIs(check(["hawai\u02bbi"], any_of=["hawai i"]), True)

    def test_a_word_is_matched_whole(self) -> None:
        self.assertIs(check(["東京物語"], matches_any=["東京"]), False)
        self.assertIs(check(["東京 物語"], matches_any=["東京"]), True)
        self.assertIs(check(["ужасный день"], matches_any=["ужас"]), False)
        self.assertIs(check(["की कहानी"], matches_any=["क"]), False, "a vowel sign belongs to its word")
        self.assertIs(check(["Søren"], matches_any=["ren"]), False)

    def test_a_latin_word_beside_another_script_still_hits(self) -> None:
        for value, word in (("SF映画", "sf"), ("1ª temporada", "1"), ("alien³", "alien"), ("映画SF", "映画"), ("映画3", "映画"),
                            ("映画\u0663", "映画")):
            with self.subTest(value=value):
                self.assertIs(check([value], matches_any=[word]), True)

    def test_the_advisory_flag_and_the_decision_agree(self) -> None:
        cfg = SimpleNamespace(integrations=SimpleNamespace(enabled=lambda name: True))
        item = SimpleNamespace(media_type="movie", created_at=None)
        for keywords, rejected in ((["ужасы"], True), (["комедия"], False)):
            for operator in ({"any_of": "bad"}, {"matches_any": "bad"}):
                with self.subTest(keywords=keywords, operator=operator):
                    policy = Policy.model_validate({
                        "auto_approve": "on", "lists": {"bad": ["horror", "ужасы"]},
                        "rules": [{"id": "r", "check": "keyword", "on_hit": "reject", **operator}],
                    })
                    record = TMDBResult(tmdb_id=1, keywords=keywords)
                    self.assertEqual(bool(title_rule_hits(policy, "movie", record, cfg)), rejected)
                    self.assertEqual(
                        evaluate(item, title_signals(record), policy).outcome, REJECT if rejected else APPROVE,
                    )


def record(title, original=None, year=2001, hits=1, mode=MATCH_WITH_YEAR):
    return TMDBResult(
        tmdb_id=1, title=title, original_title=original or title, year=year, match_mode=mode, exact_title_hits=hits,
    )


class TitleTests(unittest.TestCase):
    def test_a_title_is_itself_in_any_script(self) -> None:
        for title in ("架空の灯台", "Выдуманный маяк", "가상의 등대", "काल्पनिक दीप", "Φανταστικός Φάρος", "١٩٨٤", "१२३"):
            with self.subTest(title=title):
                self.assertEqual(title_similarity(title, title), 1.0)
                self.assertIsNone(identity_problem(record(title), title, 2001))
                self.assertIsNone(identity_problem(record("Invented Light", title), title, 2001))
                self.assertIsNone(identity_problem(record(title, mode=MATCH_NO_YEAR), title, None))

    def test_a_shared_latin_part_does_not_make_two_titles_one(self) -> None:
        for a, b in (
            ("Lumo 灯台", "Lumo 海岸"),
            ("The Invented Lighthouse Chronicles 灯台", "The Invented Lighthouse Chronicles 海岸"),
            ("Lumo Маяк", "Lumo Берег"),
        ):
            with self.subTest(a=a):
                self.assertIn("alike", identity_problem(record(b), a, 2001))

    def test_a_post_that_writes_both_names_is_that_title(self) -> None:
        for local, original in (("Lumo", "架空の灯台"), ("The Invented Lighthouse", "Выдуманный маяк"), ("Лумо", "灯台")):
            for post in (f"{local} ({original})", f"{original} / {local}", local, original):
                with self.subTest(post=post):
                    self.assertIsNone(identity_problem(record(local, original), post, 2001))
                    results = [{"title": local, "original_title": original}, {"title": local, "original_title": "海岸"}]
                    if post not in (local, original):
                        hits = _exact_title_hits(results, post, ("title", "original_title"))
                        self.assertEqual(hits, 1)
                        self.assertIsNone(identity_problem(record(local, original, hits=hits, mode=MATCH_NO_YEAR), post, None))

    def test_a_wrong_name_beside_the_right_one_is_not(self) -> None:
        for local in ("Lumo", "The Invented Lighthouse Chronicles"):
            with self.subTest(local=local):
                self.assertIn("alike", identity_problem(record(local, "海岸"), f"{local} 灯台", 2001))

    def test_a_wrong_name_is_seen_beside_a_long_title_of_a_third_script(self) -> None:
        found = record("Выдуманный маяк", "架空の灯台")
        self.assertIn("alike", identity_problem(found, "Выдуманный маяк (海岸)", 2001))
        self.assertIsNone(identity_problem(found, "Выдуманный маяк (架空の灯台)", 2001))
        self.assertIsNone(identity_problem(found, "Выдуманный маяк", 2001))
        self.assertIn("alike", identity_problem(record("Lumo", "カクウノ灯台"), "Lumo 海岸ノ灯", 2001))

    def test_a_translation_the_record_does_not_list_contradicts_nothing(self) -> None:
        name = "The Invented Lighthouse Chronicles of the Harbour"
        for title in (name, "Lumo"):
            for original in (title, "架空の灯台"):
                with self.subTest(title=title, original=original):
                    self.assertIsNone(identity_problem(record(title, original), f"{title} (Маяк)", 2001))
                    self.assertIn("alike", identity_problem(record(title, original), "Маяк", 2001))

    def test_a_wrong_latin_name_beside_a_long_right_one_is_seen(self) -> None:
        original = "架空の灯台と海岸の長い物語の続き"
        for post in (f"Bad {original}", f"{original} 2"):
            with self.subTest(post=post):
                self.assertIn("alike", identity_problem(record("Good", original), post, 2001))
        self.assertIsNone(identity_problem(record("Good 2", f"{original} 2"), f"{original} 2", 2001))
        self.assertIn("alike", identity_problem(record("灯台"), "Bad 灯台", 2001), "also when TMDB lists no Latin one")
        self.assertIsNone(identity_problem(record("Good", original), f"Good {original}", 2001))

    def test_two_latin_names_in_a_row_name_nothing(self) -> None:
        found = record("Invented Light", "Luz Inventada")
        self.assertIn("alike", identity_problem(found, "Invented Light Luz Inventada", 2001))

    def test_a_number_in_a_title_of_another_script_counts(self) -> None:
        self.assertNotEqual(normalise("架空の灯台Ⅱ"), normalise("架空の灯台"))
        self.assertIn("not exactly", identity_problem(record("架空の灯台", mode=MATCH_NO_YEAR), "架空の灯台Ⅱ", None))

    def test_the_year_and_the_uniqueness_still_guard(self) -> None:
        title = "架空の灯台"
        self.assertIn("is from 2001", identity_problem(record(title), title, 1990))
        self.assertIn("2 records", identity_problem(record(title, hits=2, mode=MATCH_NO_YEAR), title, None))

    def test_a_title_with_nothing_to_compare_is_never_the_same(self) -> None:
        self.assertEqual(title_similarity("★", "★"), 0.0)
        self.assertIsNotNone(identity_problem(record("★"), "★", 2001))

    def test_exact_hits_count_the_title_itself(self) -> None:
        results = [{"title": "Lumo 灯台"}, {"title": "Lumo 海岸"}, {"title": "x", "original_title": "Lumo 灯台"}]
        self.assertEqual(_exact_title_hits(results, "Lumo 灯台", ("title", "original_title")), 2)

    def test_duplicates_compare_the_whole_title(self) -> None:
        self.assertTrue(titles_match("架空の灯台物語", "架空の灯台物語", MediaType.MOVIE))
        self.assertFalse(titles_match("Lumora 架空の灯台", "Lumora 海岸の物語", MediaType.MOVIE))
        self.assertTrue(titles_match("灯台物語", "灯台物語", MediaType.MOVIE), "four signs are a whole title")
        self.assertFalse(titles_match("灯台物語", "海岸物語", MediaType.MOVIE))
        self.assertFalse(titles_match("Lumo", "Lumo", MediaType.MOVIE), "four Latin letters are too few")

    def test_a_name_in_a_second_script_does_not_hide_a_duplicate(self) -> None:
        both = "Lumora 架空の灯台"
        for name in ("Lumora", "架空の灯台"):
            with self.subTest(name=name):
                self.assertTrue(titles_match(name, both, MediaType.MOVIE))
                self.assertTrue(titles_match(both, name, MediaType.MOVIE))
        self.assertTrue(titles_match("Lumora", "Lumora काल्पनिक दीप", MediaType.MOVIE), "vowel signs go with their letters")
        self.assertFalse(titles_match("Dinora", both, MediaType.MOVIE))
        self.assertFalse(titles_match("Lumora", "架空の灯台", MediaType.MOVIE))
        self.assertFalse(titles_match("架空の灯台 2", "架空の灯台 Lumora", MediaType.MOVIE), "a number still counts")


class TypedTitleTests(unittest.TestCase):
    def resolve(self, text, *results):
        with mock.patch.object(ingest, "_tmdb_get", mock.AsyncMock(return_value={"results": list(results)})):
            return asyncio.run(ingest.resolve_title(text))

    @staticmethod
    def film(title, original, year="2001"):
        return {"media_type": "movie", "title": title, "original_title": original, "release_date": f"{year}-01-01"}

    def test_another_film_s_original_title_is_not_a_match(self) -> None:
        other = self.film("Invented Shore", "海岸の物語")
        self.assertIsNone(self.resolve("架空の灯台 2001", other))
        self.assertIsNone(self.resolve("★ 2001", self.film("Other", "!!")))
        found = self.resolve("架空の灯台 2001", other, self.film("Invented Light", "架空の灯台"))
        self.assertEqual((found.title, found.year), ("Invented Light", 2001))

    def test_both_names_typed_together_are_that_film(self) -> None:
        film = self.film("Lumo", "架空の灯台")
        self.assertIsNotNone(self.resolve("Lumo (架空の灯台) 2001", film))
        self.assertIsNone(self.resolve("Lumo (海岸の物語) 2001", film))

    def test_the_year_still_guards(self) -> None:
        self.assertIsNone(self.resolve("架空の灯台 1990", self.film("Invented Light", "架空の灯台")))

    def test_the_spellings_a_typed_title_may_use_still_match(self) -> None:
        for typed, title in (("Die Strasse", "Die Straße"), ("Edición No 5", "Edicion Nº 5"), ("ＬＵＭＯ", "Lumo"),
                             ("ß", "ß")):
            with self.subTest(typed=typed):
                self.assertIsNotNone(self.resolve(typed, self.film(title, title)))


if __name__ == "__main__":
    unittest.main()
