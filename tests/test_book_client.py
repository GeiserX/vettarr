"""Book subject lookup: matching, classification, pacing and failures."""

import asyncio
import json
import logging
import os
import threading
import time
import unittest
import urllib.error
import urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

logging.disable(logging.CRITICAL)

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

from vettarr.checker import book_client, gather
from vettarr.checker.book_client import (
    DEFAULT_FORMAT_TAGS,
    BookQuery,
    BookRecord,
    best_match,
    build_query,
    check_book_sync,
    normalise,
    similarity,
)
from vettarr.config.schema import Config, ReleaseWords, warnings


class _FakeResponse:
    def __init__(self, body: str):
        self._body = body.encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _openlibrary(docs):
    return json.dumps({"docs": docs})


def _google(items):
    return json.dumps({"items": items})


class QueryTests(unittest.TestCase):
    def test_title_and_author_are_split_on_the_dash(self) -> None:
        """"Title - Author" is the order the group writes, every time."""
        q = build_query("El camino de los reyes - Nombre Ejemplo")
        self.assertEqual(q.title, "El camino de los reyes")
        self.assertEqual(q.author, "Nombre Ejemplo")
        self.assertEqual(q.raw, "El camino de los reyes - Nombre Ejemplo")

    def test_a_bare_title_has_no_author(self) -> None:
        q = build_query("El nombre del viento")
        self.assertIsNone(q.author)
        self.assertEqual(q.title, "El nombre del viento")

    def test_a_hyphenated_word_is_not_a_separator(self) -> None:
        q = build_query("Spider-Man")
        self.assertIsNone(q.author)

    def test_the_last_separator_is_the_one_that_splits(self) -> None:
        """A title can carry a dash of its own; the author never does."""
        q = build_query("Un titulo - con su propio guion - Nombre Ejemplo")
        self.assertEqual(q.title, "Un titulo - con su propio guion")
        self.assertEqual(q.author, "Nombre Ejemplo")


class FormatTagTests(unittest.TestCase):
    """A group may tag audiobooks "Title (MP3-Narrated) - Author". Left in
    the title, the tag gives Open Library zero records. Which words make such
    a tag is `release_words.format_tags`; the group's own word is config."""

    TAGS = (*DEFAULT_FORMAT_TAGS, "narrated", "full cast")

    def test_the_audiobook_shape_is_cleaned(self) -> None:
        raw = "Los habitos atomicos (MP3-Narrated) - Nombre Ejemplo"
        q = build_query(raw, self.TAGS)
        self.assertEqual(q.title, "Los habitos atomicos")
        self.assertEqual(q.author, "Nombre Ejemplo")
        self.assertEqual(q.raw, raw)

    def test_every_format_tag_is_stripped(self) -> None:
        for tag in (
            "(MP3-Narrated)", "(MP3)", "(Full Cast)", "(M4B)", "(EPUB)",
            "(PDF)", "(MOBI)", "(AZW3)", "(CBR)", "(CBZ)", "(epub)",
            "(EPUB, PDF)", "(MP3 - Full Cast)", "[EPUB]", "[PDF/EPUB]",
            "( mp3 )", "(Epub y Pdf)", "(EPUB Y PDF)", "(MP3 AND PDF)", "(full  cast)",
        ):
            with self.subTest(tag=tag):
                q = build_query(f"Un titulo cualquiera {tag} - Nombre Ejemplo", self.TAGS)
                self.assertEqual(q.title, "Un titulo cualquiera")
                self.assertEqual(q.author, "Nombre Ejemplo")

    def test_a_word_the_config_does_not_list_is_part_of_the_title(self) -> None:
        q = build_query("Un titulo cualquiera (MP3-Narrated) - Nombre Ejemplo")
        self.assertEqual(q.title, "Un titulo cualquiera (MP3-Narrated)")
        self.assertEqual(build_query("Un titulo (MP3) - Nombre Ejemplo", []).title, "Un titulo (MP3)")

    def test_the_default_words_are_the_schema_default(self) -> None:
        self.assertEqual(list(DEFAULT_FORMAT_TAGS), ReleaseWords().format_tags)

    def test_a_tag_anywhere_is_stripped(self) -> None:
        for raw in (
            "(EPUB) Un titulo cualquiera - Nombre Ejemplo",
            "Un titulo cualquiera - Nombre Ejemplo (PDF)",
            "Un titulo (MP3) cualquiera - Nombre Ejemplo",
        ):
            with self.subTest(raw=raw):
                q = build_query(raw)
                self.assertEqual(q.title, "Un titulo cualquiera")
                self.assertEqual(q.author, "Nombre Ejemplo")

    def test_a_bare_title_with_a_tag_is_cleaned(self) -> None:
        q = build_query("El nombre del viento (EPUB)")
        self.assertEqual(q.title, "El nombre del viento")
        self.assertIsNone(q.author)

    def test_a_parenthetical_that_is_part_of_the_title_stays(self) -> None:
        for title in (
            "Sobrevivi (1871)",
            "El principito (Edicion ilustrada)",
            "Manual de PDF (guia practica)",
            "Cuentos (MP3 de regalo)",
            "Historia [Tomo II]",
        ):
            with self.subTest(title=title):
                q = build_query(f"{title} - Nombre Ejemplo")
                self.assertEqual(q.title, title)
                self.assertEqual(q.author, "Nombre Ejemplo")

    def test_the_cleaned_title_is_what_gets_searched(self) -> None:
        body = _openlibrary([])
        with (
            mock.patch.object(book_client, "_sleep", lambda _s: None),
            mock.patch.object(
                book_client.urllib.request, "urlopen",
                side_effect=[_FakeResponse(body), _FakeResponse(_google([]))],
            ) as opener,
        ):
            check_book_sync("Los habitos atomicos (MP3-Narrated) - Nombre Ejemplo", None, ("mp3", "narrated"))
        url = opener.call_args_list[0].args[0].full_url
        self.assertIn("title=Los+habitos+atomicos&", url)
        self.assertNotIn("MP3", url)


