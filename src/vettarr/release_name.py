"""The title, year and season in the name of a video release.

One reader for both ways a name comes in: intake (a torrent's name, a
magnet's, a typed line) and the parser (the release line of a post).
``read_release_name`` answers only for a name that says it is a video. For
anything else (a book, a typed title, a note) it returns None, and the caller
reads the text by its own rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

FILE_EXT = re.compile(r"\.(torrent|mkv|mp4|avi|epub|pdf|mobi|azw3|cbz|cbr|m4b|mp3|flac)$", re.IGNORECASE)
_VIDEO_EXT = re.compile(r"\.(?:mkv|mp4|avi)$", re.IGNORECASE)

# The patterns below read a name whose dots and underscores are spaces.
#
# A quality, a source or a codec. One of them makes a name a video release's.
_VIDEO = (
    r"\d{3,4}[pi]|4K|UHD|WEB[\s-]?DL|WEB[\s-]?Rip|Blu[\s-]?Ray|BDRip|BRRip|HDTV|DVDRip|HDRip|REMUX"
    r"|[xh]\s?26[45]|HEVC"
)
_VIDEO_TAG = re.compile(rf"(?<!\w)(?:{_VIDEO})(?!\w)", re.IGNORECASE)
# These end a title too, but do not say what the file is.
_END = re.compile(rf"(?<!\w)(?:{_VIDEO}|AMZN|DSNP|HMAX|ATVP|AVC|AV1|HDR\d*)(?!\w)", re.IGNORECASE)
# Tags that are also words of titles ("The Pack", "The Proper Man"): they end
# a title only after its year. A season or a quality has ended it already.
_LOOSE = re.compile(
    r"(?<!\w)(?:WEB|NF|DV|MULTI|DUAL|PROPER|REPACK|COMPLETE|PACK|REMASTERED|RESTORED|EXTENDED|UNCUT|UNRATED)(?!\w)",
    re.IGNORECASE,
)
_BOOK_TAG = re.compile(r"(?<!\w)(?:EPUB|PDF|MOBI|AZW3?|CB[ZR7]|M4B)(?!\w)", re.IGNORECASE)
# "S02", "S02E05", "S01-S03" and "S2", then "2x05" (never "1920x1080"), then "Season 2".
_SEASON = re.compile(
    r"(?<!\w)(?:S(\d{2})(?!\d)|S(\d)(?=E\d|(?!\w))|(\d{1,2})x\d{2}(?!\w)"
    r"|(?P<word>Seasons?|Temporadas?)[\s-]*(\d{1,2})(?!\w))",
    re.IGNORECASE,
)
_SCENE_SEASON = re.compile(r"(?<!\w)S\d{2}(?!\d)", re.IGNORECASE)
# "2024", "(2024)", and "2019-2021", which counts as its first year.
_YEAR = re.compile(r"(\()?(?<!\w)((?:19|20)\d{2})(?!\w)(?:[-–](?:19|20)\d{2}(?!\w))?\)?")
_FIRST_WORD = re.compile(r"[^\W_]+")
_SEPARATORS = str.maketrans("._", "  ")


def drop_bracketed(text: str, pair: str, instead: str) -> str:
    """``text`` with every ``[...]`` or ``(...)`` replaced; ``pair`` is the two brackets.

    What follows the last closing bracket holds no pair. It is left out of
    the search, which would run to the end of the text from every open one.
    """
    end = text.rfind(pair[1]) + 1
    return re.sub(rf"\{pair[0]}[^\{pair[1]}]*\{pair[1]}", instead, text[:end]) + text[end:]


@dataclass(frozen=True)
class ReleaseName:
    title: str | None
    year: int | None = None
    #: The first season it names, as "S02".
    season: str | None = None
    #: The season is written as words. "Open Season 2" is a film.
    season_in_words: bool = False


def read_release_name(name: str, *, video: bool | None = None, seasons: bool = True) -> ReleaseName | None:
    """What a video release's name says, or None when it does not say it is one.

    The title ends at the last year before the first quality, source, codec or
    season; with no year there, at that tag. The word a name opens with is
    always the title's ("2012", "1917"), and a year still to come is a word of
    it ("Blade Runner 2049").

    ``video`` is what the caller knows of the files: True makes any name a
    video's, False none. ``seasons=False`` reads the name as a film's, so that
    a season is more of the title.
    """
    if video is False:
        return None
    name = name.strip()
    stem = FILE_EXT.sub("", name)
    words = stem.translate(_SEPARATORS)
    if not video:
        if _BOOK_TAG.search(name.translate(_SEPARATORS)):
            return None
        scene = not re.search(r"\s", stem) and _SCENE_SEASON.search(words)
        if not (_VIDEO_EXT.search(name) or _VIDEO_TAG.search(words) or scene):
            return None

    # What stands in square brackets is never the title, but may be the season.
    shown = drop_bracketed(stem, "[]", " ")
    text = shown.translate(_SEPARATORS)
    first = _FIRST_WORD.search(text)
    if first is None:
        return None

    def after_first(pattern: re.Pattern[str]) -> re.Match[str] | None:
        return pattern.search(text, first.end())

    season = after_first(_SEASON) if seasons else None
    ends = [m.start() for m in (after_first(_END), season) if m]
    latest = date.today().year + 2
    years = [m for m in _YEAR.finditer(text, first.end()) if int(m[2]) <= latest]
    if years and (loose := _LOOSE.search(text, years[0].end())) is not None:
        ends.append(loose.start())
    end = min(ends, default=len(text))

    before = [m for m in years if m.start() < end]
    # A year in brackets is meant as the year, whatever number follows it.
    year = next((m for m in before if m[1]), before[-1] if before else None)
    title = shown[: year.start() if year else end].strip()
    if year is None and season is None and years:
        year = years[0]  # "Some.Film.BluRay.2024.1080p"
    # In a name with spaces a dot belongs to its word: "Mr. Nobody".
    title = title.replace("_", " ") if re.search(r"\s", title) else title.translate(_SEPARATORS)
    title = re.sub(r"\s+", " ", title).strip(" -–").rstrip(" -–([,")

    if season is None and seasons:
        season = _SEASON.search(" ".join(re.findall(r"\[([^\]]*)\]", words[: words.rfind("]") + 1])))
    return ReleaseName(
        title or None,
        int(year[2]) if year else None,
        f"S{int(next(n for n in season.group(1, 2, 3, 5) if n)):02d}" if season else None,
        bool(season and season["word"]),
    )
