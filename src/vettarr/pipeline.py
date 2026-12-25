from __future__ import annotations

import asyncio
import functools
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm.attributes import set_committed_value

from vettarr import delivery, dryrun, events, ingest, language, retry
from vettarr.checker.book_client import BookVerdict, check_book
from vettarr.checker.content_rules import CONCURRENT_DUPLICATE
from vettarr.checker.folding import by_script, fold, normalise, only_scripts_of, written_names
from vettarr.checker.gather import (
    context_signals,
    gather_signals,
    identity,
    match_set,
    title_rule_hits,
)
from vettarr.checker.imdb_client import ParentsGuide, fetch_parents_guide
from vettarr.checker.policy import (
    APPROVE,
    META_COPY_SINCE,
    META_DUPLICATE,
    META_FILM_OR_SERIES,
    META_IDENTITY,
    META_MATCH_SET,
    REJECT,
    REVIEW,
    RULE,
    UNAVAILABLE,
    WAIT,
    Applied,
    Decision,
    Reason,
    act,
    evaluate,
    needed_signals,
    policy_version,
    worth_rerunning,
)
from vettarr.checker.tmdb_client import TMDBClient, TMDBResult
from vettarr.config import settings
from vettarr.database import async_session
from vettarr.delivery import seerr as seerr_api
from vettarr.ingest import LINK_NOT_READ, held_for_review, read_link_again, source_for, tmdb_link
from vettarr.models import (
    OP_APPROVAL,
    OP_MANUAL_DOWNLOAD,
    OP_RECHECK,
    OP_REPARSE,
    AutoDecision,
    ContentCheck,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    MediaType,
    Recommendation,
    TorrentSearch,
)
from vettarr.parser.regex_parser import classify_non_media, drop_bracketed, parse_message
from vettarr.searcher import fits as releases
from vettarr.searcher.qbittorrent_client import QBittorrentClient, category_for

log = logging.getLogger(__name__)

_VIDEO_TYPES = {MediaType.MOVIE, MediaType.SERIES}
_BOOK_TYPES = {MediaType.EBOOK, MediaType.AUDIOBOOK, MediaType.MAGAZINE, MediaType.COMIC, MediaType.MUSIC}
# Types a book catalogue can describe. A lookup runs only when a rule of the
# type reads what the catalogue answers.
_BOOK_LOOKUP_TYPES = {MediaType.EBOOK, MediaType.AUDIOBOOK, MediaType.MAGAZINE, MediaType.COMIC}
_CATALOGUE_SIGNALS = frozenset({"subject", "language", "publisher", "pages"})

# How many items one batch of a backlog re-run holds.
RECHECK_BATCH = 20
# How many re-check batches one backlog re-run may drive before it stops and
# leaves the rest to the hourly re-check.
RERUN_MAX_LOOPS = 50

# Seconds before each new try of an item whose processing raised. After the
# last one it goes to a person.
_RETRY_DELAYS = (10.0, 60.0, 180.0)

tmdb_client = TMDBClient()
_qbt = QBittorrentClient()

_QUOTES = re.compile(r'["""\'«»]')
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_QUALITY = re.compile(
    r"\b(?:1080p|720p|480p|2160p|4K|HDR10?\+?|WEB[- ]?DL|BluRay|BDRip|BDRemux|"
    r"x264|x265|H\.?26[45]|HEVC|AVC|AAC|DD\+?|DTS(?:-HD)?|FLAC|MULTi|SPANiSH|"
    r"Voz\s*Humana|PROPER|PACK|Subs|Atmos|"
    r"epub|pdf|m4a|m4b|mp3|azw3?|mobi|cbr|cbz|mkv|avi|mp4)\b",
    re.IGNORECASE,
)
# Read from the first space of a run: trying each one costs the square of its length.
_AUTHOR_SEP = re.compile(r"(?<!\s)\s+[-–—]\s+")
_FILE_EXT = re.compile(r"\.\w{2,4}$")

_MIN_NORM_LEN = 6
_MIN_MEANINGFUL_WORDS = 3
_SUBSTR_LEN_RATIO = 0.60
_STOPWORDS = language.STOPWORDS

# What tells one issue of a periodical from the next: an issue number
# ("Nº 256", "N° 256", "Núm. 256", "#256") or a month, read on the folded,
# accent-free title. A year alone is not an edition: novels carry years too.
_ISSUE = re.compile(r"(?:\bn(?:[ºo°]|um(?:ero)?)?\.?\s*|#\s*)(\d{1,5})\b")
_MONTH = re.compile(r"\b(" + "|".join(sorted(language.MONTHS, key=len, reverse=True)) + r")\b")
# Where a text goes on naming seasons in a way that is not read here ("Seasons 1, 2 & 3"), or means them all.
_UNCLEAR_SEASONS = re.compile(
    rf"(?<!\w)(?:s|(?:{releases._SEASON_WORDS})\s?)\d{{1,2}}(?:-s?\d{{1,2}})?+(?:\s-\s|[\s-])"
    r"(?:(?:and|y|et|und|to|a|al)\s)?\d{1,2}(?!\w)"
    rf"|(?<!\w)(?:{releases._WHOLE_SERIES.pattern}|(?:integral|collection|coleccion)(?!\w))")
# "T01" is a season in Spanish.
_SEASON_T = re.compile(r"(?<![^\W\d_])t(?=\d{1,2}(?!\d))", re.IGNORECASE)
# "Name (other name)".
_SECOND_NAME = re.compile(r"([^()\[\]]*[^()\[\]\s])\s*[(\[]([^()\[\]]+)[)\]]\s*")
_NUMBER_MARKERS = frozenset("part parte vol volume volumen tomo book libro chapter capitulo no".split())
# A month in a film or series title is part of its name, not an edition.
_NO_EDITIONS = {MediaType.MOVIE, MediaType.SERIES}


@dataclass(frozen=True)
class Edition:
    issue: int | None
    month: int | None  # 1 to 12, whatever language named it
    year: int | None


def _fold(title: str) -> str:
    t = unicodedata.normalize("NFD", title)
    return "".join(c for c in t if unicodedata.category(c) != "Mn").lower()


@functools.lru_cache(maxsize=8192)
def _edition(title: str) -> Edition | None:
    """The issue a periodical title names, or None for anything that is not one."""
    folded = _fold(_FILE_EXT.sub("", title))
    issue = _ISSUE.search(folded)
    month = _MONTH.search(folded)
    if not issue and not month:
        return None
    year = _YEAR.search(folded)
    return Edition(
        issue=int(issue.group(1)) if issue else None,
        month=language.MONTHS[month.group(1)] if month else None,
        year=int(year.group()) if year else None,
    )


def _same_edition(a: str, b: str) -> bool | None:
    """Whether two periodical titles name the same issue.

    None when neither is a periodical and the ordinary title rules decide.
    A periodical never matches a title that is not one, and two issues match
    on their number when both carry one, else on month and year.
    """
    ea, eb = _edition(a), _edition(b)
    if ea is None and eb is None:
        return None
    if ea is None or eb is None:
        return False
    if ea.issue is not None and eb.issue is not None:
        return ea.issue == eb.issue
    if ea.month and eb.month:
        return (ea.month, ea.year) == (eb.month, eb.year)
    return False


def _without_edition(title: str) -> str:
    folded = _fold(title)
    return _MONTH.sub(" ", _ISSUE.sub(" ", folded))


@functools.lru_cache(maxsize=16384)
def normalize_title(title: str, media_type: MediaType | None = None) -> str:
    """Reduce a title to its core words for duplicate comparison."""
    t = _FILE_EXT.sub("", title)
    t = drop_bracketed(t, "()", " ")
    t = drop_bracketed(t, "[]", " ")
    t = _QUOTES.sub("", t)
    # Only strip at author/group separator for video types;
    # for books/music "Author - Title" is the full meaningful title
    if media_type not in _BOOK_TYPES:
        parts = _AUTHOR_SEP.split(t, maxsplit=1)
        t = parts[0]
    t = _YEAR.sub("", t)
    return normalise(_QUALITY.sub("", t))


def titles_match(a: str, b: str, media_type: MediaType | None = None) -> bool:
    same_edition = None if media_type in _NO_EDITIONS else _same_edition(a, b)
    if same_edition is False:
        return False
    if same_edition:
        # The same issue of the same periodical, if the names agree once the
        # issue number and month are out of the way.
        a, b = _without_edition(a), _without_edition(b)
    na, nb = normalize_title(a, media_type), normalize_title(b, media_type)
    # "Lumo" and "Lumo 架空の灯台" are one film: the second name says nothing about the first.
    if not (na.isascii() and nb.isascii()):
        na, nb = only_scripts_of(na, [nb]), only_scripts_of(nb, [na])
    if na and na == nb and not na.isascii():
        return True  # A few signs are a whole title in some scripts.
    if not na or not nb or len(na) < _MIN_NORM_LEN or len(nb) < _MIN_NORM_LEN:
        return False
    if na == nb:
        return True
    short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) / len(long) >= _SUBSTR_LEN_RATIO and f" {short} " in f" {long} ":
        return True
    wa = set(na.split()) - _STOPWORDS
    wb = set(nb.split()) - _STOPWORDS
    shorter = min(len(wa), len(wb))
    if shorter < _MIN_MEANINGFUL_WORDS:
        return False
    overlap = len(wa & wb) / shorter
    return overlap >= 0.85


