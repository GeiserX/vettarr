"""Whether a release name is the title that was checked.

``fits(name, item)`` answers (fits, why). It reads the name from its start:
one of the item's names, and then only what a release adds to a title (a
year, a season, tags). Any other word there makes it a longer title, so
another one. A doubt is a no: a person then decides, with ``why`` in front
of them.
"""

from __future__ import annotations

import functools
import itertools
import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from vettarr.checker import book_client
from vettarr.checker.folding import fold, written_names
from vettarr.checker.gather import posted_title
from vettarr.config import settings
from vettarr.language import MONTHS
from vettarr.models import MediaType
from vettarr.release_name import one_episode

_MIB = 1024 * 1024
# Under these a release cannot be what its name says.
_SMALLEST = {MediaType.MOVIE: 50 * _MIB, MediaType.SERIES: 15 * _MIB, MediaType.AUDIOBOOK: 5 * _MIB}

_READ_OR_HEARD = frozenset({
    MediaType.EBOOK, MediaType.AUDIOBOOK, MediaType.MAGAZINE, MediaType.COMIC, MediaType.MUSIC,
})

ANOTHER = "it is another title"
UNREADABLE = "its name could not be read"
# A file system stops at 255. Whoever made a torrent chose its name, and a
# longer one would only be slow to read.
_LONGEST_NAME = 255


def too_small(size: Any, media_type: MediaType) -> bool:
    """A size no real release of this type has. An unknown size (0) is not small."""
    return isinstance(size, int) and 0 < size < _SMALLEST.get(media_type, 0)


def fits(name: str | None, item: Any, *, copy: bool = False) -> tuple[bool, str]:
    """Whether a release of this name is the item, and why not when it is not.

    ``copy`` is for the duplicate check, never for a download: it asks whether the name may be a copy,
    so an article more or less, the season and the year of a series are no reason for a no.

    ``item`` is an ``ItemRef`` or a ``SearchItem``. Its ``episode`` says that
    the request asked for that episode, not for the season.
    """
    text = _prepared(name or "")
    if len(text) > _LONGEST_NAME or not fold(text):
        return False, UNREADABLE
    if _PROGRAM.search((name or "").rstrip(" .")):
        return False, "it is a program"
    file = _FILE.search((name or "").strip())
    kind, wanted = _KIND.get(file[1].lower()) if file else None, _WANTED.get(item.media_type)
    # A film's name may end in its sound: "Some.Film.1080p.FLAC".
    if kind and wanted and kind != wanted and not (kind == _SOUND and _PICTURE.search(_ascii_dashes(text))):
        return False, kind
    if item.media_type in _READ_OR_HEARD and _VIDEO_FILE.search(_ascii_dashes(text)):
        return False, _VIDEO
    if item.media_type in (MediaType.MAGAZINE, MediaType.COMIC):
        return _fits_issue(text, item)
    if item.media_type in (MediaType.EBOOK, MediaType.AUDIOBOOK, MediaType.MUSIC):
        return _fits_book(text, item)
    return _fits_video(text, item, copy)


def episode_asked(season: str | None, raw_text: str | None, title: str | None = None) -> str | None:
    """The episodes a post names, when it names no whole season: an item keeps only the season of "S02E05".

    "E05" is episode 5 of a season nobody knows: "[Group] Some Show - 05".
    """
    asked, text = _seasons(_ascii_dashes(season or "")), (raw_text or "").strip()
    # With no season it may be the day of a daily show. Further down, a day is when something was posted.
    named = _seasons(_ascii_dashes(text if asked else text.partition("\n")[0]))
    episodes = sorted((s, e) for s, e in named.episodes if s in asked.whole or (not asked and s > 99))
    if episodes and not named.whole:
        return " ".join(_called(*e) for e in episodes)
    one = one_episode(title, raw_text)
    if one is None or not one.startswith("E"):
        return one
    return f"S{min(asked.whole):02d}{one}" if asked.whole else one


def episode_of(item: Any) -> str | None:
    """``episode_asked`` for an item, by the title its post has: a match a person set gives it another."""
    return episode_asked(item.season, getattr(item, "raw_text", None), posted_title(item))


# --- reading words ----------------------------------------------------------

