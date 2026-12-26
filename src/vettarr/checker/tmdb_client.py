from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from functools import cached_property

import httpx

from vettarr.checker.folding import holds_title, normalise, written_names
from vettarr.config import settings
from vettarr.config.signals import certification_rank
from vettarr.models import MediaType
from vettarr.searcher.tracker_guard import parse_retry_after

log = logging.getLogger(__name__)

_BASE = "https://api.themoviedb.org/3"
_IMG_BASE = "https://image.tmdb.org/t/p"

# A request that failed in passing gets one more attempt. Its pause and the
# attempt itself together take no more than _RETRY_SECONDS.
_RETRY_SECONDS = 3.0
_RETRY_PAUSE = 0.5
_PASSING_STATUSES = frozenset({429, 500, 502, 503, 504})

# How the TMDB record was found. A record found only after the year was
# dropped is never trusted enough to approve by itself.
MATCH_NONE = "none"
MATCH_WITH_YEAR = "with_year"
MATCH_NO_YEAR = "no_year"
MATCH_YEAR_DROPPED = "year_dropped"

# What a search result calls its titles. TMDB names them differently for films
# and for television.
_MOVIE_TITLE_FIELDS = ("title", "original_title")
_TV_TITLE_FIELDS = ("name", "original_name")


@dataclass
class TMDBResult:
    tmdb_id: int | None = None
    imdb_id: str | None = None
    title: str | None = None
    #: The title in its own language, which is what a scene release usually
    #: carries while `title` comes back localised.
    original_title: str | None = None
    #: Release year (films) or first-air year (series) of the matched record.
    year: int | None = None
    #: One of MATCH_NONE / MATCH_WITH_YEAR / MATCH_NO_YEAR / MATCH_YEAR_DROPPED.
    match_mode: str = MATCH_NONE
    poster_url: str | None = None
    backdrop_url: str | None = None
    genres: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    plot: str | None = None
    #: Country -> its strictest rating.
    certifications: dict[str, str] = field(default_factory=dict)
    #: Country -> every distinct rating TMDB lists for it.
    all_certifications: dict[str, list[str]] = field(default_factory=dict)
    #: TMDB genre ids, beside the localised names in `genres`. A rule names a
    #: genre by id so it reads the same whatever the language.
    genre_ids: list[int] = field(default_factory=list)
    original_language: str | None = None
    #: Production countries (films) or origin countries (series), ISO 3166-1.
    countries: list[str] = field(default_factory=list)
    runtime: int | None = None
    vote_average: float | None = None
    vote_count: int | None = None
    adult: bool | None = None
    #: Part of a collection (a saga or a sequel). Films only.
    collection: bool | None = None
    #: The first day anyone could watch it, ``YYYY-MM-DD``: the earliest
    #: theatrical, digital, physical or TV release in any country (films; a
    #: festival premiere does not count), or the first air date (series).
    released_on: str | None = None
    cast: list[str] = field(default_factory=list)
    crew: list[str] = field(default_factory=list)
    studios: list[str] = field(default_factory=list)
    #: Series only: TMDB's status ("Ended", "Returning Series", ...), the
    #: episode count of the whole show and of each season.
    status: str | None = None
    number_of_episodes: int | None = None
    season_episodes: dict[int, int] = field(default_factory=dict)
    #: How many records the search returned that the post could mean: each one
    #: whose title, normalised, is exactly the title that was searched for and,
    #: when the post has a year, whose year fits it, and each better-known one
    #: that a less known match can be mistaken for (see ``_pick``). A post with
    #: no year can only be confirmed when that number is 1: "Suspiria" returns
    #: two films called Suspiria, and nothing in the post says which one it is.
    exact_title_hits: int = 0
    #: The lookup got no usable answer: a timeout, a refused key, a rate limit
    #: or a server error. An empty result without it is a real "no match".
    lookup_failed: bool = False


def _exact_titles(results: list, title: str, fields: tuple[str, str]) -> list[dict]:
    """The search results that carry exactly the title that was searched for, each record once.

    Normalised on both sides, so accents and punctuation do not count as a
    difference. Both the localised and the original title are looked at,
    because a match on either one is what `identity_problem` accepts.
    """
    wanted = normalise(title)
    if not wanted:
        return []
    exact, seen = [], set()
    for record in results:
        if record.get("id") is not None and record["id"] in seen:
            continue
        if any(normalise(name) == wanted for name in written_names(*(record.get(field) for field in fields))):
            exact.append(record)
            seen.add(record.get("id"))
    return exact