@dataclass(eq=False)
class Work:
    """One side of a duplicate check: an item, a stored row, or the name of a torrent."""

    title: str
    media_type: MediaType
    from_client: bool = False
    #: The season its column has, and the text that was read from. No text: the column says it all.
    season: str | None = None
    text: str = ""
    #: The title as an issue of a periodical is told by it, when that is another.
    dated: str | None = None
    #: Only an id a request named, or one whose identity check passed.
    tmdb_id: int | None = None
    #: What TMDB calls it, from a match that is confirmed.
    tmdb_title: str | None = None
    tmdb_original_title: str | None = None
    year: int | None = None

    @functools.cached_property
    def years(self) -> frozenset[int]:
        """The years it states: an item in its column, a torrent anywhere in its name."""
        if not self.from_client:
            return frozenset({self.year} - {None})
        return frozenset(int(y) for y in _YEAR.findall(self.title.replace("_", " ")))

    @functools.cached_property
    def seasons(self) -> frozenset[int] | None:
        """Every season it covers, or None when that is not certain.

        The parser keeps the first season of a pack ("S01" of "S01-S03"), so
        the text is read again. One that names no season leaves the column's.
        """
        column = delivery.seasons_of(self.season) or []
        if not self.text:
            return frozenset(column) or None
        named: set[int] = set()
        for line in self.text.splitlines():
            line = _SEASON_T.sub("s", releases._ascii_dashes(line))
            read = releases._seasons(line)
            if _UNCLEAR_SEASONS.search(line):
                return None
            named |= read.whole | {season for season, _ in read.episodes}
        span = named.union(column)
        return frozenset(range(min(span), max(span) + 1) if named else column) or None

    @functools.cached_property
    def _named(self) -> list:
        return [releases._seasons(_SEASON_T.sub("s", releases._ascii_dashes(line))) for line in self.text.splitlines()]

    @functools.cached_property
    def pieces(self) -> frozenset[tuple[int | None, int]] | None:
        """The single episodes it is, each with its season or None ("Show - 05"). None when it names one nobody can read."""
        found: set[tuple[int | None, int]] = {e for r in self._named for e in r.episodes}
        # An item's text starts with its title.
        lone = releases.one_episode(self.title, self.text.partition("\n")[2] or self.text) if self.text else None
        if not found and lone and lone.startswith("E"):
            found.add((min(delivery.seasons_of(self.season) or [None]), int(lone[1:])))
        if not found and any(r.piece for r in self._named):
            return None
        return frozenset(found)

    @functools.cached_property
    def episodes(self) -> frozenset[tuple[int, int]] | None:
        """The single episodes its text names, or None for one of a season nobody knows."""
        return None if self.pieces is None or any(season is None for season, _ in self.pieces) else self.pieces

    @functools.cached_property
    def squeezed(self) -> str:
        """The name without spaces, with ü as u and as ue: where to look for a word cheaply."""
        name = releases._prepared(self.title)
        return fold(f"{name}|{name.translate(releases._UMLAUTS)}").replace(" ", "")

    @functools.cached_property
    def spelled_out(self) -> str:
        """Its title as `titles_match` reads it, with what stands in brackets: often its name in another script."""
        return normalize_title(re.sub(r"[()\[\]]", " ", self.title), self.media_type)

    @functools.cached_property
    def readings(self) -> list[Work]:
        """The ways to read its title: a book is posted as "Title - Author" and as "Author - Title"."""
        title, author = releases._title_and_author(self) if self.media_type in _BOOK_TYPES else (None, None)
        return [self, replace(self, title=f"{author} - {title}")] if author else [self]

    @functools.cached_property
    def either_name(self) -> list[Work]:
        """The two names in "Up (架空の灯台)", each in its own script: a release carries one of them."""
        names = m.groups() if (m := _SECOND_NAME.fullmatch(self.title)) else ()
        scripts = [set(by_script(normalise(name))) for name in names]
        return [replace(self, title=name) for name in names] if names and all(scripts) and not scripts[0] & scripts[1] else []

    @functools.cached_property
    def telling_words(self) -> list[list[str]]:
        """For each name it has, the words no spelling changes: every release of it has them all."""
        if self.media_type in _BOOK_TYPES:
            names = [releases._title_and_author(work)[0] for work in self.readings]
        else:
            known = written_names(self.tmdb_title, self.tmdb_original_title)
            names = [releases._ARTICLE.sub("", releases._prepared(n)) for n in [*releases._own_names(self), *known]]
        return [
            [w for w in fold(releases._JOINERS.sub(" ", name).replace("'", " ")).split()
             if len(w) > 1 and releases._token(w) == w and w not in releases._AND | _NUMBER_MARKERS]
            for name in [*names, *(n.translate(releases._UMLAUTS) for n in names)]
        ]

    @functools.cached_property
    def numbered(self) -> tuple[list[str], list[str], bool]:
        """The title's other words, its numbers (2, II and two are one), and whether one ends a part of it."""
        words, numbers, last = [], [], False
        name = drop_bracketed(drop_bracketed(releases._prepared(self.title), "[]", " - "), "()", " - ")
        for part in releases._SPLIT.split(name):
            part = [releases._token(w) for w in normalise(releases._untagged(part).replace("'", "")).split()]
            part = [w for w in part if w not in _NUMBER_MARKERS]
            numbers += [w for w in part if w.isdecimal()]
            words += [w for w in part if not w.isdecimal()]
            last = last or (len(part) > 1 and part[-1].isdecimal())
        return sorted(words), numbers, last

    @functools.cached_property
    def segments(self) -> list[str]:
        """The parts of a book's name: its title, its author, and whatever else it says."""
        parts = releases._SPLIT.split(_QUALITY.sub("", releases._prepared(self.title)))
        return [p for p in map(releases._untagged, parts) if normalise(p)]


@functools.lru_cache(maxsize=8192)
def _release_work(name: str, media_type: MediaType) -> Work:
    """A torrent's name, read once however many items are compared with it."""
    return Work(name, media_type, from_client=True, text=name)


def _other_number(a: Work, b: Work) -> bool:
    """Whether the same words carry another number: "Part 1" and "Part 2", "Title" and "Title II"."""
    (words, na, ends_a), (others, nb, ends_b) = a.numbered, b.numbered
    if words != others or na == nb:
        return False
    if na and nb:
        return len(na) == len(nb)
    # A first part often does not say so, and a number in front may count files.
    return bool(words) and len(na + nb) == 1 and (ends_a or ends_b) and int((na + nb)[0]) > 1


def _other_author(a: Work, b: Work) -> bool:
    """Whether two books of one title each name a person, and these share no name."""
    if len(a.segments) != 2 or len(b.segments) != 2:
        return False
    return any(
        releases._same(title, listed) and releases._person(one) and releases._person(other)
        and not releases._agrees(one, other) and not {*normalise(one).split()} & {*normalise(other).split()}
        for title, one in (a.segments, a.segments[::-1]) for listed, other in (b.segments, b.segments[::-1])
    )


def _years_apart(a: Work, b: Work) -> bool:
    """Whether both say their year and the two are more than one apart."""
    if any(abs(x - y) <= 1 for x in a.years for y in b.years):
        return False
    # "Title.1984.1080p" is not of 1984 when the title is "Title 1984". A column has only the year.
    return all(
        x.years - {int(y) for y in _YEAR.findall(other.title) if x.from_client} for x, other in ((a, b), (b, a)))


def _other_episodes(a: Work, b: Work) -> bool:
    """Whether each is single episodes and nothing more, and none of them may be in both."""
    if not a.pieces or not b.pieces or any(r.whole for work in (a, b) for r in work._named):
        return False
    return all(n != m or (s is not None and t is not None and s != t) for s, n in a.pieces for t, m in b.pieces)


def same_work(ours: Work, theirs: Work) -> bool:
    """Whether `theirs` may be a copy of `ours`. Every duplicate check asks this.

    A copy that is missed is downloaded twice, and a wrong hold costs a
    question: so what looks alike is held, unless something both of them
    state says that they are two works.
    """
    media_type, dated = ours.media_type, ours.dated or ours.title
    if media_type == MediaType.MAGAZINE or (
        media_type not in _NO_EDITIONS and _same_edition(dated, theirs.title) is not None
    ):
        return titles_match(dated, theirs.title, media_type)
    same_id = ours.tmdb_id is not None and ours.tmdb_id == theirs.tmdb_id
    if not (same_id or titles_match(dated, theirs.title, media_type) or _named_alike(ours, theirs)):
        return False
    if media_type == MediaType.SERIES and (
        (ours.seasons and theirs.seasons and not ours.seasons & theirs.seasons) or _other_episodes(ours, theirs)
    ):
        return False
    if same_id:
        return True
    return not (
        (ours.tmdb_id is not None and theirs.tmdb_id is not None)
        or (media_type == MediaType.MOVIE and _years_apart(ours, theirs))
        or (media_type != MediaType.SERIES and _other_number(ours, theirs))
        or (media_type in _BOOK_TYPES and _other_author(ours, theirs))
    )