_VIDEO, _SOUND, _BOOK = "it is a video", "it is sound only", "it is a book"
_KIND = {
    extension: kind for kind, extensions in (
        (_VIDEO, "mkv mp4 avi m2ts wmv mov"), (_SOUND, "m4a m4b mp3 flac"),
        (_BOOK, "epub pdf mobi azw azw3 fb2 djvu cbz cbr cb7"),
    ) for extension in extensions.split()
}
_WANTED = {
    MediaType.MOVIE: _VIDEO, MediaType.SERIES: _VIDEO, MediaType.AUDIOBOOK: _SOUND, MediaType.MUSIC: _SOUND,
    MediaType.EBOOK: _BOOK, MediaType.MAGAZINE: _BOOK, MediaType.COMIC: _BOOK,
}
_EXTENSION = re.compile(rf"(?:[\s.]true)?\.(?:{'|'.join(_KIND)}|torrent|iso|zip|rar)$", re.IGNORECASE)
# ".epub", "[EPUB]", ".EPUB-KITE"
_FILE = re.compile(rf"[.\[(]({'|'.join(_KIND)})[\])]?(?:-\w+)?$", re.IGNORECASE)
_PROGRAM = re.compile(r"\.(?:exe|msi|bat|cmd|scr|com|lnk|apk|dmg|pkg|jse?|vb[es]?|wsf|hta|ps1|pif|jar)$", re.IGNORECASE)
# "(ES)": a language. "(US)" is not here: it may be another country's version.
_MARK = re.compile(r"[(\[](?:es|en|fr|de|it|pt|nl|pl|ru|ja|jp|ko|ca|sv|cs|hu|tr|zh)[)\]]", re.IGNORECASE)
_LETTERS = str.maketrans({
    "ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ß": "ss", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L",
    "ı": "i", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th", "²": " 2", "³": " 3", "™": "", "®": "", "©": "",
    "’": "'", "‘": "'", "`": "'", "´": "'",
})
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"})
_COUNT = {word: str(n) for n, words in enumerate((
    "one uno", "two dos", "three tres", "four cuatro", "five cinco", "six seis", "seven siete", "eight ocho",
    "nine nueve", "ten diez"), 1) for word in words.split()}
# "&" is dropped as punctuation, so the word is too.
_AND = frozenset(("and", "y", "und"))
# One word for each of these, in front of a number.
_MARKERS = {"volume": "vol", "volumen": "vol", "parte": "part", "libro": "book"}
_JOINERS = re.compile(r"(?<=\w)[-·•*](?=\w)")
# Where a word of a release name ends. An apostrophe is inside one.
_WORD = re.compile(r"[^\s\-._,:;!?¡¿()\[\]{}/\\|+&~…–—\"“”«»*#·•=【】]+")


def _prepared(text: str) -> str:
    text = unicodedata.normalize("NFC", text.strip().translate(_LETTERS))
    return _MARK.sub(" ", _EXTENSION.sub("", text)).replace("_", " ").strip()


def _token(word: str) -> str:
    if word.isascii() and word.isdigit():
        return str(int(word)) if len(word) < 5 else word
    if word in _COUNT:
        return _COUNT[word]
    if set(word) <= set("ivx"):
        return book_client._value(word) or word
    return word


def _join_letters(words: list[str]) -> list[str]:
    """"s w a t" is "swat": an acronym with its dots read as spaces."""
    out: list[str] = []
    for alone, run in itertools.groupby(words, lambda w: len(w) == 1 and w.isalpha()):
        out += ["".join(run)] if alone else run
    return out


@functools.lru_cache(maxsize=4096)
def _forms(text: str) -> frozenset[tuple[str, ...]]:
    """Every way the same words may be written: with or without a hyphen, an apostrophe, the dots of an acronym."""
    out = set()
    for hyphen, apostrophe, umlaut in itertools.product((" ", ""), (" ", ""), (False, True)):
        t = text.translate(_UMLAUTS) if umlaut else text
        words = fold(_JOINERS.sub(hyphen, t).replace("'", apostrophe)).split()
        for ws in (words, _join_letters(words)):
            kept = [w for w in ws if w not in _AND] or ws
            if kept:
                kept = [_token(w) for w in kept]
                out.add(tuple(
                    _MARKERS.get(w, w) if after.isdecimal() else w for w, after in zip(kept, [*kept[1:], ""], strict=True)))
    return frozenset(out)


def _same(a: str, b: str) -> bool:
    return bool(_forms(a) & _forms(b))


def _starts(text: str, name: str) -> Iterator[tuple[int, bool]]:
    """Where ``name`` ends when ``text`` starts with it, and whether only the spaces differ ("Spider Man", "Spiderman")."""
    wanted = _forms(name)
    if not wanted:
        return
    glued = {"".join(w) for w in wanted}
    longest = max(map(len, glued)) * 2 + 12
    for word in _WORD.finditer(text):
        forms = _forms(text[: word.end()])
        if forms & wanted:
            yield word.end(), True
        elif {"".join(f) for f in forms} & glued:
            yield word.end(), False
        if forms and min(len("".join(f)) for f in forms) > longest:
            return


# --- what a release adds to a title -----------------------------------------

_N = r"(?:\d{1,2}|one|two|three|four|five|six|i{1,3}|iv|v|vi{0,3}|uno|dos|tres)"
_YEAR = re.compile(r"(?:18[89]|19\d|20\d)\d(?!\w)")
# From one of these on, a name is all tags.
_TAG = re.compile(
    r"(?:\d{3,4}[pi]|4k|8k|[uf]hd|hd|sd|web(?=$|[\s-]+(?:dl|rip|\d{3,4}[pi]|[xh][\s-]?26|av1|hevc|hdr|flac|mp3|aac|epub))"
    r"|web-?dl|web-?rip|blu-?\s?ray|b[dr]-?(?:rip|remux|mux)|bd(?:25|50)?|microhd|hdtv|pdtv|dsr|tvrip|satrip|vhsrip"
    r"|dvd(?:rip|scr|[59])?|hdrip|hdcam|hdts|telesync|telecine|screener|remux|amzn|nf|dsnp|hmax|atvp|hulu|pcok"
    r"|[xh][\s-]?26[456]|hevc|avc|av1|xvid|divx|(?:8|10)[\s-]?bits?|hdr\d*|dolby|dv|e?ac3|aac|dts|ddp?\d?|truehd|atmos"
    r"|flac|mp3|opus|ogg|alac|\d{2,3}\s?kbps|epub|(?:true\s)?pdf|mobi|azw3?|fb2|djvu|cb[zr7]|m4[ab]|cd|vinyl)(?!\w)")
