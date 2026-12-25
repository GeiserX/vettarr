"""Which titles the duplicate check takes for the same thing.

A magazine filed as an ebook ("NEW EBOOK" over "Workshop Monthly -
October") used to match the 2024 issue already on disk, because the check
dropped years and issue numbers before comparing. Those are what tell one
issue from the next, so they decide first.
"""

import asyncio
import logging
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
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

import policy_fixture
from test_wiring import _throwaway_postgres
from vettarr import pipeline
from vettarr.checker import gather
from vettarr.checker.imdb_client import ParentsGuide
from vettarr.checker.policy import APPROVE, Applied, Decision, Reason
from vettarr.checker.tmdb_client import MATCH_WITH_YEAR, TMDBResult
from vettarr.config import runtime
from vettarr.models import AutoDecision, ContentCheck, ItemStatus, MediaItem, MediaType
from vettarr.pipeline import _dup_title, _edition, titles_match


class EditionTests(unittest.TestCase):
    def test_an_issue_number_is_read_in_every_spelling(self) -> None:
        for title in (
            "Workshop Monthly - Octubre 2024 - Nº 256.pdf",
            "Trail and Tide - N° 167",
            "Clio núm. 298",
            "Coches No. 202",
            "Gadget & PC #214",
        ):
            with self.subTest(title=title):
                self.assertIsNotNone(_edition(title))
                self.assertIsNotNone(_edition(title).issue)

    def test_a_month_names_an_edition(self) -> None:
        edition = _edition("Workshop Monthly - Octubre 2026")
        self.assertEqual((edition.issue, edition.month, edition.year), (None, 10, 2026))

    def test_an_english_month_names_an_edition(self) -> None:
        edition = _edition("Workshop Monthly - October 2026")
        self.assertEqual((edition.issue, edition.month, edition.year), (None, 10, 2026))
        self.assertEqual(_edition("Workshop Monthly - Septiembre 2026"), _edition("Workshop Monthly - September 2026"))
        self.assertEqual(_edition("Workshop Monthly - Setiembre 2026"), _edition("Workshop Monthly - September 2026"))

    def test_a_year_alone_is_not_an_edition(self) -> None:
        self.assertIsNone(_edition("Un mar de oro verde - Emilio Lara - 2026"))
        self.assertIsNone(_edition("La hija - Carmen Laforet"))

    def test_a_word_ending_in_n_is_not_an_issue_marker(self) -> None:
        self.assertIsNone(_edition("Volumen 3 - Autor Ejemplo"))


class PeriodicalMatchTests(unittest.TestCase):
    def test_another_years_english_issue_is_not_a_duplicate(self) -> None:
        """The example in the module docstring, in English."""
        self.assertFalse(titles_match(
            "Workshop Monthly - October 2026", "Workshop Monthly - October 2024", MediaType.EBOOK,
        ))
        self.assertTrue(titles_match(
            "Workshop Monthly - October 2026", "Workshop Monthly - October 2026.pdf", MediaType.EBOOK,
        ))

    def test_another_years_issue_is_not_a_duplicate(self) -> None:
        self.assertFalse(titles_match(
            "Workshop Monthly - Octubre 2026",
            "Workshop Monthly - Octubre 2024 - Nº 256.pdf",
            MediaType.EBOOK,
        ))
        self.assertFalse(titles_match(
            "Trail and Tide - Octubre 2026", "Trail and Tide - Octubre 2022 - Nº 167",
            MediaType.EBOOK,
        ))

    def test_the_same_issue_number_is_a_duplicate(self) -> None:
        self.assertTrue(titles_match(
            "Workshop Monthly - Nº 256", "Workshop Monthly - Octubre 2024 - Nº 256.pdf",
            MediaType.EBOOK,
        ))

    def test_the_same_month_and_year_is_a_duplicate(self) -> None:
        self.assertTrue(titles_match(
            "Trail and Tide - Octubre 2022", "Trail and Tide - Octubre 2022.pdf",
            MediaType.EBOOK,
        ))

    def test_a_different_issue_number_is_not_a_duplicate(self) -> None:
        self.assertFalse(titles_match("Clio Nº 298", "Clio Nº 299", MediaType.EBOOK))

    def test_a_different_periodical_with_the_same_issue_is_not_a_duplicate(self) -> None:
        self.assertFalse(titles_match(
            "Coches Nº 202", "Motos Nº 202", MediaType.EBOOK,
        ))

    def test_a_film_named_after_a_month_is_not_a_periodical(self) -> None:
        """A month in a film or series title is part of the name: the year a
        release adds must not turn the copy already there into another issue."""
        for title, name in (("Octubre Rojo", "Octubre Rojo 1990 1080p"), ("October Sky", "October Sky (1999)")):
            with self.subTest(title=title):
                self.assertTrue(titles_match(title, name, MediaType.MOVIE))

    def test_a_periodical_never_matches_a_book(self) -> None:
        self.assertFalse(titles_match(
            "Octubre - Autor Ejemplo", "Octubre Nº 12", MediaType.EBOOK,
        ))