def all_of_it(ours: Work, theirs: Work) -> bool:
    """Whether `theirs` is a copy of `ours` with nothing of it left out: an episode is a copy of its season, not all of it."""
    if not same_work(ours, theirs):
        return False
    if ours.media_type != MediaType.SERIES:
        return True
    if ours.episodes is None or theirs.episodes is None:
        return False
    if theirs.episodes and not (ours.episodes and ours.episodes <= theirs.episodes):
        return False
    return ours.seasons == theirs.seasons or bool(ours.seasons and theirs.seasons and ours.seasons <= theirs.seasons)


def _named_alike(ours: Work, theirs: Work) -> bool:
    """What `titles_match` cannot see: a short title, 2 for II, a dropped article, a release under the original title."""
    if ours.squeezed and ours.squeezed == theirs.squeezed:
        return True
    # "Lumo" and "Lumo (架空の灯台)": what one says in a script the other does not use is no difference.
    a, b = ours.spelled_out, theirs.spelled_out
    if not (a.isascii() and b.isascii()) and (shared := only_scripts_of(a, [b])) and shared == only_scripts_of(b, [a]):
        # When each says more in a script of its own, a number or an article is not a name they share.
        if shared in (a, b) or any(sum(map(str.isalpha, w)) > 1 for w in shared.split() if w not in _STOPWORDS):
            return True
    # Either book may be the one that leaves out its author.
    return (
        _reads_as(theirs, ours) or (ours.media_type in _BOOK_TYPES and _reads_as(ours, theirs))
        or (theirs.from_client and any(_reads_as(theirs, name) for name in ours.either_name))
    )


def _reads_as(name: Work, title: Work) -> bool:
    if not any(all(w in name.squeezed for w in words) for words in title.telling_words):
        return False  # Reading a name takes a millisecond, and there are thousands.
    text = _SEASON_T.sub("S", name.title) if name.media_type == MediaType.SERIES else name.title
    return any(releases.fits(text, asked, copy=True)[0] for asked in title.readings)


def _item_work(item: MediaItem, tmdb: TMDBResult | None) -> Work:
    """The item being decided. ``tmdb`` is the match its check just found, if there was one."""
    known = tmdb if (identity(tmdb, item) or {}).get("ok") else None
    work = _stored_work(
        item.media_type, item.title, item.year, item.season, item.raw_text, item.named_tmdb_id, item.origin_key,
        known.tmdb_id if known else None, True,
    )
    # A confirmed match lends the item the names TMDB has for it.
    names = {"tmdb_title": known.title, "tmdb_original_title": known.original_title} if known else {}
    return replace(work, dated=_dup_title(item), **names)


@functools.lru_cache(maxsize=8192)
def _stored_work(
    media_type: MediaType, title: str, year: int | None = None, season: str | None = None, raw_text: str | None = None,
    named_tmdb_id: int | None = None, origin_key: str | None = None,
    checked_tmdb_id: int | None = None, checked_ok: bool | None = None,
) -> Work:
    """A row of the duplicate query. An id that was only looked up counts when its identity check passed."""
    # What a Seerr request asks for is written by its source, id and seasons both.
    request = seerr_api.request_of(origin_key) is not None
    link = tmdb_link(raw_text) if request else None
    tmdb_id = link[1] if link else named_tmdb_id or (checked_tmdb_id if checked_ok is True else None)
    return Work(
        title, media_type, year=year, season=season, tmdb_id=tmdb_id,
        text="" if request else f"{title}\n{raw_text or ''}",
    )


async def _first_copy(ours: Work, others: list[tuple], is_copy: Callable[[Work, Work], bool] | None = None) -> str | None:
    """The first of these (title, reader, its arguments) that may be the same work.

    In a thread: comparing thousands of them would hold up everything else.
    """
    return await asyncio.to_thread(
        lambda: next((title for title, read, args in others if (is_copy or same_work)(ours, read(*args))), None))


async def _matching_torrent(item: MediaItem, *, tmdb: TMDBResult | None = None) -> str | None:
    """The name of a torrent in qBittorrent that may be this item, or None."""
    return (await _look_in_client(item, tmdb=tmdb))[0]


async def _look_in_client(item: MediaItem, *, tmdb: TMDBResult | None = None) -> tuple[str | None, bool]:
    """`_matching_torrent`, and whether the names it was looked for in are not the client's current ones."""
    names = await _get_qbt_names(_qbt_category(item))
    unread = _qbt_unread  # Before the next await: another item's refresh may change it.
    work = _item_work(item, tmdb)
    return await _first_copy(work, [(n, _release_work, (n, item.media_type)) for n in names]), unread


_qbt_name_cache: list[tuple[str, str]] = []
_qbt_cache_ts: float = float("-inf")  # Never read. An empty client is an answer too.
_qbt_unread = False  # The last refresh failed, so a name that is not in the cache may be in the client.
_qbt_cache_lock = asyncio.Lock()


async def _get_qbt_names(category: str | None = None) -> list[str]:
    """Names of the torrents in qBittorrent, cached for 5 min.

    With `category`, only the torrents filed under it: a series is not a
    duplicate of the novel it was made from.
    """
    global _qbt_name_cache, _qbt_cache_ts, _qbt_unread
    import time
    # One refresh at a time. A batch of posts checks several items at once, and
    # without the lock each of them fetched the whole list when the cache aged.
    async with _qbt_cache_lock:
        now = time.monotonic()
        if now - _qbt_cache_ts > 300:
            try:
                _qbt_name_cache = await _qbt.list_all_names()
                _qbt_cache_ts = now
                _qbt_unread = False
                log.info("Refreshed qBt name cache: %d torrents", len(_qbt_name_cache))
            except Exception:
                _qbt_unread = True
                log.warning("qBittorrent name cache refresh failed", exc_info=True)
    return [name for name, cat in _qbt_name_cache if category is None or cat == category]


def _qbt_category(item: MediaItem) -> str | None:
    """The qBittorrent category an item of this type lives in, or None when the
    config files no category for it and every torrent is compared."""
    return category_for(item.media_type) or None


# Statuses that mean the title is already settled here: a human said yes, or
# it is on its way in, or it arrived. This is the set the review UI has always
# been told about, and it does not change.
_SETTLED_STATUSES = (
    ItemStatus.APPROVED, ItemStatus.DOWNLOADING, ItemStatus.COMPLETED,
)

# An approved title being fetched is as settled as one still queued for it. A
# search a person only looks through (OP_MANUAL_SEARCH) approved nothing.
_FETCHING = and_(
    MediaItem.status == ItemStatus.SEARCHING,
    MediaItem.error_message.in_([OP_APPROVAL, OP_MANUAL_DOWNLOAD]),
)

# Statuses that mean another post of the same title is still being worked out.
# Nothing has been decided about it yet, so it is not a duplicate in the sense
# the UI means -- but approving a second copy of it by itself would download
# the same thing twice. One still in PENDING_PARSE is not here: nobody has read
# it yet, and it will find this one settled when its turn comes.
_IN_FLIGHT_STATUSES = (
    ItemStatus.PARSED, ItemStatus.CHECKING, ItemStatus.SEARCHING, ItemStatus.AWAITING_DATA,
)


def _comparable(item: MediaItem) -> bool:
    # Magazines always share the same base name, differing only by issue number
    return bool(item.title) and item.media_type != MediaType.MAGAZINE


def _dup_title(item: MediaItem) -> str:
    """The title as the duplicate check reads it.

    The group writes a magazine's month in the title and its year in the
    year field ("Workshop Monthly - Octubre", 2026), and the year is what
    tells this October's issue from the 2024 one already on disk.
    """
    if item.year and not _YEAR.search(item.title):
        return f"{item.title} {item.year}"
    return item.title


async def _matching_title(
    session, item: MediaItem, statuses, earlier_only=False, also=None, *, tmdb: TMDBResult | None = None,
    ours: Work | None = None, is_copy: Callable[[Work, Work], bool] | None = None,
):
    """The title of another item in one of `statuses` (or matching `also`) that is this one, or None."""
    ours = ours or _item_work(item, tmdb)
    in_status = MediaItem.status.in_(list(statuses))
    conditions = [
        MediaItem.id != item.id,
        # A film and the book it adapts share a title, never a download.
        MediaItem.media_type == item.media_type,
        MediaItem.title.isnot(None),
        in_status if also is None else or_(in_status, also),
    ]
    if earlier_only:
        # Of two posts racing each other, only the later one gives way, so
        # exactly one of them still downloads.
        conditions[0] = MediaItem.id < item.id
    # The stored check is joined: a relationship cannot be read on an async session.
    existing = await session.execute(
        select(
            MediaItem.title, MediaItem.year, MediaItem.season, MediaItem.raw_text, MediaItem.named_tmdb_id,
            MediaItem.origin_key, ContentCheck.tmdb_id, MediaItem.signals[META_IDENTITY]["ok"].as_boolean(),
        )
        .outerjoin(ContentCheck, ContentCheck.media_item_id == MediaItem.id)
        .where(*conditions)
    )
    return await _first_copy(ours, [(row[0], _stored_work, (item.media_type, *row)) for row in existing if row[0]], is_copy)


async def _check_settled_copy(session, item: MediaItem, *, tmdb: TMDBResult | None = None) -> str | None:
    """Another item of this title that is approved, on its way in or here, or None. Asks only the database."""
    db_title = await _matching_title(session, item, _SETTLED_STATUSES, also=_FETCHING, tmdb=tmdb)
    return f"Already approved in vettarr: {db_title}" if db_title else None