# Words a release puts between the title and those tags, languages and cuts of the film.
_LOOSE = re.compile(
    r"(?:(?:spanish|castellano|latino|english|french|german|italian|japanese|korean|russian|portuguese|nordic|swedish"
    r"|norwegian|danish|finnish|dutch|polish|hindi|catalan)(?:\sedition)?|espanol|ingles|eng|esp|spa|v[om]?s?e|vos?"
    r"|truefrench|vostfr|vff?|deutsch|italiano|ita|hq|hc|tpb|hoe?rbuch|multi\w*|dual(?:\saudio)?|dl|dubbed|subbed|subs?|subtitled|subtitulado|audio"
    r"|(?:(?:the\s)?(?:director'?\s?s|final|extended|theatrical|international)\s(?:cut|edition|version))|extended|unrated"
    r"|uncut|theatrical|uncensored|(?:\d+(?:st|nd|rd|th)\s)?(?:anniversary|special|collector'?\s?s|deluxe|limited|revised"
    r"|updated|expanded|unabridged|kindle|digital|illustrated)\sedition|(?:\d+(?:st|nd|rd|th)|first|second|third)\sedition"
    r"|remaster(?:ed)?|restored|criterion|imax|open\smatte|3d|hybrid|custom|proper|repack|rerip|internal|limited|retail"
    r"|complet[ea]|(?:mini|limited|tv)[\s-]?series|miniserie|full|pack|v\d|unabridged|audiobook"
    r"|audiolibro|ebook|digital|scan|deluxe|lp|ep)(?!\w)")
# The same, but only after the year: in front of it they may be words of a longer title.
_LOOSE_LATER = re.compile(
    r"(?:cam|ts|tc|hdtc|real|md|dc|dovi|v\so\ss(?:\se)?|pal|ntsc|redux|rip|colorized|criterion\scollection|cast|ing|ger|fra|jpn|kor|rus|por|hin"
    r"|turkish|arabic|thai|chinese|mandarin|cantonese|greek|czech|hungarian|romanian|ukrainian|hebrew|tamil|telugu|indonesian"
    r"|\w*subs?|legendado|\w*dub|dublado|doblad[ao]|lektor|(?:h|half|full)?[\s-]?(?:sbs|ou)"
    r"|(?:ultimate|diamond|platinum|alternate|rogue|producer'?\s?s)\s(?:cut|edition|version)"
    r"|(?:ma|ip|it|max|cr|stan|pmtp|hbo|now)(?=[\s-]web)|(?:tmdb|imdb|tvdb)(?:id)?[\s-]\w+)(?!\w)")
_WHOLE_SERIES = re.compile(
    r"(?:(?:the\s)?complete\s(?:series|collection)|(?:the\s)?(?:complete\s)?box[\s-]?set|all\s(?:the\s)?seasons"
    r"|(?:la\s)?(?:mini)?series?\scomplet[ea]|todas\slas\stemporadas|integrale)(?!\w)")
_BATCH = re.compile(r"batch(?!\w)")
_SERIES_WORD = re.compile(r"(?<!\w)(?:mini)?series?(?!\w)")
# "COMPLETE.BLURAY" is a whole disc, and "Complete Collection" a set, of films as well.
_COMPLETE = re.compile(r"(?<!\w)(?:batch|complet[ea])(?!\w|[\s-]+(?:uhd|blu|bd|dvd|box|collection))")
# A remake of another country bears the same name.
_COUNTRY = re.compile(r"(us|uk|au|nz)(?!\w)")
_AKA = re.compile(r"(?<=\S)[\s.(\[]+aka[\s.]+", re.IGNORECASE)
_ARTICLE = re.compile(r"^(?:the|an?|el|la|los|las)[\s.]+(?=\S)", re.IGNORECASE)
# "[Group] Some Show - 01 [1080p]"
_NUMBER_ONLY = re.compile(r"^\s+-\s+(\d{1,3}|(?!19|20)\d{4})(?:v\d)?(?!\w)")
# "Some Show (01-26)": all of a season, not its first few.
_ALL_EPISODES = re.compile(r"^[\s(\[-]+0*1\s?[-~]\s?[1-9]\d{1,2}(?![\w-])")
# "Some.Film.2024-KiTE": who made it, by its capitals. "2024-Reloaded" may be more of the title.
_GROUP = re.compile(r"(?:19|20)\d\d[)\]]?-(?![IVX]+\b)(\w*[A-Z]\w*[A-Z]\w*)")
_PART = re.compile(rf"(?<!\w)(?:part|parte|vol|volume|volumen)\s?{_N}(?!\w)")
_GAP = re.compile(r"[\s-]*")
_ANY_TAG = re.compile(rf"(?<!\w){_TAG.pattern}")
_EXTRA = re.compile(
    r"(?<!\w)(?:trailer|teaser|soundtrack|ost|featurettes?|making of"
    r"|sample|xxx|parod(?:y|ia)|fan[\s-]?(?:edit|made|film))(?!\w)")