def _exact_title_hits(results: list, title: str, fields: tuple[str, str]) -> int:
    return len(_exact_titles(results, title, fields))


# Of two records with one title and one year, a post means the known one when
# the others are entries hardly anybody has seen: a short film, a duplicate.
_KNOWN_VOTES = 100
_UNKNOWN_VOTES = 10


def _votes(record: dict) -> int:
    return _int(record.get("vote_count")) or 0


def _pick(
    results: list, title: str, year: int | None, fields: tuple[str, str], date_field: str
) -> tuple[int | None, int]:
    """The record a post most likely means, and how many it could mean.

    TMDB sorts by popularity, so its first result can be a sequel, or another
    film the post does not name. An exact title comes before it. With a year,
    the exact titles of that year count, or, when there is none, those a year
    away: release groups and TMDB differ by one. Several of them is a doubt
    for a person, unless one is known and every other is not. Without an
    exact title that fits, it is TMDB's first result, as the checks after
    this one judge it.

    A record few people know is also a doubt beside a known one the post can
    mean: the same title a year away, or a longer title around it.
    """
    results = [r for r in results if r.get("id") is not None]
    if not results:
        return None, 0

    def away(record: dict) -> int | None:
        found = _year_of(record.get(date_field))
        return None if year is None or found is None else abs(found - year)

    fitting = _exact_titles(results, title, fields)
    if year is not None:
        near = [r for r in fitting if away(r) in (0, 1)]
        fitting = [r for r in near if away(r) == 0] or near
        known = [r for r in fitting if _votes(r) >= _UNKNOWN_VOTES]
        if len(fitting) > 1 and len(known) == 1 and _votes(known[0]) >= _KNOWN_VOTES:
            fitting = known
    if not fitting:
        return results[0]["id"], 0
    rivals = 0
    if len(fitting) == 1 and _votes(fitting[0]) < _KNOWN_VOTES:
        wanted = normalise(title)
        rivals = len({
            r["id"] for r in results
            if r["id"] != fitting[0]["id"] and _votes(r) >= _KNOWN_VOTES and (year is None or away(r) in (0, 1))
            and any(holds_title(normalise(name), wanted) for name in written_names(*(r.get(field) for field in fields)))
        })
    return fitting[0]["id"], len(fitting) + rivals


#: TMDB release types a viewer could watch: limited theatrical, theatrical,
#: digital, physical, TV. Type 1, a premiere, is a festival screening.
_VIEWABLE_RELEASE_TYPES = frozenset({2, 3, 4, 5, 6})
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _day_of(date_text: object) -> str | None:
    """``2007-05-04`` from TMDB's ``2007-05-04T00:00:00.000Z`` or ``2007-05-04``."""
    if isinstance(date_text, str) and _DAY.match(date_text):
        return date_text[:10]
    return None


def _year_of(date_text: object) -> int | None:
    if isinstance(date_text, str) and len(date_text) >= 4 and date_text[:4].isdigit():
        return int(date_text[:4])
    return None


def _rating(value: object) -> str:
    """A rating without the spaces around it; "" when there is none."""
    return value.strip() if isinstance(value, str) else ""


def _add_rating(ratings: dict[str, list[str]], country: str, value: object) -> None:
    """Note one rating of a country. A blank one is skipped, a repeated one moves last."""
    rating = _rating(value)
    if rating:
        ratings[country] = [r for r in ratings.get(country, []) if r != rating] + [rating]


def _strictest(ratings: dict[str, list[str]]) -> dict[str, str]:
    """Country -> the strictest rating its scale orders, or the last one when it orders none."""
    out = {}
    for country, listed in ratings.items():
        ranked = [r for r in listed if certification_rank(country, r) is not None]
        out[country] = max(ranked, key=lambda r: certification_rank(country, r)) if ranked else listed[-1]
    return out


def _status_of(exc: httpx.HTTPError) -> int | None:
    return getattr(getattr(exc, "response", None), "status_code", None)