async def _check_duplicate(session, item: MediaItem, *, tmdb: TMDBResult | None = None) -> str | None:
    """Return the matching title if this item is a duplicate, else None.

    Checks vettarr DB (already downloaded/approved) and qBittorrent.
    """
    if not _comparable(item):
        return None

    settled = await _check_settled_copy(session, item, tmdb=tmdb)
    if settled:
        return settled

    name = await _matching_torrent(item, tmdb=tmdb)
    if name:
        category = _qbt_category(item)
        where = f"qBittorrent ({category})" if category else "qBittorrent"
        return f"Already in {where}: {name}"

    return None


async def _check_in_flight_twin(session, item: MediaItem, *, tmdb: TMDBResult | None = None) -> str | None:
    """An earlier post of the same title that nobody has decided yet, or None.

    Read only by the auto-approval policy. It never becomes a duplicate
    message, so the review queue shows exactly what it showed before.
    """
    if not _comparable(item):
        return None
    return await _matching_title(
        session, item, _IN_FLIGHT_STATUSES, earlier_only=True, tmdb=tmdb
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Verdict:
    """A decision, what is done with it under `auto_approve`, and what it read."""

    decision: Decision
    applied: Applied
    signals: dict | None = None


# What each outcome leaves in the 0.11 column. A policy rejection has no
# label there: the column stays empty and `policy_outcome` says reject.
_AUTO_DECISION = {
    APPROVE: AutoDecision.AUTO_APPROVE,
    REVIEW: AutoDecision.NEEDS_REVIEW,
    WAIT: AutoDecision.WAIT,
    REJECT: None,
}


def decision_values(verdict: Verdict, now: datetime) -> dict:
    """The columns a decision writes. Pure: no I/O, no ORM.

    Separate from `apply_decision` so the same decision can be written either
    onto a loaded row or through a conditional UPDATE that refuses to land if
    somebody moved the row while the lookups were running.

    An approval leaves exactly what a human approval leaves, so the existing
    search worker picks the item up with no further wiring. A rejection never
    deletes the post: it only sets the status.
    """
    applied, decision = verdict.applied, verdict.decision
    values: dict = {
        "auto_decision": _AUTO_DECISION[applied.outcome],
        "auto_reasons": [r.text for r in applied.reasons],
        "auto_decided_at": now,
        "reasons": [r.to_json() for r in applied.reasons],
        "policy_version": decision.policy_version,
        "policy_outcome": decision.outcome,
        "signals": verdict.signals,
        # An approval of before, which came back to be decided again, is no answer to this decision.
        "reviewed_at": None,
    }
    if applied.outcome == APPROVE:
        values["status"] = ItemStatus.APPROVED
        values["reviewed_at"] = now
        values["error_message"] = None
    elif applied.outcome == WAIT:
        values["status"] = ItemStatus.AWAITING_DATA
    elif applied.outcome == REJECT:
        values["status"] = ItemStatus.REJECTED
        values["error_message"] = "Rejected by policy: " + "; ".join(
            r.text for r in applied.reasons if r.kind == RULE
        )
    else:
        values["status"] = ItemStatus.PENDING_REVIEW
    return values


def apply_decision(item: MediaItem, verdict: Verdict, now: datetime) -> None:
    """Write a policy decision onto a loaded item."""
    for column, value in decision_values(verdict, now).items():
        setattr(item, column, value)


def flags_of(decision: Decision) -> tuple[Recommendation, list[str]]:
    """The advisory badge: the rule hits behind a review or a rejection."""
    if decision.outcome not in (REVIEW, REJECT):
        return Recommendation.NEUTRAL, []
    flags = [r.text for r in decision.reasons if r.kind == RULE]
    return (Recommendation.REJECT if flags else Recommendation.NEUTRAL), flags


def emit_decision(item: MediaItem, verdict: Verdict, *, newly_held: bool = True) -> None:
    """The events a written decision raises: decision, would-have, needs-you.

    ``newly_held=False`` is the backlog re-run's: an item it leaves in the
    review queue was announced when it was first held, and is not announced
    as needing a person a second time.
    """
    payload = {
        "title": item.title,
        "media_type": getattr(item.media_type, "value", item.media_type),
        "outcome": verdict.decision.outcome,
        "done": verdict.applied.outcome,
        "reasons": [r.text for r in verdict.applied.reasons],
        "policy_version": verdict.decision.policy_version,
    }
    events.emit(events.DECISION, item.id, **payload)
    if verdict.applied.shadow:
        events.emit(events.WOULD_HAVE, item.id, **payload)
    if verdict.applied.outcome == REVIEW and newly_held:
        events.emit(events.NEEDS_YOU, item.id, **payload)


def outcome_values(
    result: Verdict,
    now: datetime,
    *,
    recommendation: Recommendation | None = None,
    flags: list[str] | None = None,
    duplicate_of: str | None = None,
    reparsing: bool = False,
) -> dict:
    """Every column the end of a run writes, decision and verdict together.

    One dict, so the pipeline and the hourly re-check can each hand it to a
    conditional UPDATE instead of setting attributes on a row that may have
    moved underneath them.
    """
    values = decision_values(result, now)
    if recommendation is not None:
        values["auto_recommendation"] = recommendation
        if recommendation == Recommendation.REJECT and "error_message" not in values:
            values["error_message"] = "; ".join(flags or [])
    if duplicate_of:
        values["auto_recommendation"] = Recommendation.REJECT
        values["error_message"] = duplicate_of
    elif reparsing and "error_message" not in values:
        values["error_message"] = None
    return values


async def _write_if_still(session, item: MediaItem, status: ItemStatus, values: dict) -> bool:
    """Move the item on from `status`, but only if it is still there and in no other operation's hands.

    Every write of the first pass goes through here, so of two consumers of
    one item only one takes each step, and none touches an item that is
    decided. That holds for a person too: the lookups take network time, and
    CHECKING is a status the operator can reject from. If they did, this UPDATE
    matches nothing and what this run reached is thrown away. After a False
    the session is rolled back, and `item` must not be read again.
    """
    written = await session.execute(
        update(MediaItem)
        .where(
            MediaItem.id == item.id,
            MediaItem.status == status,
            MediaItem.error_message == item.error_message,
        )
        .values(**values)
        .returning(MediaItem.id)
    )
    if written.scalar_one_or_none() is None:
        await session.rollback()
        return False
    await session.commit()
    return True


# Marks the advisory locks below as this app's; the second key is the media type.
_APPROVAL_LOCK_ID = 0x5654


async def _approve_alone(session, media_type: MediaType) -> None:
    """Wait until no other automatic approval of this type is being written, until this transaction ends."""
    await session.execute(
        select(func.pg_advisory_xact_lock(_APPROVAL_LOCK_ID, list(MediaType).index(media_type)))
    )


async def _last_look(
    session, item: MediaItem, result: Verdict, now: datetime, *, tmdb: TMDBResult | None = None,
) -> tuple[Verdict, str | None]:
    """An approval, held against every copy of the title as it stands now. The settled copy found, if any.

    The first check for copies ran before the lookups, which take seconds: two
    copies decided at the same moment each saw the other undecided at most.
    From here to the commit one approval of a type is written at a time, with
    no request in between, so the second sees the first. Of two still undecided
    the lower id goes on, and only the other is held. The undecided are read
    first: one that is settled between the two reads is then in the second.
    """
    if result.applied.outcome != APPROVE or not _comparable(item):
        return result, None
    await _approve_alone(session, item.media_type)
    twin = await _check_in_flight_twin(session, item, tmdb=tmdb)
    settled = await _check_settled_copy(session, item, tmdb=tmdb)
    if not settled and not twin:
        return result, None
    signals = {**(result.signals or {}), META_DUPLICATE: settled or CONCURRENT_DUPLICATE}
    return _judge(item, signals, now), settled


# What a copy of an approved item that still waits for a release means for it.
_HERE, _COMING, _PART = "here", "coming", "part"


def _copy_in_sight(item: MediaItem) -> bool:
    """Whether a person approved this item with a copy named on its page."""
    signals = item.signals or {}
    known, since = signals.get(META_DUPLICATE), signals.get(META_COPY_SINCE)
    return bool(known) and known != CONCURRENT_DUPLICATE and delivery._approved_by_a_person(item) and (
        since is None or item.reviewed_at > datetime.fromisoformat(since))


async def copy_of_waiting(session, item: MediaItem) -> tuple[str, str] | None:
    """The copy that is settled of an item with no release, and what it means for it: `_HERE`, `_COMING` or `_PART`.

    A copy is what every duplicate check calls one. Not for a person who
    approved the item with a settled copy in sight: they want both.
    """
    if not _comparable(item) or _copy_in_sight(item):
        return None
    check = (
        await session.execute(select(ContentCheck).where(ContentCheck.media_item_id == item.id))
    ).scalar_one_or_none()
    sure = check is not None and ((item.signals or {}).get(META_IDENTITY) or {}).get("ok") is True
    ours = replace(
        _stored_work(
            item.media_type, item.title, item.year, item.season, item.raw_text, item.named_tmdb_id, item.origin_key,
            check.tmdb_id if sure else None, sure,
        ),
        dated=_dup_title(item),
        **({"tmdb_title": check.tmdb_title, "tmdb_original_title": check.tmdb_original_title} if sure else {}),
    )
    for what, statuses, also, is_copy in (
        (_HERE, (ItemStatus.COMPLETED,), None, all_of_it),
        (_COMING, _SETTLED_STATUSES, _FETCHING, all_of_it),
        (_PART, _SETTLED_STATUSES, _FETCHING, same_work),
    ):
        if title := await _matching_title(session, item, statuses, also=also, ours=ours, is_copy=is_copy):
            return title, what
    return None


async def ask_or_leave(session, due: list[MediaItem]) -> tuple[int, Callable[[], Awaitable[None]]]:
    """Hand the worker each of these items with no release, but one a copy was approved of since. How many.

    A title downloads once. While its copy is on the way the item is left for
    another day, which counts as one it was asked for, so that it neither
    downloads beside a copy that arrives nor is lost with one that fails.
    When all of it is here, it is not asked for again. When only a part is,
    an episode of the season it asks for, a person is asked, as for any
    duplicate. Under the lock of `_last_look`, so a copy that is being
    approved at this moment is seen, or sees this one.

    The caller holds the rows and commits, and then awaits what is returned
    beside the number: the events and the reviewers' push.
    """
    now, asked = _now(), 0
    held: list[tuple[MediaItem, Verdict]] = []
    left: list[tuple[MediaItem, str, bool]] = []
    for media_type in sorted({item.media_type for item in due if _comparable(item)}, key=list(MediaType).index):
        await _approve_alone(session, media_type)
    for item in due:
        copy = await copy_of_waiting(session, item)
        if copy is None:
            if not _copy_in_sight(item) and META_DUPLICATE in (item.signals or {}):
                item.signals = {k: v for k, v in item.signals.items() if k not in (META_DUPLICATE, META_COPY_SINCE)}
            item.status, item.error_message, item.retry_after = ItemStatus.APPROVED, None, None
            asked += 1
            continue
        title, what = copy
        settled = f"Already approved in vettarr: {title}"
        first = (item.signals or {}).get(META_DUPLICATE) != settled
        signals = {**(item.signals or {}), META_DUPLICATE: settled}
        if first:
            # A person who approves it from here on has seen that there is a copy. One who did before has not.
            signals[META_COPY_SINCE] = now.isoformat()
        if what == _PART:
            verdict = _judge(item, signals, now)
            values = {**outcome_values(verdict, now, duplicate_of=settled), **retry.CLEARED}
            held.append((item, verdict))
        else:
            values = dict(retry.CLEARED) if what == _HERE else retry.ask_tomorrow(item)
            last = values["retry_after"] is None
            why = f'another post of it, "{title}", is {"downloaded" if what == _HERE else "approved or on its way"}; ' + (
                "this one is not asked for again by itself. Approve the item to ask for it as well" if last
                else "this one is looked at again in a day"
            )
            values |= {"error_message": f"{why[0].upper()}{why[1:]}", "signals": signals}
            if first or last:
                left.append((item, why, last and what != _HERE))
        for column, value in values.items():
            setattr(item, column, value)

    async def tell() -> None:
        for item, why, over in left:
            # `retrying` keeps it from the reviewers: nobody has to do anything while it goes on, or once the copy is here.
            events.emit(
                events.DELIVERY_FAILED, item.id, title=item.title, media_type=item.media_type.value,
                target=delivery.request_kind(item.origin_key) or delivery.QBITTORRENT,
                reason=why, retrying=not over, no_release=True,
            )
        for item, verdict in held:
            emit_decision(item, verdict)
            await held_for_review(item.id)

    return asked, tell


def _needed(item: MediaItem) -> set[str]:
    """What the decision about this item reads, under the scope its source, sender and clock pick."""
    cfg = settings.config
    return needed_signals(cfg.policy, item.media_type.value, context_signals(item, cfg, _now()))


async def _decide(
    session,
    item: MediaItem,
    tmdb_result: TMDBResult | None,
    parents_guide: ParentsGuide | None,
    book: BookVerdict | None,
    duplicate_of: str | None,
    now: datetime,
    twin_of: str | None = None,
    doubt: str | None = None,
    *,
    stored_search: bool = True,
) -> Verdict:
    """Gather the item's signals, evaluate the policy, and say what to do.

    ``doubt`` says why it is not known whether the item is a film or a series.

    With auto-approval off nothing that costs a request is asked: the
    decision is still made and recorded, from what was looked up already.
    """
    cfg = settings.config
    snapshot = await gather_signals(
        session, item, cfg,
        tmdb=tmdb_result, guide=parents_guide, book=book,
        book_looked_up=book is not None,
        duplicate_of=duplicate_of, twin_of=twin_of, now=now,
        lookups=cfg.policy.auto_approve != "off", stored_search=stored_search,
    )
    if doubt:
        snapshot[META_FILM_OR_SERIES] = doubt
    return _judge(item, snapshot, now)


def _judge(item: MediaItem, snapshot: dict, now: datetime) -> Verdict:
    """Evaluate the policy on signals already gathered. No I/O."""
    cfg = settings.config
    policy = cfg.policy
    decision = evaluate(
        item, snapshot, policy,
        now=now, default_min_votes=cfg.integrations.imdb_guide.min_votes,
    )
    return Verdict(decision, act(decision, policy.auto_approve), snapshot)


async def _lookup_book(item: MediaItem) -> BookVerdict | None:
    if item.media_type not in _BOOK_LOOKUP_TYPES or not item.title:
        return None
    if settings.config.policy.auto_approve == "off":
        return None
    if not _needed(item) & _CATALOGUE_SIGNALS:
        return None
    try:
        words = settings.config.release_words
        google = settings.config.integrations.google_books
        return await check_book(
            item.title, settings.google_books_api_key or None, words.format_tags, words.edition_tags,
            words.companion_words, google is None or google.enabled,
        )
    except Exception:
        log.exception("Book lookup failed for item %d", item.id)
        return BookVerdict(error="network error")


def _source_key(item: MediaItem) -> str | None:
    """The key of the source whose formats read this item.

    Its own; a row from before sources existed has none and is read as its
    chat's source, or else as the first userbot source.
    """
    if item.source_key:
        return item.source_key
    source = source_for(None, item.telegram_chat_id)
    return source.key if source is not None else None


@dryrun.about_item("item_id")
async def process_item(item_id: int, *, link_again: bool = False) -> None:
    """Read, look up and decide one item. ``link_again`` first resolves the link it was kept for."""
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        if not item or item.status != ItemStatus.PENDING_PARSE:
            return

        # A post is read with the formats of the source it came from.
        source = _source_key(item)
        if link_again:
            linked = await read_link_again(item.raw_text, source=source)
            if linked and not await _write_if_still(session, item, ItemStatus.PENDING_PARSE, linked):
                log.info("Item %d is another run's already; leaving it alone", item_id)
                return
            if (status := linked.get("status")) is not None:
                if status == ItemStatus.PENDING_REVIEW:
                    await held_for_review(item_id)
                return
        parsed = parse_message(item.raw_text, source=source)
        if item.title and item.media_type != MediaType.UNKNOWN:
            # Intake already named it (a torrent's name, an id link, a typed
            # title): that wins, and the parser fills in the rest.
            parsed.title, parsed.media_type = item.title, item.media_type
            parsed.year = item.year or parsed.year
            # A film has none: an earlier run may have found that "Open Season 2" is a film's title.
            parsed.season = None if item.media_type == MediaType.MOVIE else item.season or parsed.season
        read = {
            "media_type": parsed.media_type,
            "title": parsed.title,
            "year": parsed.year,
            "quality": parsed.quality,
            "source": parsed.source,
            "season": parsed.season,
            "size_text": parsed.size_text,
            "release_group": parsed.release_group,
            "external_links": parsed.external_links,
        }

        if not parsed.is_valid:
            non_media = classify_non_media(item.raw_text, source=source)
            if non_media:
                # The operator's own notes and the links they drop in the same group.
                # Terminal: never reviewed, never re-parsed, never deleted.
                read.update(status=ItemStatus.IGNORED, error_message=non_media)
                if await _write_if_still(session, item, ItemStatus.PENDING_PARSE, read):
                    log.info("Ignoring non-media message (id=%d): %s", item_id, non_media)
                return
            read["status"] = ItemStatus.PARSE_FAILED
            if item.error_message == OP_REPARSE:
                read["error_message"] = "Reparse failed"
            await _write_if_still(session, item, ItemStatus.PENDING_PARSE, read)
            return

        film, doubt = await _film_after_all(item, parsed.title, parsed.media_type)
        read.update(film, status=ItemStatus.PARSED)
        if not await _write_if_still(session, item, ItemStatus.PENDING_PARSE, read):
            log.info("Item %d is another run's already; leaving it alone", item_id)
            return

        tmdb_result: TMDBResult | None = None
        parents_guide: ParentsGuide | None = None
        recommendation: Recommendation | None = None
        flags: list[str] = []
        # Only a video is parked in CHECKING, and CHECKING is the only status
        # this run passes through that a human can act on meanwhile.
        checking = item.media_type in _VIDEO_TYPES and bool(item.title)
        if checking:
            checked = await _check_content(session, item)
            if checked is None:
                log.info("Item %d is another run's already; leaving it alone", item_id)
                return
            tmdb_result, parents_guide = checked

        dup_match = await _check_duplicate(session, item, tmdb=tmdb_result)
        twin_of = None if dup_match else await _check_in_flight_twin(session, item, tmdb=tmdb_result)
        book = None if dup_match else await _lookup_book(item)

        if dup_match:
            log.info("Duplicate detected for '%s' (id=%d): %s", item.title, item.id, dup_match)
        elif twin_of:
            log.info(
                "Another post of '%s' is still being processed; item %d goes to review",
                item.title, item.id,
            )

        now = _now()
        result = await _decide(
            session, item, tmdb_result, parents_guide, book, dup_match, now, twin_of=twin_of, doubt=doubt,
        )
        result, settled = await _last_look(session, item, result, now, tmdb=tmdb_result)
        dup_match = dup_match or settled
        if checking:
            recommendation, flags = flags_of(result.decision)
        values = outcome_values(
            result, now,
            recommendation=recommendation,
            flags=flags,
            duplicate_of=dup_match,
            reparsing=item.error_message == OP_REPARSE,
        )

        still = ItemStatus.CHECKING if checking else ItemStatus.PARSED
        if not await _write_if_still(session, item, still, values):
            log.info(
                "Item %d ('%s') was decided elsewhere while it was being "
                "checked; dropping the %s this run reached",
                item_id, parsed.title, result.decision.outcome,
            )
            return

        emit_decision(item, result)
        log.info(
            "Item %d ('%s'): %s, %s (%s)",
            item.id, item.title, result.decision.outcome, result.applied.outcome,
            "; ".join(r.text for r in result.applied.reasons),
        )
        if values["status"] == ItemStatus.PENDING_REVIEW:
            await held_for_review(item.id)
        elif values["status"] == ItemStatus.REJECTED:
            await _decline_request(item)


async def _decline_request(item: MediaItem) -> None:
    """A rejection the policy made of a request is passed on: Seerr declines it, AudioBookRequest deletes it.

    Never raises: the decision is written, and an app that cannot be told
    now is told by the source's next poll, which finds the request still
    waiting beside a rejected item.
    """
    if delivery.request_kind(item.origin_key) is None:
        return
    try:
        await delivery.decline_for(item.id, item.origin_key)
    except Exception:
        log.exception("Could not decline the request of item %d", item.id)


async def _check_content(
    session, item: MediaItem
) -> tuple[TMDBResult, ParentsGuide] | None:
    """The pipeline's content check: park the item in CHECKING, then look it up.

    Nothing about the verdict is written to the item here. What this returns is
    written once, at the end, through a conditional UPDATE -- which is the only
    way a rejection taken mid-lookup survives. None when the item is no longer
    PARSED: another run took it.
    """
    if not await _write_if_still(session, item, ItemStatus.PARSED, {"status": ItemStatus.CHECKING}):
        return None
    return await _run_content_check(session, item)


def _named_id(item: MediaItem) -> int | None:
    """The TMDB id the item itself names, by which its record is read, never by its title.

    A Seerr request names its title by TMDB id, and that id is what gets
    approved there. So is a title a link named, on every check.
    """
    asked = tmdb_link(item.raw_text) if seerr_api.request_of(item.origin_key) else None
    return asked[1] if asked is not None else item.named_tmdb_id


async def _film_after_all(
    item: MediaItem, title: str | None, media_type: MediaType,
) -> tuple[dict, str | None]:
    """What to write on an item read as a series when it is a film (``ingest.film_of``), and why nobody could say.

    Writes nothing: the lookup takes network time, and a person may decide
    the item meanwhile. The caller puts the columns in its conditional UPDATE.
    """
    if _named_id(item) is not None:
        return {}, None
    try:
        film = await ingest.film_of(title, media_type, item.raw_text)
    except ingest.LookupFailed as exc:
        return {}, str(exc)
    if film is None:
        return {}, None
    return {"title": film.title, "year": film.year, "season": None, "media_type": film.media_type}, None


class LookupMissed(Exception):
    """The title lookup found nothing where the item's stored check has a match.

    An outage, a refused key and a rate limit all come back as "no match". A
    caller that asked to keep a stored match (a person's re-run) writes
    nothing then, instead of deciding the item on data it has just lost.
    """


@dryrun.about_item("item")
async def _run_content_check(
    session, item: MediaItem, *, keep_match: bool = False, match: TMDBResult | None = None,
) -> tuple[TMDBResult, ParentsGuide]:
    """Look the title up and store the content check. Never touches status.

    The caller owns the item's status and error message, because the two
    callers own them differently: the pipeline holds a loaded row, while the
    hourly re-check writes its result through a conditional UPDATE so a human
    decision taken mid-lookup is never overwritten.

    With ``keep_match``, a lookup that comes back empty for an item whose
    stored check has a match raises ``LookupMissed`` and stores nothing.

    A stored answer to whether the match is the title asked for is renewed
    with it: the duplicate check of another item reads both before this one is
    decided, and after a run that broke off.

    ``match`` is the record of a title a person set. It is not looked up again,
    and nothing is committed: the caller writes it together with the decision.
    """
    tmdb_result = TMDBResult()
    parents_guide = ParentsGuide()

    named = _named_id(item)
    try:
        if match is not None:
            tmdb_result = match
        elif named is not None:
            tmdb_result = await tmdb_client.by_id(named, item.media_type)
        else:
            tmdb_result = await tmdb_client.search(item.title, item.year, item.media_type)
    except Exception:
        tmdb_result.lookup_failed = True
        log.exception("TMDB search failed for item %d", item.id)

    # The parents guide is asked for only while a rule reads it.
    cfg = settings.config
    wants_guide = cfg.integrations.enabled("imdb_guide") and any(
        name.startswith("imdb.") for name in _needed(item)
    )
    if tmdb_result.imdb_id and wants_guide:
        try:
            parents_guide = await fetch_parents_guide(tmdb_result.imdb_id)
        except Exception:
            log.exception("IMDb parents guide failed for %s", tmdb_result.imdb_id)

    title_flags = title_rule_hits(cfg.policy, item.media_type.value, tmdb_result, cfg)

    existing = (
        await session.execute(
            select(ContentCheck).where(ContentCheck.media_item_id == item.id)
        )
    ).scalar_one_or_none()
    if keep_match and existing is not None and existing.tmdb_id and not tmdb_result.tmdb_id:
        raise LookupMissed(item.id)
    check = existing or ContentCheck(media_item_id=item.id)
    check.tmdb_id = tmdb_result.tmdb_id
    check.tmdb_title = tmdb_result.title
    check.tmdb_original_title = tmdb_result.original_title
    check.imdb_id = tmdb_result.imdb_id
    check.poster_url = tmdb_result.poster_url
    check.backdrop_url = tmdb_result.backdrop_url
    check.genres = tmdb_result.genres
    check.keywords = tmdb_result.keywords
    check.plot = tmdb_result.plot
    check.certifications = tmdb_result.certifications
    check.sex_rating = parents_guide.sex_rating
    check.violence_rating = parents_guide.violence_rating
    check.profanity_rating = parents_guide.profanity_rating
    check.frightening_rating = parents_guide.frightening_rating
    check.alcohol_rating = parents_guide.alcohol_rating
    check.guide_votes = dict(parents_guide.votes)
    # The 0.11 content flag column, now: did a keyword or genre rule hit.
    check.title_rule_hit = bool(title_flags)
    check.title_rule_words = title_flags
    if existing is None:
        session.add(check)
    if match is None:
        if META_IDENTITY in (item.signals or {}):
            item.signals = {**item.signals, META_IDENTITY: identity(tmdb_result, item)}
        await session.commit()

    log.info(
        "Content check done for '%s' (id=%d): title flags=%d guide_fetched=%s",
        item.title, item.id, len(title_flags), parents_guide.fetched,
    )
    return tmdb_result, parents_guide


async def _claim_waiting_item(session, item_id: int) -> MediaItem | None:
    """Take an item out of the waiting queue, or return None if somebody beat us.

    One statement, so two workers cannot both believe they have it: only the
    UPDATE that still saw AWAITING_DATA returns a row.
    """
    claimed = await session.execute(
        update(MediaItem)
        .where(
            MediaItem.id == item_id,
            MediaItem.status == ItemStatus.AWAITING_DATA,
        )
        .values(status=ItemStatus.CHECKING, error_message=OP_RECHECK)
        .returning(MediaItem.id)
    )
    if claimed.scalar_one_or_none() is None:
        return None
    await session.commit()
    return await session.get(MediaItem, item_id)


async def _release_waiting_item(
    item_id: int, status: ItemStatus = ItemStatus.AWAITING_DATA, error_message: str | None = None,
    held: tuple[ItemStatus, str] = (ItemStatus.CHECKING, OP_RECHECK),
) -> None:
    """Put a claim back after a failed re-check, if it is still ours."""
    async with async_session() as session:
        await session.execute(
            update(MediaItem)
            .where(
                MediaItem.id == item_id,
                MediaItem.status == held[0],
                MediaItem.error_message == held[1],
            )
            .values(status=status, error_message=error_message)
        )
        await session.commit()


_WAITING = (ItemStatus.AWAITING_DATA, None)
# Claims that could not be put back because the database did not answer, and
# the status and the message each is put back with, and is held by when another action took it.
_unreleased: dict[int, tuple] = {}


def give_back_later(item_id: int, status: ItemStatus, error_message: str | None, **held) -> None:
    """The next re-check puts this claim back to where it was before it starts."""
    _unreleased[item_id] = (status, error_message, *held.values())


async def _give_back(*item_ids: int) -> None:
    """Put claims back. Never raises: one that cannot be is put back before the next pass."""
    for item_id in item_ids:
        try:
            await _release_waiting_item(item_id, *_unreleased.get(item_id, _WAITING))
            _unreleased.pop(item_id, None)
        except Exception:
            log.exception("Could not put item %d back; the next re-check does", item_id)
            _unreleased.setdefault(item_id, _WAITING)


async def _write_recheck_result(
    session,
    item_id: int,
    result: Verdict,
    recommendation: Recommendation,
    flags: list[str],
    duplicate_of: str | None,
    now: datetime,
    *,
    named: dict | None = None,
    film: dict | None = None,
) -> bool:
    """Write the decision, but only if the item is still the one we claimed.

    Everything between the claim and here is network time. If the operator rejected
    the item while TMDB and IMDb were being asked, their decision is the one that
    counts and this UPDATE matches nothing.

    ``named`` is the columns of a title a person set. They land with the
    decision or not at all, and the searches for the title before it go. So
    does a hand-over of it that was never answered: the worker would take that
    one up for the title that was set (``search_jobs._attach``). ``film`` is
    what the item turned out to be meanwhile (``_film_after_all``), and lands
    or is dropped with the decision too.
    """
    values = {
        # The claim's marker is on the row, so a decision with nothing to say clears it, as a re-parse does.
        **outcome_values(
            result, now, recommendation=recommendation, flags=flags, duplicate_of=duplicate_of, reparsing=True),
        **(film or {}),
        **(named or {}),
    }

    written = await session.execute(
        update(MediaItem)
        .where(
            MediaItem.id == item_id,
            MediaItem.status == ItemStatus.CHECKING,
            MediaItem.error_message == OP_RECHECK,
        )
        .values(**values)
        .returning(MediaItem.id)
    )
    if written.scalar_one_or_none() is None:
        await session.rollback()
        return False
    if named:
        await session.execute(delete(TorrentSearch).where(TorrentSearch.media_item_id == item_id))
        await delivery.forget_marks(session, [item_id])
        await session.execute(
            update(Download)
            .where(Download.media_item_id == item_id, Download.status == DownloadStatus.PENDING)
            .values(status=DownloadStatus.ERROR)
        )
    await session.commit()
    return True


async def _decide_again(
    session, item: MediaItem, *, doubt: str | None = None, **lookup,
) -> tuple[Verdict, Recommendation, list[str], str | None]:
    """Look a claimed item up and decide it: the verdict, its flag and why, and the copy it duplicates.

    ``doubt`` is why nobody could say whether it is a film or a series;
    ``lookup`` is passed on to ``_run_content_check``.
    """
    tmdb_result: TMDBResult | None = None
    parents_guide: ParentsGuide | None = None
    recommendation, flags = Recommendation.NEUTRAL, []
    if item.media_type in _VIDEO_TYPES and item.title:
        tmdb_result, parents_guide = await _run_content_check(session, item, **lookup)
    # Asked again, not carried over: a title approved by hand in the
    # meantime must not be downloaded a second time.
    duplicate_of = await _check_duplicate(session, item, tmdb=tmdb_result)
    book = None if duplicate_of else await _lookup_book(item)
    now = _now()
    result = await _decide(
        session, item, tmdb_result, parents_guide, book, duplicate_of, now, doubt=doubt,
        stored_search=lookup.get("match") is None,
    )
    result, settled = await _last_look(session, item, result, now, tmdb=tmdb_result)
    if item.media_type in _VIDEO_TYPES:
        recommendation, flags = flags_of(result.decision)
    return result, recommendation, flags, duplicate_of or settled


@dryrun.about_item("item_id")
async def decide_with_match(item_id: int, match: TMDBResult, *, was_held: bool) -> str | None:
    """Decide a claimed item (``OP_RECHECK``) as the title a person set. What was done, or None.

    The item becomes that title, as one a link named is: its id, its name and
    its year, so the search, the delivery and the duplicate checks all ask for
    what was judged. What the post said is kept in the signals. Everything is
    written in one transaction, on the condition every re-check has: when a
    person rejected the item meanwhile, or a step here raised, nothing of the
    new title is stored.

    ``was_held`` is whether it was in the review queue already: the reviewers
    were told of it then, and are told now when it only just got there.
    """
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        if item is None:
            return None
        found = (
            await session.execute(
                select(ContentCheck.tmdb_id, ContentCheck.tmdb_title).where(ContentCheck.media_item_id == item_id)
            )
        ).one_or_none()
        was, old_title = found or (None, None)
        # Set a second time, the item's own title is the first one's, not the post's.
        before = match_set(item) or {"post_title": item.title, "post_year": item.year}
        named = {
            "named_tmdb_id": match.tmdb_id, "title": (match.title or match.original_title)[:500], "year": match.year,
        }
        chosen = {
            "id": match.tmdb_id, "title": named["title"], "year": match.year, "was": was,
            "post_title": before["post_title"], "post_year": before["post_year"],
        }
        # Read by the checks below, and not the session's to write: the last UPDATE does.
        for column, value in {**named, "signals": {**(item.signals or {}), META_MATCH_SET: chosen}}.items():
            set_committed_value(item, column, value)
        # Unflushed until then too, so nobody waits on this item's rows while the lookups run.
        with session.no_autoflush:
            decided = await _decide_again(session, item, match=match)
            if not await _write_recheck_result(session, item_id, *decided, _now(), named=named):
                return None
    result = decided[0]
    events.emit(
        events.MATCH_SET, item_id, title=chosen["title"], year=match.year, media_type=item.media_type.value,
        tmdb_id=match.tmdb_id, old_tmdb_id=was, old_title=old_title, post_title=chosen["post_title"],
    )
    emit_decision(item, result, newly_held=not was_held)
    log.info("Item %d: a person set its TMDB match to %s (was %s): %s", item_id, match.tmdb_id, was, result.applied.outcome)
    if result.applied.outcome == REVIEW and not was_held:
        await held_for_review(item_id)
    return result.applied.outcome


async def recheck_waiting_items(
    limit: int | None = None,
    *,
    only_ids: Collection[int] | None = None,
    decisions: list[str] | None = None,
    push_held: bool = True,
    keep_match: bool = False,
    missed: list[int] | None = None,
) -> int:
    """Re-decide items parked waiting for parental-guide data.

    The items are picked once, at the start, and each is looked at once: one
    that goes on waiting cannot keep a later one from its turn. Each is claimed
    with one atomic statement and its result written back conditionally on that
    claim, so neither a second worker nor a human decision taken mid-lookup can
    be overwritten.

    `only_ids` narrows the pick to those items, and `decisions` collects what
    was done with every item this run wrote (approve, review, reject, wait).
    Both are for the backlog re-run, which also passes `push_held=False`: its
    items were pushed to the reviewers when they were first held, and one that
    is still held must not reach them a second time.

    `keep_match` is for a person's re-run of an item that was already looked
    up: when the title lookup now comes back empty, nothing is written (not
    the check, not a decision), the item stays waiting and its id is added to
    `missed`.
    """
    await _give_back(*_unreleased)
    pick = select(MediaItem.id).where(MediaItem.status == ItemStatus.AWAITING_DATA)
    if only_ids is not None:
        pick = pick.where(MediaItem.id.in_(list(only_ids)))
    async with async_session() as session:
        ids = (
            await session.execute(pick.order_by(MediaItem.created_at).limit(limit))
        ).scalars().all()

    count = 0
    for item_id in ids:
        item = None
        try:
            async with async_session() as session:
                item = await _claim_waiting_item(session, item_id)
                if item is None:
                    continue
                film, doubt = await _film_after_all(item, item.title, item.media_type)
                if doubt and keep_match:
                    raise LookupMissed(item_id)
                for column, value in film.items():
                    # Read as the film from here on, and written with the decision only: this marks nothing as changed.
                    set_committed_value(item, column, value)
                decided = await _decide_again(session, item, doubt=doubt, keep_match=keep_match)
                result = decided[0]
                if await _write_recheck_result(session, item_id, *decided, _now(), film=film):
                    count += 1
                    if decisions is not None:
                        decisions.append(result.applied.outcome)
                    emit_decision(item, result, newly_held=push_held)
                    log.info(
                        "Re-checked waiting item %d: %s (%s)",
                        item_id, result.applied.outcome,
                        "; ".join(r.text for r in result.applied.reasons),
                    )
                    if result.applied.outcome == REVIEW and push_held:
                        await held_for_review(item_id)
                    elif result.applied.outcome == REJECT:
                        await _decline_request(item)
                else:
                    log.info(
                        "Waiting item %d was decided elsewhere; leaving it alone",
                        item_id,
                    )
        except LookupMissed:
            log.warning(
                "Re-check of item %d found no title where one is stored; nothing written",
                item_id,
            )
            await _give_back(item_id)
            if missed is not None:
                missed.append(item_id)
        except asyncio.CancelledError:
            if item is not None:
                await asyncio.shield(_give_back(item_id))
            raise
        except Exception:
            log.exception("Re-check failed for waiting item %d", item_id)
            await _give_back(item_id)
    return count


@dataclass(frozen=True)
class RerunSummary:
    requeued: int = 0
    redecided: int = 0
    auto_approved: int = 0
    still_review: int = 0
    waiting: int = 0
    rejected: int = 0
    #: Set when nothing was looked at, with the reason.
    skipped: str | None = None

    def text(self) -> str:
        if self.skipped:
            return f"Re-run: {self.skipped}"
        if not self.requeued:
            return (
                "Re-run: nothing in the review queue is there for a setting that has changed since."
            )
        lines = [
            f"Re-run: {self.requeued} re-queued, {self.redecided} re-decided.",
            f"Auto-approved: {self.auto_approved}",
            f"Still review: {self.still_review}",
            f"Waiting for data: {self.waiting}",
        ]
        if self.rejected:
            lines.append(f"Rejected: {self.rejected}")
        left = self.requeued - self.redecided
        if left:
            lines.append(
                f"Not re-decided here: {left} (decided by hand meanwhile, failed, "
                "or past the loop bound; the hourly re-check takes any still waiting)"
            )
        return "\n".join(lines)


def _requeue_filter():
    """Never touched by a human, and sent to review by the policy itself."""
    return (
        MediaItem.status == ItemStatus.PENDING_REVIEW,
        MediaItem.reviewed_at.is_(None),
        MediaItem.auto_decision == AutoDecision.NEEDS_REVIEW,
    )


async def rerun_pending_reviews(max_loops: int = RERUN_MAX_LOOPS) -> RerunSummary:
    """Decide again every review a setting made, where that setting has moved.

    Items whose first stored reason is a setting (auto-approval off, shadow
    mode, a type held by its mode) go back to AWAITING_DATA in one
    conditional UPDATE, and are then re-decided through the hourly re-check's
    own claim and conditional write. A human decision taken at any point
    wins: the UPDATE skips anything already reviewed, and the claim skips
    anything no longer waiting. Rule hits, duplicates and wrong matches are
    never re-run.

    Only what could end somewhere else is re-queued (`worth_rerunning`):
    nothing while auto-approval is off, no shadow review of this same policy
    while still in shadow, no item whose type is still held by its mode. A
    row 0.11 decided is read by its own words: the switch being off and a
    type outside its list are settings, anything else is not re-run.
    """
    policy = settings.config.policy
    if policy.auto_approve == "off":
        return RerunSummary(
            skipped="auto-approval is off, so every item would be held again. "
            "Set policy.auto_approve to shadow or on first."
        )
    async with async_session() as session:
        rows = (
            await session.execute(
                select(
                    MediaItem.id, MediaItem.reasons, MediaItem.auto_reasons,
                    MediaItem.policy_version, MediaItem.media_type,
                ).where(*_requeue_filter())
            )
        ).all()
        candidates = [
            item_id for item_id, reasons, auto_reasons, version, media_type in rows
            if worth_rerunning(reasons, auto_reasons, version, media_type, policy)
        ]
        if not candidates:
            return RerunSummary()
        requeued = list(
            (
                await session.execute(
                    update(MediaItem)
                    .where(MediaItem.id.in_(candidates), *_requeue_filter())
                    .values(status=ItemStatus.AWAITING_DATA)
                    .returning(MediaItem.id)
                )
            ).scalars().all()
        )
        await session.commit()
    log.info("Re-run: %d policy reviews re-queued", len(requeued))

    # Batch by batch over our own ids, never the whole waiting queue: an item
    # that waits again stays AWAITING_DATA, so "until nothing was re-checked"
    # would re-ask TMDB for it on every loop.
    decisions: list[str] = []
    pending = requeued
    loops = 0
    while pending and loops < max_loops:
        batch, pending = pending[:RECHECK_BATCH], pending[RECHECK_BATCH:]
        loops += 1
        await recheck_waiting_items(
            len(batch), only_ids=batch, decisions=decisions, push_held=False,
        )

    summary = RerunSummary(
        requeued=len(requeued),
        redecided=len(decisions),
        auto_approved=decisions.count(APPROVE),
        still_review=decisions.count(REVIEW),
        waiting=decisions.count(WAIT),
        rejected=decisions.count(REJECT),
    )
    log.info("%s", summary.text().replace("\n", "; "))
    return summary


async def requeue_unfinished() -> int:
    """Queue again every item the last process read and never decided. Run once at start-up.

    The queue is in memory, and reading the message again finds the item
    already there, so nothing else comes back for these. A Seerr or an
    AudioBookRequest request is among them: its source's poll queues only one
    that still waits there. An operation's own row (a re-check, a reparse) is
    recovered by that operation (`search_jobs`).
    """
    async with async_session() as session:
        found = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.status.in_(ingest.UNFINISHED),
                MediaItem.error_message.is_(None),
                MediaItem.auto_decided_at.is_(None),
                MediaItem.reviewed_at.is_(None),
                MediaItem.id.notin_(select(Download.media_item_id)),
            )
            .values(status=ItemStatus.PENDING_PARSE)
            .returning(MediaItem.id)
        )
        ids = sorted(found.scalars().all())
        await session.commit()
    for item_id in ids:
        ingest.enqueue(item_id)
    if ids:
        log.warning("Queued %d items again that were read and never decided", len(ids))
    return len(ids)