class BookMatchTests(unittest.TestCase):
    """The rules for everything else are the ones that were there before."""

    def test_case_and_accents_do_not_matter(self) -> None:
        self.assertTrue(titles_match(
            "La Hija - Carmen Laforet", "La hija - Carmen Laforet", MediaType.EBOOK,
        ))

    def test_a_different_book_is_not_a_duplicate(self) -> None:
        self.assertFalse(titles_match(
            "El grito - Yrsa Sigurdardóttir", "El castigo - Yrsa Sigurdardóttir",
            MediaType.EBOOK,
        ))


class DupTitleTests(unittest.TestCase):
    def test_the_post_year_joins_a_title_that_has_none(self) -> None:
        item = SimpleNamespace(title="Workshop Monthly - Octubre", year=2026)
        self.assertEqual(_dup_title(item), "Workshop Monthly - Octubre 2026")

    def test_a_title_with_its_own_year_is_left_alone(self) -> None:
        item = SimpleNamespace(title="Trail and Tide - Octubre 2022", year=2026)
        self.assertEqual(_dup_title(item), "Trail and Tide - Octubre 2022")

    def test_no_year_means_no_change(self) -> None:
        item = SimpleNamespace(title="La hija - Carmen Laforet", year=None)
        self.assertEqual(_dup_title(item), "La hija - Carmen Laforet")


M, S, E, A, C = MediaType.MOVIE, MediaType.SERIES, MediaType.EBOOK, MediaType.AUDIOBOOK, MediaType.COMIC
CHECKED = {"_identity": {"ok": True}}
# Long enough for the word comparison to look past one word that differs.
LONG = "The Long Slow Dark Cold Way Back Home From Beyond Every Quiet Winter Harbor Light Station"


def media_item(title, media_type, year=None, season=None, raw_text=None, **columns):
    return MediaItem(
        id=columns.pop("id", 10), title=title, media_type=media_type, year=year, season=season,
        raw_text=raw_text or " ".join(filter(None, (title, season))), **columns,
    )


class _Rows:
    """Answers the duplicate query with these (item, looked-up TMDB id) pairs."""

    def __init__(self, *rows):
        self.rows = rows

    async def execute(self, statement):
        return [
            (i.title, i.year, i.season, i.raw_text, i.named_tmdb_id, i.origin_key, checked,
             ((i.signals or {}).get("_identity") or {}).get("ok"))
            for i, checked in self.rows
        ]


def found(asked, other, *, tmdb=None, checked=None):
    """What `_check_duplicate` says of an item beside another item, or beside a torrent's name."""
    client = isinstance(other, str)
    session = _Rows() if client else _Rows((other, checked))
    with mock.patch.object(pipeline, "_get_qbt_names", mock.AsyncMock(return_value=[other] if client else [])):
        return asyncio.run(pipeline._check_duplicate(session, asked, tmdb=tmdb))


def record(tmdb_id, title, year=None, original=None):
    return TMDBResult(
        tmdb_id=tmdb_id, title=title, original_title=original or title, year=year,
        match_mode=MATCH_WITH_YEAR, exact_title_hits=1,
    )