# After the tags, these say that the release has them as well.
_EXTRA_FIRST = re.compile(r"(?<!\w)(?:extras?|bonus)(?!\w)")
_BOOK_FILE = re.compile(r"(?<!\w)(?:epub|pdf|mobi|azw3?|fb2|djvu|cb[zr7]|m4b)(?!\w)")
_VIDEO_FILE = re.compile(
    r"(?<!\w)(?:(?:480|576|720|1080|2160)[pi]|web-?rip|blu-?ray|bdrip|brrip|hdtv|hdrip|dvdrip|xvid|hevc|[xh]\s?26[45])(?!\w)")
_PICTURE = re.compile(rf"{_VIDEO_FILE.pattern}|(?<!\w)(?:web(?:-?dl)?|dvd\d?|remux)(?!\w)")

_WHOLE = re.compile(r"(?<!\w)(?:s\d{1,2})+(?:-s?\d{1,2})?(?!\w)")
_SEASON_WORDS = "season|seasons|temporada|temporadas|temp|saison|staffel|stagione|series"
_NTH = rf"(\d{{1,2}}|{'|'.join(_COUNT)})"
_SEASON_NAMED = re.compile(rf"(?<!\w)(?:{_SEASON_WORDS})\s?{_NTH}(?:\s?(?:-|to|a)\s?{_NTH})?(?!\w)")
_SEASON_NTH = re.compile(r"(?<!\w)(\d{1,2})(?:a|o|ª|º|st|nd|rd|th)\s(?:season|temporada)(?!\w)")
_EPISODE = re.compile(r"(?<!\w)s(\d{1,2})[\s-]?((?:[\s-]?e\d{1,4})+)(?:-(\d{1,4}))?(?!\w)")
_EPISODE_X = re.compile(r"(?<!\w)(\d{1,2})x(\d{1,3})(?:-(\d{1,3}))?(?!\w)")
_NO_SEASON = re.compile(r"E(\d+)")
_EPISODE_ONLY = re.compile(
    r"(?<!\w)(?:episode|episodio|ep|cap|capitulo|e)\s?\d{1,4}(?!\w)|(?<=\d) - \d{1,4}(?!\w)")
# A daily show names its episodes by their day: kept as season 2024, episode 315.
_DAY = re.compile(r"(?<!\w)((?:19|20)\d\d)[\s-](0[1-9]|1[0-2])[\s-]([0-3]\d)(?!\w)")
_RANGE_SPAN = 60


@dataclass
class _Seasons:
    whole: set[int] = field(default_factory=set)
    episodes: set[tuple[int, int]] = field(default_factory=set)
    #: An episode or half a season, of a season the name may not give.
    piece: bool = False

    def __bool__(self) -> bool:
        return bool(self.whole or self.episodes or self.piece)


def _seasons(text: str) -> _Seasons:
    """The seasons and episodes a folded text names (hyphens kept)."""
    out = _Seasons()

    def episodes(season: int, numbers: list[int], last: str | None, spans: bool) -> None:
        if last or (spans and len(numbers) == 2):
            numbers = list(range(numbers[0], min(int(last) if last else numbers[-1], numbers[0] + 400) + 1)) or numbers
        out.episodes.update((season, n) for n in numbers)

    def seasons(first: str, last: str | None) -> None:
        a, b = (int(_COUNT.get(n, n)) for n in (first, last or first))
        out.whole.update(range(a, b + 1) if a <= b <= a + _RANGE_SPAN else (a, b))

    def read_whole(m: re.Match[str]) -> str:
        head, _, last = m[0].partition("-")
        numbers = re.findall(r"\d+", head)
        for number in numbers[:-1]:
            seasons(number, None)
        seasons(numbers[-1], last.lstrip("s") or None)
        return "s"

    for m in _EPISODE.finditer(text):
        episodes(int(m[1]), [int(n) for n in re.findall(r"\d+", m[2])], m[3], "-" in m[2].strip(" -"))
    for m in _EPISODE_X.finditer(text):
        episodes(int(m[1]), [int(m[2])], m[3], False)
    text = _EPISODE_X.sub(" ", _EPISODE.sub(" ", text))
    days = {(int(y), int(m + d)) for y, m, d in _DAY.findall(text)}
    out.episodes |= days
    out.piece = bool(days or _EPISODE_ONLY.search(text))
    text = _WHOLE.sub(read_whole, re.sub(r"(s\d{1,2}) - (?=s\d)", r"\1-", text))
    for m in _SEASON_NAMED.finditer(text):
        seasons(m[1], m[2])
    for m in _SEASON_NTH.finditer(_SEASON_NAMED.sub("s", text)):
        seasons(m[1], None)
    return out


@dataclass
class _Rest:
    """What follows the title in a release name, when it is only what a release adds."""

    years: list[int]
    seasons: _Seasons
    part: bool
    country: str | None
    #: The part of the name this was read from, folded.
    text: str


def _is_season(rest: str) -> bool:
    patterns = (_EPISODE, _EPISODE_X, _WHOLE, _SEASON_NAMED, _SEASON_NTH, _EPISODE_ONLY, _DAY)
    return any(p.match(rest) for p in patterns)