# Item id -> how many times in a row its processing raised.
_failures: dict[int, int] = {}


async def _start_again(item_id: int) -> bool:
    """Send an item back to the start of the pipeline. False when it is decided, or an operation's."""
    async with async_session() as session:
        moved = await session.execute(
            update(MediaItem)
            .where(
                MediaItem.id == item_id,
                MediaItem.status.in_(ingest.UNFINISHED),
                MediaItem.error_message.is_(None),
            )
            .values(status=ItemStatus.PENDING_PARSE)
            .returning(MediaItem.id)
        )
        found = moved.scalar_one_or_none() is not None
        await session.commit()
    return found


async def _hold_unfinished(item_id: int, tries: int, exc: Exception) -> None:
    """Hand an item that cannot be processed to a person, unless it is decided after all."""
    async with async_session() as session:
        item = await session.get(MediaItem, item_id)
        if item is None or item.status not in ingest.UNFINISHED or item.error_message is not None:
            return
        reasons = (Reason(
            UNAVAILABLE, None,
            f"It could not be checked: {tries} tries failed ({type(exc).__name__}). "
            "The service log has the details.",
        ),)
        held = Verdict(
            Decision(REVIEW, reasons, policy_version(settings.config.policy)), Applied(REVIEW, reasons),
        )
        if not await _write_if_still(session, item, item.status, decision_values(held, _now())):
            return
        emit_decision(item, held)
    await held_for_review(item_id)