def _retry_pause(exc: httpx.HTTPError) -> float | None:
    """Seconds to wait before asking again, or None when asking again is no use."""
    if isinstance(exc, httpx.TransportError):
        return _RETRY_PAUSE
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in _PASSING_STATUSES:
        return None
    asked = parse_retry_after(exc.response.headers.get("Retry-After"))
    pause = max(_RETRY_PAUSE, asked or 0.0)
    return pause if pause < _RETRY_SECONDS else None


@dataclass
class _Lookup:
    """One title lookup, however many requests it takes. It has one retry in all."""

    retried: bool = False


class TMDBClient:
    def __init__(self) -> None:
        self._client = httpx.AsyncClient(timeout=15)

    # Read on first use, not at construction: a module-level client is built
    # at import, before the config is resolved.
    @cached_property
    def _api_key(self) -> str:
        return settings.tmdb_api_key

    @property
    def _language(self) -> str:
        """``integrations.tmdb.language``: titles and genre names come back in it."""
        block = settings.config.integrations.tmdb
        return block.language if block is not None else "en-US"

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict, lookup: _Lookup | None = None) -> httpx.Response:
        """A successful answer from TMDB, asking once more after a passing failure.

        Raises the failure that stands otherwise. Never from inside an
        ``except`` block: a chained error would carry the first one's address,
        and with it the API key, into a logged traceback.
        """
        lookup = lookup or _Lookup()
        try:
            return await self._ask(path, params)
        except httpx.HTTPError as exc:
            failure = exc
        pause = None if lookup.retried else _retry_pause(failure)
        if pause is None:
            raise failure
        lookup.retried = True
        try:
            async with asyncio.timeout(_RETRY_SECONDS):
                await asyncio.sleep(pause)
                return await self._ask(path, params)
        except TimeoutError:
            pass
        raise failure

    async def _ask(self, path: str, params: dict) -> httpx.Response:
        resp = await self._client.get(f"{_BASE}{path}", params=params)
        resp.raise_for_status()
        return resp

    async def search(self, title: str, year: int | None, media_type: MediaType) -> TMDBResult:
        result = TMDBResult()
        if not self._api_key:  # TMDB is off: no title leaves for it.
            result.lookup_failed = True
            return result
        lookup = _Lookup()
        try:
            if media_type == MediaType.SERIES:
                tmdb_id, mode, exact_hits = await self._search_tv(title, year, lookup)
                if tmdb_id:
                    result = await self._get_tv_details(tmdb_id, lookup)
            else:
                tmdb_id, mode, exact_hits = await self._search_movie(title, year, lookup)
                if tmdb_id:
                    result = await self._get_movie_details(tmdb_id, lookup)
            if result.tmdb_id:
                result.match_mode = mode
                result.exact_title_hits = exact_hits
        except httpx.HTTPError as exc:
            # Never the error's own text or a traceback: both carry the
            # request URL, and the URL carries the API key.
            status = _status_of(exc)
            result.lookup_failed = True
            log.warning(
                "TMDB search failed for '%s' (%s): %s", title, year,
                f"HTTP {status}" if status else type(exc).__name__,
            )
        except Exception:
            result.lookup_failed = True
            log.exception("TMDB search failed for '%s' (%s)", title, year)
        return result

    async def by_id(self, tmdb_id: int, media_type: MediaType) -> TMDBResult:
        """The record of a title whose TMDB id is known: a Seerr request names its title by it.

        Nothing was searched for, so the record is the title asked for and
        not a match to doubt. Empty when TMDB cannot be asked, like ``search``.
        """
        result = TMDBResult()
        if not self._api_key:
            result.lookup_failed = True
            return result
        try:
            if media_type == MediaType.SERIES:
                result = await self._get_tv_details(tmdb_id)
            else:
                result = await self._get_movie_details(tmdb_id)
            result.match_mode = MATCH_WITH_YEAR
            result.exact_title_hits = 1
        except httpx.HTTPError as exc:
            # As in `search`: the error's own text carries the API key.
            status = _status_of(exc)
            # An unknown id is an answer; everything else is none.
            result.lookup_failed = status != 404
            log.warning(
                "TMDB lookup of id %s failed: %s", tmdb_id, f"HTTP {status}" if status else type(exc).__name__,
            )
        except Exception:
            result.lookup_failed = True
            log.exception("TMDB lookup of id %s failed", tmdb_id)
        return result

    async def _search_movie(
        self, title: str, year: int | None, lookup: _Lookup | None = None
    ) -> tuple[int | None, str, int]:
        params: dict = {"api_key": self._api_key, "query": title, "language": self._language}
        if year:
            params["year"] = year
        resp = await self._get("/search/movie", params, lookup)
        results = resp.json().get("results", [])
        if results:
            tmdb_id, hits = _pick(results, title, year, _MOVIE_TITLE_FIELDS, "release_date")
            return tmdb_id, (MATCH_WITH_YEAR if year else MATCH_NO_YEAR) if tmdb_id else MATCH_NONE, hits
        if not year:
            return None, MATCH_NONE, 0
        del params["year"]
        resp = await self._get("/search/movie", params, lookup)
        results = resp.json().get("results", [])
        if not results:
            return None, MATCH_NONE, 0
        tmdb_id, hits = _pick(results, title, year, _MOVIE_TITLE_FIELDS, "release_date")
        return tmdb_id, MATCH_YEAR_DROPPED if tmdb_id else MATCH_NONE, hits

    async def _search_tv(
        self, title: str, year: int | None, lookup: _Lookup | None = None
    ) -> tuple[int | None, str, int]:
        params: dict = {"api_key": self._api_key, "query": title, "language": self._language}
        if year:
            params["first_air_date_year"] = year
        resp = await self._get("/search/tv", params, lookup)
        results = resp.json().get("results", [])
        if results:
            tmdb_id, hits = _pick(results, title, year, _TV_TITLE_FIELDS, "first_air_date")
            return tmdb_id, (MATCH_WITH_YEAR if year else MATCH_NO_YEAR) if tmdb_id else MATCH_NONE, hits
        if not year:
            return None, MATCH_NONE, 0
        del params["first_air_date_year"]
        resp = await self._get("/search/tv", params, lookup)
        results = resp.json().get("results", [])
        if not results:
            return None, MATCH_NONE, 0
        tmdb_id, hits = _pick(results, title, year, _TV_TITLE_FIELDS, "first_air_date")
        return tmdb_id, MATCH_YEAR_DROPPED if tmdb_id else MATCH_NONE, hits

    async def _get_movie_details(self, tmdb_id: int, lookup: _Lookup | None = None) -> TMDBResult:
        params = {
            "api_key": self._api_key,
            "language": self._language,
            "append_to_response": "keywords,release_dates,external_ids,credits",
        }
        resp = await self._get(f"/movie/{tmdb_id}", params, lookup)
        data = resp.json()

        genres = [g["name"] for g in data.get("genres", [])]
        keywords = [k["name"] for k in data.get("keywords", {}).get("keywords", [])]

        ratings: dict[str, list[str]] = {}
        released: list[str] = []
        for rd in data.get("release_dates", {}).get("results", []):
            country = rd.get("iso_3166_1", "")
            for rel in rd.get("release_dates", []):
                _add_rating(ratings, country, rel.get("certification"))
                day = _day_of(rel.get("release_date"))
                if day and rel.get("type") in _VIEWABLE_RELEASE_TYPES:
                    released.append(day)

        result = TMDBResult(
            tmdb_id=tmdb_id,
            imdb_id=data.get("external_ids", {}).get("imdb_id"),
            title=data.get("title"),
            original_title=data.get("original_title"),
            year=_year_of(data.get("release_date")),
            poster_url=f"{_IMG_BASE}/w342{data['poster_path']}" if data.get("poster_path") else None,
            backdrop_url=f"{_IMG_BASE}/w780{data['backdrop_path']}" if data.get("backdrop_path") else None,
            genres=genres,
            keywords=keywords,
            plot=data.get("overview"),
            certifications=_strictest(ratings),
            all_certifications=ratings,
            countries=[
                c.get("iso_3166_1") for c in data.get("production_countries", [])
                if isinstance(c, dict) and c.get("iso_3166_1")
            ],
            runtime=_int(data.get("runtime")),
            adult=data.get("adult") if isinstance(data.get("adult"), bool) else None,
            collection=data.get("belongs_to_collection") is not None,
            released_on=min(released) if released else None,
            **_common(data),
        )
        return result

    async def tvdb_id(self, tmdb_id: int) -> int | None:
        """The TVDB id TMDB lists for a series, or None when it lists none or TMDB is off.

        Sonarr and Seerr know a series by it. Raises when TMDB cannot be
        asked; the caller must not log the error's text, which carries the
        address and with it the API key.
        """
        if not self._api_key:
            return None
        resp = await self._client.get(
            f"{_BASE}/tv/{tmdb_id}/external_ids", params={"api_key": self._api_key},
        )
        resp.raise_for_status()
        return _int(resp.json().get("tvdb_id"))

    async def _get_tv_details(self, tmdb_id: int, lookup: _Lookup | None = None) -> TMDBResult:
        params = {
            "api_key": self._api_key,
            "language": self._language,
            "append_to_response": "keywords,content_ratings,external_ids,credits",
        }
        resp = await self._get(f"/tv/{tmdb_id}", params, lookup)
        data = resp.json()

        genres = [g["name"] for g in data.get("genres", [])]
        keywords = [k["name"] for k in data.get("keywords", {}).get("results", [])]

        ratings: dict[str, list[str]] = {}
        for cr in data.get("content_ratings", {}).get("results", []):
            _add_rating(ratings, cr.get("iso_3166_1", ""), cr.get("rating"))

        result = TMDBResult(
            tmdb_id=tmdb_id,
            imdb_id=data.get("external_ids", {}).get("imdb_id"),
            title=data.get("name"),
            original_title=data.get("original_name"),
            year=_year_of(data.get("first_air_date")),
            poster_url=f"{_IMG_BASE}/w342{data['poster_path']}" if data.get("poster_path") else None,
            backdrop_url=f"{_IMG_BASE}/w780{data['backdrop_path']}" if data.get("backdrop_path") else None,
            genres=genres,
            keywords=keywords,
            plot=data.get("overview"),
            certifications=_strictest(ratings),
            all_certifications=ratings,
            countries=[c for c in data.get("origin_country", []) if isinstance(c, str)],
            runtime=_int(next(iter(data.get("episode_run_time") or []), None)),
            adult=data.get("adult") if isinstance(data.get("adult"), bool) else None,
            # A series is never part of a TMDB collection.
            collection=False,
            released_on=_day_of(data.get("first_air_date")),
            status=data.get("status") if isinstance(data.get("status"), str) else None,
            number_of_episodes=_int(data.get("number_of_episodes")),
            season_episodes={
                s["season_number"]: s["episode_count"]
                for s in data.get("seasons", [])
                if isinstance(s, dict)
                and isinstance(s.get("season_number"), int)
                and isinstance(s.get("episode_count"), int)
            },
            **_common(data),
        )
        return result


