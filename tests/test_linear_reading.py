"""Reading a post costs time in proportion to its length, and reads what it read before."""
from __future__ import annotations

import ast
import pathlib
import random
import re
import time
import unittest
from types import SimpleNamespace

from vettarr import ingest, pipeline
from vettarr.checker import gather
from vettarr.config.schema import FormatProfile
from vettarr.parser import formats, regex_parser
from vettarr.release_name import one_episode

_TESTS = pathlib.Path(__file__).parent
_DEMO = _TESTS.parent / "src" / "vettarr" / "demo.py"

CARD = formats.compile_format(FormatProfile.model_validate({
    "key": "card", "kind": "card", "header_markers": ["\U0001f4c1", "Category"],
    "ignore_line_prefixes": ["\U0001f4c1"],
    "category_words": {"movie": ["Movie"], "series": ["Series"]},
    "fields": {"title": ["Title"], "type": ["Type"], "year": ["Year"], "link": ["Link"]},
}))


def _release(text: str) -> dict:
    return gather.release_signals(SimpleNamespace(raw_text=text, title="Some Film"))


def _parse(text: str):
    return regex_parser.parse_message(text, (CARD,))


class GrowthTests(unittest.TestCase):
    """Four times the text may cost about four times the time; a quadratic pattern costs sixteen."""

    CASES = {
        "split_release_name, [": (ingest.split_release_name, lambda n: "[" * 10 * n),
        "split_release_name, a video's [": (ingest.split_release_name, lambda n: "a 1080p " + "[" * 10 * n),
        "split_release_name, years": (ingest.split_release_name, lambda n: "a " + "2019 " * n + "1080p"),
        "split_release_name, Season then spaces": (
            ingest.split_release_name, lambda n: "a " + "Season" + " " * 10 * n + "x 1080p"),
        "split_release_name, years then a shape": (
            ingest.split_release_name, lambda n: "a " + "2019 " * n + "04x03 1080p"),
        "split_release_name, (": (ingest.split_release_name, lambda n: "[a] b 1080p " + "( 1" * 10 * n),
        "one_episode, lines": (lambda t: one_episode("b", t), lambda n: "[a] b - 05 x 1080p\n" * n),
        "parse_message, questions": (_parse, lambda n: "a 1080p " + "?" * 10 * n + "x"),
        "parse_message, words then a question": (_parse, lambda n: "a? " * 5 * n + "1080p x"),
        "parse_message, 2x05 then spaces": (_parse, lambda n: "a 2x05" + " " * 10 * n + "x"),
        "split_release_name, underscores": (ingest.split_release_name, lambda n: "a 1080p " + "_" * 10 * n + "x"),
        "split_release_name, days": (ingest.split_release_name, lambda n: "a " + "2024 03 15 " * n + "1080p"),
        "split_release_name, tags in capitals": (ingest.split_release_name, lambda n: "a " + "PROPER " * n + "1080p"),
        "split_release_name, Second then spaces": (
            ingest.split_release_name, lambda n: "a " + "Second" + " " * 10 * n + "x 1080p"),
        "split_release_name, dashes": (ingest.split_release_name, lambda n: "[a] b" + " -" * 10 * n + " x 1080p"),
        "parse_message, short lines": (_parse, lambda n: "a\n" * n + "1080p"),
        "normalize_title, (": (pipeline.normalize_title, lambda n: "(" * 10 * n),
        "normalize_title, [": (pipeline.normalize_title, lambda n: "[" * 10 * n),
        "normalize_title, spaces": (pipeline.normalize_title, lambda n: "a" + " " * n + "b"),
        "size_gb, digits": (gather.size_gb, lambda n: "1" * n),
        "size_gb, digits then spaces": (gather.size_gb, lambda n: "1" * n + " " * n + "x"),
        "release_signals, digits": (_release, lambda n: "1" * n),
        "parse_message, [": (_parse, lambda n: "[" * n),
        "parse_message, digits": (_parse, lambda n: "1" * n),
        "parse_message, dashes": (_parse, lambda n: "a" + "-" * n + "x"),
        "parse_message, a title of (": (_parse, lambda n: "Title: a" + "(" * n + "x"),
        "parse_message, marker emoji": (_parse, lambda n: "\U0001f4c1" * n),
        "parse_message, a marker then spaces": (_parse, lambda n: "Category" + " " * n + "x"),
        "parse_message, a type label then spaces": (_parse, lambda n: "Type" + " " * n + "x"),
        "parse_message, a marker then empty lines": (_parse, lambda n: "Category" + "\n " * n + "x"),
        "_DASH_END, spaces": (lambda t: regex_parser._DASH_END.sub("", t), lambda n: "a" + " " * n + "b"),
        "parse_message, type line spaces and digits": (
            _parse, lambda n: "Type: Movie - 1080p - x" + " " * n + "-" + "1" * n),
        "parse_message, type line spaces": (_parse, lambda n: "Type: Movie - 1080p -" + " " * n + "x" * n),
        "parse_message, type line with no source": (
            _parse, lambda n: "Type: Movie - 1080p -" + " " * n + "-" + "x" * n),
    }

    def test_the_cost_grows_with_the_length(self) -> None:
        def cost(read, text: str) -> float:
            best = float("inf")
            for _ in range(3):
                start = time.process_time()
                read(text)
                best = min(best, time.process_time() - start)
                if best > 0.5:
                    break
            return best

        for what, (read, text) in self.CASES.items():
            with self.subTest(what=what):
                short, long = cost(read, text(1500)), cost(read, text(6000))
                self.assertLess(long, 8 * short + 0.02, f"{short:.4f}s, then {long:.4f}s for 4 times the text")