async def _work(item_id: int) -> float | None:
    """Process one queued item. The seconds until its next try, or None when it is out of the pipeline's hands.

    An exception says nothing about whether the decision was written, so the
    row is asked: a decided one is done, and only an undecided one is tried
    again. While the database cannot even take the hold, the item is kept.
    """
    try:
        if item_id in _failures and not await _start_again(item_id):
            return None
        await process_item(item_id)
        return None
    except Exception as exc:
        log.exception("Pipeline failed for item %d", item_id)
        tries = _failures[item_id] = _failures.get(item_id, 0) + 1
        try:
            if tries > len(_RETRY_DELAYS):
                await _hold_unfinished(item_id, tries, exc)
                return None
            if not await _start_again(item_id):
                return None
        except Exception:
            log.exception("Could not write what is next for item %d; it is tried again", item_id)
        return _RETRY_DELAYS[min(tries, len(_RETRY_DELAYS)) - 1]


async def process_queue(queue) -> None:
    """Worker that processes items from the ingestion queue."""
    while True:
        item_id = await queue.get()
        wait = None
        try:
            wait = await _work(item_id)
        finally:
            if wait is None:
                _failures.pop(item_id, None)
                ingest.release(item_id)
            else:
                # Not slept out here: the other items need the worker.
                asyncio.get_running_loop().call_later(wait, queue.put_nowait, item_id)
            queue.task_done()


