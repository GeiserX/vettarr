"""One release name, one answer: what intake and the parser read off a video's name.

Every name goes through both readers, and through the whole way in: a
torrent or a magnet through ``ingest``, then the pipeline's own reading of
the row that made. Film rules on a series, or a title cut in half, let a
title pass that a rule should have stopped.
"""

import asyncio
import pathlib
import tempfile
import unittest
from unittest import mock
from urllib.parse import quote

# First: it sets the environment the app's modules read.
from test_sources import HASH, INBOX_USER_CHAT, REVIEWER, Harness, tmdb_answers, torrent
from test_pipeline_auto_approve import full_guide, make_item, matched_tmdb, run_process, settings_stub

from vettarr import ingest
from vettarr.config.schema import FormatProfile
from vettarr.models import MediaType
from vettarr.parser.formats import compile_format
from vettarr.parser.regex_parser import has_release_structure, parse_message

SETTINGS = settings_stub()
TORRENTS = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(TORRENTS.cleanup)
M, S, U, E = MediaType.MOVIE, MediaType.SERIES, MediaType.UNKNOWN, MediaType.EBOOK

# Name -> (title, year, season, type). Each of these was read wrong by one reader or both.
FIXED = {
    # The last year is the year, not the first.
    "Blade.Runner.2049.2017.1080p.BluRay.x264-GRP": ("Blade Runner 2049", 2017, None, M),
    "Wonder.Woman.1984.2020.1080p.WEB-DL.x264-GRP": ("Wonder Woman 1984", 2020, None, M),
    "Death Race 2000 1975 720p BluRay x264-GRP": ("Death Race 2000", 1975, None, M),
    "Blade Runner 2049 (2017) [1080p] [BluRay]": ("Blade Runner 2049", 2017, None, M),
    # A year still to come is a word of the title.
    "Blade.Runner.2049.1080p.BluRay.x264-GRP": ("Blade Runner 2049", None, None, M),
    # A tag that is also a word is a word until the year has passed.
    "The.Pack.2015.1080p.WEB-DL.x264-GRP": ("The Pack", 2015, None, M),
    "The.Web.2013.1080p.WEB-DL.x264-GRP": ("The Web", 2013, None, M),
    "The.Proper.Man.2020.1080p.WEB-DL.x264-GRP": ("The Proper Man", 2020, None, M),
    "A.Complete.Unknown.2024.2160p.WEB-DL.x265-GRP": ("A Complete Unknown", 2024, None, M),
    "Some.Film.1999.REMASTERED.2019.1080p.BluRay.x264-GRP": ("Some Film", 1999, None, M),
    # A bare year between spaces.
    "Some Film 2024 1080p WEB-DL": ("Some Film", 2024, None, M),
    "The Invented Film - 1998 - 1080p BluRay x264-GRP": ("The Invented Film", 1998, None, M),
    "Some.Film.BluRay.2024.1080p.x264-GRP": ("Some Film", 2024, None, M),
    # A season, however it is written. These were films.
    "Some.Show.S2.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    "Some Show S2 1080p WEB-DL": ("Some Show", None, "S02", S),
    "Some.Show.S2E05.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    "Some.Show.2x05.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    "Some Show 2x05 1080p WEB-DL": ("Some Show", None, "S02", S),
    "Some.Show.Season.2.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    "Some Show (2019) Season 2 1080p WEB-DL": ("Some Show", 2019, "S02", S),
    "Some Show Temporada 2 1080p WEB-DL": ("Some Show", None, "S02", S),
    "Some Show Seasons 1-3 1080p BluRay x265": ("Some Show", None, "S01", S),
    "Some.Show.S01-S03.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S01", S),
    "Some Show (2019-2021) S01-S03 1080p WEB-DL": ("Some Show", 2019, "S01", S),
    "Some Show [Season 2] [1080p] [WEB-DL]": ("Some Show", None, "S02", S),
}
# Read right by both before, and still.
UNCHANGED = {
    "Some.Film.2024.1080p.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.2024.PROPER.MULTi.1080p.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.(2024).1080p.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.1080p.WEB-DL.x264-GRP": ("Some Film", None, None, M),
    "2001.A.Space.Odyssey.1968.1080p.BluRay.x264-GRP": ("2001 A Space Odyssey", 1968, None, M),
    "2001.A.Space.Odyssey.1080p.BluRay.x264-GRP": ("2001 A Space Odyssey", None, None, M),
    "1917.2019.1080p.BluRay.x264-GRP": ("1917", 2019, None, M),
    "2012.2009.1080p.BluRay.x264-GRP": ("2012", 2009, None, M),
    "2012.1080p.BluRay.x264-GRP": ("2012", None, None, M),
    "300.2006.1080p.BluRay.x264-GRP": ("300", 2006, None, M),
    "1984.1984.1080p.BluRay.x264-GRP": ("1984", 1984, None, M),
    "Fahrenheit.451.2018.1080p.WEB-DL.x264-GRP": ("Fahrenheit 451", 2018, None, M),
    "Vanilla.Sky.2001.1080p.BluRay.x264-GRP": ("Vanilla Sky", 2001, None, M),
    "Dual.2022.1080p.WEB-DL.x264-GRP": ("Dual", 2022, None, M),
    # Not a season: a title, a year, a picture's dimensions.
    "10x10.2018.1080p.WEB-DL.x264-GRP": ("10x10", 2018, None, M),
    "The.4x4.Story.2019.1080p.WEB-DL.x264-GRP": ("The 4x4 Story", 2019, None, M),
    "Open.Season.2006.1080p.BluRay.x264-GRP": ("Open Season", 2006, None, M),
    "Some.Film.2024.1080p.1920x1080.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.2024.720p.720x576.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Show.S02E05.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    "Some.Show.2019.S01.720p.HDTV.x264-GRP": ("Some Show", 2019, "S01", S),
    "24.S02.720p.HDTV.x264-GRP": ("24", None, "S02", S),
}
# What `split_release_name` answers where no tag says "video": books, and lines a person typed.
NOT_VIDEO = {
    "Some Film 2024": ("Some Film", 2024, None),
    "Some Show 2x05": ("Some Show 2x05", None, None),
    "Some Show Season 2": ("Some Show Season 2", None, None),
    "Some Show S02": ("Some Show", None, "S02"),
    "1917 (2019)": ("1917", 2019, None),
    "Example Author - 1984.epub": ("Example Author", 1984, None),
    "Example Author - An Invented Book (2019) [EPUB]": ("Example Author - An Invented Book", 2019, None),
    "Example Author - The Complete Pack 2019.pdf": ("Example Author - The", None, None),
    "Some Magazine Season 2 2019.pdf": ("Some Magazine Season 2", 2019, None),
    "Learning.4K.Video.2x05.2019.PDF": ("Learning", None, None),
}
OPEN_SEASON = "Open.Season.2.2008.1080p.BluRay.x264-GRP"