def _year_at(rest: str) -> int | None:
    m = _YEAR.match(rest)
    # A year still to come is a word of the title: "Blade Runner 2049".
    return int(m[0]) if m and int(m[0]) <= date.today().year + 2 else None


def _rest(raw: str, others: Iterable[str], series: bool) -> _Rest | None:
    """Read what follows the title; None when it says that the title goes on, before its year or after."""
    # The other name of the same work may follow it: "Título (Original Title) 2019".
    raw = raw.lstrip(" -–—.,:/|([")
    for other in others:
        end = max((end for end, exact in _starts(raw, other) if exact), default=0)
        if end:
            raw = raw[end:]
            break
    text, groups = _ascii_dashes(raw), {fold(group) for group in _GROUP.findall(raw)}
    at, lead, country, loose = _GAP.match(text).end(), [], None, False
    while at < len(text):
        rest = text[at:]
        if _TAG.match(rest) or _is_season(rest) or _EXTRA.match(rest) or _EXTRA_FIRST.match(rest):
            break
        if (year := _year_at(rest)) is not None:
            lead.append(year)
            at += 4
        elif (m := (series and (_WHOLE_SERIES.match(rest) or _BATCH.match(rest))) or (lead and _LOOSE_LATER.match(rest)) or _LOOSE.match(rest)):
            loose = True
            at += m.end()
        elif (m := _COUNTRY.match(rest)) is not None:
            country, at = m[1], at + m.end()
        elif text[at - 1] == "-" and (m := re.match(r"\w+", rest)) and (m[0] in groups or (loose and m[0] == rest)):
            at += m.end()  # "Some.Film.SPANISH-GROUP"
        else:
            return None
        at += _GAP.match(text[at:]).end()
    tail = text[at:]
    if len(set(lead)) > 1 and not series:
        return None  # "Wonder Woman" is not "Wonder Woman 1984 (2020)".
    later = [int(y) for y in re.findall(r"(?<!\w)(?:18[89]|19\d|20\d)\d(?!\w)", _DAY.sub(" ", tail))]
    named = _seasons(text)
    return _Rest(lead + (later if series or not lead else []), named, bool(_PART.search(text)), country, text)


def _ascii_dashes(raw: str) -> str:
    return fold(re.sub(r"[–—]", "-", raw), keep="-")


def _leads(text: str) -> list[str]:
    """The name, and the name without what a poster puts in front: "[Group] ", "www.site.example - "."""
    out = [text]
    bare = re.sub(r"^(?:\s*(?:\[[^\]]*\]|【[^】]*】|\{[^}]*\}))+[\s\-_.]*", "", text)
    bare = re.sub(r"^\s*www\.\S+\s*-\s*", "", bare, flags=re.IGNORECASE)
    if bare != text and fold(bare):
        out.append(bare)
    return out


def _near(years: list[int], wanted: int | None) -> bool:
    return not years or not wanted or any(abs(y - wanted) <= 1 for y in years)


# --- films and series -------------------------------------------------------


def _own_names(item: Any) -> list[str]:
    title = item.title or ""
    names = [title, re.sub(r"(?<!\s)\s*\((?:19|20)\d{2}\)\s*$", "", title)]
    if item.media_type == MediaType.SERIES:
        names.append(re.sub(rf"(?<![\s\-–:,(])[\s\-–:,(]+(?:(?:{_SEASON_WORDS})\s?\d{{1,2}}|S\d{{1,2}}|(?:19|20)\d\d(?:[-. ]\d\d){{2}})\)?\s*$", "", title, flags=re.IGNORECASE))
    return [n for n in dict.fromkeys(map(_prepared, names)) if fold(n)]


def _known(name: str, names: Iterable[str]) -> bool:
    return any(_same(name, n) for n in names)


def _name_end(side: str) -> int:
    """Where the name ends in one side of "A 2019 aka B S01 1080p"."""
    for word in itertools.islice(_WORD.finditer(side), 1, None):
        rest = _ascii_dashes(side[word.start():])
        if _TAG.match(rest) or _year_at(rest) or _is_season(rest):
            return word.start()
    return len(side)


def _readings(text: str) -> Iterator[tuple[str, list[str]]]:
    """The name as it is, then as each side of its "aka" with all that follows a name, and the other sides."""
    yield text, []
    sides = _AKA.split(text)
    if not 1 < len(sides) < 5:
        return
    ends = [_name_end(side) for side in sides]
    names = [side[:end] for side, end in zip(sides, ends, strict=True)]
    tail = " ".join(side[end:] for side, end in zip(sides, ends, strict=True))
    for n, name in enumerate(names):
        yield f"{name} {tail}", names[:n] + names[n + 1:]