async def reprocess_failed() -> int:
    """Re-parse items that previously failed parsing."""
    async with async_session() as session:
        result = await session.execute(
            select(MediaItem.id, MediaItem.error_message).where(MediaItem.status == ItemStatus.PARSE_FAILED)
        )
        rows = result.all()

    count = 0
    for item_id, said in rows:
        async with async_session() as session:
            result = await session.execute(
                update(MediaItem)
                .where(
                    MediaItem.id == item_id,
                    MediaItem.status == ItemStatus.PARSE_FAILED,
                )
                .values(
                    status=ItemStatus.PENDING_PARSE,
                    error_message=OP_REPARSE,
                )
                .returning(MediaItem.id)
            )
            if result.scalar_one_or_none() is None:
                continue
            await session.commit()
        try:
            await process_item(item_id, link_again=said in LINK_NOT_READ)
        except Exception:
            log.exception("Reparse failed for item %d", item_id)
            async with async_session() as session:
                await session.execute(
                    update(MediaItem)
                    .where(
                        MediaItem.id == item_id,
                        MediaItem.error_message == OP_REPARSE,
                        # A rejection leaves the marker, and it stands.
                        MediaItem.status.in_(ingest.UNFINISHED),
                    )
                    .values(
                        status=ItemStatus.ERROR,
                        error_message="Reparse failed; recheck item",
                    )
                )
                await session.commit()
        count += 1
    return count
