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
VIDEO_EXT = re.compile(r"\.(?:mkv|mp4|avi)$", re.IGNORECASE)

# The words of release names. Everything that reads one builds on these.
SOURCE = r"WEB[\s._-]?DL|WEB[\s._-]?Rip|Blu[\s._-]?Ray|BDRip|BRRip|HDTV|DVDRip|HDRip|REMUX"
DIMENSIONS = r"\d{3,4}x\d{3,4}"
# A quality, a source or a codec. One of them makes a name a video release's.
_VIDEO = rf"\d{{3,4}}[pi](?:\d\d)?|4K|UHD|{SOURCE}|[xh][\s.]?26[45]|HEVC"
# These end a title too, but do not say what the file is.
TAGS = r"AMZN|DSNP|HMAX|ATVP|AVC|AV1|HDR\d*"
# Tags that are also words of titles ("The Pack", "The Proper Man"): they end
# a title only after its year. A season or a quality has ended it already.
VIDEO_WORDS = "WEB|NF|DV"
EDITION_WORDS = "MULTI|DUAL|PROPER|REPACK|COMPLETE|PACK"
BOOK_FORMATS = "EPUB|PDF|MOBI|AZW3?|CB[ZR7]|M4B"
# "2x05", never an aspect ratio.
_EPISODE_X = r"(?!16x(?:09|10)|21x09)\d{1,2}x\d{2}"
# One episode, in a text as it is written.
EPISODE = re.compile(rf"(?<![^\W_])(?:[ST]\d{{1,2}}\s*E\d{{1,3}}|{_EPISODE_X})(?![^\W_])", re.IGNORECASE)

BOOK_TAG = re.compile(rf"(?<![^\W_])(?:{BOOK_FORMATS})(?![^\W_])", re.IGNORECASE)
VIDEO_TAG = re.compile(rf"(?<![^\W_])(?:{_VIDEO})(?![^\W_])", re.IGNORECASE)

# The patterns below read a name whose dots and underscores are spaces.
_END = re.compile(rf"(?<!\w)(?:{_VIDEO}|{TAGS}|{DIMENSIONS})(?!\w)", re.IGNORECASE)
_LOOSE = re.compile(
    rf"(?<!\w)(?:{VIDEO_WORDS}|{EDITION_WORDS}|REMASTERED|RESTORED|EXTENDED|UNCUT|UNRATED)(?!\w)", re.IGNORECASE
)
_COUNT = {word: n for words in (
    "one two three four five six seven eight nine ten", "uno dos tres cuatro cinco seis siete ocho nueve diez",
) for n, word in enumerate(words.split(), 1)}
_NTH = {word: n for words in (
    "first second third fourth fifth sixth seventh eighth ninth tenth",
    "primera segunda tercera cuarta quinta sexta séptima octava novena décima",
) for n, word in enumerate(words.split(), 1)}
_NUMBERS = _COUNT | _NTH
# "S02", "S02E05", "S01-S03", "S2" and "T02", then "2x05", then the season in
# words: "Season 2", "Season Two", "2nd Season", "Second Season".
_SEASON = re.compile(
    rf"(?<!\w)(?:S(\d{{2}})(?!\d)|S(\d)(?=E\d|(?!\w))|T(\d{{2}})(?=E\d|(?!\w))|(?={_EPISODE_X}(?!\w))(\d{{1,2}})x"
    rf"|(?P<words>(?:Seasons?|Temporadas?)(?:[\s-]*(\d{{1,2}})|[\s-]+({'|'.join(_COUNT)}))(?!\w)"
    rf"|(?:(\d{{1,2}})(?:st|nd|rd|th|a|ª|º)|({'|'.join(_NTH)}))[\s-]+(?:Season|Temporada)(?!\w)))",
    re.IGNORECASE,
)
_WORDS = _SEASON.groupindex["words"]
_SCENE_SEASON = re.compile(r"(?<!\w)S\d{2}(?!\d)", re.IGNORECASE)
# "2024", "(2024)", and "2019-2021", which counts as its first year.
_YEAR = re.compile(r"(\()?(?<!\w)((?:19|20)\d{2})(?!\w)(?:[-–](?:19|20)\d{2}(?!\w))?\)?")
_YEAR_IN_SQUARE = re.compile(r"(?<=[^\W_])([\s._-]*)\[((?:19|20)\d{2})\]")
# The day of a daily show.
_DAY = re.compile(r"(?<!\w)((?:19|20)\d{2})[\s-](\d{2})[\s-](\d{2})(?!\w)")
# "[Group] Some Show - 05": the title and the episode.
_NUMBERED = re.compile(r"\s[-–]\s\d{2,3}(?:v\d)?$", re.IGNORECASE)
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
    #: It names a season, a day or an episode.
    series: bool = False