class SameWorkTests(unittest.TestCase):
    """A copy is held unless something stated says that it is another work."""

    def held(self, pairs) -> None:
        for asked, other in pairs:
            with self.subTest(asked=asked.title, season=asked.season, other=getattr(other, "raw_text", other)):
                self.assertIsNotNone(found(asked, other))

    def let_through(self, pairs) -> None:
        for asked, other in pairs:
            with self.subTest(asked=asked.title, season=asked.season, other=getattr(other, "raw_text", other)):
                self.assertIsNone(found(asked, other))

    def both_ways(self, check, pairs) -> None:
        check([pair for a, b in pairs for pair in ((a, b), (b, a))])

    def test_the_same_title_is_held_however_short(self) -> None:
        self.held([
            (media_item("Ox", M, 2021), media_item("Ox", M, 2021)),
            (media_item("1964", M, 2020), media_item("1964", M, 2020)),
            (media_item("Ox 2", M, 2021), media_item("Ox II", M, 2021)),
            (media_item("灯台", M), media_item("灯台", M)),
            (media_item("Dust", E), media_item("Dust", E)),
            (media_item("1964", C), media_item("1964", C)),
        ])

    def test_two_titles_with_nothing_to_compare_never_match(self) -> None:
        self.let_through([(media_item("...", M), media_item("---", M)), (media_item("...", M), "---")])

    def test_a_release_of_the_title_in_the_client_is_held(self) -> None:
        self.held([
            (media_item("Ox", M, 2021), "Ox.2021.1080p.WEB-DL.x264-KITE"),
            (media_item("The Ox", M, 2021), "Ox.2021.1080p.WEB-DL.x264-KITE"),
            (media_item("Ox", S, season="S02"), "Ox.S02E05.1080p.WEB-DL.x264-KITE"),
            (media_item("Ox", S, season="S02"), "Ox.S01-S03.1080p.WEB-DL.x264-KITE"),
            (media_item("Über Ox", M, 2019), "Ueber.Ox.2019.1080p.WEB-DL-KITE"),
            (media_item("Salt & Light", M, 2019), "Salt.and.Light.2019.1080p.WEB-DL-KITE"),
            (media_item("Harbor Light 2", M, 2019), "Harbor.Light.II.2019.1080p.WEB-DL-KITE"),
            (media_item("The Salt Clock - Elena Vance", E), "The Salt Clock.epub"),
        ])

    def test_a_release_under_the_original_title_is_held(self) -> None:
        asked = media_item("Luz del Puerto", M, 2019)
        name = "Harbor.Light.2019.1080p.WEB-DL.x264-KITE"
        self.assertIsNotNone(found(asked, name, tmdb=record(5, "Luz del Puerto", 2019, "Harbor Light")))
        # A record that is not the title asked for lends it no name.
        self.assertIsNone(found(asked, name, tmdb=record(5, "Harbor Light", 2019)))

    def test_a_second_name_in_another_script_is_no_difference(self) -> None:
        both = [media_item(name, M) for name in ("Lumo 架空の灯台", "Lumo (架空の灯台)")]
        self.both_ways(self.held, [(media_item(name, M), b) for name in ("Lumo", "架空の灯台") for b in both])
        self.both_ways(self.let_through, [
            (media_item(name, M), both[0]) for name in ("Dino", "海岸の物語", "Lumo 海岸の物語", "Lumo 2 架空の灯台", "架空の灯台 2")])

    def test_one_episode_with_no_season_is_not_the_series(self) -> None:
        def show(text: str, season: str | None = None):
            item = media_item("Harbor Watch", S, season=season)
            item.raw_text = text
            return item

        lone, series = show("[Kite] Harbor Watch - 05 [1080p].mkv"), show("Harbor Watch")
        work = pipeline._stored_work(S, lone.title, None, None, lone.raw_text, None, None, None, False)
        self.assertEqual((work.pieces, work.episodes), (frozenset({(None, 5)}), None))
        whole = pipeline._stored_work(S, series.title, None, None, series.raw_text, None, None, None, False)
        self.assertFalse(pipeline.all_of_it(whole, work))
        self.both_ways(self.held, [(lone, series), (lone, show("[Kite] Harbor Watch - 05 [720p].mkv"))])
        self.both_ways(self.let_through, [
            (lone, show("[Kite] Harbor Watch - 06 [1080p].mkv")),
            (show("Harbor Watch S02E05 1080p", "S02"), show("Harbor Watch S02E06 1080p", "S02")),
            (show("Harbor Watch T02E05 1080p", "S02"), show("Harbor Watch T02E06 1080p", "S02")),
        ])
        spanish = pipeline._stored_work(S, "Harbor Watch", None, "S02", "Harbor Watch T02E05", None, None, None, False)
        season = pipeline._stored_work(S, "Harbor Watch", None, "S02", "Harbor Watch S02", None, None, None, False)
        self.assertEqual((pipeline.all_of_it(season, spanish), pipeline.all_of_it(spanish, season)), (False, True))
        self.both_ways(self.held, [
            (show("Harbor Watch S02E05 1080p", "S02"), show("Harbor Watch S02E05 720p", "S02")),
            (show("Harbor Watch S02E05-E07 1080p", "S02"), show("Harbor Watch S02E06 1080p", "S02")),
            (show("Harbor Watch S02E05 1080p", "S02"), show("Harbor Watch S02 1080p", "S02")),
        ])

    def test_a_number_or_an_article_is_not_a_name_two_scripts_share(self) -> None:
        self.both_ways(self.let_through, [(media_item(a, M), media_item(b, M)) for a, b in (
            ("Movie 2", "Кино 2"), ("Film 3", "映画 3"), ("A (日本語)", "A (한국어)"), ("The (海岸)", "The (등대)"))])
        self.both_ways(self.held, [(media_item(a, M), media_item(b, M)) for a, b in (
            ("Lumo (海岸)", "Lumo (등대)"), ("300", "300 (海岸)"), ("It (海岸)", "It"))])

    def test_a_release_under_one_of_the_two_names_is_held(self) -> None:
        for title in ("Up (架空の灯台)", "架空の灯台 (Up)"):
            for name in ("Up.2024.1080p.WEB-DL-KITE", "架空の灯台.2024.1080p.WEB-DL-KITE"):
                with self.subTest(title=title, name=name):
                    self.assertIsNotNone(found(media_item(title, M, 2024), name))
            self.assertIsNone(found(media_item(title, M, 2024), "Upward.2024.1080p.WEB-DL-KITE"))
        # Brackets in the title's own script say something else about it.
        self.assertIsNone(found(media_item("Up (Harbor)", M, 2024), "Up.2024.1080p.WEB-DL-KITE"))

    def test_what_was_held_before_still_is(self) -> None:
        self.held([
            (media_item("Harbor's Light", M, 2019), "Harbors.Light.2019.1080p.BluRay-KITE"),
            (media_item("The Harbor Light Keeper", M, 2019), "Harbor.Light.Keeper.2019.1080p-KITE"),
            (media_item("Harbor Light", M, 2019), "Harbor Light 2019 BluRay 1080p"),
            (media_item("Harbor Light", M, 2019), "Harbor Light - Otro Titulo (2019) 1080p"),
            (media_item("Harbor Light", S, season="S02"), "Harbor Light S02 WEB-DL 1080p"),
            (media_item("Harbor Light", S, season="S02"), "Harbor Light T02 1080p"),
            (media_item("The Salt Clock - Elena Vance", E), "Elena Vance - The Salt Clock.epub"),
            (media_item("The Salt Clock - Elena Vance", E), "The Salt Clock (Sea 1) - Elena Vance.epub"),
            # The longer title only contains the shorter one.
            (media_item("Harbor Light", M, 2019), "Harbor Light Returns (2019)"),
        ])

    def test_other_seasons_are_other_works(self) -> None:
        self.let_through([
            (media_item("North Pier", S, season="S02"), "North.Pier.S01.1080p.WEB-DL-KITE"),
            (media_item("North Pier", S, season="S02"), "North Pier Season 1 1080p"),
            (media_item("North Pier", S, season="S04"), "North.Pier.S01-S03.1080p.WEB-DL-KITE"),
            (media_item("North Pier", S, season="S02"), media_item("North Pier", S, season="S01")),
        ])
        self.assertIsNone(found(
            media_item("North Pier", S, season="S02", named_tmdb_id=600),
            media_item("North Pier", S, season="S01", named_tmdb_id=600),
        ))

    def test_a_pack_counts_with_every_season_it_names(self) -> None:
        for raw in (
            "North.Pier.S01-S03.1080p.WEB-DL-KITE", "North Pier S01-03 1080p", "North.Pier.S01.S02.S03.1080p-KITE",
            "North Pier Seasons 1, 2 & 3 1080p", "North Pier S1 to S3 1080p", "North Pier S01E01-S03E10",
            "magnet:?xt=urn:btih:x&dn=North%20Pier%20S01-S03", "North Pier S01\nSeasons 1-3",
            "North Pier S01 Complete Series",
        ):
            with self.subTest(raw=raw):
                # The parser keeps the first season only.
                pack = media_item("North Pier", S, season="S01", raw_text=raw)
                asked = media_item("North Pier", S, season="S02", named_tmdb_id=600)
                self.assertIsNotNone(found(asked, pack))
                pack.named_tmdb_id = 600
                self.assertIsNotNone(found(asked, pack))

    def test_a_season_nothing_confirms_is_unknown(self) -> None:
        asked = media_item("North Pier", S, season="S02")
        self.held([
            (asked, media_item("North Pier", S)),
            (asked, "North Pier 1080p"), (media_item("Ox", S, season="S02"), "Ox 1080p"),
            # The two disagree.
            (asked, media_item("North Pier", S, season="S03", raw_text="North.Pier.S01.1080p-KITE")),
            # A film has none, whatever its post says.
            (media_item("Harbor Light", M, raw_text="S01"), media_item("Harbor Light", M, raw_text="S02")),
        ])

    def test_a_text_that_names_no_season_leaves_the_items_own(self) -> None:
        link = "https://www.themoviedb.org/tv/600"
        for first, second in ((link, link), ("North Pier T01", "North Pier T02"), ("a link", "North Pier S02")):
            with self.subTest(first=first):
                one = media_item("North Pier", S, season="S01", raw_text=first)
                two = media_item("North Pier", S, season="S02", raw_text=second)
                self.assertIsNone(found(two, one))
                self.assertIsNone(found(one, two))
                self.assertIsNotNone(found(two, media_item("North Pier", S, season="S02", raw_text=first)))
        two = media_item("North Pier", S, season="S02")
        self.let_through([(two, "North Pier T01 1080p"), (two, "North.Pier.T01E05.1080p")])
        self.held([(two, "North Pier T02 1080p"), (two, "North Pier T01-T03 1080p"),
                   (media_item("Ox", S, season="S02"), "Ox.T02.1080p"),
                   (two, media_item("North Pier", S, season="S01", raw_text="North Pier T01-T03"))])

    def test_the_whole_series_has_every_season_however_it_is_said(self) -> None:
        for title in ("Ox", "North Pier"):
            asked = media_item(title, S, season="S02")
            for words in ("Complete Collection", "All Seasons", "All.the.Seasons", "Box Set", "Complete.Box-Set",
                          "Todas las Temporadas", "The Complete Series", "Serie Completa", "Integrale"):
                self.held([(asked, f"{title} {words} 1080p"),
                           (asked, media_item(title, S, season="S01", raw_text=f"{title} S01 {words}"))])

    def test_a_dropped_article_is_the_same_title(self) -> None:
        self.held([
            (media_item("The Sopranos", S, season="S01"), "Sopranos.S01.1080p.BluRay"),
            (media_item("La Casa de Papel", S, season="S01"), "Casa.de.Papel.S01.1080p.WEB-DL"),
            (media_item("The Wire", S, 2002, "S05"), "Wire.S05.2008.1080p.BluRay"),
            (media_item("The Wire", S, season="S02"), "Wire.Complete.Series.1080p"),
            (media_item("The Room", M, 2003), "Room.2003.1080p.BluRay"),
        ])
        self.both_ways(self.held, [
            (media_item("The Wire", S, season="S02"), media_item("Wire", S, season="S02")),
            (media_item("The Room", M, 2003), media_item("Room", M, 2003)),
        ])
        self.both_ways(self.let_through, [
            (media_item("The Wire", S, season="S02"), media_item("Wire", S, season="S03")),
            (media_item("The Room", M, 2003), media_item("Room", M, 2015)),
        ])
        self.let_through([
            (media_item("The Room", M, 2003), "Room.2015.1080p.BluRay"),
            (media_item("The Sopranos", S, season="S01"), "Sopranos.S02.1080p.BluRay"),
        ])

    def test_two_spellings_of_a_part_are_one(self) -> None:
        self.both_ways(self.held, [
            (media_item("Kill Bill Vol. 1", M), media_item("Kill Bill Volume 1", M)),
            (media_item("Dune: Part One", M), media_item("Dune Parte 1", M)),
            (media_item("Ox Book 2", E), media_item("Ox Libro Dos", E)),
        ])
        self.held([
            (media_item("Kill Bill Vol 2", M), "Kill.Bill.Volume.II.2004.1080p.BluRay"),
            (media_item("Dune: Part One", M, 2021), "Dune.Parte.1.2021.1080p"),
        ])
        self.both_ways(self.let_through, [
            (media_item("Kill Bill Vol. 1", M), media_item("Kill Bill Volume 2", M)),
            (media_item("Dune: Part One", M), media_item("Dune Parte 2", M)),
            (media_item("Ox Book 2", E), media_item("Ox Libro 3", E)),
        ])

    def test_an_umlaut_and_its_two_letters_are_the_same(self) -> None:
        self.both_ways(self.held, [(media_item("Ueber Ox", M, 2019), media_item("Über Ox", M, 2019))])
        self.held([(media_item("Ueber Ox", M, 2019), "Über.Ox.2019.1080p.WEB-DL-KITE")])

    def test_a_seerr_request_names_its_seasons_itself(self) -> None:
        request = media_item(
            "North Pier", S, season="S01 S03", origin_key="seerr:requests:4",
            raw_text="https://www.themoviedb.org/tv/600\nSeasons: 1, 3",
        )
        self.assertIsNone(found(media_item("North Pier", S, season="S02"), request))
        self.assertIsNotNone(found(media_item("North Pier", S, season="S03"), request))

    def test_films_more_than_a_year_apart_are_other_films(self) -> None:
        self.let_through([
            (media_item("Amber Lantern", M, 2019), media_item("Amber Lantern", M, 1978)),
            (media_item("Amber Lantern", M, 2019), "Amber.Lantern.1978.1080p.BluRay-KITE"),
            (media_item("Amber Lantern", M, 2019), media_item("Amber Lantern", M, 2017)),
        ])
        self.held([
            (media_item("Amber Lantern", M, 2019), media_item("Amber Lantern", M, 2018)),
            (media_item("Amber Lantern", M, 2019), media_item("Amber Lantern", M)),
            (media_item("Amber Lantern", M, 2019), "Amber.Lantern.1080p.BluRay-KITE"),
            # The year is a word of the title.
            (media_item("Amber Lantern 1984", M, 2020), "Amber.Lantern.1984.1080p.BluRay-KITE"),
            (media_item("Amber Lantern 2049", M, 2017), "Amber.Lantern.2049.1080p.BluRay-KITE"),
            # A series is dated by its season in one post and by its start in another.
            (media_item("North Pier", S, 2024), media_item("North Pier", S, 2018)),
        ])

    def test_a_title_that_is_a_year_does_not_hide_the_years_of_two_films(self) -> None:
        self.both_ways(self.let_through, [(media_item("1984", M, 1984), media_item("1984", M, 1956))])
        self.held([(media_item("1984", M, 1956), "1984.1080p.BluRay"), (media_item("1984", M, 1956), "1984.1956.1080p")])

    def test_another_number_is_another_work(self) -> None:
        self.let_through([
            (media_item("Harbor Light", M), "Harbor.Light.2.1080p.WEB-DL-KITE"),
            (media_item("Harbor Light - Part 1", M), "Harbor Light - Part Two 1080p"),
            (media_item(f"{LONG} II", M), media_item(f"{LONG} III", M)), (media_item(f"{LONG} Part 2", M), f"{LONG} 3"),
            (media_item("The Salt Clock - Elena Vance", E), "The Salt Clock 2 - Elena Vance.epub"),
            (media_item("The Salt Clock 2 - Elena Vance", E), "Elena Vance - The Salt Clock Vol. 3.epub"),
        ])
        self.held([
            (media_item("Harbor Light", M), "Harbor Light Part 1 1080p"),
            (media_item("Harbor Light", M), "02. Harbor Light 1080p"),
            (media_item(f"{LONG} II", M), media_item(f"{LONG} 2", M)),
            (media_item("Harbor Light", S), "Harbor Light 2 1080p"),
            (media_item("Harbor Light 2", M), "Harbor.Light.2.5.1.1080p"),
            (media_item("Harbor Light Orchard", M), "Harbor Light Orchard Disc 2"),
        ])

    def test_a_book_by_somebody_else_is_another_book(self) -> None:
        asked = media_item(f"{LONG} - Elena Vance", E)
        self.let_through([(asked, f"{LONG} - Kenji Sato.epub"), (asked, f"Kenji Sato - {LONG}.epub")])
        self.held([
            (asked, f"{LONG}.epub"), (asked, f"{LONG} - E. Vance.epub"), (asked, f"Vance, Elena - {LONG}.epub"),
            (asked, f"{LONG} - Kenji Sato, Elena Vance.epub"), (asked, f"{LONG} - Voz Humana.mp3"),
            (asked, f"{LONG} - Marco Vance.epub"), (asked, f"{LONG} - Planeta.epub"),
        ])

    def test_a_book_is_the_same_with_its_author_first(self) -> None:
        self.both_ways(self.held, [
            (media_item("Frank Herbert - Dune", E), media_item("Dune", E)),
            (media_item("Frank Herbert - Dune", E), media_item("Dune - Frank Herbert", E)),
            (media_item("Voltaire - Candide", A), media_item("Candide", A)),
            (media_item("J.R.R. Tolkien - The Hobbit", E), media_item("John Ronald Reuel Tolkien - The Hobbit", E)),
            (media_item("H. G. Wells - The Time Machine", E), media_item("Herbert George Wells - The Time Machine", E)),
            (media_item("H. G. Wells - The Time Machine", E), media_item("The Time Machine - Herbert George Wells", E)),
        ])
        self.held([(media_item("Frank Herbert - Dune", E), "Dune.epub")])
        self.both_ways(self.let_through, [
            (media_item("Emma - Jane Austen", E), media_item("Jane Austen - Persuasion", E)),
            (media_item("Frank Herbert - Dune", E), media_item("Dune - Otto Sample", E)),
        ])

    def test_a_periodical_goes_by_its_issue_alone(self) -> None:
        # Short names, which the other rules would match.
        self.let_through([
            (media_item("Clio Nº 298", C), "Clio Nº 299"), (media_item("Clio Nº 298", C), "Clio.cbz"),
            (media_item("Workshop - Octubre 2026", E), "Workshop - Octubre 2024.pdf"),
        ])
        self.held([(media_item("Workshop Monthly - Octubre", E, 2026), "Workshop Monthly - Octubre 2026.pdf")])