def _written() -> list[str]:
    """Every string in the tests and in the demo data, and each line of it."""
    found: set[str] = set()
    for path in [*sorted(_TESTS.glob("*.py")), _DEMO]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
                found.add(node.value)
                found.update(node.value.split("\n"))
    return sorted(found)


def _made_up(pieces: list[str], count: int = 4000) -> list[str]:
    rng = random.Random(7)
    return ["".join(rng.choices(pieces, k=rng.randint(1, 12))) for _ in range(count)]


class SameResultTests(unittest.TestCase):
    """Each pattern that changed, against the one it replaced."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.written = _written()

    def compare(self, old, new, pieces: list[str], lines_only: bool = False) -> None:
        for text in [*self.written, *_made_up(pieces)]:
            if lines_only and "\n" in text:
                continue
            if old(text) != new(text):
                self.fail(f"{text!r}: was {old(text)!r}, is {new(text)!r}")

    @staticmethod
    def first(pattern: re.Pattern):
        return lambda text: (m.span(), m.groups()) if (m := pattern.search(text)) else None

    def test_brackets(self) -> None:
        drop = regex_parser.drop_bracketed
        for pair, pieces in (("[]", ["[", "]", "a", " ", "\n", "("]), ("()", ["(", ")", "a", " ", "\n", "["])):
            old = re.compile(rf"\{pair[0]}[^\{pair[1]}]*\{pair[1]}")
            self.compare(lambda t: old.sub(" ", t), lambda t: drop(t, pair, " "), pieces)
        lazy = re.compile(r"\[.*?\]")
        self.compare(lambda t: lazy.sub("", t), lambda t: drop(t, "[]", ""), ["[", "]", "a", " "], lines_only=True)

    def test_sizes_and_freeleech(self) -> None:
        size = ["1", "23", ".", ",", " ", "GB", "MiB", "TB", "x", "\n", "٣"]
        free = ["1", "00", "%", " ", "free", "Free", "leech", "-", "x"]
        for old, new, pieces in (
            (r"(\d+(?:[.,]\d+)?)\s*(TiB|TB|GiB|GB|MiB|MB)\b", gather._SIZE, size),
            (r"(\d+(?:[.,]\d+)?\s*(?:GiB|GB|MiB|MB|TiB|TB))", regex_parser._SIZE_RE, size),
            (r"(\d+)\s*%\s*free|\bfree-?leech\b", gather._FREELEECH, free),
            (r"(\d+)%\s*Free", regex_parser._FREELEECH_RE, free),
        ):
            with self.subTest(old=old):
                self.compare(self.first(re.compile(old, re.IGNORECASE)), self.first(new), pieces)

    def test_the_author_separator(self) -> None:
        old = re.compile(r"\s+[-–—]\s+")
        self.compare(
            lambda t: old.split(t, maxsplit=1), lambda t: pipeline._AUTHOR_SEP.split(t, maxsplit=1),
            ["a", " ", "\n", "-", "–", "—"],
        )

    def test_what_is_trimmed_off_a_title(self) -> None:
        pieces = ["a", " ", "(", "[", "-", "–", "\n", "("]
        for old, new in (
            (r"[\s(]+$", regex_parser._OPEN_PAREN_END),
            (r"\s*[-–]+\s*$", regex_parser._DASH_END),
            (r"\s*(?<![-–])[-–]+\s*$", regex_parser._DASH_END),
        ):
            with self.subTest(old=old):
                self.compare(lambda t: re.sub(old, "", t), lambda t: new.sub("", t), pieces)

    def test_the_type_line(self) -> None:
        source = CARD.type_line.pattern
        self.assertIn(formats._SOURCE_AND_SIZE, source)
        old = re.compile(
            source.replace(formats._SOURCE_AND_SIZE, rf"\s*(?P<source>.+?)\s*-\s*(?P<size>{formats._SIZE})"),
            re.IGNORECASE,
        )
        pieces = ["Type: Movie - 1080p -", " ", " ", "\n", "-", "WEB", "4", ".2", " GB", "-DL"]
        self.compare(self.first(old), self.first(CARD.type_line), pieces)

    def test_the_category_that_opens_a_line(self) -> None:
        """A marker that is only symbols is among the symbols a line may open with."""
        symbols = formats._SYMBOLS
        marker = "(?:\U0001f4c1|(?<!\\w)Category(?!\\w))"
        opener = rf"(?:(?:{marker}|(?:(?<!\w)Type(?!\w)))\s*:?{symbols})?"
        pieces = ["\U0001f4c1", "Category", "Type", ":", " ", "\n", "_", "Movie", "Series", "->", "-", "x"]
        for media_type, new in CARD.hints:
            word = media_type.value.capitalize()
            old = re.compile(rf"(?m:^{symbols}{opener}(?:(?<!\w){word}(?!\w))\s*{formats._ARROWS})", re.IGNORECASE)
            self.compare(lambda t: bool(old.search(t)), lambda t: bool(new.search(t)), pieces)

    def test_the_space_after_what_opens_a_line(self) -> None:
        """A category may be a pattern that takes the space before it: that space is still left to it."""
        spaced = formats.compile_format(FormatProfile.model_validate({
            "key": "card", "kind": "card", "header_markers": ["Category"], "fields": {"type": ["Type"]},
            "category_words": {"movie": ["/ Movie/", "/\\s+Film/"], "series": ["Series"]},
        }))
        new_opener = rf"(?:\s*\n)?{formats._SYMBOLS}"
        pieces = ["Category", "Type", ":", " ", "  ", "\t", "\n", "\r", "\u2003", "_", "Movie", "Film", "Series", "->", "x"]
        for media_type, new in [*CARD.hints, *spaced.hints]:
            self.assertIn(new_opener, new.pattern)
            old = re.compile(new.pattern.replace(new_opener, rf"\s*:?{formats._SYMBOLS}"), re.IGNORECASE)
            with self.subTest(media_type=media_type):
                self.compare(self.first(old), self.first(new), pieces)


if __name__ == "__main__":
    unittest.main()