def _fits_video(text: str, item: Any, copy: bool) -> tuple[bool, str]:
    why, own, series = ANOTHER, _own_names(item), item.media_type == MediaType.SERIES
    checked = [_prepared(n) for n in written_names(getattr(item, "tmdb_title", None), getattr(item, "tmdb_original_title", None))]
    names = list(dict.fromkeys(own + [n for n in checked if fold(n)]))
    translated = any(not _known(n, own) for n in names)
    for reading, others in _readings(text):
        strange = [o for o in others if not any(_known(lead, names) for lead in _leads(o))]
        for start, name in itertools.product(_leads(reading), names):
            aside = " ".join([reading[: len(reading) - len(start)], *strange])
            bare, bare_name = _ARTICLE.sub("", start), _ARTICLE.sub("", name)
            pairs = [(start, name, False)]
            if (bare != start) != (bare_name != name):
                pairs.append((bare, bare_name, True))
            for begin, wanted, article in pairs:
                for end, exact in _starts(begin, wanted):
                    after = begin[end:]
                    number = _NUMBER_ONLY.match(after) if series else None
                    if series:
                        after = _NUMBER_ONLY.sub(r" S01E\1", _ALL_EPISODES.sub(" S01 ", after))
                    rest = _rest(after, (n for n in names if n != name), series)
                    if rest is None:
                        continue
                    # Not quite the name: something else has to agree.
                    if not exact and not (rest.years and item.year):
                        continue
                    if article and not copy and item.year not in rest.years and not (item.season and rest.seasons):
                        continue
                    problem = _problem(rest, item, aside, copy, int(number[1]) if number else None)
                    if problem is None and strange and (translated or not (rest.years and item.year)):
                        problem = (
                            "its other name is not one of the title's" if translated
                            else "no year says which of its names is right")
                    if problem is None:
                        return True, ""
                    why = problem
    return False, why


def _problem(rest: _Rest, item: Any, aside: str, copy: bool, number: int | None) -> str | None:
    """What a name that has the title still says against it.

    ``aside`` is what was skipped to find the title, ``number`` the episode of "Some Show - 05".
    """
    any_season = copy and item.media_type == MediaType.SERIES
    if not any_season and not _near(rest.years, item.year):
        return f"it is from {rest.years[0]}, not {item.year}"
    if rest.country and not (rest.years and item.year):
        return f"it is the {rest.country.upper()} version, which may be another one"
    aside, tag = _ascii_dashes(aside), _ANY_TAG.search(rest.text)
    if _EXTRA.search(f"{aside} {rest.text}") or _EXTRA_FIRST.search(f"{aside} {rest.text[: tag.start() if tag else None]}"):
        return "it is a trailer, a sample, extras, music or a parody, not the work itself"
    if _BOOK_FILE.search(rest.text) and item.media_type in (MediaType.MOVIE, MediaType.SERIES):
        return _BOOK
    if item.media_type == MediaType.MOVIE:
        if rest.seasons or _SERIES_WORD.search(rest.text):
            return "it is a series"
        return ANOTHER if rest.part else None
    if any_season:
        return None
    wanted = getattr(item, "episode", None) or ""
    if (counted := _NO_SEASON.fullmatch(wanted)) is not None:
        # "S01E05" may be another season's, and a pack is more than was asked for.
        return None if number == int(counted[1]) else f"it does not say that it is episode {int(counted[1])}, with no season"
    asked = _seasons(_ascii_dashes(wanted or item.season or ""))
    if not asked:
        if item.media_type != MediaType.SERIES:
            return None
        if not (rest.seasons or _SERIES_WORD.search(rest.text) or _COMPLETE.search(rest.text)):
            return "it does not say that it is a series"
    return _season_problem(rest, asked)


def _said(seasons: Iterable[int]) -> str:
    return ", ".join(f"S{n:02d}" for n in sorted(seasons)[:6])


def _called(season: int, episode: int) -> str:
    return f"S{season:02d}E{episode:02d}" if season < 100 else f"{season}-{episode // 100:02d}-{episode % 100:02d}"


def _season_problem(rest: _Rest, asked: _Seasons) -> str | None:
    has = rest.seasons
    if asked.episodes:
        lacking = [(s, e) for s, e in sorted(asked.episodes) if (s, e) not in has.episodes and s not in has.whole]
        if not lacking and not (rest.part and not has.episodes):
            return None
        return f"it does not name {_called(*(lacking or sorted(asked.episodes))[0])}"
    if has.episodes and not asked.whole <= has.whole or (has.episodes and not has.whole):
        more = "episodes" if len(has.episodes) > 1 else "one episode"
        return f"it is {more} ({_called(*min(has.episodes))}), not {'the season' if asked.whole else 'the series'}"
    if has.piece:
        return f"it is one episode, not {'the season' if asked.whole else 'the series'}"
    if not asked.whole <= has.whole:
        lacking = _said(asked.whole - has.whole)
        return f"it is {_said(has.whole)}, without {lacking}" if has.whole else f"it does not name {lacking}"
    return "it is a part of the season" if rest.part else None


# --- books, audiobooks and music --------------------------------------------

_SPLIT = re.compile(r"\s+[-–—]\s+|\s*[\[({]|[\])}]\s*(?:[-–—]\s+)?")
_BY = re.compile(r"\s+by\s+", re.IGNORECASE)
_BY_ANOTHER = "it is by "
# "Harbour Cycle #2", "Harbour Cycle 02"
_IN_SERIES = re.compile(r"\S\s*(?:#|\s)\s*\d{1,3}$")
_NOT_A_NAME = frozenset(
    "the of a an in on to for with book books part vol volume guide series saga edition el los las un una libro parte "
    "chronicles trilogy cycle classics collection".split())