class TrustedIdTests(unittest.TestCase):
    """The TMDB id decides only when a request named it or its check passed."""

    ASKED = ("Harbor Light", M, 2024)

    def test_the_same_id_is_the_same_work_under_any_title(self) -> None:
        for other, checked in (
            (media_item("Luz del Puerto", M, 2010, named_tmdb_id=500), None),
            (media_item("Luz del Puerto", M, 2010, signals=CHECKED), 500),
            (media_item("Luz del Puerto", M, 2010, origin_key="seerr:requests:4",
                        raw_text="https://www.themoviedb.org/movie/500"), None),
        ):
            with self.subTest(other=other.raw_text, checked=checked):
                self.assertIsNotNone(
                    found(media_item(*self.ASKED), other, tmdb=record(500, *self.ASKED[::2]), checked=checked))

    def test_another_id_is_another_work_under_the_same_title(self) -> None:
        other = media_item(*self.ASKED, signals=CHECKED)
        self.assertIsNone(found(media_item(*self.ASKED), other, tmdb=record(500, *self.ASKED[::2]), checked=999))
        self.assertIsNone(found(media_item(*self.ASKED, named_tmdb_id=500), other, checked=999))

    def test_an_id_nobody_confirmed_decides_nothing(self) -> None:
        for signals in (None, {}, {"_identity": {"ok": False}}):
            with self.subTest(signals=signals):
                same = media_item(*self.ASKED, signals=signals)
                other = media_item("Copper Moon", M, 2024, signals=signals)
                asked, tmdb = media_item(*self.ASKED), record(500, *self.ASKED[::2])
                self.assertIsNotNone(found(asked, same, tmdb=tmdb, checked=999))
                self.assertIsNone(found(asked, other, tmdb=tmdb, checked=500))

    def test_a_fresh_match_that_is_another_title_decides_nothing(self) -> None:
        same = media_item(*self.ASKED, signals=CHECKED)
        self.assertIsNotNone(found(media_item(*self.ASKED), same, tmdb=record(999, "Copper Moon", 2024), checked=500))


