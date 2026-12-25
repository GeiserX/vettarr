"""Whether a release name is the title that was checked (searcher/fits.py).

A false alarm costs a person's time and a miss downloads what nobody checked,
so the table has both. Film titles that are hard to tell apart are real ones;
everything else is invented.
"""

import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from vettarr import demo, ingest
from vettarr.config import settings
from vettarr.config.schema import Config
from vettarr.models import MediaType
from vettarr.parser.regex_parser import parse_message
from vettarr.searcher.fits import UNREADABLE, episode_asked, fits, too_small

M, S, E, A, Z, C, U, X = (
    MediaType.MOVIE, MediaType.SERIES, MediaType.EBOOK, MediaType.AUDIOBOOK,
    MediaType.MAGAZINE, MediaType.COMIC, MediaType.MUSIC, MediaType.UNKNOWN,
)


def item(kind, title, year=None, season=None, tmdb=None, original=None, episode=None):
    return SimpleNamespace(
        media_type=kind, title=title, year=year, season=season, episode=episode,
        tmdb_title=tmdb, tmdb_original_title=original,
    )


FITS = [
    # --- films
    (item(M, "Some Film", 2024), "Some.Film.2024.1080p.WEB-DL.x264-KITE"),
    (item(M, "Some Film", 2024), "Some Film (2024) [1080p] [BluRay]"),
    (item(M, "Some Film", 2024), "some_film_2023_720p_bluray.mkv"),
    (item(M, "Some Film", 2024), "Some.Film.1080p.WEB-DL"),
    (item(M, "Some Film", 2024), "Some Film"),
    (item(M, "Some Film"), "Some.Film.2024.1080p"),
    (item(M, "Some Film", 2024), "[KITE] Some Film (2024) 1080p"),
    (item(M, "Some Film", 2024), "www.tracker-a.example - Some Film 2024 HDRip"),
    (item(M, "Some Film", 2024), "Some.Film.SPANiSH.2024.1080p.BluRay.x264-ROOK"),
    (item(M, "Some Film", 2024), "Some.Film.Extended.Cut.2024.REMUX"),
    (item(M, "Some Film", 2024), "Some Film - Director's Cut (2024) 1080p"),
    (item(M, "Some Film (2024)", 2024), "Some.Film.2024.1080p"),
    (item(M, "Léon", 1994), "Leon.1994.Remastered.1080p"),
    (item(M, "Amélie", 2001, original="Le Fabuleux Destin d'Amélie Poulain"),
     "Le.Fabuleux.Destin.d.Amelie.Poulain.2001.FRENCH.1080p"),
    (item(M, "El faro inventado", 2019, tmdb="The Invented Lighthouse", original="El faro inventado"),
     "The.Invented.Lighthouse.2019.1080p"),
    (item(M, "El faro inventado", 2019, tmdb="The Invented Lighthouse"),
     "El faro inventado (The Invented Lighthouse) (2019) 1080p"),
    (item(M, "Some Film", 2019), "Otra Pelicula AKA Some Film 2019 1080p"),
    (item(M, "Some Film", 2019), "Some.Film.AKA.Otra.Pelicula.2019.1080p"),
    (item(M, "Lumo", 2019, original="架空の灯台"), "架空の灯台.2019.1080p.WEB-DL"),
    (item(M, "Lumo (架空の灯台)", 2019, tmdb="Lumo", original="架空の灯台"), "Lumo.2019.1080p.WEB-DL"),
    (item(M, "Fast & Furious", 2009), "Fast.and.Furious.2009.1080p"),
    (item(M, "Don't Look Up", 2021), "Dont.Look.Up.2021.1080p.NF.WEB-DL"),
    (item(M, "Don’t Look Up", 2021), "Don.t.Look.Up.2021.1080p"),
    (item(M, "Ocean's Eleven", 2001), "Oceans.Eleven.2001.1080p"),
    (item(M, "Spider-Man", 2002), "Spiderman.2002.1080p"),
    (item(M, "Spider-Man", 2002), "Spider.Man.2002.1080p"),
    (item(M, "Spiderman", 2002), "Spider.Man.2002.1080p"),
    (item(M, "WALL·E", 2008), "WALL-E.2008.1080p.BluRay"),
    (item(M, "E.T. the Extra-Terrestrial", 1982), "ET.the.Extra.Terrestrial.1982.1080p"),
    (item(M, "S.W.A.T.", 2003), "SWAT.2003.1080p"),
    (item(M, "[REC]", 2007), "[REC].2007.1080p"),
    (item(M, "1917", 2019), "1917.2019.1080p.BluRay"),
    (item(M, "2012", 2009), "2012.2009.1080p.BluRay"),
    (item(M, "Blade Runner 2049", 2017), "Blade.Runner.2049.2017.2160p"),
    (item(M, "Blade Runner 2049", 2017), "Blade.Runner.2049.1080p"),
    (item(M, "Wonder Woman 1984", 2020), "Wonder.Woman.1984.2020.1080p"),
    (item(M, "Dune: Part Two", 2024), "Dune.Part.2.2024.1080p"),
    (item(M, "Dune: Part Two", 2024), "Dune Part II (2024) 1080p"),
    (item(M, "Rocky II", 1979), "Rocky.2.1979.1080p"),
    (item(M, "Rocky II", 1979), "Rocky II 1979 1080p"),
    (item(M, "Se7en", 1995), "Se7en.1995.1080p"),
    (item(M, "Alien³", 1992), "Alien.3.1992.1080p"),
    (item(M, "Charlotte's Web", 2006), "Charlottes.Web.2006.1080p.WEB-DL"),
    (item(M, "Open Season 2", 2008), "Open.Season.2.2008.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.2024.1080p.BluRay.Extras.x264-KITE"),
    (item(M, "Øen", 2020), "Oen.2020.DANISH.1080p"),
    (item(M, "Die fünf Laternen", 2020), "Die.fuenf.Laternen.2020.GERMAN.1080p"),
    # --- series
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S02.1080p.WEB-DL-KITE"),
    (item(S, "Some Show", 2024, "S02"), "Some Show (2024) Season 2 Complete 1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S01-S03.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S01-03.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some Show - Temporada 2 [1080p]"),
    (item(S, "Some Show", 2024, "S02"), "Some Show 2ª Temporada 1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S01S02.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some Show Seasons 1 to 3 1080p"),
    (item(S, "Some Show", 2024, "S01-S03 S05"), "Some.Show.S01-S05.1080p"),
    (item(S, "Some Show", 2024, "S02", episode="S02E05"), "Some.Show.S02E05.1080p"),
    (item(S, "Some Show", 2024, "S02", episode="S02E05"), "Some.Show.S02E04E05.1080p"),
    (item(S, "Some Show", 2024, "S02", episode="S02E05"), "Some.Show.S02.1080p"),
    (item(S, "Some Show", 2024, "S02", episode="S02E05"), "Some Show 2x05 720p"),
    (item(S, "Some Show", 2024, None), "Some.Show.S01.1080p"),
    (item(S, "Some Show", 2024, None), "Some.Show.2024.Complete.1080p"),
    (item(S, "Some Show", 2020, "S01"), "Some.Show.2020-2023.S01-S04.1080p"),
    (item(S, "Some Show", 2005, "S02"), "Some.Show.US.2005.S02.720p"),
    (item(S, "Una serie inventada", 2024, "S01", tmdb="An Invented Show"), "An.Invented.Show.S01.1080p"),
    (item(S, "Some Show S02", 2024, "S02"), "Some.Show.S02.1080p"),
    (item(S, "1883", 2021, "S01"), "1883.S01.1080p"),
    # --- books and audiobooks
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier - Jane Example (2020) [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "Jane Example - The Quiet Pier.epub"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "The.Quiet.Pier.Jane.Example.2020.EPUB-KITE"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier by Jane Example EPUB"),
    (item(E, "The Quiet Pier - Jane Example"), "Example, Jane - The Quiet Pier (epub)"),
    (item(E, "The Quiet Pier - Jane Example"), "Jane Example - Harbour Cycle 02 - The Quiet Pier (epub)"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier - Jane Example - 2020 - The Harbour Cycle"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier (Harbour Cycle #2) - Jane Example.epub"),
    (item(E, "The Quiet Pier"), "The Quiet Pier - Jane Example [EPUB]"),
    (item(E, "The Quiet Pier"), "The Quiet Pier (2020) - Jane Example [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier (2020) - Jane Example [EPUB]"),
    (item(E, "Crónica de un faro - José Ejemplo"), "Cronica de un faro - Jose Ejemplo.pdf"),
    (item(A, "The Quiet Pier - Jane Example"), "The Quiet Pier - Jane Example (Unabridged) [M4B 64kbps]"),
    (item(A, "The Quiet Pier"), "The.Quiet.Pier.M4B-TARN"),
    # --- magazines and comics
    (item(Z, "Workshop Monthly - Octubre", 2026), "Workshop Monthly - Octubre 2026 [PDF]"),
    (item(Z, "Workshop Monthly - Octubre", 2026), "Workshop.Monthly.October.2026.PDF-KITE"),
    (item(Z, "Workshop Monthly 2025-03", 2025), "Workshop Monthly - March 2025.pdf"),
    (item(Z, "Workshop Monthly 2025-03", 2025), "Workshop.Monthly.2025.03.PDF"),
    (item(Z, "Workshop Monthly Nº 256"), "Workshop Monthly #256 PDF"),
    (item(Z, "Trail Weekly 14 March 2025", 2025), "Trail.Weekly.2025.03.14.PDF"),
    (item(C, "Lanternjaw #4"), "Lanternjaw 004 (2024) (Digital).cbz"),
    (item(C, "Lanternjaw #4"), "Lanternjaw.4.CBR-VALE"),
    (item(C, "Lanternjaw #4 - Jane Example"), "Lanternjaw #4 - Jane Example [CBZ]"),
    (item(C, "Lanternjaw Vol. 2"), "Lanternjaw v02 (2024).cbz"),
    # --- between the year and the tags: a language, a cut, a source
    *((item(M, "Some Film", 2024), f"Some.Film.2024.{words}.1080p") for words in (
        "SPANISH", "Directors.Cut", "The.Final.Cut", "Ultimate.Edition", "Criterion.Collection", "HC.HDRip", "CAM", "MAX.WEB-DL",
        "iTALiAN.MD", "US", "PAL.DVD9", "3D.HSBS", "KORSUB", "Dublado", "Dual.Audio.Hindi.English", "Eng.Subs", "AKA.Otra.Pelicula")),
    (item(M, "Some Film", 2024), "Some.Film.2024.DVDRip.XviD.MP3"),
    (item(M, "Some Film", 2024), "Some.Film.2024.1080p.BluRay.FLAC"),
    # --- an article on one side only, with the year or the season
    (item(M, "The Matrix", 1999), "Matrix.1999.1080p"),
    (item(M, "Faro de papel", 2020), "El.Faro.de.papel.2020.1080p"),
    (item(S, "Some Show", 2024, "S02"), "The.Some.Show.S02.1080p"),
    # --- both names, known
    (item(M, "El faro inventado", 2019, tmdb="The Invented Lighthouse"),
     "The.Invented.Lighthouse.AKA.El.faro.inventado.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.AKA.Otra.Serie.2024.S02.1080p"),
    # --- seasons in words, and an episode by its number alone
    (item(S, "Some Show", 2024, "S02"), "Some Show Season Two 1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some Show Temporada Dos 1080p"),
    (item(S, "Some Show", 2024, None), "Some.Show.COMPLETE.SERIES.1080p"),
    (item(S, "Some Show", 2024, None), "Some Show Serie Completa 1080p"),
    (item(S, "Some Show", 2024, "S01", episode="S01E01"), "[KITE] Some Show - 01 [1080p].mkv"),
    # --- who reads it is not who wrote it
    (item(A, "The Quiet Pier - Jane Example"), "Jane Example - The Quiet Pier (read by Otto Sample) MP3"),
    (item(A, "The Quiet Pier - Jane Example"), "The Quiet Pier - Jane Example - Narrado por Otto Sample [MP3]"),
    (item(A, "The Quiet Pier"), "The Quiet Pier (Narrated by Otto Sample).m4b"),
    # --- months in the languages a magazine comes in
    *((item(Z, "Workshop Monthly - March 2025", 2025), f"Workshop Monthly - {month} 2025.pdf")
      for month in ("März", "Mars", "Marzo", "Março")),
    # --- music, and a type that could not be read
    (item(U, "The Paper Boats - Low Tide Sessions"), "The Paper Boats - Low Tide Sessions (2020) [FLAC]"),
    (item(U, "The Paper Boats - Low Tide Sessions"), "The_Paper_Boats-Low_Tide_Sessions-CD-FLAC-2020-KITE"),
    (item(X, "Some Thing", 2024), "Some.Thing.2024.1080p"),
]

OTHER = [
    # --- films: another title, a longer one, a sequel, a remake
    (item(M, "Some Film", 2024), "Some.Other.Film.2019.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.2.2024.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.II.2024.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.The.Return.2024.1080p"),
    (item(M, "Some Film", 2024), "Awesome.Some.Film.2024.1080p"),
    (item(M, "Some Film", 2024), "The.Making.of.Some.Film.2024.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.2019.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.2024.Part.2.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.S01.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.2024.S01E02.1080p"),
    (item(M, "Some Film", 2024), "Some.Films.2024.1080p"),
    (item(M, "Alien", 1979), "Aliens.1986.1080p"),
    (item(M, "Alien", 1979), "Alien.Romulus.2024.1080p"),
    (item(M, "Alien", 1979), "Alien.3.1992.1080p"),
    (item(M, "Blade Runner", 1982), "Blade.Runner.2049.2017.1080p"),
    (item(M, "Blade Runner"), "Blade.Runner.2049.1080p"),
    (item(M, "Wonder Woman", 2017), "Wonder.Woman.1984.2020.1080p"),
    (item(M, "Wonder Woman 1984", 2020), "Wonder.Woman.2017.1080p"),
    (item(M, "Dune", 2021), "Dune.1984.1080p"),
    (item(M, "Dune", 2021), "Dune.Part.Two.2024.1080p"),
    (item(M, "Dune: Part Two", 2024), "Dune.Part.One.2021.1080p"),
    (item(M, "Rocky II", 1979), "Rocky.III.1982.1080p"),
    (item(M, "Unfriended", 2014), "Unfriended.Dark.Web.2018.1080p"),
    (item(M, "Midnight", 2021), "Midnight.Special.2016.1080p"),
    (item(M, "Nowhere", 1997), "Now.Here.2010.1080p"),
    (item(M, "Lumo", 2019, original="架空の灯台"), "架空の灯台2.2019.1080p"),
    (item(M, "The Good", 2006), "The.Good.German.Shepherd.2006.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.Trilogy.1080p"),
    # --- the title, but not the film or the book itself
    (item(M, "Some Film", 2024), "Some.Film.2024.Trailer.1080p"),
    (item(M, "Some Film", 2024), "Some.Film.OST.2024.FLAC"),
    (item(M, "Some Film", 2024), "Some Film (2024) [EPUB]"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S02.Extras.1080p"),
    (item(E, "The Quiet Pier"), "The.Quiet.Pier.2020.1080p.WEB-DL"),
    *((item(M, "Some Film", 2024), name) for name in (
        "Some.Film.2024.1080p.SAMPLE", "Some.Film.2024.1080p-SAMPLE.mkv", "[Sample] Some Film 2024 1080p", "Some.Film.2024.1080p.Parody")),
    # --- the title goes on after the year
    *((item(M, "Some Film", 2024), f"Some.Film.2024.{words}.1080p") for words in (
        "Reloaded", "The.Way.Home", "A.Kite.Fan.Edit", "and.Arrival", "XXX.Parody", "2", "Collection", "Behind.the.Scenes")),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.2024.The.Return.S02.1080p"),
    # --- a file of another kind
    *((item(kind, "Dune", 2021, season), f"Dune.2021.{end}") for kind, season in ((M, None), (S, "S01"))
      for end in ("EPUB", "pdf", "m4b", "mp3", "cbz")),
    *((item(kind, title), f"{title}{end}") for kind, title in (
        (E, "Frank Herbert - Dune"), (A, "Frank Herbert - Dune"), (C, "Dune #1"), (Z, "Dune Monthly #1"), (U, "Dune - Dune"))
      for end in (".mkv", ".mp4", ".avi")),
    (item(E, "Frank Herbert - Dune"), "Frank Herbert - Dune.m4b"),
    (item(A, "Frank Herbert - Dune"), "Frank Herbert - Dune.epub"),
    # --- the other name says it is something else, or no year says it is this one
    (item(M, "Some Film", 2024), "Some Film XXX Parody AKA Some Film 2024 1080p"),
    (item(M, "Some Film", 2024), "Fan Edit AKA Some Film 2024 1080p"),
    (item(M, "Some Film", 2024), "Trailer AKA Some Film 2024"),
    (item(M, "Some Film", 2024), "Otra Pelicula AKA Some Film 1080p"),
    (item(M, "Some Film", 2024), "Some Film AKA Otra Pelicula 1080p"),
    (item(M, "Some Film", 2024), "Otra Pelicula AKA Some Film 2010 1080p"),
    (item(M, "El faro inventado", 2019, tmdb="The Invented Lighthouse"), "El faro inventado AKA Het Andere Huis 2019 1080p"),
    (item(M, "El faro inventado", 2019, tmdb="The Invented Lighthouse"), "Het Andere Huis AKA The Invented Lighthouse 2019 1080p"),
    # --- an article, and nothing else that agrees
    (item(M, "The Matrix", 1999), "Matrix.1080p"),
    (item(M, "The Matrix", 1999), "Matrix.2000.1080p"),
    (item(M, "The Father", 2020), "A.Father.2020.1080p"),
    (item(S, "The Some Show", 2024), "Some.Show.Complete.1080p"),
    # --- series: another season, an episode, a part, a remake
    (item(S, "Fargo", 2014), "Fargo.2014.1080p"),
    (item(S, "Some Show", 2024, None), "Some.Show.1080p.WEB-DL"),
    (item(S, "Some Show", 2024, "S02"), "Some Show Season Three 1080p"),
    (item(S, "Some Show", 2024, "S01"), "[KITE] Some Show - 01 [1080p]"),
    (item(S, "Some Show", 2024, None), "[KITE] Some Show - 01 [1080p]"),
    (item(S, "Some Show", 2024, "S01", episode="S01E01"), "[KITE] Some Show - 02 [1080p]"),
    (item(S, "Some Show", 2024, "S02", episode="S02E01"), "[KITE] Some Show - 01 [1080p]"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S01.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S02E05.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S02E01-E04.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some Show 2x05 720p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S02.Part.1.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.1080p.WEB-DL"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.Complete.Series.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.Origins.S02.1080p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.S03-S05.1080p"),
    (item(S, "Some Show", 2024, "S01-S03 S05"), "Some.Show.S01.1080p"),
    (item(S, "Some Show", 2024, "S02", episode="S02E05"), "Some.Show.S02E06.1080p"),
    (item(S, "Some Show", 2024, None), "Some.Show.S01E01.1080p"),
    (item(S, "Some Show", 2005, "S02"), "Some.Show.UK.S02.720p"),
    (item(S, "Some Show", 2024, "S02"), "Some.Show.2001.S02.720p"),
    # --- books and audiobooks: another author, a sequel, a companion
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier - Otto Sample [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "Jane Example - The Loud Pier [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier at Night - Jane Example [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "Jane Example - The Quiet Pier - The Loud Pier.epub"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier: Study Guide - Jane Example.epub"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier 2 - Jane Example.epub"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier - The Return - Jane Example.epub"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier (2020) - Otto Sample [EPUB]"),
    (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier [EPUB] - Otto Sample"),
    (item(E, "The Quiet Pier"), "The Quiet Pier (2020) - The Return [EPUB]"),
    (item(E, "Dune - Frank Herbert"), "Dune Messiah - Frank Herbert [EPUB]"),
    (item(E, "Dune - Frank Herbert"), "Frank.Herbert.Dune.Messiah.EPUB"),
    (item(E, "The Quiet Pier"), "The Quiet Pier - The Return [EPUB]"),
    (item(E, "Copper Hill"), "Copper Hill - Box Set"),
    (item(E, "Harbour Cycle"), "Harbour Cycle (Book 2) - Jane Example.epub"),
    (item(A, "The Quiet Pier - Jane Example"), "The Loud Pier - Jane Example [M4B]"),
    (item(A, "The Quiet Pier"), "The Quiet Pier Read by Candle Light [M4B]"),
    (item(A, "The Quiet Pier - Jane Example"), "The Quiet Pier - Otto Sample (Narrated by Jane Example) [M4B]"),
    # --- magazines and comics: another issue
    *((item(Z, "Workshop Monthly - March 2025", 2025), f"Workshop Monthly - {month} 2025.pdf")
      for month in ("Avril", "Mai", "Maggio", "Dezember")),
    (item(Z, "Workshop Monthly - Octubre", 2026), "Workshop Monthly - Octubre 2025 [PDF]"),
    (item(Z, "Workshop Monthly - Octubre", 2026), "Workshop Monthly - November 2026 [PDF]"),
    (item(Z, "Workshop Monthly - Octubre", 2026), "Workshop Monthly Extra - October 2026 [PDF]"),
    (item(Z, "Workshop Monthly Nº 256"), "Workshop Monthly #257 PDF"),
    (item(Z, "Workshop Monthly 2025-03", 2025), "Workshop.Monthly.2025.04.PDF"),
    (item(Z, "Trail Weekly 14 March 2025", 2025), "Trail.Weekly.2025.03.21.PDF"),
    (item(Z, "Workshop Monthly", 2025), "Workshop.Monthly.2025.04.PDF"),
    (item(C, "Lanternjaw #4"), "Lanternjaw 005 (2024) (Digital).cbz"),
    (item(C, "Lanternjaw #4 - Jane Example", 2024), "Lanternjaw #4 - Jane Example (2010) [CBZ]"),
    (item(C, "Lanternjaw #4"), "Lanternjaw 001-012 (2024).cbz"),
    (item(C, "Lanternjaw #4"), "Lanternjaw.CBR-VALE"),
    (item(C, "Lanternjaw #4 - Jane Example"), "Lanternjaw #4 - Otto Sample [CBZ]"),
    # --- music, and a type that could not be read
    (item(U, "The Paper Boats - Low Tide Sessions"), "The Paper Boats - High Tide Sessions [FLAC]"),
    (item(U, "The Paper Boats - Low Tide Sessions"), "Otto Sample - Low Tide Sessions [FLAC]"),
    (item(X, "Some Thing", 2024), "Some.Other.Thing.2024.1080p"),
]


def asked(post, title="Some Show", year=2024, season=None):
    """The show a post asks for, with the day or the episode its text names."""
    return item(S, title, year, season, episode=episode_asked(season, post))


FILM, SHOW = item(M, "Some Film", 2024), item(S, "Some Show", 2024)
S01, S02 = item(S, "Some Show", 2024, "S01"), item(S, "Some Show", 2024, "S02")
DAY = asked("Some Show 2024.03.15 1080p\n\nPosted 2024-03-20")
DAY_IN_TITLE = asked("Some Show 2024-05-12 1080p", "Some Show 2024-05-12", None)
LONG_RUNNING = asked("Some Show S01E1071", season="S01")
PIER, HEARD = item(E, "The Quiet Pier - Jane Example"), item(A, "The Quiet Pier - Jane Example")
NUMBERED = item(Z, "Workshop Monthly Nº 256")
MONTHLY = item(Z, "Workshop Monthly - March 2025", 2025)
VOLUME, ISSUE = item(C, "Lanternjaw Vol. 2"), item(C, "Lanternjaw #4")

FITS += [(wanted, name) for wanted, names in (
    # --- who made it, straight after the year
    (item(M, "Her", 2013), ["Her.2013-NOGRP"]),
    (item(M, "Whiplash", 2014), ["Whiplash.2014-KITE.1080p.BluRay"]),
    (FILM, [
        "Some.Film.2024-KiTE", "Some.Film.(2024)-KITE.mkv", "Some.Film.2024.REAL.PROPER.1080p.WEB",
        "Some.Film.2024.PROPER.REAL.1080p", "Some Film (2024) (ES) 1080p", "Some Film [ES] (2024) 1080p",
        "Some Film (2024) Spanish Edition 1080p", "Some.Film.2024.HQ.1080p", "Some.Film.2024.HC.1080p",
        "Some.Film.2024.1080p.mp3",
    ]),
    # --- a daily show, by its day
    (DAY, [
        "Some.Show.2024.03.15.1080p.WEB.h264-KITE", "Some Show 2024-03-15 720p",
        "Some.Show.2024.03.15.Guest.Name.1080p.WEB",
    ]),
    (DAY_IN_TITLE, ["Some.Show.2024.05.12.1080p.WEB", "Some Show 2024-05-12 720p"]),
    (LONG_RUNNING, ["[KITE] Some Show - 1071 [1080p].mkv"]),
    (SHOW, [
        "[KITE] Some Show (01-26) [1080p]", "[KITE] Some Show [Batch] [1080p]", "[KITE] Some Show [1080p][Batch]",
        "Some.Show.2024.Mini-Series.1080p",
    ]),
    (S01, ["[KITE] Some Show (01-26) [1080p]", "[KITE] Some Show - 01-12 [1080p]"]),
    # --- what a book, a magazine or a comic adds
    (PIER, [
        "The Quiet Pier - Jane Example (True PDF)", "The.Quiet.Pier.Jane.Example.2020.True.PDF",
        "The Quiet Pier (ES) - Jane Example.epub", "The Quiet Pier - Jane Example (Spanish Edition).epub",
        "The Quiet Pier - Jane Example [HQ PDF]", "The Quiet Pier - Jane Example (HC) (2020).epub",
    ]),
    (HEARD, ["Jane Example - The Quiet Pier (Hörbuch).mp3", "Jane Example - The Quiet Pier Hoerbuch MP3"]),
    (NUMBERED, ["Workshop Monthly Nr. 256 PDF", "Workshop Monthly Nr 256 True PDF"]),
    (MONTHLY, [
        "Workshop Monthly - March 2025 HQ PDF", "Workshop Monthly - March 2025 (ES) [PDF]",
        "Workshop Monthly March 2025 Spanish Edition PDF",
    ]),
    (VOLUME, ["Lanternjaw v02 (2024) TPB.cbz", "Lanternjaw Vol 2 HC.cbr"]),
    (ISSUE, ["Lanternjaw 004 (2024) (HQ).cbz"]),
    (item(C, "Marco #4"), ["Marco #4.cbz"]),
) for name in names]

OTHER += [(FILM, f"Some.Film.2024.1080p.{end}") for end in "exe msi bat cmd scr com lnk apk dmg js vbs".split()]
OTHER += [(wanted, name) for wanted, names in (
    (PIER, [
        "The Quiet Pier - Jane Example.exe", "The Quiet Pier 2 - Jane Example (True PDF)",
        "The Quiet Pier - Otto Sample (Spanish Edition).epub",
    ]),
    (HEARD, ["The Quiet Pier - Jane Example.scr", "Jane Example - The Loud Pier (Hörbuch).mp3"]),
    (item(U, "The Paper Boats - Low Tide Sessions"), ["The Paper Boats - Low Tide Sessions.exe"]),
    (item(M, "The Matrix", 1999), ["The.Matrix.1999-Reloaded.1080p", "The Matrix 1999 - RELOADED 1080p"]),
    (item(M, "Dune", 2021), ["Dune.2021-II.1080p"]),
    (item(M, "Some Film"), ["Some.Film.Greek.2024.1080p"]),
    (FILM, [
        "Some.Film.2024-PARODY.1080p", "Some.Film.2024-SAMPLE.mkv", "Some.Film.2024-S01.1080p",
        "Some.Film.2024.The.Real.Story.1080p", "Some.Film.2024.03.15.1080p", "Some Film Batch 2024 1080p",
    ]),
    (DAY, [
        "Some.Show.2024.03.16.1080p", "Some.Show.2023.03.15.1080p", "Some.Show.2024.1080p", "Some.Show.S01.1080p",
        "Some.Show.2024.Complete.1080p", "Some.Other.Show.2024.03.15.1080p", "Some.Show.2024.03.20.1080p",
    ]),
    (DAY_IN_TITLE, ["Some.Show.2024.05.13.1080p"]),
    (SHOW, ["Some.Show.2024.03.15.1080p", "[KITE] Some Show [1080p]"]),
    (LONG_RUNNING, ["[KITE] Some Show - 1072 [1080p]", "[KITE] Some Show - 2024 [1080p]"]),
    (S01, [
        "[KITE] Some Show - 1071 [1080p]", "[KITE] Some Show (02-26) [1080p]", "[KITE] Some Show (01-03) [1080p]",
    ]),
    (S02, [
        "Some.Show.S02.1080p.msi", "Some.Show.2024.03.15.1080p", "Some.Show.S02.2024.03.15.1080p",
        "[KITE] Some Show (01-26) [1080p]", "[KITE] Some Show [Batch]",
    ]),
    (NUMBERED, ["Workshop Monthly Nr. 257 PDF"]),
    (MONTHLY, ["Workshop Monthly - April 2025 (ES) [PDF]"]),
    (VOLUME, ["Lanternjaw v03 (2024) TPB.cbz", "Lanternjaw Vol 2 - The Return TPB.cbz"]),
    (ISSUE, ["Lanternjaw 004.exe", "Lanternjaw 001-012 (2024) TPB.cbz"]),
) for name in names]

# --- two spellings of a part, and of the whole series
FITS += [
    (item(M, "Kill Bill: Vol. 1", 2003), "Kill.Bill.Volume.1.2003.1080p"),
    (item(M, "Kill Bill Volume 2", 2004), "Kill.Bill.Vol.II.2004.1080p"),
    (item(M, "Dune: Part One", 2021), "Dune.Parte.1.2021.1080p"),
    (item(E, "Harbour Cycle Book 2 - Jane Example"), "Harbour Cycle Libro 2 - Jane Example.epub"),
    *((S02, f"Some.Show.{words}.S01-S05.1080p") for words in (
        "Complete.Series", "Complete.Collection", "All.Seasons", "Box.Set", "Todas.las.Temporadas")),
]
# Each is one word, one number or one name away from what was asked for.
LOOKALIKES = [(wanted, name) for wanted, names in (
    # sequels
    (item(M, "Toy Story", 1995), ["Toy.Story.2.1995.1080p"]),
    (item(M, "Toy Story 3", 2010), ["Toy.Story.4.2010.1080p"]),
    (item(M, "Paddington", 2014), ["Paddington.2.2014.1080p"]),
    (item(M, "Top Gun", 1986), ["Top.Gun.Maverick.1986.1080p"]),
    (item(M, "The Matrix", 1999), ["The.Matrix.Reloaded.1999.1080p", "Matrix.Resurrections.1999.1080p"]),
    (item(M, "Gladiator", 2000), ["Gladiator.II.2000.1080p"]),
    # other parts and volumes
    (item(M, "Kill Bill Vol. 1", 2003), [
        "Kill.Bill.Volume.2.2004.1080p", "Kill.Bill.Volume.II.2003.1080p", "Kill.Bill.Part.1.2003.1080p", "Kill.Bill.2003.1080p"]),
    (item(M, "Dune: Part One", 2021), ["Dune.Parte.2.2021.1080p", "Dune.Parte.Dos.2021.1080p", "Dune.Vol.1.2021.1080p"]),
    (item(M, "The Godfather Part II", 1974), ["The.Godfather.Parte.III.1974.1080p", "The.Godfather.1974.1080p"]),
    (item(M, "Nymphomaniac: Vol. I", 2013), ["Nymphomaniac.Volumen.II.2013.1080p"]),
    (item(M, "Mesrine Part 1", 2008), ["Mesrine.Parte.2008.1080p"]),
    # remakes
    (item(M, "The Fly", 1986), ["The.Fly.1958.1080p", "Fly.1958.1080p"]),
    (item(M, "Suspiria", 1977), ["Suspiria.2018.1080p"]),
    (item(M, "1984", 1984), ["1984.1956.1080p"]),
    (item(S, "Battlestar Galactica", 2004, "S01"), ["Battlestar.Galactica.1978.S01.1080p"]),
    (item(S, "The Office", 2005, "S02"), ["The.Office.UK.S02.1080p"]),
    # other seasons, and films that go by the name of a series
    (item(S, "The Sopranos", 1999, "S01"), ["Sopranos.S02.1080p", "Sopranos.1080p", "The.Sopranos.Complete.Collection.S02-S06.1080p"]),
    (item(S, "The Wire", 2002, "S02"), ["The.Wire.Complete.Collection.1080p", "The.Wire.All.Seasons.1080p", "The.Wire.T02.1080p"]),
    (item(S, "Batman", 1966), ["Batman.Complete.Collection.1080p", "Batman.Box.Set.1080p", "Batman.1080p.Complete.Collection"]),
    (item(M, "Police Academy", 1984), ["Police.Academy.Complete.Collection.1984.1080p"]),
    # books: another volume, another author, the author's other book
    (item(E, "Mistborn Book 1 - Brandon Sanderson"), ["Mistborn Libro 2 - Brandon Sanderson.epub"]),
    (item(E, "Dune - Frank Herbert"), ["Dune - Brian Herbert.epub", "Frank Herbert - Children of Dune.epub"]),
    (item(E, "The Stranger - Albert Camus"), ["The Stranger - Harlan Coben.epub"]),
    (item(E, "Emma - Jane Austen"), ["Emma - Alexander McCall Smith.epub"]),
    (item(E, "It - Stephen King"), ["It - Alexa Chung.epub"]),
) for name in names]
OTHER += LOOKALIKES
# Without a number after it, the word is one of the title's own.
OTHER.append((item(M, "Green Book", 2018), "Green.Libro.2018.1080p"))


class FitsTable(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(settings, "_config", Config.model_validate({}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_release_of_the_title_fits(self) -> None:
        for wanted, name in FITS:
            with self.subTest(wanted=wanted.title, season=wanted.episode or wanted.season, name=name):
                self.assertEqual(fits(name, wanted), (True, ""))

    def test_a_box_set_that_was_asked_for_fits(self) -> None:
        self.assertEqual(fits("Copper Hill - Box Set", item(E, "Copper Hill - Box Set")), (True, ""))

    def test_a_release_of_anything_else_does_not_and_says_why(self) -> None:
        for wanted, name in OTHER:
            with self.subTest(wanted=wanted.title, season=wanted.episode or wanted.season, name=name):
                ok, why = fits(name, wanted)
                self.assertFalse(ok)
                self.assertTrue(why)

    def test_the_reason_says_what_was_found(self) -> None:
        for wanted, name, why in (
            (item(M, "Some Film", 2024), "Some.Film.2019.1080p", "it is from 2019, not 2024"),
            (item(M, "Some Film", 2024), "Some.Film.S01.1080p", "it is a series"),
            (item(M, "Some Film", 2024), "Other.2024.1080p", "it is another title"),
            (item(S, "Some Show", None, "S02"), "Some.Show.S01.1080p", "it is S01, without S02"),
            (item(S, "Some Show", None, "S02"), "Some.Show.1080p", "it does not name S02"),
            (item(S, "Some Show", 2024), "Some.Show.2024.1080p", "it does not say that it is a series"),
            (item(M, "Some Film", 2024), "Some.Film.2024.epub", "it is a book"),
            (item(M, "Some Film", 2024), "Some.Film.2024.mp3", "it is sound only"),
            (item(E, "Dune"), "Dune.mkv", "it is a video"),
            (item(S, "Some Show", None, "S02"), "Some.Show.S02E05.1080p", "it is one episode (S02E05), not the season"),
            (item(E, "The Quiet Pier - Jane Example"), "The Quiet Pier - Otto Sample", "it is by Otto Sample, not Jane Example"),
            (item(C, "Lanternjaw #4"), "Lanternjaw #5 [CBZ]", "it is another issue"),
            (FILM, "Some.Film.2024.1080p.exe", "it is a program"),
            (DAY, "Some.Show.2024.03.16.1080p", "it does not name 2024-03-15"),
        ):
            with self.subTest(name=name):
                self.assertEqual(fits(name, wanted), (False, why))

    def test_what_a_post_asks_for_beside_its_season(self) -> None:
        for season, post, expected in (
            ("S02", "Some Show S02E05", "S02E05"),
            ("S02", "Some Show S02 complete, S02E05 extra", None),
            (None, "Some.Show.2024.03.15.1080p", "2024-03-15"),
            (None, "Some Show 2024\n\nPosted 2024-03-15", None),
            (None, "Some Show 15/03/2024", None),
            (None, "[Group] Some Show - 05 [1080p]", "E05"),
            ("S02", "Some Show S02 2024.03.15", None),
        ):
            with self.subTest(post=post):
                self.assertEqual(episode_asked(season, post), expected)

    def test_a_name_with_nothing_to_read_is_said_as_such(self) -> None:
        for name in (None, "", " .-. ", "???", "Some.Film.2024." + "x" * 300):
            with self.subTest(name=name):
                self.assertEqual(fits(name, item(M, "Some Film")), (False, UNREADABLE))

    def test_every_release_the_demo_generates_fits_its_item(self) -> None:
        pairs = [
            (wanted, release["title"])
            for wanted in demo.build(datetime(2026, 10, 1, tzinfo=timezone.utc)).items
            for search in wanted.torrent_searches for release in search.prowlarr_results
        ]
        self.assertGreater(len(pairs), 40)
        for wanted, name in pairs:
            with self.subTest(wanted=wanted.title, name=name):
                self.assertEqual(fits(name, wanted), (True, ""))

    def test_a_name_fits_the_item_that_was_read_from_it(self) -> None:
        """A post that is only a link is named by the torrent it links to."""
        for _wanted, name in FITS:
            title, year, season = ingest.split_release_name(name)
            if _wanted.media_type not in (M, S) or year is None or "AKA" in name or "(The" in name:
                continue
            if name.startswith("www."):
                continue  # A site: `split_release_name` reads another title there.
            read = item(S if season else _wanted.media_type, title, year, season, episode=episode_asked(season, name))
            with self.subTest(name=name, read=(title, year, season)):
                self.assertEqual(fits(name, read), (True, ""))
        parsed = parse_message("Some.Show.S02.1080p.WEB-DL.x264-KITE", ())
        self.assertEqual(fits("Some.Show.S02.1080p.WEB-DL.x264-KITE", item(S, parsed.title, parsed.year, parsed.season)), (True, ""))

    def test_the_longest_name_is_read_in_no_time(self) -> None:
        """Whoever made the torrent chose its name."""
        size = 240
        for piece in ("a", "a ", "s01", "s01e01", "(", "[a] ", "a - ", "2019 ", "i.", "aka ", "spanish ", "1-", "e1 ", "#1 "):
            name = (piece * size)[:size]
            for kind in (M, S, E, C, Z):
                with self.subTest(piece=piece, kind=kind):
                    start = time.perf_counter()
                    fits(name, item(kind, "a a - a", 2019, "S01"))
                    fits(f"Some Film {name}", item(kind, "Some Film", 2019, "S01"))
                    self.assertLess(time.perf_counter() - start, 1)


class TooSmallTests(unittest.TestCase):
    def test_the_floor_of_each_type(self) -> None:
        mib = 1024 * 1024
        for kind, floor in ((M, 50), (S, 15), (A, 5)):
            with self.subTest(kind=kind):
                self.assertTrue(too_small(floor * mib - 1, kind))
                self.assertFalse(too_small(floor * mib, kind))
                self.assertFalse(too_small(0, kind), "an unknown size is not a small one")
        for kind in (E, Z, C, U, X):
            self.assertFalse(too_small(1, kind))


if __name__ == "__main__":
    unittest.main()