# Who reads an audiobook, set apart from its title.
_READER = re.compile(
    r"(?:[(\[]|\s[-–—]\s|,\s)\s*(?:narrated|read|narrado|le[ií]do|gelesen|lu|letto)\s(?:by|por|von|par|da)\s"
    r"([^()\[\],]+?)\s*(?:[)\]]|(?=\s[-–—]\s|[(\[,]|$))", re.IGNORECASE)
_NUMBERED = re.compile(rf"(?:(?:book|libro|part|parte|vol|volume|volumen|tomo)\s?)?{_N}")


def _untagged(segment: str) -> str:
    """The segment up to its first tag or year."""
    for word in _WORD.finditer(segment):
        rest = _ascii_dashes(segment[word.start():])
        if _TAG.match(rest) or _year_at(rest) or _LOOSE.fullmatch(rest):
            return segment[: word.start()].strip(" -.,")
    return segment.strip(" -.,")


def _person(text: str) -> bool:
    words = fold(text).split()
    return 2 <= len(words) <= 5 and not any(c.isdigit() for c in text) and not _NOT_A_NAME & set(words)


def _agrees(author: str, segment: str) -> bool:
    record = book_client.BookRecord("", [segment])
    return book_client._authors_agree(book_client.BookQuery("", "", author), record) or _same(author, segment) \
        or sorted(fold(author).split()) == sorted(fold(segment).split())


def _title_and_author(item: Any) -> tuple[str, str | None]:
    words = settings.config.release_words
    query = book_client.build_query(item.title, words.format_tags, words.edition_tags, words.companion_words)
    if item.media_type == MediaType.MUSIC and query.author:
        return _prepared(query.author), _prepared(query.title)  # "Artist - Album"
    return _prepared(query.title), _prepared(query.author) if query.author else None


def _fits_book(text: str, item: Any) -> tuple[bool, str]:
    title, author = _title_and_author(item)
    if item.media_type == MediaType.AUDIOBOOK:
        text = _READER.sub(lambda m: " " if _person(m[1]) else m[0], text)
    companions = book_client._companion(tuple(settings.config.release_words.companion_words)).findall
    if set(companions(book_client._plain(text))) != set(companions(book_client._plain(item.title or ""))):
        return False, "it is a companion or a collection, not the work itself"
    # In one piece, as a dotted name has it: "Title.Author.2020.EPUB-GROUP".
    names = [_prepared(item.title or ""), title, *([f"{author} {title}", f"{title} {author}"] if author else [])]
    why = ANOTHER
    for start in _leads(text):
        by_another = _fits_segments(_SPLIT.split(start), title, author)
        if by_another.startswith(_BY_ANOTHER):
            return False, by_another
        for name in dict.fromkeys(names):
            for end, exact in _starts(start, name):
                rest = _rest(start[end:], [author] if author and name == title else [], False)
                if rest is None or not exact or rest.part:
                    continue
                if _near(rest.years, item.year):
                    return True, ""
                why = f"it is from {rest.years[0]}, not {item.year}"
        for segments in (_SPLIT.split(start), _SPLIT.split(_BY.sub(" - ", start))):
            verdict = _fits_segments(segments, title, author)
            if verdict == "":
                years = [int(y) for y in re.findall(r"(?<!\w)(?:18[89]|19\d|20\d)\d(?!\w)", start)]
                if any(_near([y], item.year) for y in years) or not years or not item.year:
                    return True, ""
                verdict = f"it is from {years[0]}, not {item.year}"
            if verdict != ANOTHER:
                why = verdict
    return False, why


def _fits_segments(segments: list[str], title: str, author: str | None) -> str:
    """Why "Title - Author - Series" or "Author - Series - Title" is not the book; "" when it is."""
    parts = [p for p in map(_untagged, segments) if fold(p)]
    at = next((i for i, p in enumerate(parts) if _same(p, title)), None)
    if at is None:
        return ANOTHER
    others = parts[:at] + parts[at + 1:]
    if not others:
        return ""
    after = parts[at + 1:]
    if after and _NUMBERED.fullmatch(fold(after[0])):
        return ANOTHER  # "Some Series (Book 2)"
    if author:
        if any(_agrees(author, p) for p in others):
            if at:
                # Between a series and its author the title still ends the name.
                return "" if all(_agrees(author, p) for p in after) else ANOTHER
            between = itertools.takewhile(lambda p: not _agrees(author, p), after)
            return "" if all(_IN_SERIES.search(p) for p in between) else ANOTHER
        other = next((p for p in others if _person(p)), None)
        return f"{_BY_ANOTHER}{other}, not {author}" if other else ANOTHER
    if at == 0:
        return "" if _person(after[0]) else ANOTHER
    return "" if not after and _person(parts[0]) else ANOTHER


# --- magazines and comics ---------------------------------------------------