class OneRuleTests(unittest.TestCase):
    """The two policy signals and the twin check answer as the duplicate check does."""

    def signals(self, asked, rows=(), names=(), tmdb=None):
        with mock.patch.object(pipeline, "_get_qbt_names", mock.AsyncMock(return_value=list(names))):
            return asyncio.run(gather.costly_signals(
                _Rows(*rows), asked, policy_fixture.config(), {"already_requested", "in_download_client"},
                tmdb=tmdb, now=datetime(2026, 6, 1, tzinfo=timezone.utc),
            ))

    def test_the_signals_use_the_same_rule(self) -> None:
        asked = media_item("Ox", S, season="S02")
        pack, first = (media_item("Ox", S, season="S01", raw_text=f"Ox.{s}.1080p-KITE") for s in ("S01-S03", "S01"))
        out = self.signals(asked, [(pack, None)], ["Ox.S02.1080p-KITE"])
        self.assertEqual((out["already_requested"], out["in_download_client"]), (True, True))
        out = self.signals(asked, [(first, None)], ["Ox.S01.1080p-KITE"])
        self.assertEqual((out["already_requested"], out["in_download_client"]), (False, False))

    def test_every_check_reads_the_fresh_match(self) -> None:
        asked, tmdb = media_item("Luz del Puerto", M, 2019), record(5, "Luz del Puerto", 2019, "Harbor Light")
        row = (media_item("Another Name", M, 2019, named_tmdb_id=5), None)
        out = self.signals(asked, [row], ["Harbor.Light.2019.1080p.WEB-DL-KITE"], tmdb)
        self.assertEqual((out["already_requested"], out["in_download_client"]), (True, True))
        self.assertEqual(asyncio.run(pipeline._check_in_flight_twin(_Rows(row), asked, tmdb=tmdb)), "Another Name")

    def test_a_title_is_put_in_its_compared_form_once_for_all_items(self) -> None:
        names = [f"Ox.{n}.S07.1080p.WEB-DL-KITE" for n in range(50)]
        with mock.patch.object(pipeline, "drop_bracketed", mock.Mock(wraps=pipeline.drop_bracketed)) as read:
            for asked in ("Harbor Light", "Copper Moon", "Amber Lantern"):
                for name in names:
                    titles_match(asked, name, M)
        self.assertLessEqual(read.call_count, 2 * (3 + len(names)))

    def test_a_client_name_is_read_once_for_all_items(self) -> None:
        name = "Ox.S07.1080p.WEB-DL-KITE"
        self.assertIs(pipeline._release_work(name, S), pipeline._release_work(name, S))