class GoogleBooksKeyTests(unittest.TestCase):
    """Keyless Google Books shares one exhausted daily quota. A key fixes that,
    and must never reach a log line."""

    KEY = "test-key-9f3a1c"

    def setUp(self) -> None:
        patches = [
            mock.patch.object(book_client, "_sleep", lambda _s: None),
            mock.patch.dict(book_client._last_request_at, {}, clear=True),
            mock.patch.dict(book_client._cooling_until, {}, clear=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _google_url(self, api_key):
        with mock.patch.object(
            book_client.urllib.request, "urlopen",
            side_effect=[_FakeResponse(_openlibrary([])), _FakeResponse(_google([]))],
        ) as opener:
            check_book_sync("Cocina de mercado - Nombre Ejemplo", api_key)
        return opener.call_args_list[1].args[0].full_url

    def test_the_key_is_sent_when_configured(self) -> None:
        url = self._google_url(self.KEY)
        self.assertIn("googleapis.com", url)
        self.assertIn(f"key={self.KEY}", url)

    def test_no_key_is_sent_when_not_configured(self) -> None:
        for api_key in (None, ""):
            with self.subTest(api_key=api_key):
                self.assertNotIn("key=", self._google_url(api_key))

    def test_open_library_never_gets_the_key(self) -> None:
        with mock.patch.object(
            book_client.urllib.request, "urlopen",
            side_effect=[_FakeResponse(_openlibrary([])), _FakeResponse(_google([]))],
        ) as opener:
            check_book_sync("Cocina de mercado - Nombre Ejemplo", self.KEY)
        self.assertNotIn("key=", opener.call_args_list[0].args[0].full_url)

    def test_a_failed_request_never_logs_the_key(self) -> None:
        query = BookQuery(raw="X", title="X")

        def http_error(req, **_kwargs):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

        def odd_error(req, **_kwargs):
            raise RuntimeError(f"unexpected failure fetching {req.full_url}")

        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        for failure, expected in ((http_error, "http 429"), (odd_error, "network error")):
            with self.subTest(failure=failure.__name__):
                book_client._cooling_until.clear()
                with (
                    mock.patch.object(
                        book_client.urllib.request, "urlopen", side_effect=failure
                    ),
                    self.assertLogs(book_client.log, level="DEBUG") as logs,
                ):
                    records, error = book_client.search_google_books(query, self.KEY)
                self.assertEqual((records, error), ([], expected))
                self.assertTrue(logs.records)
                # Formatted in full, traceback included: output alone omits it.
                formatter = logging.Formatter()
                for record in logs.records:
                    line = formatter.format(record)
                    self.assertNotIn(self.KEY, line)
                    self.assertNotIn("key=", line)


class NormaliseTests(unittest.TestCase):
    def test_accents_and_case_are_removed(self) -> None:
        self.assertEqual(normalise("El Nombre del Viento"), "el nombre del viento")
        self.assertEqual(normalise("Crónica"), "cronica")

    def test_a_subtitle_is_cut(self) -> None:
        self.assertEqual(
            normalise("El camino de los reyes: Archivo de las tormentas 1"),
            "el camino de los reyes",
        )

    def test_a_parenthetical_is_cut(self) -> None:
        self.assertEqual(normalise("Dune (Dune Chronicles #1)"), "dune")


class SimilarityTests(unittest.TestCase):
    def test_identical_titles_score_one(self) -> None:
        self.assertEqual(similarity("Dune", "dune"), 1.0)

    def test_a_missing_article_still_matches(self) -> None:
        self.assertGreaterEqual(
            similarity("El nombre del viento", "Nombre del viento"),
            book_client.MATCH_THRESHOLD,
        )

    def test_a_different_book_is_far_below_the_line(self) -> None:
        self.assertLess(
            similarity("El nombre del viento", "El temor de un hombre sabio"),
            book_client.MATCH_THRESHOLD,
        )

    def test_an_empty_side_scores_zero(self) -> None:
        self.assertEqual(similarity("", "Dune"), 0.0)


class NoWordListTests(unittest.TestCase):
    def test_no_subject_table_lives_in_the_client(self) -> None:
        """Which subjects matter is the operator's policy (book.subject
        rules), never the catalogue client's."""
        word_sets = [
            name for name, value in vars(book_client).items()
            if not name.startswith("__")
            and isinstance(value, (frozenset, dict)) and len(value) > 10
            and all(isinstance(v, str) for v in value)
        ]
        self.assertEqual(word_sets, [])
        self.assertFalse(hasattr(book_client, "classify_subjects"))


class MatchTests(unittest.TestCase):
    def test_the_closest_record_above_the_line_wins(self) -> None:
        records = [
            BookRecord(title="El temor de un hombre sabio", authors=["Nombre Ejemplo"]),
            BookRecord(title="El nombre del viento", authors=["Nombre Ejemplo"]),
        ]
        match = best_match(records, build_query("El nombre del viento - Nombre Ejemplo"))
        self.assertEqual(match.title, "El nombre del viento")

    def test_the_title_half_is_what_is_compared(self) -> None:
        """The post is "Title - Author"; the catalogue record is just the title."""
        records = [BookRecord(title="El camino de los reyes", authors=["Nombre Ejemplo"])]
        match = best_match(records, build_query("El camino de los reyes - Nombre Ejemplo"))
        self.assertIsNotNone(match)

    def test_nothing_above_the_line_means_no_match(self) -> None:
        records = [BookRecord(title="Una historia completamente distinta",
                              authors=["Nombre Ejemplo"])]
        self.assertIsNone(
            best_match(records, build_query("El nombre del viento - Nombre Ejemplo"))
        )

    def test_a_different_author_disqualifies_a_matching_title(self) -> None:
        records = [BookRecord(title="Dune", authors=["Otro Ejemplo"])]
        self.assertIsNone(
            best_match(records, BookQuery(raw="x", title="Dune", author="Nombre Ejemplo"))
        )

    def test_the_same_author_keeps_the_record(self) -> None:
        records = [BookRecord(title="Dune", authors=["Frank Herbert"])]
        self.assertIsNotNone(
            best_match(records, BookQuery(raw="x", title="Dune", author="Frank Herbert"))
        )

    def test_a_surname_agrees_with_the_full_name(self) -> None:
        records = [BookRecord(title="Dune", authors=["Frank Herbert"])]
        self.assertIsNotNone(
            best_match(records, BookQuery(raw="x", title="Dune", author="Herbert"))
        )

    def test_a_record_without_an_author_cannot_be_confirmed(self) -> None:
        """A book has no parental guide behind it, so the author is the only
        second opinion there is. No author, no automatic decision."""
        records = [BookRecord(title="Dune", authors=[])]
        self.assertIsNone(
            best_match(records, BookQuery(raw="x", title="Dune", author="Nombre Ejemplo"))
        )

    def test_a_post_without_an_author_cannot_be_confirmed(self) -> None:
        records = [BookRecord(title="Dune", authors=["Nombre Ejemplo"])]
        self.assertIsNone(best_match(records, BookQuery(raw="Dune", title="Dune")))


class AuthorTests(unittest.TestCase):
    def test_a_name_of_short_words_agrees_only_when_it_is_the_whole_name(self) -> None:
        for asked, listed, same in (
            ("Bo Li", "Bo Li", True), ("Bó Li", "BO LI", True), ("Ana Paz", "Ana Paz", True), ("Li Bo An", "Li Bo An", True),
            ("Li", "Li", False), ("Li", "Bo Li", False), ("Bo Li", "Li", False), ("Bo Li", "Bo Li An", False),
            ("Bo Li", "Bai Li", False), ("Bo Li", "B. Li", False), ("J. K.", "J. K.", False),
        ):
            with self.subTest(asked=asked, listed=listed):
                records = [BookRecord(title="Dune", authors=["Marcus Vance", listed])]
                match = best_match(records, BookQuery(raw="x", title="Dune", author=asked))
                self.assertEqual(match is not None, same)

    def test_who_is_the_same_author(self) -> None:
        for asked, listed, same in (
            ("Vance", "Marcus Vance", True), ("J. Vance", "Jane Vance", True), ("J. K. Vance", "Jane Vance", True),
            ("Vance, Jane", "Jane Vance", True), ("Ána López", "Ana Lopez", True), ("Ana Lopez", "Ana M. Lopez", True),
            ("Ana Lopez", "Eva Lopez", False), ("J. K. Vance", "R. L. Vance", False),
            ("J. K. Vance", "Jane R. Vance", False), ("Marcus Vance", "Jane Vance", False),
        ):
            for one, other in ((asked, listed), (listed, asked)):
                with self.subTest(asked=one, listed=other):
                    match = best_match([BookRecord("Saga", [other])], BookQuery("x", "Saga", one))
                    self.assertEqual(match is not None, same)


AUTHOR = "Nombre Ejemplo"


def _listed(entry, subjects=("A",)):
    """A record by the invented author: "Title", or ("Title", "Subtitle")."""
    title, *subtitle = entry if isinstance(entry, tuple) else (entry,)
    return BookRecord(title, [AUTHOR], list(subjects), **({"subtitle": subtitle[0]} if subtitle else {}))


def _pick(asked, *listed):
    """The position of the listed record that matches, or None."""
    records = [entry if isinstance(entry, BookRecord) else _listed(entry) for entry in listed]
    match = best_match(records, build_query(f"{asked} - {AUTHOR}"))
    return next((n for n, record in enumerate(records) if record is match), None)


class NumberRuleTests(unittest.TestCase):
    """A volume is told from another only by its number, so both full titles
    state the same numbers or it is no match."""

    LONG = "Una historia bastante larga"

    def test_other_numbers_are_no_match(self) -> None:
        for asked, listed in (
            ("Crónica: Part One", "Crónica: Part Two"),
            ("Crónica: Part 1", "Crónica: Part II"),
            ("Crónica: Part 11", "Crónica: Part Twelve"),
            ("Crónica (Vol. 2)", "Crónica (Volume Three)"),
            ("Crónica: Primera parte", "Crónica: Segunda parte"),
            ("Crónica: 1ª parte", "Crónica: Parte 2"),
            ("Crónica: Undécimo libro", "Crónica: Duodécimo libro"),
            ("Crónica (Tomo II)", "Crónica (Tomo III)"),
            ("Crónica (Saga #1)", "Crónica (Saga #2)"),
            ("Crónica: Volume 1, Part 2", "Crónica: Volume 2, Part 1"),
            ("Crónica: Volume XL", "Crónica: Volume XC"),
            ("Crónica: Volume V", "Crónica: Volume X"),
            ("Crónica I: Las noches", "Crónica V: Las noches"),
            (f"{self.LONG} 1", f"{self.LONG} 2"),
            (f"{self.LONG} I", f"{self.LONG} V"),
            (f"{self.LONG} once", f"{self.LONG} doce"),
            ("Crónica: Volume Thirteen", "Crónica: Volume Fourteen"),
            ("Crónica: Part A", "Crónica: Part B"),
            (f"{self.LONG} 1871", f"{self.LONG} 1872"),
            ("Cuentos de siete noches muy largas", "Cuentos de nueve noches muy largas"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))
                self.assertIsNone(_pick(listed, asked))
                title, colon, subtitle = listed.partition(": ")
                if colon:
                    self.assertIsNone(_pick(asked, (title, subtitle)))

    def test_a_number_on_one_side_only_is_no_match(self) -> None:
        for asked, listed in (
            ("Crónica", "Crónica: Part Two"),
            ("Crónica", ("Crónica", "Part Two")),
            ("Crónica", "Crónica (Tomo II)"),
            ("Vigía Uno", "Vigía Uno: Part 2"),
            ("Crónica: Volume 1", "Crónica: Volume 1 of 3"),
            (self.LONG, f"{self.LONG} 2"),
            (self.LONG, f"{self.LONG} V"),
            (self.LONG, f"{self.LONG} 5000"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))
                if isinstance(listed, str):
                    self.assertIsNone(_pick(listed, asked))

    def test_one_number_written_two_ways_is_the_same(self) -> None:
        for asked, listed in (
            ("Crónica: Part One", "Crónica: Part 1"),
            ("Crónica (Tomo II)", "Crónica: Volumen 2"),
            ("Crónica (Vol. 2)", ("Crónica", "Volume Two")),
            ("Crónica: Segunda parte", "Crónica: Parte dos"),
            ("Crónica: 2nd part", "Crónica: Part 02"),
            ("Crónica: Volume XL", "Crónica: Volume 40"),
            ("Crónica: Vol. V", "Crónica: Volume 5"),
            ("Crónica: Twelfth book", "Crónica: Libro duodécimo"),
            (f"{self.LONG} 2", f"{self.LONG} II"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertEqual(_pick(asked, listed), 0)
                if isinstance(listed, str):
                    self.assertEqual(_pick(listed, asked), 0)

    def test_a_year_counts_only_when_both_sides_state_one(self) -> None:
        self.assertEqual(_pick(self.LONG, f"{self.LONG} (1871)"), 0)
        self.assertEqual(_pick(f"{self.LONG} (1871)", self.LONG), 0)
        self.assertEqual(_pick(f"{self.LONG} 2 (1871)", f"{self.LONG} 2"), 0)
        self.assertIsNone(_pick(f"{self.LONG} 2 (1871)", f"{self.LONG} 3"))
        self.assertIsNone(_pick(f"{self.LONG} (1871)", f"{self.LONG} (1872)"))

    def test_a_single_roman_letter_is_a_number_only_after_a_marker_or_at_an_end(self) -> None:
        self.assertEqual(_pick("La historia de I y de X bien contada", "Historia de I y de X bien contada"), 0)
        self.assertEqual(_pick("Lo que I dijo de la ciudad larga", "Lo que dijo de la ciudad larga"), 0)
        self.assertIsNone(_pick("Lo que dijo de la ciudad larga I", "Lo que dijo de la ciudad larga"))

    def test_an_exact_title_matches_whatever_its_numbers(self) -> None:
        for title in ("Crónica 7: Part Two (1871)", "Doce", "II", "1873", "A Book in Time", "Libro ilustrado"):
            with self.subTest(title=title):
                self.assertEqual(_pick(title, "Otra cosa", title.upper()), 1)

    def test_punctuation_ends_a_marker(self) -> None:
        for title in ("The Red Book", "El gran libro", "Vigía, Part One"):
            with self.subTest(title=title):
                self.assertEqual(_pick(title, f"{title}: A Novel"), 0)
                self.assertEqual(_pick(title, (title, "A Novel")), 0)
        self.assertEqual(_pick("Crónica Vol. V Las noches", "Crónica Vol. 5 Las noches"), 0)

    def test_an_ordinary_word_is_not_a_roman_numeral(self) -> None:
        for subtitle in ("Mi vida con los lobos", "Lo que vi en el mar", "Historia di Roma", "A mix of tales",
                         "The dc years", "MI VIDA EN EL MAR"):
            with self.subTest(subtitle=subtitle):
                self.assertEqual(_pick("Crónica", ("Crónica", subtitle)), 0)
        self.assertEqual(_pick("CRÓNICA", "CRÓNICA: LO QUE VI EN EL MAR"), 0, "capitals of the whole title say nothing")

    def test_a_roman_numeral_is_still_a_number(self) -> None:
        for asked, listed in (
            ("Crónica II", "Crónica"), ("Crónica II", "Crónica III"), ("crónica ii", "crónica"),
            ("Crónica II: Las noches", "Crónica III: Las noches"), ("Crónica", "Crónica: Las noches II"),
            (f"{self.LONG} II de la costa", f"{self.LONG} de la costa"),
            (f"{self.LONG} II de la costa", f"{self.LONG} III de la costa"),
            # Nothing says these are numerals, but they still tell two titles apart.
            (f"{self.LONG} II de la costa".upper(), f"{self.LONG} III de la costa".upper()),
            (f"{self.LONG} ii de la costa", f"{self.LONG} de la costa"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))
                self.assertIsNone(_pick(listed, asked))
        self.assertEqual(_pick("Crónica II las noches largas", "Crónica 2 las noches largas"), 0)

    def test_no_text_raises(self) -> None:
        odd = (
            "A Book in Time", "Libro ilustrado", "Crónica: Volume XL", "Part", "Vol.", "#", "()", "(", "]:[",
            " / ", "= / =", "IIII", "Tomo ²", "Ⅻ", "٣", "½", "\u0301", "Летопись II", "青町 2", "\x00", "🎲 4",
            "9" * 5000,
        )
        for asked in odd:
            for listed in odd:
                with self.subTest(asked=asked[:20], listed=listed[:20]):
                    _pick(asked, listed)
                    _pick(f"Crónica {asked}", f"Crónica {listed}")


class BracketTests(unittest.TestCase):
    def test_a_bracket_only_one_side_has_is_another_book(self) -> None:
        for bracket in ("(Study Guide)", "(Graphic Novel)", "[Parody]", "(Summary)", "(Resumen", "(Учебник)"):
            with self.subTest(bracket=bracket):
                self.assertIsNone(_pick(f"Crónica {bracket}", "Crónica"))
                self.assertIsNone(_pick("Crónica", f"Crónica {bracket}"))
                self.assertIsNone(_pick("Crónica", ("Crónica " + bracket, "Las noches")))

    def test_the_same_words_in_a_subtitle_are_the_same_book(self) -> None:
        self.assertEqual(_pick("Crónica (Study Guide)", ("Crónica", "A Study Guide")), 0)
        self.assertEqual(_pick("Crónica (Saga 2)", "Crónica [Saga #2]"), 0)

    def test_an_edition_bracket_does_not_hide_a_listed_book(self) -> None:
        for bracket in ("(Spanish Edition)", "(2nd Edition)", "[Unabridged]"):
            with self.subTest(bracket=bracket):
                self.assertEqual(_pick(f"Crónica {bracket}", "Crónica"), 0)
        self.assertEqual(_pick("Crónica (Spanish Edition)", "Crónica", "Crónica (Spanish Edition)"), 1)
        self.assertIsNone(_pick("Crónica (2nd Edition)", "Crónica 2"))
        self.assertIsNone(_pick("Crónica (Spanish Edition) (Study Guide)", "Crónica"))

    def test_an_edition_bracket_on_the_listed_side_is_ignored_too(self) -> None:
        for bracket in ("(Spanish Edition)", "(2nd Edition)", "(Unabridged)"):
            with self.subTest(bracket=bracket):
                self.assertEqual(_pick("Crónica", f"Crónica {bracket}"), 0)
                self.assertEqual(_pick("Crónica (Spanish Edition)", "Crónica: Las noches", f"Crónica {bracket}"), 1)
                self.assertIsNone(_pick("Crónica", f"Crónica {bracket} (Study Guide)"))
        self.assertIsNone(_pick("Crónica (2nd Edition)", "Crónica (3rd Edition)"))
        self.assertEqual(_pick("Crónica (2nd Edition)", "Crónica (Second Edition, Revised)"), 0)
        self.assertIsNone(_pick("Crónica 2", "Crónica (2nd Edition)"))
        self.assertIsNone(_pick("(2nd Edition)", "(Unabridged)"))

    def test_a_bracket_ends_where_it_closes(self) -> None:
        self.assertEqual(_pick("Crónica", "Crónica (1871): A Novel"), 0)
        self.assertEqual(_pick("Crónica [Saga 1]: A Novel", "Crónica (Saga 1)"), 0)
        self.assertIsNone(_pick("Crónica", "Crónica (1871) Otra vez en la casa"))
        self.assertIsNone(_pick("Crónica", "Crónica (1871: A Novel"), "an unclosed one runs to the end")

    def test_any_expression_of_the_operator_is_quick(self) -> None:
        for word in ("/.*/", "/.*x/", "/.+ .+z/", r"/\w+/"):
            for text in ("Crónica (" + "a b, " * 2000, "Crónica (" + "a b, " * 19 + "c)", "(a b c) " * 1200,
                         "Crónica (" + "a b, " * 2000 + ")"):
                with self.subTest(word=word, text=text[:20]):
                    step = lambda: build_query(text, ["mp3", word], ["mp3", word]).bare
                    self.assertLess(LongTitleTests._seconds(step), 0.1)
        self.assertEqual(build_query("Crónica (Study Guide)", ["/.*/"]).title, "Crónica")
        self.assertEqual(build_query("Crónica (azw3, full cast)", ["azw", "azw3", "full", "full cast"]).title, "Crónica")


class OtherScriptTests(unittest.TestCase):
    """The fold keeps Latin letters only, so what it drops is compared apart."""

    def test_an_exact_title_matches_in_any_script(self) -> None:
        self.assertEqual(_pick("Летопись", "Другая книга", "ЛЕТОПИСЬ"), 1)
        self.assertEqual(_pick("青町日記 2", "青町日記 1", "青町日記 2"), 1)

    def test_letters_the_fold_drops_still_tell_two_books_apart(self) -> None:
        for asked, listed in (
            ("Книга 2", "Роман 2"), ("Летопись", "Книга"), ("青町日記 上", "青町日記 下"),
            ("Crónica 青", "Crónica 町"), ("か", "が"), ("कि", "की"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))


class ChoiceTests(unittest.TestCase):
    """Exact title, then a joined title, then similarity without a rival."""

    def test_the_exact_title_wins_wherever_it_is_listed(self) -> None:
        self.assertEqual(_pick("Crónica: Los años", "Crónica: Las noches", "CRONICA: los anos"), 1)
        self.assertEqual(_pick("Crónica: Los años", ("Crónica", "Las noches"), ("Crónica", "Los años")), 1)
        self.assertEqual(_pick("Crónica", ("Crónica", "Las noches"), "Crónica"), 1)
        self.assertEqual(_pick("Crónica", "Crónica / Otro relato", "Crónica"), 1)

    def test_an_exact_record_with_subjects_beats_one_without(self) -> None:
        self.assertEqual(_pick("Crónica", _listed("Crónica", ()), "Crónica"), 1)
        self.assertEqual(_pick("Crónica", _listed("Crónica", ()), _listed("Crónica", ())), 0)
        self.assertEqual(_pick("Crónica", _listed("Crónica", ()), "Crónica (2nd Edition)"), 0)

    def test_a_single_other_title_matches_and_two_do_not(self) -> None:
        self.assertEqual(_pick("Crónica", "Crónica: Las noches"), 0)
        self.assertEqual(_pick("Crónica", _listed("Crónica: Las noches", ()), ("Crónica", "Las Noches")), 1)
        self.assertEqual(_pick("Crónica", "Crónica: Las noches", "Crónica: Part Two"), 0)
        self.assertIsNone(_pick("Crónica", "Crónica: Las noches", "Crónica: Los días"))
        self.assertIsNone(_pick("Crónica", ("Crónica", "Las noches"), ("Crónica", "Los días")))

    def test_two_nearly_identical_titles_are_a_doubt(self) -> None:
        fire = "Cuentos largos para leer junto al fuego en {}primavera".format
        self.assertEqual(_pick(fire(""), fire("la ")), 0)
        self.assertIsNone(_pick(fire(""), fire("la "), fire("su ")))
        self.assertEqual(_pick(fire(""), fire("la "), fire("")), 1)

    def test_an_exact_record_without_subjects_never_takes_another_record_s(self) -> None:
        """One with a subtitle can be a study guide, whose subjects would clear the book."""
        bare = _listed("Crónica", ())
        for other in (("Crónica", "A Study Guide"), "Crónica: Las noches", ("Crónica", "Part Two")):
            with self.subTest(other=other):
                self.assertEqual(_pick("Crónica", bare, other), 0)
                self.assertEqual(_pick("Crónica", other, bare), 1)


class JoinedTitleTests(unittest.TestCase):
    def test_a_title_in_two_languages_matches_either(self) -> None:
        for asked in ("La casa", "The House", "La casa = The house"):
            with self.subTest(asked=asked):
                self.assertEqual(_pick(asked, "La casa  =  The house"), 0)
        self.assertEqual(_pick("La casa 2", "La casa 2 = The house 2"), 0)
        self.assertIsNone(best_match([_listed("La casa = The house")], build_query("La casa - Distinta Persona")))

    def test_each_side_of_a_translation_keeps_its_own_numbers(self) -> None:
        asked = "Crónica Vol. 1 Parte 2"
        self.assertEqual(_pick(asked, f"{asked} = Chronicle Vol. 1 Part 2"), 0)
        self.assertEqual(_pick(asked, f"{asked} = Chronicle"), 0)
        self.assertIsNone(_pick(asked, f"{asked} = Chronicle Vol. 2 Part 1"))

    def test_the_same_words_as_two_works_are_not_one_with_a_subtitle(self) -> None:
        self.assertIsNone(_pick("La casa: Otro libro", "La casa / Otro libro"))
        self.assertIsNone(_pick("La casa / Otro libro", ("La casa", "Otro libro")))
        self.assertEqual(_pick("La casa: Otro libro", "La casa / Otro libro", ("La casa", "Otro libro")), 1)

    def test_two_books_in_one_volume_are_neither_of_them(self) -> None:
        long = "Una historia bastante larga que no acaba nunca"
        for asked, listed in (
            ("La casa", "La casa / Otro libro"), ("Otro libro", "La casa / Otro libro"),
            ("La casa", "La casa / Study Guide"), (long, f"{long} / Sal"), (long, f"{long}/Sal"),
            ("La casa", ("La casa / Otro", "Las noches")),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))
        self.assertEqual(_pick("La casa / Otro libro", "La casa / Otro libro"), 0)

    def test_what_is_not_a_whole_title_is_not_a_part(self) -> None:
        for asked, listed in (
            ("Casa", "La casa = The house"), ("Odio", "Relatos: amor = Odio"), ("Odio", "Relatos (amor = Odio)"),
            ("Relatos", "Relatos=Tales"), ("Relatos", "Relatos = Part Two"), ("Relatos", "Relatos = Study Guide"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))


class SubtitleTests(unittest.TestCase):
    def test_two_subtitles_must_agree(self) -> None:
        for asked, listed in (
            ("Saga: The Red Dawn", "Saga: The Black Night"),
            ("Saga: A Tale of the North", "Saga: A Tale of the South"),
            ("Saga: The Red Dawn", "Saga: The Mix"),
            ("Saga: The Red Dawn", "Saga: 1871"),
            ("Saga 1: El alba roja", "Saga 1: La noche negra"),
            ("Saga: Part One: The Red Dawn", "Saga: Part One: The Black Night"),
            ("Saga (Dawn)", "Saga: Black Dawn"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertIsNone(_pick(asked, listed))
                self.assertIsNone(_pick(listed, asked))
                self.assertIsNone(_pick(asked, tuple(listed.split(": ", 1))))

    def test_the_same_subtitle_written_another_way_agrees(self) -> None:
        for asked, listed in (
            ("La vieja crónica: The Red Dawn", ("Vieja crónica", "Red dawn")),
            ("La vieja crónica: Amor y mar", "Vieja crónica: Amor & mar"),
            ("Saga: The Red Dawn", ("Saga: The Red Dawn", "A Novel")),
            ("Crónica 1: The Red Dawn", "Crónica: Book One: The Red Dawn"),
        ):
            with self.subTest(asked=asked, listed=listed):
                self.assertEqual(_pick(asked, listed), 0)


class CompanionTests(unittest.TestCase):
    LONG = "Una historia bastante larga que no acaba nunca"

    def test_a_companion_word_on_one_side_is_another_work(self) -> None:
        for word in ReleaseWords().companion_words:
            for listed in (f"{self.LONG}: A {word}", (self.LONG, word.upper()), f"{self.LONG} [{word}]",
                           f"{self.LONG} {word}", f"{self.LONG}: {word.replace(' ', '-')} for all"):
                with self.subTest(listed=listed):
                    self.assertIsNone(_pick(self.LONG, listed))
                    if isinstance(listed, str):
                        self.assertIsNone(_pick(listed, self.LONG))
        self.assertIsNone(_pick("Crónica", ("Crónica", "Analisis de la obra")), "an accent does not count")

    def test_a_word_both_titles_have_blocks_nothing(self) -> None:
        for title in ("The Collection", "La colección", "The Companion", "El resumen", "Trivia"):
            with self.subTest(title=title):
                self.assertEqual(_pick(title, title), 0)
                self.assertEqual(_pick(title, f"{title}: A Novel"), 0)

    def test_only_a_whole_word_counts(self) -> None:
        for listed in ("Crónica: Unabridged Tales", "Crónica: The Companions", "Crónica: Mangal"):
            with self.subTest(listed=listed):
                self.assertEqual(_pick("Crónica", listed), 0)

    def test_a_guide_does_not_hide_the_book_beside_it(self) -> None:
        self.assertEqual(_pick("Crónica", "Crónica: A Study Guide", "Crónica: A Novel"), 1)

    def test_the_words_are_the_operators(self) -> None:
        def pick(words, listed):
            return best_match([_listed(listed)], build_query(f"Crónica - {AUTHOR}", companion_words=words))
        self.assertIsNotNone(pick([], "Crónica: A Study Guide"))
        self.assertIsNotNone(pick(["relectura"], "Crónica: A Study Guide"))
        self.assertIsNone(pick(["Relectúra"], "Crónica: relectura"))
        self.assertIsNone(pick(["/gu[ií]as?/"], "Crónica: Guías"))
        self.assertIsNone(pick(["/guías?/"], "Crónica: Guías"))


class LongTitleTests(unittest.TestCase):
    def test_a_very_long_title_matches_only_exactly(self) -> None:
        title = "Crónica " + "larga " * 60
        self.assertEqual(_pick(title, title.upper()), 0)
        self.assertIsNone(_pick(title, title + "s"))

    def test_a_title_of_twenty_thousand_characters_is_quick(self) -> None:
        shapes = ["a / ", "a = ", "(", ")", ": ", "( ", "/ ", " ", "ab", "zyxwvutsrq", "mp3 ", "(mp3 ", "9", "é", "語",
                  "i ", "one ", "vol. ", "- ", "\u0301", "(revised ", "revised and ", "2nd ", "x\t"]
        for shape in shapes:
            text = ("Crónica " + shape * 20_000)[:20_000]
            for asked, title, subtitle in (
                (text, text[:-1] + "z", ""), (text[::-1], text, ""), (f"Crónica: {text}", "Crónica", text[::-1]),
                (f"Crónica ({text}", text, text),
            ):
                record = BookRecord(title=title, subtitle=subtitle, authors=[AUTHOR])
                with self.subTest(shape=shape):
                    steps = (lambda: build_query(asked),
                             lambda: best_match([record] * 5, BookQuery(asked, asked, AUTHOR)))
                    for step in steps:
                        # About 40 ms on a laptop and 110 on a slow runner. The mildest quadratic step seen took 380.
                        self.assertLess(self._seconds(step), 0.25)

    @staticmethod
    def _seconds(step) -> float:
        """This process's own time, the best of three, so a busy machine does not fail it."""
        times = []
        for _ in range(3):
            start = time.process_time()
            step()
            times.append(time.process_time() - start)
            if times[-1] < 0.05:
                break
        return min(times)


class _LookupCase(unittest.TestCase):
    def setUp(self) -> None:
        self.slept: list[float] = []
        for patch in (
            mock.patch.object(book_client, "_clock", lambda: 1000.0),
            mock.patch.object(book_client, "_sleep", self.slept.append),
            mock.patch.dict(book_client._last_request_at, {}, clear=True),
            mock.patch.dict(book_client._cooling_until, {}, clear=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _check(self, asked, *answers, key=None, **words):
        """Looks the title up; an answer is a body, or the HTTP code of a refusal."""
        effects = [urllib.error.HTTPError("u", a, "No", {}, None) if isinstance(a, int)
                   else a if isinstance(a, Exception) else _FakeResponse(a) for a in answers]
        book_client._cooling_until.clear()  # each lookup here stands alone
        with mock.patch.object(book_client.urllib.request, "urlopen", side_effect=effects) as opener:
            verdict = check_book_sync(f"{asked} - {AUTHOR}", key, **words)
        self.urls = [call.args[0].full_url for call in opener.call_args_list]
        self.assertEqual(len(self.urls), len(answers))
        return verdict

    @staticmethod
    def _doc(title, *subjects, **more):
        return _openlibrary([{"title": title, "author_name": [AUTHOR], "subject": list(subjects), **more}])


class EditionSearchTests(_LookupCase):
    NONE = _openlibrary([])

    def test_no_record_means_one_more_search_without_the_edition(self) -> None:
        for asked in ("Crónica (Spanish Edition)", "Crónica (2nd Edition)", "Crónica [Second Edition, Revised]",
                      "Crónica (Revised Edition)", "Crónica (Revised and Updated Edition)", "(Unabridged) Crónica"):
            with self.subTest(asked=asked):
                book_client._last_request_at.clear()
                self.slept.clear()
                verdict = self._check(asked, self.NONE, self._doc("Crónica", "A", "B", "C", subtitle="Las noches"))
                self.assertEqual(verdict.subjects, ["A", "B", "C"])
                self.assertIn("title=Cr%C3%B3nica&", self.urls[1])
                self.assertEqual(self.slept, [book_client._MIN_INTERVAL], "the second search is paced too")

    def test_any_other_bracket_is_never_dropped(self) -> None:
        for bracket in ("(Study Guide)", "(Graphic Novel)", "(Parody)", "(Summary)", "(Tomo II)", "(1871)",
                        "(Spanish)", "(Spanish Edition Study Guide)", "(Edición española)"):
            with self.subTest(bracket=bracket):
                self._check(f"Crónica {bracket}", self.NONE, _google([]))
                self.assertIn("googleapis.com", self.urls[1])

    def test_a_guide_does_not_take_the_book_google_books_lists(self) -> None:
        body = _google([{"volumeInfo": {"title": "Crónica", "authors": [AUTHOR], "categories": ["A", "B", "C"]}}])
        self.assertFalse(self._check("Crónica (Study Guide)", self.NONE, body).matched)
        self.assertTrue(self._check("Crónica (Spanish Edition)", self.NONE, self.NONE, body).matched)

    def test_the_words_are_the_operators(self) -> None:
        words = {"edition_tags": ("edición española", "/tapa (?:dura|blanda)/")}
        for bracket in ("(Edición  española)", "[tapa dura]", "(Edición española, Tapa blanda)"):
            with self.subTest(bracket=bracket):
                verdict = self._check(f"Crónica {bracket}", self.NONE, self._doc("Crónica", "A"), **words)
                self.assertEqual(verdict.subjects, ["A"])
        self._check("Crónica (Spanish Edition)", self.NONE, _google([]), **words)
        self._check("Crónica (Spanish Edition)", self.NONE, _google([]), edition_tags=())
        guide = self._doc("Crónica", "A", subtitle="A Study Guide")
        self.assertFalse(self._check("Crónica", guide, _google([])).matched)
        self.assertTrue(self._check("Crónica", guide, companion_words=()).matched)

    def test_a_record_an_error_or_an_empty_title_means_no_second_search(self) -> None:
        self._check("Crónica (Spanish Edition)", self._doc("Otro"), _google([]))
        self._check("Crónica (Spanish Edition)", 500, _google([]))
        self._check("(Spanish Edition)", self.NONE, _google([]))
        self._check("Crónica", self.NONE, _google([]))

    def test_the_second_search_keeps_the_number_rule(self) -> None:
        for asked, listed, matched in (
            ("Crónica (Spanish Edition)", "Crónica: Tomo II", False),
            ("Vigía Dos (Spanish Edition)", "Vigía Dos", True),
            ("Vigía Dos (Spanish Edition)", "Vigía Tres", False),
            ("Crónica (2nd Edition)", "Crónica (3rd Edition)", False),
        ):
            with self.subTest(asked=asked, listed=listed):
                answers = [self.NONE, self._doc(listed, "A")] + ([] if matched else [_google([])])
                self.assertEqual(self._check(asked, *answers).matched, matched)

    def test_a_403_stops_the_lookup_at_either_search(self) -> None:
        for before in ([], [self.NONE]):
            with self.subTest(before=len(before)):
                verdict = self._check("Crónica (Spanish Edition)", *before, 403)
                self.assertEqual(verdict.error, "http 403 from Open Library")

    def test_a_throttle_at_either_search_goes_to_google_books(self) -> None:
        body = _google([{"volumeInfo": {"title": "Crónica", "authors": [AUTHOR], "categories": ["A", "B", "C"]}}])
        for before in ([], [self.NONE]):
            with self.subTest(before=len(before)):
                verdict = self._check("Crónica (Spanish Edition)", *before, 429, body)
                self.assertEqual((verdict.source, verdict.subjects), ("googlebooks", ["A", "B", "C"]))


class SecondOpinionTests(_LookupCase):
    @staticmethod
    def _volume(title, *subjects, **more):
        return _google([{"volumeInfo": {"title": title, "authors": [AUTHOR], "categories": list(subjects), **more}}])

    def test_a_held_record_takes_subjects_only_from_its_own_title(self) -> None:
        for asked, listed, google, subjects in (
            ("Crónica", "Crónica", "Crónica: Las noches", []),
            ("Crónica", "Crónica", "Crónica", ["A"]),
            ("Crónica", "Crónica: Las noches", "Crónica", ["A"]),
            ("Crónica", "Crónica: Las noches", "Crónica: Las noches", ["A"]),
            ("Crónica", "Crónica: Las noches", "Crónica: Los días", []),
            ("Crónica (2nd Edition)", "Crónica", "Crónica (Second Edition)", ["A"]),
        ):
            with self.subTest(asked=asked, listed=listed, google=google):
                verdict = self._check(asked, self._doc(listed), self._volume(google, "A"))
                self.assertTrue(verdict.matched)
                self.assertEqual(verdict.subjects, subjects)

    def test_another_edition_answers_for_the_work_only(self) -> None:
        facts = {"language": ["eng"], "publisher": ["Example House"], "number_of_pages_median": 300}
        for asked, listed, same in (
            ("Crónica (Spanish Edition)", "Crónica (English Edition)", False),
            ("Crónica (Spanish Edition, 2nd Edition)", "Crónica (English Edition, 2nd Edition)", False),
            ("Crónica (2nd Edition)", "Crónica [Second Edition]", True),
            ("Crónica (Spanish Edition)", "Crónica", True),
            ("Crónica", "Crónica (English Edition)", True),
        ):
            with self.subTest(asked=asked, listed=listed):
                verdict = self._check(asked, self._doc(listed, "A", **facts))
                self.assertEqual(verdict.subjects, ["A"])
                self.assertEqual((verdict.languages, verdict.publishers, verdict.pages),
                                 (["eng"], ["Example House"], 300) if same else ([], [], None))

    def test_google_books_that_is_off_is_never_asked(self) -> None:
        self.assertFalse(self._check("Crónica", _openlibrary([]), google_books=False).matched)
        self.assertTrue(self._check("Crónica", self._doc("Crónica"), google_books=False).matched)
        self.assertEqual(self._check("Crónica", 500, google_books=False).error, "http 500 from Open Library")


class CatalogueErrorTests(_LookupCase):
    KEY = "test-key-9f3a1c"

    def test_a_google_books_429_without_a_key_names_the_setting(self) -> None:
        verdict = self._check("Crónica", _openlibrary([]), 429)
        self.assertTrue(verdict.error.startswith("http 429 from Google Books"))
        self.assertIn("integrations.google_books.api_key", verdict.error)
        self.assertNotIn("api_key", self._check("Crónica", _openlibrary([]), 403).error)

    def test_a_google_books_failure_with_a_key_never_shows_it(self) -> None:
        for failure, reason in ((429, "http 429"), (403, "http 403"), (500, "http 500"),
                                (RuntimeError(f"key={self.KEY}"), "network error")):
            with self.subTest(reason=reason):
                verdict = self._check("Crónica", _openlibrary([]), failure, key=self.KEY)
                self.assertEqual(verdict.error, f"{reason} from Google Books")
                self.assertIn(self.KEY, self.urls[1])

    def test_an_open_library_failure_is_named(self) -> None:
        self.assertEqual(self._check("Crónica", 500, _google([])).error, "http 500 from Open Library")
        self.assertEqual(self._check("Crónica", 500, 403).error, "http 403 from Google Books")
        both = self._check("Crónica", 500, 429, key=self.KEY).error
        self.assertEqual(both, "http 500 from Open Library; http 429 from Google Books")


class SubtitleFieldTests(_LookupCase):
    def test_open_library_subtitles_are_asked_for_and_read(self) -> None:
        self.assertFalse(self._check("Crónica", self._doc("Crónica", "A", subtitle="Part Two"), _google([])).matched)
        self.assertIn("subtitle", self.urls[0])
        self.assertTrue(self._check("Crónica", self._doc("Crónica", "A", subtitle=None)).matched)

    def test_google_books_subtitles_are_read(self) -> None:
        def volume(subtitle, subject):
            return {"volumeInfo": {"title": "Crónica", "subtitle": subtitle, "authors": [AUTHOR],
                                   "categories": [subject]}}
        verdict = self._check("Crónica: Part Two", _openlibrary([]),
                              _google([volume("Part One", "X"), volume("Part Two", "A")]))
        self.assertEqual(verdict.subjects, ["A"])


class ConfigTests(unittest.TestCase):
    def test_google_books_without_a_key_is_warned_about(self) -> None:
        for block, warned in (({}, True), ({"api_key": ""}, True), ({"api_key": "k"}, False),
                              ({"enabled": False}, False), (None, False)):
            with self.subTest(block=block):
                integrations = {} if block is None else {"google_books": block}
                cfg = Config.model_validate({"integrations": integrations})
                self.assertEqual(("integrations", "google_books") in [loc for loc, _ in warnings(cfg)], warned)

    def test_edition_tags_are_optional_and_checked_like_the_other_words(self) -> None:
        old = Config.model_validate({"release_words": {"format_tags": ["mp3"]}}).release_words
        self.assertEqual(old.edition_tags, ReleaseWords().edition_tags)
        self.assertEqual(old.companion_words, ReleaseWords().companion_words)
        for key in ("edition_tags", "companion_words"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                Config.model_validate({"release_words": {key: ["/(a)/"]}})
            self.assertEqual(getattr(ReleaseWords.model_validate({key: []}), key), [])

    def test_the_default_words_are_the_schema_default(self) -> None:
        self.assertEqual(list(BookQuery("x", "x").edition_tags), ReleaseWords().edition_tags)
        self.assertEqual(list(BookQuery("x", "x").companion_words), ReleaseWords().companion_words)


class LookupTests(unittest.TestCase):
    def setUp(self) -> None:
        """Nobody waits two real seconds in a unit test."""
        patches = [
            mock.patch.object(book_client, "_sleep", lambda _s: None),
            mock.patch.dict(book_client._last_request_at, {}, clear=True),
            mock.patch.dict(book_client._cooling_until, {}, clear=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_open_library_subjects_are_used(self) -> None:
        body = _openlibrary([
            {"title": "El nombre del viento", "author_name": ["Patrick Rothfuss"],
             "subject": ["Science fiction", "Adventure"], "language": ["spa", "eng"],
             "publisher": ["Editorial Ejemplo"], "number_of_pages_median": 880},
        ])
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               return_value=_FakeResponse(body)) as urlopen:
            verdict = check_book_sync("El nombre del viento - Patrick Rothfuss")
        self.assertTrue(verdict.matched)
        self.assertEqual(verdict.source, "openlibrary")
        self.assertEqual(verdict.subjects, ["Science fiction", "Adventure"])
        self.assertEqual(verdict.languages, ["spa", "eng"])
        self.assertEqual(verdict.publishers, ["Editorial Ejemplo"])
        self.assertEqual(verdict.pages, 880)
        asked = urlopen.call_args[0][0].full_url
        self.assertIn("number_of_pages_median", asked)

    def test_google_books_is_the_second_opinion(self) -> None:
        bodies = [_openlibrary([]), _google([
            {"volumeInfo": {"title": "Cocina de mercado", "authors": ["Nombre Ejemplo"],
                            "categories": ["Cooking"]}},
        ])]
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(b) for b in bodies]):
            verdict = check_book_sync("Cocina de mercado - Nombre Ejemplo")
        self.assertTrue(verdict.matched)
        self.assertEqual(verdict.source, "googlebooks")
        self.assertEqual(verdict.subjects, ["Cooking"])

    def test_no_match_anywhere_is_reported_as_unmatched(self) -> None:
        bodies = [_openlibrary([{"title": "Algo distinto"}]), _google([])]
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(b) for b in bodies]):
            verdict = check_book_sync("El nombre del viento")
        self.assertFalse(verdict.matched)

    def test_a_record_with_subjects_beats_an_earlier_one_without(self) -> None:
        bodies = [
            _openlibrary([{"title": "Dune", "author_name": ["Nombre Ejemplo"]}]),
            _google([{"volumeInfo": {"title": "Dune", "authors": ["Nombre Ejemplo"], "categories": ["list-a-word"]}}]),
        ]
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(b) for b in bodies]):
            verdict = check_book_sync("Dune - Nombre Ejemplo")
        self.assertEqual((verdict.source, verdict.subjects), ("googlebooks", ["list-a-word"]))

    def test_a_match_with_no_subjects_is_reported_empty(self) -> None:
        bodies = [
            _openlibrary([{"title": "Dune", "author_name": ["Nombre Ejemplo"]}]),
            _google([]),
        ]
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(b) for b in bodies]):
            verdict = check_book_sync("Dune - Nombre Ejemplo")
        self.assertTrue(verdict.matched)
        self.assertEqual(verdict.subjects, [])

    def test_the_title_and_author_fields_are_searched_not_free_text(self) -> None:
        """Open Library runs Solr, and a leading hyphen in q means NOT, so the
        raw "Author - Title" string the group posts returns nothing at all."""
        body = _openlibrary([])
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(body),
                                            _FakeResponse(_google([]))]) as opener:
            check_book_sync("El nombre del viento - Patrick Rothfuss")
        url = opener.call_args_list[0].args[0].full_url
        self.assertIn("title=El+nombre+del+viento", url)
        self.assertIn("author=Patrick+Rothfuss", url)
        self.assertNotIn("q=", url)
        self.assertNotIn("-", url.split("?", 1)[1])

    def test_each_catalogue_is_asked_once(self) -> None:
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(_openlibrary([])),
                                            _FakeResponse(_google([]))]) as opener:
            check_book_sync("Patrick Rothfuss - El nombre del viento")
        self.assertEqual(opener.call_count, 2, "one Open Library call, one Google Books call")

    def test_an_open_library_match_survives_a_google_books_rate_limit(self) -> None:
        body = _openlibrary([{"title": "Dune", "author_name": ["Nombre Ejemplo"]}])
        error = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[_FakeResponse(body), error]):
            verdict = check_book_sync("Dune - Nombre Ejemplo")
        self.assertTrue(verdict.matched)
        self.assertIsNone(verdict.error)

    def test_a_403_stops_the_lookup_there(self) -> None:
        error = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=error) as opener:
            verdict = check_book_sync("Dune")
        self.assertEqual(verdict.error, "http 403 from Open Library")
        self.assertFalse(verdict.matched)
        self.assertEqual(opener.call_count, 1, "no second source after a 403")

    def test_a_429_from_both_stops_the_lookup_there(self) -> None:
        error = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=error) as opener:
            verdict = check_book_sync("Dune")
        self.assertIn("Open Library and Google Books are both limiting requests (http 429)", verdict.error)
        self.assertFalse(verdict.matched)
        self.assertEqual(opener.call_count, 2, "each catalogue once, and no wait for a long cooldown")

    def test_a_404_still_tries_google_books(self) -> None:
        error = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        body = _google([{"volumeInfo": {"title": "Dune", "authors": ["Nombre Ejemplo"],
                                        "categories": ["Fiction"]}}])
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=[error, _FakeResponse(body)]) as opener:
            verdict = check_book_sync("Dune - Nombre Ejemplo")
        self.assertEqual(opener.call_count, 2)
        self.assertTrue(verdict.matched)

    def test_a_timeout_is_not_a_match(self) -> None:
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               side_effect=TimeoutError()):
            verdict = check_book_sync("Dune")
        self.assertFalse(verdict.matched)
        self.assertEqual(verdict.error, "timeout from Open Library")

    def test_a_non_json_answer_is_not_a_match(self) -> None:
        with mock.patch.object(book_client.urllib.request, "urlopen",
                               return_value=_FakeResponse("<html>nope</html>")):
            verdict = check_book_sync("Dune")
        self.assertFalse(verdict.matched)

    def test_an_empty_title_asks_for_nothing(self) -> None:
        with mock.patch.object(book_client.urllib.request, "urlopen") as opener:
            verdict = check_book_sync("   ")
        self.assertFalse(verdict.matched)
        opener.assert_not_called()

    def test_check_book_never_raises(self) -> None:
        with mock.patch.object(book_client, "check_book_sync", side_effect=RuntimeError("boom")):
            verdict = asyncio.run(book_client.check_book("Dune"))
        self.assertEqual(verdict.error, "network error")