# Crew jobs that name who made the title, for the `crew` signal.
_CREW_JOBS = frozenset({
    "Director", "Screenplay", "Writer", "Story", "Novel", "Producer",
    "Executive Producer", "Original Music Composer", "Creator",
})
_CAST_LIMIT = 20


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _names(rows: object, limit: int | None = None) -> list[str]:
    names: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        name = row.get("name") if isinstance(row, dict) else None
        if isinstance(name, str) and name and name not in names:
            names.append(name)
        if limit is not None and len(names) >= limit:
            break
    return names


def _common(data: dict) -> dict:
    """The fields films and series share, read the same way for both."""
    credits = data.get("credits") if isinstance(data.get("credits"), dict) else {}
    crew = _names([
        row for row in credits.get("crew", [])
        if isinstance(row, dict) and row.get("job") in _CREW_JOBS
    ])
    crew += [name for name in _names(data.get("created_by")) if name not in crew]
    studios = _names(data.get("production_companies"))
    studios += [name for name in _names(data.get("networks")) if name not in studios]
    vote_average = data.get("vote_average")
    return {
        "genre_ids": [
            g["id"] for g in data.get("genres", [])
            if isinstance(g, dict) and isinstance(g.get("id"), int)
        ],
        "original_language": data.get("original_language") or None,
        "vote_average": float(vote_average) if isinstance(vote_average, (int, float)) else None,
        "vote_count": _int(data.get("vote_count")),
        "cast": _names(credits.get("cast"), _CAST_LIMIT),
        "crew": crew,
        "studios": studios,
    }