_MONTH_NAME = {number: name for name, number in reversed(MONTHS.items())}
# German, French, Italian and Portuguese, folded. Read here only: the edition is then written in English.
_MONTH = {name: n for names in (
    "januar februar marz april mai juni juli august september oktober november dezember",
    "janvier fevrier mars avril mai juin juillet aout septembre octobre novembre decembre",
    "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre",
    "janeiro fevereiro marco abril maio junho julho agosto setembro outubro novembro dezembro",
) for n, name in enumerate(names.split(), 1)} | MONTHS
_ISO = re.compile(r"(?<!\d)((?:19|20)\d{2})[\s-](0[1-9]|1[0-2])(?:[\s-]([0-3]\d))?(?!\d)")
_ISO_BACK = re.compile(r"(?<!\d)(?:([0-3]\d)[\s-])?(0[1-9]|1[0-2])[\s-]((?:19|20)\d{2})(?!\d)")
_ISSUE_WORD = re.compile(r"(?<!\w)(?:issue|numero|num|nr|no|nº|n°|n)\s?(?=\d)|#\s*")
_ALL_TAGS = re.compile(rf"(?:{_LOOSE.pattern}(?:\s+|$))*(?:{_TAG.pattern}|$)")
_MONTHS = "|".join(sorted(_MONTH, key=len, reverse=True))
_DAY_BEFORE = re.compile(rf"(?<![\w#])([0-3]?\d)\s(?:de\s)?({_MONTHS})(?!\w)")
_DAY_AFTER = re.compile(rf"(?<!\w)({_MONTHS})\s([0-3]?\d)(?!\w)")
_BARE_NUMBER = re.compile(r"(?<![\w#])(\d{1,4})(?!\w)")


@dataclass
class _Issue:
    name: str
    #: "#4 march 2025": what ``pipeline._same_edition`` compares.
    edition: str
    day: int | None
    years: list[int]


def _issue(text: str, year: int | None = None) -> _Issue:
    """The periodical a text names, and which issue of it."""
    def iso(y: str, month: str, day: str | None) -> str:
        return f" {int(day) if day else ''} {_MONTH_NAME[int(month)]} {y} "

    raw = re.sub(r"[–—./]", "-", text) if re.search(r"\d[–—./]\d", text) else text
    t = " ".join(fold(raw, keep="#-").split())
    t = _ISO.sub(lambda m: iso(m[1], m[2], m[3]), t)
    t = _ISO_BACK.sub(lambda m: iso(m[3], m[2], m[1]), t)
    t = " ".join(t.replace("-", " ").split())
    t = next((t[: word.start()].strip() for word in re.finditer(r"(?<=\s)\S+", t) if _ALL_TAGS.match(t[word.start():])), t)
    t = re.sub(r"(?<!\w)(?:v|vols?|volume|volumen)\s?(?=\d)", "vol ", _ISSUE_WORD.sub("#", t))
    day = None
    if m := _DAY_BEFORE.search(t):
        day, t = int(m[1]), f"{t[:m.start()]} {m[2]} {t[m.end():]}"
    elif m := _DAY_AFTER.search(t):
        day, t = int(m[2]), f"{t[:m.start()]} {m[1]} {t[m.end():]}"
    years = [int(y) for y in re.findall(r"(?<![\w#])(?:19|20)\d{2}(?!\w)", t)]
    t = re.sub(r"(?<![\w#])(?:19|20)\d{2}(?!\w)", " ", t)
    numbers = [*re.finditer(r"#(\d{1,5})(?!\w)", t), *reversed(list(_BARE_NUMBER.finditer(t)))]
    if issue := next((m for m in numbers if m.start()), None):
        t = f"{t[:issue.start()]} {t[issue.end():]}"
    month = re.search(rf"(?<!\w)({_MONTHS})(?!\w)", t)
    if month and t.strip() != month[1]:  # A comic may be called "Marco".
        t = f"{t[:month.start()]} {t[month.end():]}"
    stated = years[:1] or ([year] if year else [])
    named = _MONTH_NAME[_MONTH[month[1]]] if month else ""
    edition = " ".join([*([f"#{int(issue[1])}"] if issue else []), *filter(None, [named]), *map(str, stated)])
    return _Issue(" ".join(t.split()), edition, day, years)


def _fits_issue(text: str, item: Any) -> tuple[bool, str]:
    from vettarr import pipeline  # It imports this package.

    asked = [(_prepared(item.title or ""), None)]
    if item.media_type == MediaType.COMIC:
        title, author = _title_and_author(item)
        if author and not any(c.isdigit() for c in author) and not set(fold(author).split()) & set(MONTHS):
            asked.append((title, author))
    why = ANOTHER
    for start in _leads(text):
        first, *more = [p for p in _SPLIT.split(start) if fold(p)]
        listed = [(start, [])]
        if item.media_type == MediaType.COMIC and more:
            listed.append((first, [p for p in map(_untagged, more) if fold(p)]))
        for (title, author), (name, others) in itertools.product(asked, listed):
            want, has = _issue(title, item.year), _issue(name)
            if not _same(want.name, has.name):
                continue
            person = next((p for p in others if _person(p)), None)
            if any(not _person(p) for p in others):
                continue
            if author and person and not _agrees(author, person):
                why = f"{_BY_ANOTHER}{person}, not {author}"
            elif pipeline._same_edition(want.edition, has.edition) is False or want.day != has.day:
                why = "it is another issue"
            elif not _near(years := has.years or _issue(start).years, item.year):
                why = f"it is from {years[0]}, not {item.year}"
            else:
                return True, ""
    return False, why