def _is_day(m: re.Match[str]) -> bool:
    try:
        date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return False
    return True


def read_release_name(name: str, *, video: bool | None = None, seasons: bool = True) -> ReleaseName | None:
    """What a video release's name says, or None when it does not say it is one.

    The title ends at the last year before the first quality, source, codec,
    season or day; with no year there, at that tag. The word a name opens with
    is always the title's ("2012", "1917"), and a year still to come is a word
    of it ("Blade Runner 2049").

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
        if BOOK_TAG.search(name):
            return None
        scene = not re.search(r"\s", stem) and _SCENE_SEASON.search(words)
        if not (VIDEO_EXT.search(name) or VIDEO_TAG.search(stem) or scene):
            return None

    # What stands in square brackets is never the title, but may be the year or the season.
    grouped = stem.startswith("[")
    stem = _YEAR_IN_SQUARE.sub(r"\1(\2)", stem)
    spaced = re.search(r"\s", drop_bracketed(stem, "[]", "").strip())
    shown = drop_bracketed(stem, "[]", " " if spaced else ".")
    if grouped:
        shown = shown.lstrip(" .")
    text = shown.translate(_SEPARATORS)
    first = _FIRST_WORD.search(text)
    if first is None:
        return None
    start = first.end()

    tag = _END.search(text, start)
    season = _SEASON.search(text, start) if seasons else None
    latest = date.today().year + 2
    years = [m for m in _YEAR.finditer(text, start) if int(m[2]) <= latest]
    # A day after the tags is when it was posted.
    days = _DAY.finditer(text, start, tag.start() if tag else len(text)) if seasons else ()
    day = next((m for m in days if _is_day(m)), None)
    if day is not None:
        years = [m for m in years if m.start() < day.start()]
    end = min((m.start() for m in (tag, season, day) if m), default=len(text))
    if years and (loose := _LOOSE.search(text, years[0].end(), end)) is not None:
        end = loose.start()

    before = [m for m in years if m.start() < end]
    # A year in brackets is meant as the year, whatever number follows it.
    year = next((m for m in before if m[1]), before[-1] if before else None)
    title = shown[: year.start() if year else _before_tags(text, start, end)].strip()
    if year is None and season is None and years:
        year = years[0]  # "Some.Film.BluRay.2024.1080p"
    # In a name with spaces a dot belongs to its word: "Mr. Nobody".
    title = title.replace("_", " ") if re.search(r"\s", title) else title.translate(_SEPARATORS)
    title = re.sub(r"\s+", " ", title).strip(" -–").rstrip(" -–([,")

    numbered = None
    if seasons and grouped and not (season or day or year):
        numbered = _NUMBERED.search(title)
        title = title[: numbered.start()] if numbered else title
    if season is None and seasons:
        season = _SEASON.search(" ".join(re.findall(r"\[([^\]]*)\]", words[: words.rfind("]") + 1])))
    number = next(n for i, n in enumerate(season.groups(), 1) if n and i != _WORDS) if season else None
    return ReleaseName(
        title or None,
        int(year[2]) if year else None,
        f"S{_NUMBERS.get(number.lower()) or int(number):02d}" if number else None,
        bool(season and season["words"]),
        bool(season or day or numbered),
    )


def _before_tags(text: str, start: int, end: int) -> int:
    """Where the title ends when "PROPER" stands right before the quality at ``end``.

    In capitals (or "MULTi") beside a title that is not, such a word is a tag; else it may be the title's last.
    """
    cut = end
    for m in reversed(list(_LOOSE.finditer(text, start, end))):
        if not m[0][:-1].isupper() or text[m.end(): cut].strip(" -"):
            break
        cut = m.start()
    return cut if any(c.islower() for c in text[:cut]) else end
