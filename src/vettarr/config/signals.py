"""The policy signal catalogue.

A rule checks one signal with one operator against one value. The catalogue
is fixed in code because every signal is backed by a fetch or a field the app
already reads; the config only chooses thresholds and lists.

``kind`` says what a rule's value looks like:

- ``severity``: none, mild, moderate, severe (the parents-guide scale)
- ``number``: an int or float; ``between`` takes ``[low, high]``
- ``bool``: true or false, used with ``is``
- ``terms``: a list of words or ids, or the name of a list under ``policy.lists``
- ``certification``: ``CC:rating`` with a two-letter country, e.g. ``ES:18``
- ``resolution``: one of ``RESOLUTIONS``
- ``time``: ``HH:MM``; ``between`` takes ``[from, to]`` and may cross midnight
"""

from __future__ import annotations

from dataclasses import dataclass

MEDIA_TYPES: tuple[str, ...] = (
    "movie", "series", "audiobook", "ebook", "magazine", "comic", "music",
)
VIDEO = ("movie", "series")
BOOKS = ("audiobook", "ebook", "magazine", "comic")

SEVERITIES: tuple[str, ...] = ("none", "mild", "moderate", "severe")
RESOLUTIONS: tuple[str, ...] = ("480p", "576p", "720p", "1080p", "2160p")

OPERATORS: tuple[str, ...] = (
    "at_least", "at_most", "between", "is", "any_of", "none_of", "matches_any",
)


@dataclass(frozen=True)
class Signal:
    name: str
    group: str
    kind: str
    operators: tuple[str, ...]
    types: tuple[str, ...] = MEDIA_TYPES
    voted: bool = False


_NUM = ("at_least", "at_most", "between")
_SET = ("any_of", "none_of")
_LIST = ("any_of", "none_of", "matches_any")


def _catalogue() -> dict[str, Signal]:
    rows = [
        # Title metadata (TMDB).
        Signal("certification", "title", "certification", ("at_least", "any_of", "none_of"), VIDEO),
        Signal("genre", "title", "terms", _SET, VIDEO),
        Signal("keyword", "title", "terms", _LIST, VIDEO),
        Signal("original_language", "title", "terms", _SET, VIDEO),
        Signal("country", "title", "terms", _SET, VIDEO),
        Signal("year", "title", "number", _NUM),
        Signal("runtime_minutes", "title", "number", _NUM, VIDEO),
        Signal("rating", "title", "number", ("at_least", "at_most"), VIDEO),
        Signal("vote_count", "title", "number", ("at_least", "at_most"), VIDEO),
        Signal("adult", "title", "bool", ("is",), VIDEO),
        Signal("collection", "title", "bool", ("is",), VIDEO),
        Signal("released", "title", "bool", ("is",), VIDEO),
        Signal("cast", "title", "terms", _LIST, VIDEO),
        Signal("crew", "title", "terms", _LIST, VIDEO),
        Signal("studio", "title", "terms", _LIST, VIDEO),
        # Parents guide (IMDb). Voted: split_vote and min_votes apply.
        *(
            Signal(f"imdb.{c}", "parents_guide", "severity", ("at_least", "at_most"), VIDEO, voted=True)
            for c in ("violence", "nudity", "profanity", "frightening", "alcohol")
        ),
        # The release itself, from the post or the search result.
        Signal("size_gb", "release", "number", _NUM),
        Signal("resolution", "release", "resolution", ("at_least", "at_most", "any_of", "none_of"), VIDEO),
        Signal("release_source", "release", "terms", _SET, VIDEO),
        Signal("codec", "release", "terms", _SET, VIDEO),
        Signal("hdr", "release", "bool", ("is",), VIDEO),
        Signal("audio_language", "release", "terms", _SET, VIDEO),
        Signal("subtitles", "release", "terms", _SET, VIDEO),
        Signal("release_group", "release", "terms", _LIST),
        Signal("seeders", "release", "number", ("at_least", "at_most")),
        Signal("freeleech", "release", "bool", ("is",)),
        Signal("file_extensions", "release", "terms", _SET),
        Signal("file_count", "release", "number", ("at_least", "at_most")),
        # Library and state.
        # Looked up by the TMDB id of the matched record, which only a film
        # or a series has.
        Signal("in_library", "library", "bool", ("is",), VIDEO),
        Signal("already_requested", "library", "bool", ("is",)),
        Signal("in_download_client", "library", "bool", ("is",)),
        Signal("disk_free_gb", "library", "number", ("at_least", "at_most")),
        # Context.
        Signal("source", "context", "terms", _SET),
        Signal("sender", "context", "terms", _LIST),
        Signal("per_sender_per_week", "context", "number", ("at_least", "at_most")),
        Signal("time_window", "context", "time", ("between",)),
        Signal("max_active_downloads", "context", "number", ("at_least", "at_most")),
        Signal("post_age_hours", "context", "number", ("at_least", "at_most")),
        # Books and magazines.
        Signal("subject", "books", "terms", _LIST, BOOKS),
        Signal("language", "books", "terms", _SET, BOOKS),
        Signal("publisher", "books", "terms", _LIST, BOOKS),
        Signal("format", "books", "terms", _SET, BOOKS),
        Signal("pages", "books", "number", _NUM, BOOKS),
        Signal("issue_newer_than_owned", "books", "bool", ("is",), ("magazine",)),
        # Series.
        Signal("season_complete", "series", "bool", ("is",), ("series",)),
        Signal("status", "series", "terms", _SET, ("series",)),
        Signal("episode_count", "series", "number", ("at_least", "at_most"), ("series",)),
    ]
    return {s.name: s for s in rows}