class ThrottleTests(unittest.TestCase):
    """A 429 rests one catalogue, and the other is asked at once."""

    OL, GOOGLE = "openlibrary.org", "www.googleapis.com"
    BOOK = f"Crónica - {AUTHOR}"
    KEY = "test-key-9f3a1c"
    NONE = {OL: _openlibrary([]), GOOGLE: _google([])}

    def setUp(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []
        self.locked_sleeps = 0
        self.sent: list[tuple[str, float]] = []
        self.urls: list[str] = []
        self.answers: dict[str, list] = defaultdict(list)
        for patch in (
            mock.patch.object(book_client, "_clock", lambda: self.now),
            mock.patch.object(book_client, "_sleep", self._sleep),
            mock.patch.object(book_client.urllib.request, "urlopen", self._urlopen),
            mock.patch.dict(book_client._last_request_at, {}, clear=True),
            mock.patch.dict(book_client._cooling_until, {}, clear=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _sleep(self, seconds: float) -> None:
        if book_client._pace_lock.acquire(blocking=False):
            book_client._pace_lock.release()
        else:
            self.locked_sleeps += 1
        self.slept.append(seconds)
        self.now += seconds

    def _urlopen(self, req, **_kwargs):
        host = urllib.parse.urlsplit(req.full_url).hostname
        self.sent.append((host, self.now))
        self.urls.append(req.full_url)
        self.assertTrue(self.answers[host], f"an unexpected request to {host}")
        answer = self.answers[host].pop(0)
        if isinstance(answer, str):
            return _FakeResponse(answer)
        code, retry_after = answer
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        raise urllib.error.HTTPError(req.full_url, code, "No", headers, None)

    @staticmethod
    def _google_book(*subjects):
        return _google([{"volumeInfo": {"title": "Crónica", "authors": [AUTHOR], "categories": list(subjects)}}])

    @staticmethod
    def _open_book(*subjects):
        return _openlibrary([{"title": "Crónica", "author_name": [AUTHOR], "subject": list(subjects)}])

    def _hosts(self):
        return [host for host, _ in self.sent]

    def _assert_unread(self, verdict) -> None:
        """Every book signal is missing, which is what hands the book to a person."""
        self.assertFalse(verdict.matched)
        signals = gather.book_signals(verdict, looked_up=True)
        blank = gather.book_signals(None, looked_up=True)
        self.assertEqual({k: type(v) for k, v in signals.items()}, {k: type(v) for k, v in blank.items()})
        for word in ("https://", ".org", ".com", self.KEY, "Crónica"):
            self.assertNotIn(word, verdict.error)

    # -- the other catalogue answers --

    def test_the_other_catalogue_answers_at_once(self) -> None:
        self.answers[self.OL] = [(429, None)]
        self.answers[self.GOOGLE] = [self._google_book("A", "B", "C")]
        verdict = check_book_sync(self.BOOK, self.KEY)
        self.assertEqual((verdict.source, verdict.subjects, verdict.error), ("googlebooks", ["A", "B", "C"], None))
        self.assertEqual(self.sent, [(self.OL, 1000.0), (self.GOOGLE, 1000.0)])
        self.assertIn(f"key={self.KEY}", self.urls[1])

    def test_a_resting_catalogue_gets_no_request_until_it_is_over(self) -> None:
        self.answers[self.OL] = [(429, "45")]
        self.answers[self.GOOGLE] = [self._google_book("A", "B", "C")] * 3
        for self.now in (1000.0, 1010.0, 1044.0):
            self.assertEqual(check_book_sync(self.BOOK).source, "googlebooks")
        self.assertEqual(self._hosts(), [self.OL, self.GOOGLE, self.GOOGLE, self.GOOGLE])
        self.now = 1045.0
        self.answers[self.OL] = [self._open_book("A", "B", "C")]
        self.assertEqual(check_book_sync(self.BOOK).source, "openlibrary")

    def test_the_other_catalogue_keeps_the_title_and_author_rules(self) -> None:
        for title, author in (("Crónica: A Study Guide", AUTHOR), ("Crónica", "Otra Persona")):
            with self.subTest(title=title, author=author):
                book_client._cooling_until.clear()
                self.answers[self.OL] = [(429, None)]
                self.answers[self.GOOGLE] = [_google([
                    {"volumeInfo": {"title": title, "authors": [author], "categories": ["A", "B", "C"]}}])]
                verdict = check_book_sync(self.BOOK)
                self._assert_unread(verdict)
                self.assertIn("http 429 from Open Library, which is limiting requests", verdict.error)
                self.assertIn("Google Books", verdict.error)

    def test_an_earlier_match_is_kept_when_google_books_is_throttled(self) -> None:
        for retry_after in ("5", None):
            with self.subTest(retry_after=retry_after):
                book_client._cooling_until.clear()
                self.answers[self.OL] = [self._open_book()]
                self.answers[self.GOOGLE] = [(429, retry_after)]
                verdict = check_book_sync(self.BOOK)
                self.assertEqual((verdict.matched, verdict.source, verdict.error), (True, "openlibrary", None))
                self.assertLessEqual(max(self.slept, default=0), book_client._MIN_INTERVAL)

    def test_two_thin_lists_are_never_pooled(self) -> None:
        self.answers[self.OL] = [(429, "5"), self._open_book()]
        self.answers[self.GOOGLE] = [(429, "20")]
        self.assertEqual(check_book_sync(self.BOOK).subjects, [])
        self.now += 100
        self.answers[self.OL] = [(429, "5")]
        self.answers[self.GOOGLE] = [self._google_book("A")]
        self.assertEqual(check_book_sync(self.BOOK).subjects, ["A"])

    # -- a 403 stays final --

    def test_a_403_is_still_the_end(self) -> None:
        self.answers[self.OL] = [(403, "5")]
        self.assertEqual(check_book_sync(self.BOOK).error, "http 403 from Open Library")
        self.assertEqual((self._hosts(), book_client._cooling_until), ([self.OL], {}))

    def test_a_403_from_the_other_catalogue_means_no_wait(self) -> None:
        self.answers[self.OL] = [(429, "5")]
        self.answers[self.GOOGLE] = [(403, None)]
        verdict = check_book_sync(self.BOOK)
        self._assert_unread(verdict)
        self.assertEqual(verdict.error, "http 429 from Open Library; http 403 from Google Books")
        self.assertEqual((self.slept, self._hosts()), ([], [self.OL, self.GOOGLE]))

    # -- both are throttled --

    def test_a_short_cooldown_is_waited_out_once(self) -> None:
        for ours, theirs, again in (("10", "20", self.OL), ("20", "10", self.GOOGLE), ("30", "31", self.OL),
                                    ("10", "10", self.OL)):
            with self.subTest(ours=ours, theirs=theirs):
                for state in (book_client._cooling_until, book_client._last_request_at, self.sent, self.slept):
                    state.clear()
                start, wait = self.now, float(min(ours, theirs))
                full = {self.OL: self._open_book("A", "B", "C"), self.GOOGLE: self._google_book("A", "B", "C")}
                self.answers.update({self.OL: [(429, ours)], self.GOOGLE: [(429, theirs)]})
                self.answers[again].append(full[again])
                self.assertEqual(check_book_sync(self.BOOK).subjects, ["A", "B", "C"])
                self.assertEqual(self.sent, [(self.OL, start), (self.GOOGLE, start), (again, start + wait)])
                self.assertEqual(self.slept, [wait])

    def test_a_long_cooldown_is_not_waited_out(self) -> None:
        for retry_after in ("31", None, "86400"):
            with self.subTest(retry_after=retry_after):
                book_client._cooling_until.clear()
                self.now += 1000
                self.sent.clear()
                self.answers.update({self.OL: [(429, retry_after)], self.GOOGLE: [(429, retry_after)]})
                verdict = check_book_sync(self.BOOK, self.KEY)
                self._assert_unread(verdict)
                self.assertIn("Open Library and Google Books are both limiting requests", verdict.error)
                self.assertNotIn("api_key", verdict.error)
                self.assertEqual((self.slept, self._hosts()), ([], [self.OL, self.GOOGLE]))

    def test_the_second_attempt_is_the_last(self) -> None:
        self.answers[self.OL] = [(429, "5"), (429, "5")]
        self.answers[self.GOOGLE] = [(429, "20")]
        verdict = check_book_sync(self.BOOK)
        self._assert_unread(verdict)
        self.assertIn("both limiting requests", verdict.error)
        self.assertIn("integrations.google_books.api_key", verdict.error)
        self.assertEqual(self.slept, [5.0])

    def test_a_second_attempt_that_finds_nothing_is_still_unread(self) -> None:
        for again, other in ((self.OL, self.GOOGLE), (self.GOOGLE, self.OL)):
            with self.subTest(again=again):
                book_client._cooling_until.clear()
                self.now += 1000
                self.answers.update({again: [(429, "5"), self.NONE[again]], other: [(429, "20")]})
                verdict = check_book_sync(self.BOOK)
                self._assert_unread(verdict)
                self.assertIn("http 429", verdict.error)

    def test_the_wait_asks_again_only_for_the_title_that_was_refused(self) -> None:
        self.answers[self.OL] = [self.NONE[self.OL], (429, "5"), self._open_book("A", "B", "C")]
        self.answers[self.GOOGLE] = [(429, "20")]
        self.assertTrue(check_book_sync(f"Crónica (2nd Edition) - {AUTHOR}").matched)
        asked = [urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("title") for url in self.urls]
        self.assertEqual(asked, [["Crónica (2nd Edition)"], ["Crónica"], None, ["Crónica"]])

    def test_google_books_that_is_off_is_neither_asked_nor_named(self) -> None:
        for retry_after, slept in (("5", [5.0]), ("31", [])):
            with self.subTest(retry_after=retry_after):
                book_client._cooling_until.clear()
                self.now += 1000
                self.slept.clear()
                self.answers[self.OL] = [(429, retry_after), self._open_book("A")]
                verdict = check_book_sync(self.BOOK, google_books=False)
                self.assertEqual((verdict.matched, self.slept), (bool(slept), slept))
        self._assert_unread(verdict)
        self.assertEqual(verdict.error, "http 429 from Open Library, which is limiting requests")
        self.assertEqual(set(self._hosts()), {self.OL})

    # -- how long a catalogue rests --

    def _rest(self, *values) -> float:
        book_client._cooling_until.clear()
        for value in values:
            book_client._cool_down(self.OL, value)
        return book_client._cooldown_left(self.OL)

    def test_retry_after_is_read_as_seconds_or_a_date(self) -> None:
        for value, seconds in (("45", 45), (" 45 ", 45), ("0", 2), ("1", 2), ("86400", 86400),
                               ("86401", 86400), ("9" * 308, 86400), ("Fri, 31 Dec 9999 23:59:59 GMT", 86400),
                               (None, 60), ("", 60), ("soon", 60), ("-5", 60), ("nan", 60), ("inf", 60),
                               ("9" * 400, 60), ("9" * 5000, 60), ("²", 60), ("12:30", 60),
                               ("Mon, 01 Jan 99999999999999 00:00:00 GMT", 60)):
            with self.subTest(value=(value or "")[:40]):
                self.assertEqual(self._rest(value), seconds)
        at = datetime.now(timezone.utc) + timedelta(seconds=500)
        for value in (format_datetime(at, usegmt=True), format_datetime(at.astimezone(timezone(timedelta(hours=5))))):
            with self.subTest(value=value):
                self.assertAlmostEqual(self._rest(value), 500, delta=30)
        self.assertEqual(self._rest("Wed, 21 Oct 2015 07:28:00 GMT"), 2, "a date in the past")

    def test_a_cooldown_that_is_over_leaves_no_wait(self) -> None:
        book_client._cool_down(self.OL, "5")
        self.now += 9
        self.assertEqual(book_client._cooldown_left(self.OL), 0)

    def test_a_cooldown_is_never_shortened(self) -> None:
        self.assertEqual(self._rest("100", "5"), 100)
        self.assertEqual(self._rest("100", None), 100)
        self.assertEqual(self._rest("5", "100"), 100)

    # -- threads --

    def _start(self, step) -> threading.Thread:
        thread = threading.Thread(target=step, daemon=True)
        thread.start()
        return thread

    def test_a_thread_that_waits_for_one_host_does_not_hold_the_other(self) -> None:
        asleep, wake = threading.Event(), threading.Event()

        def sleep(_seconds):
            asleep.set()
            wake.wait(10)

        self.addCleanup(wake.set)
        book_client._last_request_at[self.OL] = self.now
        self.answers[self.GOOGLE] = [self._google_book("A")]
        self.answers[self.OL] = [self._open_book("A", "B", "C")]
        with mock.patch.object(book_client, "_sleep", sleep):
            waiting = self._start(lambda: check_book_sync(self.BOOK))
            self.assertTrue(asleep.wait(10))
            other = self._start(lambda: book_client.search_google_books(build_query(self.BOOK)))
            other.join(5)
            self.assertEqual((other.is_alive(), self._hosts()), (False, [self.GOOGLE]))
            wake.set()
            waiting.join(10)
        self.assertEqual(self._hosts(), [self.GOOGLE, self.OL])

    def test_a_lookup_in_the_queue_sees_the_throttle_of_the_one_before(self) -> None:
        """One request is on its way and a second waits its turn when the 429 comes."""
        flying, land, queued, wake = (threading.Event() for _ in range(4))
        self.addCleanup(land.set)
        self.addCleanup(wake.set)
        verdicts, plain_urlopen = [], self._urlopen

        def urlopen(req, **kwargs):
            if self.OL in req.full_url:
                flying.set()
                land.wait(10)
            return plain_urlopen(req, **kwargs)

        def sleep(seconds):
            if not queued.is_set():
                queued.set()
                wake.wait(10)
            self.now += seconds

        self.answers[self.OL] = [(429, "60")]
        self.answers[self.GOOGLE] = [self._google_book("A", "B", "C")] * 2
        with (mock.patch.object(book_client.urllib.request, "urlopen", urlopen),
              mock.patch.object(book_client, "_sleep", sleep)):
            first = self._start(lambda: verdicts.append(check_book_sync(self.BOOK)))
            self.assertTrue(flying.wait(10))
            second = self._start(lambda: verdicts.append(check_book_sync(self.BOOK)))
            self.assertTrue(queued.wait(10))
            land.set()
            first.join(10)
            wake.set()
            second.join(10)
        self.assertEqual([v.source for v in verdicts], ["googlebooks"] * 2)
        self.assertEqual(sorted(self._hosts()), [self.OL, self.GOOGLE, self.GOOGLE])

    def test_threads_on_one_host_stay_two_seconds_apart(self) -> None:
        tick, ready, sent = threading.Lock(), threading.Barrier(3), []
        first_sleep = threading.local()

        def sleep(seconds):
            wake = self.now + seconds
            if not getattr(first_sleep, "done", False):
                first_sleep.done = True
                ready.wait(10)  # three threads wake at the same moment
            with tick:
                self.now = max(self.now, wake)

        def ask():
            if book_client._pace(self.OL):
                sent.append(book_client._last_request_at[self.OL])

        self.assertTrue(book_client._pace(self.OL))
        with mock.patch.object(book_client, "_sleep", sleep):
            threads = [self._start(ask) for _ in range(3)]
            for thread in threads:
                thread.join(10)
        self.assertEqual(book_client._last_request_at[self.OL], 1006.0)
        self.assertEqual(len(sent), 3)

    def test_nothing_sleeps_with_the_lock_held(self) -> None:
        self.answers[self.OL] = [self.NONE[self.OL], (429, "5"), self.NONE[self.OL]]
        self.answers[self.GOOGLE] = [(429, "20")]
        check_book_sync(f"Crónica (2nd Edition) - {AUTHOR}")
        self.assertEqual((self.slept, self.locked_sleeps), ([2.0, 5.0], 0))


class PacingTests(unittest.TestCase):
    def test_two_hits_on_one_host_are_two_seconds_apart(self) -> None:
        slept: list[float] = []
        now = [1000.0]

        def fake_sleep(seconds: float) -> None:
            slept.append(seconds)
            now[0] += seconds

        with (
            mock.patch.object(book_client, "_clock", lambda: now[0]),
            mock.patch.object(book_client, "_sleep", fake_sleep),
            mock.patch.dict(book_client._last_request_at, {}, clear=True),
            mock.patch.dict(book_client._cooling_until, {}, clear=True),
        ):
            book_client._pace("openlibrary.org")
            book_client._pace("openlibrary.org")

        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], book_client._MIN_INTERVAL)

    def test_a_different_host_is_not_made_to_wait(self) -> None:
        slept: list[float] = []
        now = [1000.0]

        with (
            mock.patch.object(book_client, "_clock", lambda: now[0]),
            mock.patch.object(book_client, "_sleep", slept.append),
            mock.patch.dict(book_client._last_request_at, {}, clear=True),
            mock.patch.dict(book_client._cooling_until, {}, clear=True),
        ):
            book_client._pace("openlibrary.org")
            book_client._pace("www.googleapis.com")

        self.assertEqual(slept, [])


if __name__ == "__main__":
    unittest.main()
