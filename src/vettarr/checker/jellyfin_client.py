"""Is a title already in the Jellyfin library? The `in_library` signal.

Also the whole library, page by page, for `vettarr library-check`. Every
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

log = logging.getLogger(__name__)

_TIMEOUT = 10.0
_LIMIT = 50
_ITEM_TYPES = {"movie": "Movie", "series": "Series"}
_PAGE = 200
# A page of a large library takes Jellyfin longer than one search.
_PAGE_TIMEOUT = 60.0


@dataclass(frozen=True)
class LibraryTitle:
    """A film or series as Jellyfin lists it."""

    media_type: str
    title: str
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


def _library_title(item: dict[str, Any]) -> LibraryTitle:
    """Raises on an item that is not a film or a series."""
    media_type = next(name for name, kind in _ITEM_TYPES.items() if kind == item["Type"])
    year, tmdb_id = item.get("ProductionYear"), _tmdb_id_of(item) or ""
    return LibraryTitle(
        media_type=media_type,
        title=str(item.get("Name") or ""),
        year=year if isinstance(year, int) and year > 0 else None,
        rating=str(item.get("OfficialRating") or "").strip() or None,
        tmdb_id=int(tmdb_id) if tmdb_id.isascii() and tmdb_id.isdecimal() and int(tmdb_id) > 0 else None,
    )


class JellyfinClient:
    def __init__(self, url: str, api_key: str, http: httpx.AsyncClient | None = None) -> None:
        self._base = url.rstrip("/")
        self._key = api_key
        self._http = http or httpx.AsyncClient(timeout=_TIMEOUT)

    async def close(self) -> None:
        await self._http.aclose()

    async def library(self, media_types: Iterable[str]) -> list[LibraryTitle]:
        """Every film and series of these types. Raises ``LibraryUnread`` rather than return a part."""
        found: dict[str, LibraryTitle] = {}
        start, total = 0, None
        while total is None or start < total:
            params = {
                "IncludeItemTypes": ",".join(_ITEM_TYPES[name] for name in media_types),
                "Recursive": "true",
                "Fields": "ProviderIds",
                # Oldest first, so a title added meanwhile lands at the end and moves no page.
                "SortBy": "DateCreated,SortName",
                "SortOrder": "Ascending",
                "StartIndex": str(start),
                "Limit": str(_PAGE),
            }
            why = None
            try:
                resp = await self._http.get(
                    f"{self._base}/Items", params=params, timeout=_PAGE_TIMEOUT,
                    headers={"Authorization": f'MediaBrowser Token="{self._key}"'},
                )
                if resp.is_success:
                    page = resp.json()
                    items, stated = page["Items"], int(page["TotalRecordCount"])
                    found.update({str(item["Id"]): _library_title(item) for item in items})
                else:
                    why = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                why = type(exc).__name__  # its text can carry the address
            except Exception:
                why = "its answer was not a list of titles"
            if why:
                raise LibraryUnread(f"Jellyfin could not be read ({why})", len(found), total)
            total = max(total or 0, stated)
            if not items:
                break
            start += len(items)
        if len(found) < (total or 0):
            # A title removed while the pages were read moves the next one past us.
            raise LibraryUnread("Jellyfin listed fewer titles than it counts", len(found), total)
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


_clients: dict[tuple[str, str], JellyfinClient] = {}


def client_for(cfg) -> JellyfinClient | None:
    """The client for ``integrations.jellyfin``, or None while it is off. One per URL and key."""
    if not cfg.integrations.enabled("jellyfin"):
        return None
    block = cfg.integrations.jellyfin
    key = (block.url, block.api_key.get_secret_value())
    if key not in _clients:
        _clients[key] = JellyfinClient(*key)
    return _clients[key]
