"""Is a title already in the Jellyfin library? The `in_library` signal.

Also the whole library, in one request, for `vettarr library-check`. Every
request here is a GET.

Jellyfin is asked for items whose name matches the title, with their
provider ids, and an item counts only when its TMDB provider id is the TMDB
id of the matched record. A name alone never counts: two films share a name
far more often than a TMDB id. Uses ``integrations.jellyfin`` (url, api_key).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from vettarr import client_cache

log = logging.getLogger(__name__)

_TIMEOUT = 10.0
_LIMIT = 50
_ITEM_TYPES = {"movie": "Movie", "series": "Series"}
_MEDIA_TYPES = {kind: name for name, kind in _ITEM_TYPES.items()}
# A whole library takes Jellyfin longer than one search.
_LIBRARY_TIMEOUT = httpx.Timeout(300.0, connect=_TIMEOUT)


@dataclass(frozen=True)
class LibraryTitle:
    """A film or series as Jellyfin lists it."""

    media_type: str
    title: str
    #: The title in its own language, when Jellyfin holds it.
    original_title: str | None
    year: int | None
    #: Jellyfin's own rating of it, which its parental limits read.
    rating: str | None
    #: None when Jellyfin holds no id, or something that is not one.
    tmdb_id: int | None


class LibraryUnread(Exception):
    """The library was not read to its end. ``read`` of ``total`` titles were; ``total`` may be unknown."""

    def __init__(self, why: str, read: int, total: int | None) -> None:
        super().__init__(why)
        self.read = read
        self.total = total


def _tmdb_id_of(item: object) -> str | None:
    ids = item.get("ProviderIds") if isinstance(item, dict) else None
    if not isinstance(ids, dict):
        return None
    for key, value in ids.items():
        if str(key).lower() == "tmdb" and value not in (None, ""):
            return str(value).strip()
    return None


def _library_title(item: dict[str, Any]) -> tuple[str, LibraryTitle]:
    """The item's id and what it is. Raises on one without an id, or that is no film and no series."""
    item_id = item["Id"]
    if not isinstance(item_id, str) or not item_id:
        raise ValueError("an item without an id")
    media_type = _MEDIA_TYPES[item["Type"]]
    year, tmdb_id = item.get("ProductionYear"), _tmdb_id_of(item) or ""
    return item_id, LibraryTitle(
        media_type=media_type,
        title=str(item.get("Name") or ""),
        original_title=str(item.get("OriginalTitle") or "") or None,
        year=year if isinstance(year, int) and year > 0 else None,
        rating=str(item.get("OfficialRating") or "").strip() or None,
        tmdb_id=int(tmdb_id) if tmdb_id.isdecimal() and int(tmdb_id) > 0 else None,
    )


class JellyfinClient:
    def __init__(self, url: str, api_key: str, http: httpx.AsyncClient | None = None) -> None:
        self._base = url.rstrip("/")
        self._key = api_key
        self._http = http or httpx.AsyncClient(timeout=_TIMEOUT)

    async def close(self) -> None:
        await self._http.aclose()

    async def library(self, media_types: Iterable[str]) -> list[LibraryTitle]:
        """Every film and series of these types. Raises ``LibraryUnread`` rather than return a part.

        One request, not pages: a title removed between two pages would move
        the next one past us, and the counts could still agree. The answer is
        some hundred bytes a title.
        """
        params = {
            "IncludeItemTypes": ",".join(_ITEM_TYPES[name] for name in media_types),
            "Recursive": "true",
            "Fields": "ProviderIds,OriginalTitle",
            "EnableImages": "false",
            "EnableUserData": "false",
        }
        try:
            resp = await self._http.get(
                f"{self._base}/Items", params=params, timeout=_LIBRARY_TIMEOUT,
                headers={"Authorization": f'MediaBrowser Token="{self._key}"'},
            )
        except Exception as exc:
            # Never its text, which can carry the address.
            raise LibraryUnread(f"Jellyfin could not be read ({type(exc).__name__})", 0, None) from None
        if not resp.is_success:
            raise LibraryUnread(f"Jellyfin could not be read (HTTP {resp.status_code})", 0, None)
        try:
            answer = resp.json()
            found = dict(_library_title(item) for item in answer["Items"])
        except Exception:
            why = "Jellyfin could not be read (its answer was not a list of titles)"
            raise LibraryUnread(why, 0, None) from None
        total = answer.get("TotalRecordCount")
        if not isinstance(total, int) or total < 0:
            raise LibraryUnread("Jellyfin did not say how many titles it has", len(found), None)
        if len(found) != total:
            raise LibraryUnread("Jellyfin listed another number of titles than it counts", len(found), total)
        return list(found.values())

    async def has_tmdb_id(
        self, tmdb_id: int, media_type: str, titles: Iterable[str | None]
    ) -> bool | None:
        """True when the library holds this TMDB id, False when it does not.

        None when Jellyfin could not be asked: the signal is then missing,
        never "not in the library".
        """
        wanted = str(tmdb_id)
        item_type = _ITEM_TYPES.get(media_type)
        if item_type is None:
            return None
        seen: set[str] = set()
        for title in titles:
            term = (title or "").strip()
            if not term or term.lower() in seen:
                continue
            seen.add(term.lower())
            params = {
                "searchTerm": term,
                "IncludeItemTypes": item_type,
                "Recursive": "true",
                "Fields": "ProviderIds",
                "Limit": str(_LIMIT),
            }
            try:
                resp = await self._http.get(
                    f"{self._base}/Items",
                    params=params,
                    headers={"Authorization": f'MediaBrowser Token="{self._key}"'},
                )
            except Exception as exc:
                log.warning("Jellyfin lookup failed: %s", type(exc).__name__)
                return None
            if not resp.is_success:
                log.warning("Jellyfin lookup failed: HTTP %s", resp.status_code)
                return None
            try:
                items = resp.json().get("Items")
            except Exception:
                log.warning("Jellyfin lookup: response was not JSON")
                return None
            if any(_tmdb_id_of(item) == wanted for item in items or []):
                return True
        return False if seen else None


_clients: client_cache.Clients = {}


def _closer(client: JellyfinClient):
    return client._http.aclose


def client_for(cfg) -> JellyfinClient | None:
    """The client for ``integrations.jellyfin``, or None while it is off.

    One is kept. Another URL or key, or switching it off, replaces it, and
    the old one closes when its last request is over (``client_cache``).
    """
    if not cfg.integrations.enabled("jellyfin"):
        client_cache.dropped(_clients, "jellyfin", _closer)
        return None
    block = cfg.integrations.jellyfin
    key = (block.url, block.api_key.get_secret_value())
    return client_cache.kept(_clients, "jellyfin", key, lambda: JellyfinClient(*key), _closer)