@unittest.skipUnless(_throwaway_postgres(), "no throwaway PostgreSQL offered (set MIGRATION_TEST_DSN)")
class DuplicatesAgainstPostgresTests(unittest.TestCase):
    """Real rows on a real async session, where an unloaded relationship cannot be read."""

    DATABASE = "duplicates_probe"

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
        self.search = mock.AsyncMock(return_value=TMDBResult())
        for target, name, value in (
            (pipeline, "async_session", self.session), (pipeline, "_get_qbt_names", mock.AsyncMock(return_value=[])),
            (pipeline, "held_for_review", mock.AsyncMock()), (runtime, "_config", policy_fixture.config()),
            (pipeline, "check_book", mock.AsyncMock(return_value=None)), (pipeline.tmdb_client, "search", self.search),
            (pipeline, "fetch_parents_guide", mock.AsyncMock(return_value=ParentsGuide())),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        async def create():
            async with engine.begin() as conn:
                await conn.run_sync(MediaItem.metadata.create_all)

        asyncio.run(create())
        self.message = 0

    def _drop(self) -> None:
        self.admin.execute(f"DROP DATABASE IF EXISTS {self.DATABASE} WITH (FORCE)")

    async def add(self, title, media_type, status, **columns) -> int:
        self.message += 1
        async with self.session() as session:
            item = media_item(title, media_type, id=None, status=status, telegram_message_id=self.message,
                              telegram_chat_id=-1, **columns)
            session.add(item)
            await session.commit()
            return item.id

    async def row(self, item_id) -> MediaItem:
        async with self.session() as session:
            return await session.get(MediaItem, item_id)

    def test_every_type_is_decided_beside_its_copy(self) -> None:
        """As a new item, in the hourly re-check and in a re-run. None has a TMDB match."""
        async def go():
            items = {}
            # A type nobody could read is not taken from the row, so it is no part of this.
            for media_type in [t for t in MediaType if t != MediaType.UNKNOWN]:
                title = f"Harbor Light {media_type.value}"
                await self.add(title, media_type, ItemStatus.COMPLETED)
                items[media_type] = [
                    await self.add(title, media_type, ItemStatus.PENDING_PARSE),
                    await self.add(title, media_type, ItemStatus.AWAITING_DATA),
                    await self.add(title, media_type, ItemStatus.PENDING_REVIEW,
                                   auto_decision=AutoDecision.NEEDS_REVIEW, reasons=[], signals={}),
                ]
            with mock.patch.object(pipeline, "worth_rerunning", lambda *_: True):
                rerun = await pipeline.rerun_pending_reviews()
            self.assertEqual(rerun.redecided, len(items))
            for new, waiting, _ in items.values():
                await pipeline.process_item(new)
                self.assertEqual(await pipeline.recheck_waiting_items(only_ids=[waiting]), 1)
            return {t: [await self.row(i) for i in ids] for t, ids in items.items()}

        for media_type, rows in asyncio.run(go()).items():
            for way, item in zip(("new", "re-check", "re-run"), rows, strict=True):
                with self.subTest(media_type=media_type.value, way=way):
                    self.assertIsNotNone(item.policy_outcome)
                    if media_type != MediaType.MAGAZINE:  # An issue is told by its number, not here.
                        self.assertEqual(item.status, ItemStatus.PENDING_REVIEW)
                        self.assertEqual(item.error_message, f"Already approved in vettarr: {item.title}")

    def test_the_stored_id_is_read_with_its_check_and_a_row_without_one_stays(self) -> None:
        async def go():
            for title, checked, signals in (
                ("Copper Moon", None, None), ("Luz del Puerto", 500, None), ("Faro Viejo", 500, CHECKED),
            ):
                item_id = await self.add(title, M, ItemStatus.COMPLETED, year=2024, signals=signals)
                if checked:
                    async with self.session() as session:
                        session.add(ContentCheck(media_item_id=item_id, tmdb_id=checked))
                        await session.commit()
            asked = media_item("Harbor Light", M, 2024, named_tmdb_id=500), media_item("Copper Moon", M, 2024)
            async with self.session() as session:
                return [await pipeline._matching_title(session, a, (ItemStatus.COMPLETED,)) for a in asked]

        self.assertEqual(asyncio.run(go()), ["Faro Viejo", "Copper Moon"])

    def test_a_new_id_is_never_read_with_the_answer_about_the_old_one(self) -> None:
        """While the item is decided again, and after a run that broke off."""
        async def copy_of(asked) -> str | None:
            async with self.session() as session:
                return await pipeline._matching_title(session, asked, pipeline._IN_FLIGHT_STATUSES)

        async def go(title, before, ok, match, asked):
            item_id = await self.add(title, M, ItemStatus.AWAITING_DATA, year=2024, signals={"_identity": {"ok": ok}, "size_gb": 4})
            async with self.session() as session:
                session.add(ContentCheck(media_item_id=item_id, tmdb_id=before))
                await session.commit()
            self.search.return_value = match
            seen = []

            async def broken(*_args, **_kwargs):
                seen.append(await copy_of(asked))
                raise RuntimeError("the next step failed")

            with mock.patch.object(pipeline, "_check_duplicate", broken):
                await pipeline.recheck_waiting_items(only_ids=[item_id])
            row = await self.row(item_id)
            self.assertEqual((row.status, row.signals["size_gb"]), (ItemStatus.AWAITING_DATA, 4))
            seen.append(await copy_of(asked))
            async with self.session() as session:
                await session.delete(await session.get(MediaItem, item_id))
                await session.commit()
            return seen

        wrong, right = record(999, "Copper Moon", 2024), record(500, "Luz del Puerto", 2024)
        for case, (before, ok, match, asked, expected) in {
            "a copy beside a wrong id": (500, True, wrong, ("Luz del Puerto", 500), "Luz del Puerto"),
            "another film with the wrong id": (500, True, wrong, ("Copper Moon", 999), None),
            "a copy beside a right id": (999, False, right, ("Harbor Light", 500), "Luz del Puerto"),
            "no match any more": (500, True, TMDBResult(), ("Luz del Puerto", 999), "Luz del Puerto"),
        }.items():
            with self.subTest(case):
                item = media_item(asked[0], M, 2024, named_tmdb_id=asked[1])
                self.assertEqual(asyncio.run(go("Luz del Puerto", before, ok, match, item)), [expected] * 2)

    def test_the_fresh_match_reaches_both_checks_of_a_new_item(self) -> None:
        """Only the id says that these are one film."""
        self.search.return_value = record(500, "Harbor Light", 2024)

        async def go(status, run):
            other = await self.add("Luz del Puerto", M, status, named_tmdb_id=500)
            item = await self.add("Harbor Light", M, run, year=2024)
            await (pipeline.process_item(item) if run == ItemStatus.PENDING_PARSE
                   else pipeline.recheck_waiting_items(only_ids=[item]))
            decided = await self.row(item)
            async with self.session() as session:
                for i in (item, other):
                    await session.delete(await session.get(MediaItem, i))
                await session.commit()
            return [r["kind"] for r in decided.reasons]

        for status, run in (
            (ItemStatus.COMPLETED, ItemStatus.PENDING_PARSE), (ItemStatus.AWAITING_DATA, ItemStatus.PENDING_PARSE),
            (ItemStatus.COMPLETED, ItemStatus.AWAITING_DATA),
        ):
            with self.subTest(beside=status.value, run=run.value):
                self.assertIn("duplicate", asyncio.run(go(status, run)))

    def test_an_approval_is_not_held_beside_another_film_of_the_same_name(self) -> None:
        """The last look knows the fresh match too. Only the ids say that these are two films."""
        self.search.return_value = record(500, "Harbor Light", 2024)
        reasons = (Reason("clear", None, "clean"),)
        approved = pipeline.Verdict(Decision(APPROVE, reasons, "v1"), Applied(APPROVE, reasons), {})

        async def go(status, run):
            other = await self.add("Harbor Light", M, status, named_tmdb_id=600)
            item = await self.add("Harbor Light", M, run, year=2024)
            with mock.patch.object(pipeline, "_decide", mock.AsyncMock(return_value=approved)):
                await (pipeline.process_item(item) if run == ItemStatus.PENDING_PARSE
                       else pipeline.recheck_waiting_items(only_ids=[item]))
            decided = await self.row(item)
            async with self.session() as session:
                for i in (item, other):
                    await session.delete(await session.get(MediaItem, i))
                await session.commit()
            return decided.status

        for status in (ItemStatus.COMPLETED, ItemStatus.AWAITING_DATA):
            for run in (ItemStatus.PENDING_PARSE, ItemStatus.AWAITING_DATA):
                with self.subTest(beside=status.value, run=run.value):
                    self.assertEqual(asyncio.run(go(status, run)), ItemStatus.APPROVED)


if __name__ == "__main__":
    unittest.main()