def by_intake(name: str, files: list[str] | None = None, tmdb: dict | None = None):
    patch, _calls = tmdb_answers(tmdb or {})
    with patch:
        got = asyncio.run(ingest.resolve_name(name, files))
    return got.title, got.year, got.season, got.media_type


def by_parser(text: str, formats=()):
    item = parse_message(text, formats)
    return item.title, item.year, item.season, item.media_type


def arrive(message: dict, tmdb: dict | None = None):
    """The item a message ends as: through ``ingest``, then the pipeline."""
    patch, _calls = tmdb_answers(tmdb or {})
    with Harness() as h, patch, mock.patch.object(ingest, "TORRENTS_DIR", pathlib.Path(TORRENTS.name)):
        h.run("inbox", ingest.Incoming(INBOX_USER_CHAT, 7, sender_id=REVIEWER, **message))
    values = {k: v for k, v in h.inserted[0].items() if k in ("title", "year", "season", "media_type")}
    item = make_item(h.inserted[0]["raw_text"], **values)
    run_process(item, settings=SETTINGS, content=(matched_tmdb(), full_guide()))
    return item.title, item.year, item.season, item.media_type


def as_torrent(name: str, files: list[str] | None = None) -> dict:
    fetch = mock.AsyncMock(return_value=torrent(name, files))
    return {"document_name": "x.torrent", "fetch_document": fetch}


