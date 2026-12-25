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
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

# First: it sets the environment the app's modules read.
from test_sources import HASH, INBOX_USER_CHAT, REVIEWER, Harness, tmdb_answers, torrent
from test_pipeline_auto_approve import (
    _throwaway_postgres,
    full_guide,
    make_item,
    matched_tmdb,
    run_process,
    settings_stub,
)

from test_delivery import config

from vettarr import delivery, ingest, pipeline, review
from vettarr.checker import gather, policy
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.checker.tmdb_client import TMDBResult
from vettarr.config import runtime
from vettarr.config.schema import FormatProfile, Policy
from vettarr.models import ItemStatus, MediaItem, MediaType
from vettarr.parser.formats import compile_format
from vettarr.parser.regex_parser import has_release_structure, parse_message
from vettarr.searcher.fits import episode_asked, fits
from vettarr.searcher.search_service import SearchItem, asked_of

SETTINGS = settings_stub()
FILMS_ONLY = settings_stub(auto_approve_types=frozenset({"movie"}))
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
    "Some.Show.2024.T02.1080p.WEB-DL.x264-GRP": ("Some Show", 2024, "S02", S),
    "Some Show T02E05 1080p WEB-DL": ("Some Show", None, "S02", S),
    "Some.Show.Season.One.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S01", S),
    "Some Show 2nd Season 1080p WEB-DL": ("Some Show", None, "S02", S),
    "Some.Show.Second.Season.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    "Some Show Temporada Dos 1080p WEB-DL": ("Some Show", None, "S02", S),
    "Some.Show.Segunda.Temporada.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
    # A daily show's date is no season, and not the year of the show.
    "Some.Show.2024.03.15.1080p.WEB-DL.x264-GRP": ("Some Show", None, None, S),
    "Some Show 2024-03-15 1080p WEB-DL": ("Some Show", None, None, S),
    "Some.Show.(2019).2024.03.15.1080p.WEB-DL.x264-GRP": ("Some Show", 2019, None, S),
    # A number after a dash is an episode, when the name opens with a group and says nothing else.
    "[Group] Some Show - 05 [1080p]": ("Some Show", None, None, S),
    "[Group] Some Show - 112v2 [1080p][HEVC]": ("Some Show", None, None, S),
    "[Group] Some Show - 05 [S02] [1080p]": ("Some Show", None, "S02", S),
    "[Group] Some Show S2 - 05 [1080p]": ("Some Show", None, "S02", S),
    "[Group] Some Show - 05 (2023) [1080p].mkv": ("Some Show", 2023, None, S),
    "[Group] Some Show - 05 (1080p) [HEVC].mkv": ("Some Show", None, None, S),
    "[Group] Some Show - 12 [1080p] (1.2 GB)": ("Some Show", None, None, S),
    "[Group] Some Film (1.2 GB) [1080p] [BluRay]": ("Some Film", None, None, M),
    "[Group] Some Film 2024 (1.2 GB) [1080p] [BluRay]": ("Some Film", 2024, None, M),
    # But a number before a season or a day is the title's.
    "[Group] Area - 51 2x05 [1080p]": ("Area - 51", None, "S02", S),
    "[Group] Area - 51 2024-03-15 [1080p] [WEB-DL]": ("Area - 51", None, None, S),
    "[Group].Some Film 2024 1080p WEB-DL": ("Some Film", 2024, None, M),
    # Square brackets in a name with no spaces.
    "Stranger.Things.[S04].1080p.WEB-DL.x264-GRP": ("Stranger Things", None, "S04", S),
    "The.Expanse.[Season 5].1080p.WEB-DL.x264-GRP": ("The Expanse", None, "S05", S),
    "Some.Film.[2024].1080p.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some Film [2024] 1080p WEB-DL": ("Some Film", 2024, None, M),
    # What the parser did not know for a video.
    "Some_Film_2024_1080p_WEB-DL_x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.2024.1080p.Blu-Ray.x264-GRP": ("Some Film", 2024, None, M),
    "Some Film 2024 1080p Blu-Ray": ("Some Film", 2024, None, M),
    "Some.Film.2024.1080p.Blu.Ray.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.2024.1080p.WEB.DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.2024.1080p.WEB.Rip.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.1990.576p.DVDRip.x264-GRP": ("Some Film", 1990, None, M),
    "Some Film 2024 1920x1080 WEB-DL": ("Some Film", 2024, None, M),
    "Some.Film.1990.DVDRip.avi": ("Some Film", 1990, None, M),
    "Some.Film.2024.1080p": ("Some Film", 2024, None, M),
    "Some.Film.1080p.x265-GRP": ("Some Film", None, None, M),
    "Some Film 2024 2160p60 WEB-DL": ("Some Film", 2024, None, M),
    # A tag in capitals right before the quality is a tag.
    "Some.Film.PROPER.1080p.WEB-DL.x264-GRP": ("Some Film", None, None, M),
    "Some Film REPACK PROPER 1080p WEB-DL": ("Some Film", None, None, M),
    "Some.Show.COMPLETE.S02.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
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
    "The.Four.Seasons.1981.1080p.BluRay.x264-GRP": ("The Four Seasons", 1981, None, M),
    "Season.of.the.Lantern.2011.1080p.BluRay.x264-GRP": ("Season of the Lantern", 2011, None, M),
    "A.Man.for.All.Seasons.1966.1080p.BluRay.x264-GRP": ("A Man for All Seasons", 1966, None, M),
    "Second.Season.2010.1080p.BluRay.x264-GRP": ("Second Season", 2010, None, M),
    "Terminator.T2.1991.1080p.BluRay.x264-GRP": ("Terminator T2", 1991, None, M),
    "T-2.2009.1080p.BluRay.x264-GRP": ("T-2", 2009, None, M),
    "Some.Film.1968.16x09.1080p.BluRay.x264-GRP": ("Some Film", 1968, None, M),
    "Some.Film.1968.1080p.21x09.BluRay.x264-GRP": ("Some Film", 1968, None, M),
    "Some.Film.1968.1080p.BluRay.16x10.x264-GRP": ("Some Film", 1968, None, M),
    "Some.Show.04x03.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S04", S),
    # Not a day: there is no month 13, and no 31 February.
    "Some.Film.2024.13.15.1080p.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    "Some.Film.2024.02.31.1080p.WEB-DL.x264-GRP": ("Some Film", 2024, None, M),
    # A day after the tags is when it was posted.
    "Some Film 2019 1080p WEB-DL 2024-03-15": ("Some Film", 2019, None, M),
    # No episode without a group in front, or after a year.
    "Some Film - 05 1080p WEB-DL": ("Some Film - 05", None, None, M),
    "[Group] Some Film 1998 - 05 1080p WEB-DL": ("Some Film", 1998, None, M),
    "Some Film - 05 (2019) 1080p WEB-DL": ("Some Film - 05", 2019, None, M),
    # In a title all in capitals a tag cannot be told from a word.
    "THE.WEB.1080p.WEB-DL.x264-GRP": ("THE WEB", None, None, M),
    "The.Pack.1080p.WEB-DL.x264-GRP": ("The Pack", None, None, M),
    "Some.Film.MULTi.1080p.BluRay.x264-GRP": ("Some Film", None, None, M),
    "Some.PROPER.Film.1080p.WEB-DL.x264-GRP": ("Some PROPER Film", None, None, M),
    # A year in round brackets wins, and a year after a season is that season's.
    "Some Film (1984) 2020 1080p WEB-DL": ("Some Film", 1984, None, M),
    "Some.Show.S02.2024.1080p.WEB-DL.x264-GRP": ("Some Show", None, "S02", S),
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
    "Some Show T02": ("Some Show T02", None, None),
}
# Books about video: a video word is a word of the title, and none is a film.
BOOKS = {
    "Mastering.4K.Video.Production.2023.PDF": ("Mastering 4K Video Production", 2023, None, E),
    "HEVC.and.H265.Compression.Guide.2022.EPUB": ("HEVC and H265 Compression Guide", 2022, None, E),
    "History.of.BluRay.2018.PDF": ("History of BluRay", 2018, None, E),
    "History.of.1080p.BluRay.2018.PDF": ("History of 1080p BluRay", 2018, None, E),
    "1080p.Display.Engineering.2020.PDF": ("1080p Display Engineering", 2020, None, E),
    "Learning.Web.Video.2x05.2019.PDF": ("Learning Web Video 2x05", 2019, None, E),
    "An.Invented.Comic.4K.2019.CBZ": ("An Invented Comic 4K", 2019, None, MediaType.COMIC),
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
    with patch:
        run_process(item, settings=SETTINGS, content=(matched_tmdb(), full_guide()))
    return item.title, item.year, item.season, item.media_type


def film_of(item):
    return asyncio.run(ingest.film_of(item.title, item.media_type, item.raw_text))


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

    def test_a_book_is_never_a_film(self) -> None:
        film = {"/search/multi": {"results": [
            {"media_type": "movie", "title": "Mastering", "release_date": "2023-01-01"},
        ]}}
        for name, expected in BOOKS.items():
            for how, read in (
                ("intake", lambda n: by_intake(n, tmdb=film)),
                ("torrent", lambda n: arrive(as_torrent(n), film)),
                ("magnet", lambda n: arrive({"text": f"magnet:?xt=urn:btih:{HASH}&dn={quote(n)}"}, film)),
            ):
                with self.subTest(name=name, how=how):
                    self.assertEqual(read(name), expected)
            with self.subTest(name=name, how="parser"):
                title, *_, media_type = by_parser(f"{name}\n4.2 MB")
                self.assertEqual(title, name)
                self.assertNotIn(media_type, (M, S))
        # The files say it where the name does not.
        self.assertEqual(by_intake("Some.4K.Guide.2019", ["a.epub"]), ("Some 4K Guide", 2019, None, E))
        self.assertEqual(by_intake("Learning.Web.Design", ["a.epub"]), ("Learning Web Design", None, None, E))
        self.assertEqual(by_intake("An.Invented.Comic.S02", ["a.cbz"])[3], MediaType.COMIC)
        self.assertEqual(by_intake("An.Invented.Comic.2019.CB7")[3], MediaType.COMIC)

    def test_a_book_s_post_keeps_its_whole_title(self) -> None:
        card = compile_format(FormatProfile(key="card", kind="scene", type_hints={"ebook": ["EBOOK"]}))
        for name in ("Mastering.4K.Video.Production.2023.PDF", "The 4K Guide by Example Author"):
            with self.subTest(name=name):
                self.assertEqual(by_parser(f"{name}\nEBOOK", (card,)), (name, None, None, E))

    def test_book_files_do_not(self) -> None:
        name = "Some Book Season 2"
        self.assertEqual(by_intake(name, ["a.epub"]), (name, None, None, E))
        self.assertEqual(by_intake(name, ["a.pdf", "b.mp4"]), (name, None, None, E))

    def test_a_booklet_beside_a_film_changes_nothing(self) -> None:
        self.assertEqual(
            by_intake("The.Pack.2015.1080p.BluRay.x264-GRP", ["a.pdf", "b.mkv"]), ("The Pack", 2015, None, M))


class FilmsOnlyPolicyTests(unittest.TestCase):
    """The policy approves films by itself and holds series: no series and no book gets by as a film."""

    def status(self, name: str, title: str, year: int | None):
        patch, _calls = tmdb_answers({})
        with patch:
            read = asyncio.run(ingest.resolve_name(name))
        found = matched_tmdb(title=title, original_title=title, year=year or 2024, exact_title_hits=1)
        by_name, post = make_item(name, **read.columns()), make_item(f"{name}\n4.2 GB")
        for item in (by_name, post):
            run_process(item, settings=FILMS_ONLY, content=(found, full_guide()))
        return by_name.status, post.status

    def test_a_series_or_a_book_is_not_approved(self) -> None:
        for name, title, year in (
            ("Some.Show.2024.03.15.1080p.WEB-DL.x264-GRP", "Some Show", 2024),
            ("Some.Show.2024.T02.1080p.WEB-DL.x264-GRP", "Some Show", 2024),
            ("[Group] Some Show - 05 [1080p] [WEB-DL]", "Some Show - 05", None),
            ("Some.Show.Season.One.2024.1080p.WEB-DL.x264-GRP", "Some Show Season One", 2024),
            ("Mastering.4K.Video.Production.2023.PDF", "Mastering", None),
        ):
            with self.subTest(name=name):
                self.assertNotIn(ItemStatus.APPROVED, self.status(name, title, year))

    def test_a_film_is(self) -> None:
        self.assertEqual(
            self.status("The.Pack.2015.1080p.WEB-DL.x264-GRP", "The Pack", 2015), (ItemStatus.APPROVED,) * 2)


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

    def test_the_film_is_asked_for_by_the_title_already_read(self) -> None:
        patch, calls = tmdb_answers({})
        with patch:
            item = make_item("The.Pack.Season.2.2015.1080p.WEB-DL.x264-GRP", title="The Pack", season="S02", media_type=S)
            self.assertIsNone(film_of(item))
        self.assertEqual(calls, [("/search/multi", {"query": "The Pack Season 2"})])

    def test_only_a_season_in_words_is_asked_about(self) -> None:
        for name, title in (
            ("Some.Show.S02.2019.1080p.WEB-DL", "Some Show"), ("Some.Show.Season.2.1080p.WEB-DL", "Some Show"),
            ("Some.Show.2015.Season.2.1080p.WEB-DL", "Some Show"),
        ):
            patch, calls = tmdb_answers({})
            with self.subTest(name=name), patch:
                self.assertIsNone(film_of(make_item(name, title=title, media_type=S)))
                self.assertEqual(calls, [])

    def test_what_a_person_set_is_not_asked_about(self) -> None:
        for title, media_type in (("Open", M), ("Another Title", S)):
            patch, calls = tmdb_answers(self.FILM)
            with self.subTest(title=title, media_type=media_type), patch:
                item = make_item(OPEN_SEASON, title=title, media_type=media_type)
                self.assertIsNone(film_of(item))
                self.assertEqual(calls, [])

    def test_a_series_by_that_name_is_no_film(self) -> None:
        patch, _calls = tmdb_answers({"/search/multi": {"results": [
            {"media_type": "tv", "name": "Open Season 2", "first_air_date": "2008-09-24"},
        ]}})
        with patch:
            self.assertIsNone(film_of(make_item(OPEN_SEASON, title="Open", media_type=S)))

    def test_a_group_that_calls_it_a_film_is_believed(self) -> None:
        card = compile_format(FormatProfile(
            key="header", header_markers=["Category:"], category_words={"movie": ["Movies"], "series": ["Series"]},
        ))
        text = "Open Season 2 (2008) 1080p BluRay x264-GRP\nCategory: Movies -> BluRay\n4.2 GB"
        self.assertEqual(by_parser(text, (card,)), ("Open Season 2", 2008, None, M))
        # Nor is a date or a number an episode's there.
        for name, expected in (
            ("Some Film 2024 03 15 1080p BluRay", ("Some Film", 2024, None, M)),
            ("[Group] Some Film - 05 1080p BluRay", ("Some Film - 05", None, None, M)),
        ):
            with self.subTest(name=name):
                self.assertEqual(by_parser(f"{name}\nCategory: Movies -> BluRay\n4.2 GB", (card,)), expected)
        # But an episode is one whatever the group calls it, as S02E05 always was.
        for episode in ("2x05", "S2", "S02E05"):
            text = f"Some Show {episode} 1080p WEB-DL\nCategory: Movies -> WEB-DL\n4.2 GB"
            with self.subTest(episode=episode):
                self.assertEqual(by_parser(text, (card,)), ("Some Show", None, "S02", S))

    def test_an_aspect_ratio_does_not_overrule_a_group(self) -> None:
        card = compile_format(FormatProfile(key="h", header_markers=["Category:"], category_words={"movie": ["Movies"]}))
        text = "Some Film 1968 16x09 1080p BluRay\nCategory: Movies -> BluRay\n4.2 GB"
        self.assertEqual(by_parser(text, (card,)), ("Some Film", 1968, None, M))

    def test_a_picture_s_shape_after_the_year_is_asked_about(self) -> None:
        name = "Classic.Film.1955.04x03.1080p.BluRay.x264-GRP"
        film = {"media_type": "movie", "title": "Classic Film", "release_date": "1955-05-01"}
        show = {"media_type": "tv", "name": "Classic Film", "first_air_date": "1955-01-01"}
        series = ("Classic Film", 1955, "S04", S)
        for what, results, expected in (
            ("the film", [film], ("Classic Film", 1955, None, M)), ("nothing", [], series), ("the series", [show], series),
            ("both", [film, show], series), ("another year", [{**film, "release_date": "1956-01-01"}], series),
        ):
            for how, message in (("torrent", as_torrent(name)), ("post", {"text": f"{name}\n4.2 GB"})):
                with self.subTest(what=what, how=how):
                    self.assertEqual(arrive(message, {"/search/multi": {"results": results}}), expected)

    def test_elsewhere_it_is_an_episode_and_nothing_is_asked(self) -> None:
        for name in ("Some.Show.04x03.2014.1080p.WEB-DL", "Some.Show.2014.04x04.1080p.WEB-DL", "Some.Show.2014.2x03.1080p", "Some.Show.2014.Part.04x03.1080p"):
            patch, calls = tmdb_answers({})
            with self.subTest(name=name), patch:
                self.assertIsNone(film_of(make_item(name, title="Some Show", media_type=S)))
                self.assertEqual(calls, [])

    def test_a_group_that_calls_that_shape_a_film_is_believed(self) -> None:
        card = compile_format(FormatProfile(key="h", header_markers=["Category:"], category_words={"movie": ["Movies"]}))
        text = "Classic Film 1955 04x03 1080p BluRay\nCategory: Movies -> BluRay\n4.2 GB"
        self.assertEqual(by_parser(text, (card,)), ("Classic Film", 1955, None, M))
        self.assertEqual(by_parser("Some Show 2014 04x03 1080p")[2:], ("S04", S))

    def test_an_address_is_not_a_release_name(self) -> None:
        for path in ("some-show-2x05-1080p", "some-show-season-2-1080p"):
            with self.subTest(path=path):
                self.assertFalse(has_release_structure(f"https://tracker-a.example/{path}", ()))


class NotAReleaseTests(unittest.TestCase):
    """What a person says about video is not a video."""

    def test_talk_about_video_is_no_release(self) -> None:
        for text in (
            "I watched it in 4K last night", "is season 2 out in 1080p yet?", "we got to 2nd season in 4K",
            "the new 2024 4K screens are cheap", "wallpaper_2024_4K.jpg", "screenshot_1080p.png",
            "my HEVC files do not play", "Learn Blu-ray authoring", "#4K", "setup.2024.1080p.exe",
            "Thanks for the 1080p one, 2024-03-15 works for me", "Did you watch episode 2x05 in 1080p?",
            "We watched the 1080p BluRay of Season 2", "got 2x05 in 1080p", "Some Show 2x05 1080p?",
        ):
            with self.subTest(text=text):
                self.assertEqual(by_parser(text)[3], U)
                self.assertFalse(has_release_structure(text, ()))

    def test_a_book_has_no_season(self) -> None:
        card = compile_format(FormatProfile(
            key="card", header_markers=["Category:"], category_words={"ebook": ["Books"]}, type_headers={"ebook": ["EBOOK"]}))
        for text in (
            "S01.Screenplay.Collection.2021.PDF", "The Screenplays S01\nEBOOK", "The Screenplays S01\nEBOOK\nCategory: Books -> PDF",
        ):
            with self.subTest(text=text):
                title, _year, season, _type = by_parser(text, (card,))
                self.assertIn("S01", title)
                self.assertIsNone(season)

    def test_a_written_header_still_names_a_book_about_video(self) -> None:
        card = compile_format(FormatProfile(
            key="card", type_headers={"ebook": ["NEW EBOOK"]}, fields={"title": ["Title"]}))
        for title in ("The 4K Guide", "Blu-Ray 2019", "HEVC.x265.2019"):
            with self.subTest(title=title):
                self.assertEqual(by_parser(f"NEW EBOOK\nTitle: {title}", (card,))[3], E)

    def test_a_note_that_names_a_season_keeps_all_its_words(self) -> None:
        self.assertEqual(by_parser("Thanks for Some Show S02 it was great")[0], "Thanks for Some Show S02 it was great")

    def test_a_season_in_dots_needs_no_other_tag(self) -> None:
        self.assertEqual(by_parser("Some.Show.S02"), ("Some Show", None, "S02", S))
        self.assertEqual(by_intake("The.Pack.S02"), ("The Pack", None, "S02", S))

    def test_a_season_written_as_a_release_writes_it_is_read_in_any_line(self) -> None:
        self.assertEqual(by_parser("Some Show S02 en 1080p")[2:], ("S02", S))

    def test_a_name_in_dots_with_a_service_s_tag_keeps_its_title(self) -> None:
        self.assertEqual(by_parser("Some.Film.2024.AMZN")[:2], ("Some Film", 2024))

    def test_a_video_file_needs_no_other_tag(self) -> None:
        self.assertEqual(by_parser("Some.Show.2x05.mkv"), ("Some Show", None, "S02", S))

    def test_a_name_that_is_all_brackets(self) -> None:
        self.assertEqual(ingest.split_release_name("[1080p]"), (None, None, None))


class NobodyCouldSayTests(unittest.TestCase):
    """TMDB did not answer whether it is the film: no rule settles the item before somebody knows."""

    def decide(self, rules: Policy, hours: float = 0) -> policy.Decision:
        now = datetime(2026, 1, 2, tzinfo=timezone.utc)
        item = make_item(OPEN_SEASON, title="Open", media_type=S, created_at=now - timedelta(hours=hours))
        return policy.evaluate(item, {policy.META_FILM_OR_SERIES: "nobody knows"}, rules, now=now)

    def test_a_type_that_is_always_approved_waits_and_then_goes_to_a_person(self) -> None:
        always = Policy.model_validate({"auto_approve": "on", "types": {"series": {"mode": "always", "max_wait_hours": 24}}})
        for hours, outcome in ((1, policy.WAIT), (25, policy.REVIEW)):
            with self.subTest(hours=hours):
                decision = self.decide(always, hours)
                self.assertEqual((decision.outcome, decision.texts[0]), (outcome, "nobody knows"))

    def test_a_type_whose_missing_data_goes_to_a_person_does(self) -> None:
        now = Policy.model_validate({"auto_approve": "on", "types": {"series": {"mode": "always", "when_data_missing": "review"}}})
        self.assertEqual(self.decide(now).outcome, policy.REVIEW)

    def test_a_series_rule_does_not_reject_what_may_be_a_film(self) -> None:
        rules = Policy.model_validate({"auto_approve": "on", "rules": [
            {"id": "old", "check": "year", "at_most": 2010, "on_hit": "reject"}]})
        item = make_item(OPEN_SEASON, title="Open", media_type=S)
        for doubt, outcome in ((None, policy.REJECT), ("nobody knows", policy.WAIT)):
            with self.subTest(doubt=doubt):
                signals = {"year": 2008, policy.META_FILM_OR_SERIES: doubt}
                self.assertEqual(policy.evaluate(item, signals, rules).outcome, outcome)


@unittest.skipUnless(_throwaway_postgres(), "no throwaway PostgreSQL offered (set MIGRATION_TEST_DSN)")
class FilmOrSeriesAgainstPostgresTests(unittest.TestCase):
    """The answer lands with the decision or not at all: a person may decide the item while TMDB is asked."""

    DATABASE = "film_or_series_probe"
    FILM = SeasonOrTitleTests.FILM["/search/multi"]

    def setUp(self) -> None:
        import psycopg
        from sqlalchemy import URL
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        self.admin = psycopg.connect(_throwaway_postgres(), autocommit=True)
        self.addCleanup(self.admin.close)
        self._drop()
        self.admin.execute(f"CREATE DATABASE {self.DATABASE}")
        self.addCleanup(self._drop)
        info = self.admin.info
        engine = create_async_engine(URL.create(
            pipeline.settings.database_url.split(":", 1)[0], username=info.user, password=info.password or None,
            host=info.host, port=info.port, database=self.DATABASE,
        ), poolclass=NullPool)
        self.session = async_sessionmaker(engine, expire_on_commit=False)
        self.asked = mock.AsyncMock(return_value=self.FILM)
        self.search = mock.AsyncMock(return_value=TMDBResult(lookup_failed=True))
        for target, name, value in (
            (pipeline, "async_session", self.session), (review, "async_session", self.session),
            (pipeline, "_get_qbt_names", mock.AsyncMock(return_value=[])), (pipeline, "held_for_review", mock.AsyncMock()),
            (runtime, "_config", SETTINGS.config), (ingest, "_tmdb_get", self.asked),
            (pipeline.tmdb_client, "search", self.search),
            (pipeline, "fetch_parents_guide", mock.AsyncMock(return_value=ParentsGuide())),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        async def create():
            async with engine.begin() as conn:
                await conn.run_sync(MediaItem.metadata.create_all)

        asyncio.run(create())

    def _drop(self) -> None:
        self.admin.execute(f"DROP DATABASE IF EXISTS {self.DATABASE} WITH (FORCE)")

    def decide(self, *, new: bool = False, meanwhile=None, hours: float = 0, **kwargs) -> MediaItem:
        """The item after the hourly re-check, or after the first pass, with ``meanwhile`` done while TMDB is asked."""
        async def go():
            columns = {"title": "Open", "season": "S02", "media_type": S, "status": ItemStatus.AWAITING_DATA}
            async with self.session() as session:
                item = MediaItem(
                    telegram_message_id=1, telegram_chat_id=-1, raw_text=OPEN_SEASON,
                    created_at=datetime.now(timezone.utc) - timedelta(hours=hours),
                    **({"status": ItemStatus.PENDING_PARSE, "media_type": U} if new else columns),
                )
                session.add(item)
                await session.commit()

            async def answer(*_args, **_params):
                if meanwhile is not None:
                    await meanwhile(item.id)
                return self.FILM

            if self.asked.side_effect is None:
                self.asked.side_effect = answer
            if new:
                await pipeline.process_item(item.id)
            else:
                await pipeline.recheck_waiting_items(only_ids=[item.id], **kwargs)
            async with self.session() as session:
                return await session.get(MediaItem, item.id)

        return asyncio.run(go())

    def read(self, item: MediaItem) -> tuple:
        return item.title, item.year, item.season, item.media_type

    async def reject(self, item_id: int) -> None:
        self.assertTrue((await review.reject_item(item_id)).rejected)

    async def approve(self, item_id: int) -> None:
        async with self.session() as session:
            item = await session.get(MediaItem, item_id)
            item.status, item.error_message, item.reviewed_at = ItemStatus.APPROVED, None, datetime.now(timezone.utc)
            await session.commit()

    def test_the_answer_is_written_with_the_decision(self) -> None:
        for new in (False, True):
            with self.subTest(new=new):
                item = self.fresh().decide(new=new)
                self.assertEqual(self.read(item), ("Open Season 2", 2008, None, M))
                self.assertIsNotNone(item.policy_outcome)
                self.search.assert_awaited_once_with("Open Season 2", 2008, M)
                self.search.reset_mock()

    def fresh(self):
        self.asked.side_effect = None

        async def clear():
            from sqlalchemy import delete

            async with self.session() as session:
                await session.execute(delete(MediaItem))
                await session.commit()

        asyncio.run(clear())
        return self

    def test_a_person_s_decision_meanwhile_stands_and_so_does_what_they_decided_on(self) -> None:
        for how, status in ((self.reject, ItemStatus.REJECTED), (self.approve, ItemStatus.APPROVED)):
            with self.subTest(status=status):
                item = self.fresh().decide(meanwhile=how)
                self.assertEqual(item.status, status)
                self.assertEqual(self.read(item), ("Open", None, "S02", S))

    def test_the_first_pass_drops_its_answer_too(self) -> None:
        item = self.decide(new=True, meanwhile=self.approve)
        self.assertEqual((item.status, item.title), (ItemStatus.APPROVED, None))

    def test_silence_waits_as_long_as_missing_data_does_and_then_asks_a_person(self) -> None:
        self.asked.side_effect = ingest.LookupFailed("silent")
        for new in (True, False):
            for hours, status in ((0, ItemStatus.AWAITING_DATA), (24 * 30, ItemStatus.PENDING_REVIEW)):
                with self.subTest(new=new, hours=hours):
                    self.fresh()
                    self.asked.side_effect = ingest.LookupFailed("silent")
                    item = self.decide(new=new, hours=hours)
                    self.assertEqual((item.status, item.title, item.media_type), (status, "Open", S))
                    self.assertIn(ingest.FILM_OR_SERIES, [r["text"] for r in item.reasons])

    def test_a_title_a_link_named_is_not_asked_about(self) -> None:
        item = make_item(OPEN_SEASON, title="Open", media_type=S, named_tmdb_id=5)
        self.assertEqual(asyncio.run(pipeline._film_after_all(item, "Open", S)), ({}, None))
        self.asked.assert_not_awaited()

    def test_a_person_s_re_run_in_an_outage_writes_nothing(self) -> None:
        self.asked.side_effect = ingest.LookupFailed("silent")
        missed: list[int] = []
        item = self.decide(keep_match=True, missed=missed)
        self.assertEqual((item.status, item.auto_decision, missed), (ItemStatus.AWAITING_DATA, None, [item.id]))


class OneEpisodeTests(unittest.TestCase):
    """A post of one episode is never a season, nor the whole series."""

    POSTS = {
        "[Group] Some Show - 05 [1080p]": "E05", "[Group] Some Show - 05v2 (2023) [1080p].mkv": "E05",
        "**[Group] Some Show - 05 [1080p]**\n1.2 GB": "E05",
        "NEW\n[Group] Some Show - 05 [1080p]": "E05",
        f"magnet:?xt=urn:btih:{HASH}&dn={quote('[Group] Some Show - 05 [1080p]')}": "E05",
        "[Group] Some Show S2 - 05 [1080p]": "S02E05", "[Group] Some Show S2 - 05 1080p WEB-DL": "S02E05", "[Group] Some Show - 05 [S02] [1080p]": "S02E05",
        "Some.Show.2024.03.15.1080p.WEB-DL.x264-GRP": "2024-03-15",
        "NEW\nSome.Show.2024.03.15.1080p.WEB-DL.x264-GRP": "2024-03-15",
        "Some.Show.S02E05.1080p.WEB-DL.x264-GRP": "S02E05",
    }
    WHOLE = (
        "Some.Show.COMPLETE.1080p.WEB-DL.x264-GRP", "[Group] Some Show [1080p]", "[Group] Some Show (01-12) [1080p]",
        "[Group] Some Show - 01-12 [1080p]", "[Group] Some Show S2 [1080p]", "Some.Show.S02.1080p.WEB-DL.x264-GRP",
        "[Group] Some Show [1080p]\n[Group] Some Show - 01.mkv\n[Group] Some Show - 02.mkv",
        "Some Show 1080p WEB-DL\nPosted 2024-03-15", "Some Show S02 - 05 1080p WEB-DL",
        "Some.Show.S02.2024.03.15.1080p.WEB-DL.x264-GRP",
    )

    def asked(self, post: str) -> SearchItem:
        season = "S02" if "S2" in post or "S02" in post else None
        return SearchItem("Some Show", None, season, S, episode=episode_asked(season, post, "Some Show"))

    def complete(self, post: str):
        item = SimpleNamespace(title="Some Show", season=self.asked(post).season, raw_text=post)
        return gather.series_signals(None, item)["season_complete"]

    def test_the_post_is_one_episode_for_the_rules_and_for_the_search(self) -> None:
        for post, episode in self.POSTS.items():
            with self.subTest(post=post):
                self.assertEqual(self.asked(post).episode, episode)
                self.assertIs(self.complete(post), False)

    def test_a_card_s_title_may_say_it(self) -> None:
        self.assertEqual(episode_asked(None, "NEW\nTitle: Some Show 2024-03-15", "Some Show 2024-03-15"), "2024-03-15")

    def test_it_stays_one_under_the_title_a_person_set(self) -> None:
        for post, episode in (("NEW\n[Group] Some Show - 05 [1080p]", "E05"), ("NEW\nTitle: Some Show 2024-03-15", "2024-03-15")):
            title = "Some Show 2024-03-15" if "Title" in post else "Some Show"
            item = make_item(
                post, title="Another Name", media_type=S, named_tmdb_id=7,
                signals={"_match_set": {"id": 7, "title": "Another Name", "year": None, "was": None,
                                        "post_title": title, "post_year": None}})
            with self.subTest(post=post):
                self.assertEqual(asked_of(item, None).episode, episode)
                self.assertIs(gather.series_signals(None, item)["season_complete"], False)
                self.assertIn(episode, delivery.whole_series_for(item, config({"series": "sonarr"})) or "")

    def test_a_whole_series_stays_one(self) -> None:
        for post in self.WHOLE:
            with self.subTest(post=post):
                self.assertIsNone(self.asked(post).episode)
                self.assertIsNot(self.complete(post), False)
                self.assertIsNone(delivery.whole_series_for(
                    make_item(post, title="Some Show", media_type=S), config({"series": "sonarr"})))

    def test_only_that_episode_is_taken(self) -> None:
        item = self.asked("[Group] Some Show - 05 [1080p]")
        for name, ok in (
            ("[Group] Some Show - 05 [1080p]", True), ("[Other] Some Show - 05v2 [720p].mkv", True),
            ("[Group] Some Show - 06 [1080p]", False), ("Some.Show.S01.1080p.WEB-DL", False),
            ("Some.Show.S01E05.1080p.WEB-DL", False), ("Some.Show.S02E05.1080p.WEB-DL", False),
            ("[Group] Some Show (01-12) [1080p]", False), ("Some.Show.COMPLETE.SERIES.1080p.BluRay", False),
        ):
            with self.subTest(name=name):
                self.assertEqual(fits(name, item)[0], ok)

    def test_the_policy_never_approves_a_whole_series_for_it(self) -> None:
        approves = Policy.model_validate({"auto_approve": "on", "types": {"series": {"mode": "always"}}})
        for post in ("[Group] Some Show - 05 [1080p]", "Some.Show.2024.03.15.1080p.WEB-DL.x264-GRP"):
            for target, outcome in (("sonarr", policy.REVIEW), ("seerr", policy.REVIEW), ("qbittorrent", policy.APPROVE)):
                item = make_item(post, title="Some Show", media_type=S)
                signals = gather.base_signals(
                    item, config({"series": target}), tmdb=None, guide=None, book=None, book_looked_up=False,
                    duplicate_of=None, twin_of=None, now=datetime.now(timezone.utc))
                decision = policy.evaluate(item, signals, approves)
                with self.subTest(post=post, target=target):
                    self.assertEqual(decision.outcome, outcome)
                    if outcome == policy.REVIEW:
                        self.assertIn("of an unknown season", decision.texts[0])

    def test_another_reason_for_a_person_comes_first_and_a_rejection_stands(self) -> None:
        item = make_item("x", title="Some Show", media_type=S)
        signals = {policy.META_EPISODE: "one episode", "year": 1990}
        for on_hit, texts in (("review", ["year: 1990", "one episode"]), ("reject", ["year: 1990"])):
            rules = Policy.model_validate({"rules": [{"id": "old", "check": "year", "at_most": 2000, "on_hit": on_hit}]})
            with self.subTest(on_hit=on_hit):
                decision = policy.evaluate(item, signals, rules)
                self.assertEqual((decision.outcome, decision.texts), (on_hit, texts))


class EpisodeSignalTests(unittest.TestCase):
    def test_an_episode_is_no_whole_season(self) -> None:
        for name, whole in (
            ("Some_Show_1x03_1080p", False), ("Some_Show_S01E03_1080p", False), ("Some.Show.T01E03.1080p", False),
            ("Some.Show.S01.16x09.1080p", True), ("Some.Show.S01.1080p", True),
        ):
            with self.subTest(name=name):
                item = SimpleNamespace(title="Some Show", season="S01", raw_text=name)
                self.assertIs(gather.series_signals(None, item)["season_complete"], whole)


if __name__ == "__main__":
    unittest.main()