SIGNALS: dict[str, Signal] = _catalogue()

# Prefixed spellings that name a signal by where its data comes from:
# ``tmdb.keyword`` is ``keyword``, ``book.subject`` is ``subject``.
_PREFIXES: dict[str, str] = {"tmdb.": "title", "book.": "books"}


def canonical(name: str) -> str | None:
    """The catalogue name for ``name``, accepting the prefixed aliases; None if unknown."""
    if name in SIGNALS:
        return name
    for prefix, group in _PREFIXES.items():
        if name.startswith(prefix):
            signal = SIGNALS.get(name[len(prefix):])
            if signal is not None and signal.group == group:
                return signal.name
    return None

# The signals a scope's `when` may read: each comes from the item row or the
# clock, so it is known before any lookup, is in every stored snapshot, and
# costs no request.
SCOPE_SIGNALS: tuple[str, ...] = ("source", "sender", "time_window", "post_age_hours")

# Which integration feeds each group. A rule whose integration is not enabled
# sees missing data, and its when_missing (else the type's when_data_missing) applies.
GROUP_NEEDS: dict[str, str] = {
    "title": "tmdb",
    "parents_guide": "imdb_guide",
}


# The lists of a TMDB record that `empty_is_missing` is about: an empty one is
# TMDB's silence about the title as often as it is an answer.
RECORD_LISTS: tuple[str, ...] = ("genre", "keyword", "cast", "crew", "studio")


# Rating scales, mildest first, for `certification: {at_least: CC:rating}`.
# A country not here, or a rating not on its scale, cannot be ordered, and
# the rule then counts as missing data for that item.
CERTIFICATION_SCALES: dict[str, tuple[str, ...]] = {
    "US": ("G", "TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G", "PG", "TV-PG", "PG-13", "TV-14", "R", "TV-MA", "NC-17", "X"),
    "GB": ("U", "PG", "12A", "12", "15", "18", "R18"),
    "ES": ("A", "APTA", "TP", "7", "10", "12", "13", "16", "18", "X"),
    "DE": ("0", "6", "12", "16", "18"),
    "FR": ("U", "TP", "10", "12", "16", "18"),
    "IT": ("T", "6+", "10+", "VM12", "14+", "18+"),
    "NL": ("AL", "6", "9", "12", "14", "16", "18"),
    "BR": ("L", "10", "12", "14", "16", "18"),
    "CA": ("G", "PG", "14A", "18A", "R", "A"),
    "AU": ("G", "PG", "M", "MA15+", "R18+", "X18+"),
    "SE": ("Btl", "7", "11", "15"),
    "NO": ("A", "6", "9", "12", "15", "18"),
    "DK": ("A", "7", "11", "15"),
    "FI": ("S", "K-7", "K-12", "K-16", "K-18"),
}

# Another way a country writes a rating of its scale above: Italy's older and
# television names, and how Sweden and Finland write theirs for series.
_SAME_RATING: dict[str, dict[str, str]] = {
    "IT": {"VM14": "14+", "VM18": "18+"},
    "SE": {"FRÅN 7 ÅR": "7", "FRÅN 11 ÅR": "11", "FRÅN 15 ÅR": "15"},
    "FI": {"K7": "K-7", "K12": "K-12", "K16": "K-16", "K18": "K-18"},
}


def certification_rank(country: str, rating: str) -> int | None:
    """Where a rating stands on its country's scale, 0 the mildest; None when it cannot be ordered."""
    country, rating = country.upper(), rating.upper()
    scale = [name.upper() for name in CERTIFICATION_SCALES.get(country, ())]
    rating = _SAME_RATING.get(country, {}).get(rating, rating)
    return scale.index(rating) if rating in scale else None


# A signal name that reads wrong when its underscores become spaces.
_SIGNAL_LABELS: dict[str, str] = {
    "_min_votes": "IMDb votes needed",
    "hdr": "HDR",
    "size_gb": "Size (GB)",
    "disk_free_gb": "Free disk (GB)",
    "runtime_minutes": "Runtime (minutes)",
    "rating": "Rating (TMDB)",
    "vote_count": "Votes (TMDB)",
    "per_sender_per_week": "Posts per sender per week",
    "post_age_hours": "Post age (hours)",
    "max_active_downloads": "Active downloads",
    "in_download_client": "Already in the download client",
    "issue_newer_than_owned": "Issue newer than the one owned",
}


def signal_label(name: str) -> str:
    """``imdb.violence`` is ``Violence (IMDb)``, ``original_language`` is ``Original language``."""
    if name in _SIGNAL_LABELS:
        return _SIGNAL_LABELS[name]
    if name.startswith("imdb."):
        return f"{name[5:].replace('_', ' ').capitalize()} (IMDb)"
    return name.replace("_", " ").capitalize()


INTEGRATION_LABELS: dict[str, str] = {
    "imdb_guide": "IMDb parents guide",
    "tmdb": "TMDB",
    "qbittorrent": "qBittorrent",
    "prowlarr": "Prowlarr",
    "radarr": "Radarr",
    "sonarr": "Sonarr",
    "seerr": "Seerr",
    "abreq": "AudioBookRequest",
    "google_books": "Google Books",
    "jellyfin": "Jellyfin",
}


def integration_label(name: str) -> str:
    """An integration's display name for messages shown to people."""
    return INTEGRATION_LABELS.get(name, name)