class BothReadersTests(unittest.TestCase):
    def check(self, names: dict) -> None:
        for name, expected in names.items():
            for how, read in (
                ("intake", by_intake), ("parser", by_parser),
                ("torrent", lambda n: arrive(as_torrent(n))),
                ("magnet", lambda n: arrive({"text": f"magnet:?xt=urn:btih:{HASH}&dn={quote(n)}"})),
                ("post", lambda n: arrive({"text": f"{n}\n4.2 GB"})),
            ):
                with self.subTest(name=name, how=how):
                    self.assertEqual(read(name), expected)

    def test_names_that_were_read_wrong(self) -> None:
        self.check(FIXED)

    def test_names_that_were_read_right_still_are(self) -> None:
        self.check(UNCHANGED)

    def test_what_is_not_a_video_s_name_is_read_as_before(self) -> None:
        for name, expected in NOT_VIDEO.items():
            with self.subTest(name=name):
                self.assertEqual(ingest.split_release_name(name), expected)
        self.assertEqual(by_parser("Example Author - Some Show Season 2")[2:], (None, E))
        self.assertEqual(by_parser("Some Show 2x05")[2:], (None, U))


class FilesTests(unittest.TestCase):
    """The name has no tag; the files of the torrent say what it is."""

    def test_video_files_make_it_a_release(self) -> None:
        for name in ("Some Show Season 2", "Some.Show.2x05"):
            with self.subTest(name=name):
                self.assertEqual(arrive(as_torrent(name, ["a.mkv", "b.mkv"])), ("Some Show", None, "S02", S))
        self.assertEqual(by_intake("Some.Show.2x05.mkv", ["Some.Show.2x05.mkv"]), ("Some Show", None, "S02", S))

    def test_book_files_do_not(self) -> None:
        name = "Some Book Season 2"
        self.assertEqual(by_intake(name, ["a.epub"]), (name, None, None, E))
        self.assertEqual(by_intake(name, ["a.pdf", "b.mp4"]), (name, None, None, E))

    def test_a_booklet_beside_a_film_changes_nothing(self) -> None:
        self.assertEqual(
            by_intake("The.Pack.2015.1080p.BluRay.x264-GRP", ["a.pdf", "b.mkv"]), ("The Pack", 2015, None, M))


class SeasonOrTitleTests(unittest.TestCase):
    """"Season 2" may be a season, and "Open Season 2" is a film."""

    FILM = {"/search/multi": {"results": [
        {"media_type": "movie", "title": "Open Season 2", "release_date": "2008-09-24"},
    ]}}

    def test_tmdb_knows_the_film_by_its_name_and_year(self) -> None:
        self.assertEqual(arrive(as_torrent(OPEN_SEASON), self.FILM), ("Open Season 2", 2008, None, M))

    def test_a_series_is_never_the_film_of_its_own_name(self) -> None:
        """The year stands before the season, so it is not a film's name."""
        film = {"/search/multi": {"results": [
            {"media_type": "movie", "title": "Some Show", "release_date": "2015-01-01"},
        ]}}
        name = "Some.Show.2015.Season.2.1080p.WEB-DL.x264-GRP"
        self.assertEqual(arrive(as_torrent(name), film), ("Some Show", 2015, "S02", S))

    def test_nobody_says_so_and_it_is_a_series(self) -> None:
        """No film rule is applied to what may be a series."""
        self.assertEqual(by_intake(OPEN_SEASON)[2:], ("S02", S))
        self.assertEqual(by_parser(OPEN_SEASON)[2:], ("S02", S))
        with mock.patch.object(ingest, "_tmdb_get", mock.AsyncMock(side_effect=ingest.LookupFailed("x"))):
            self.assertEqual(asyncio.run(ingest.resolve_name(OPEN_SEASON)).media_type, S)

    def test_a_group_that_calls_it_a_film_is_believed(self) -> None:
        card = compile_format(FormatProfile(
            key="header", header_markers=["Category:"], category_words={"movie": ["Movies"], "series": ["Series"]},
        ))
        text = "Open Season 2 (2008) 1080p BluRay x264-GRP\nCategory: Movies -> BluRay\n4.2 GB"
        self.assertEqual(by_parser(text, (card,)), ("Open Season 2", 2008, None, M))
        # But an episode is one whatever the group calls it, as S02E05 always was.
        for episode in ("2x05", "S2", "S02E05"):
            text = f"Some Show {episode} 1080p WEB-DL\nCategory: Movies -> WEB-DL\n4.2 GB"
            with self.subTest(episode=episode):
                self.assertEqual(by_parser(text, (card,)), ("Some Show", None, "S02", S))

    def test_an_address_is_not_a_release_name(self) -> None:
        for path in ("some-show-2x05-1080p", "some-show-season-2-1080p"):
            with self.subTest(path=path):
                self.assertFalse(has_release_structure(f"https://tracker-a.example/{path}", ()))


if __name__ == "__main__":
    unittest.main()
