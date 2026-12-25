"""Search and download, as the worker runs it after an approval.

The pieces a person's own search and grab use as well -- the one search
(`search_for`), the stored release list, adding a release and the download
row -- live here once, and `vettarr.actions` builds the web and bot
actions from them.

Everything tracker-specific comes from config.yaml's `providers`: which hosts a
session may go to, how a post's link becomes a download URL, how to search a
tracker directly, and whether to thank an uploader or keep a session alive.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from vettarr import bencode, dryrun, retry
from vettarr.checker.policy import META_TORRENT_HASH
from vettarr.config import settings
from vettarr.config.schema import Config, Provider
from vettarr.database import async_session
from vettarr.models import (
    OP_APPROVAL,
    Download,
    DownloadStatus,
    ItemStatus,
    MediaItem,
    MediaType,
    TorrentSearch,
    record_torrent_origin,
)
from vettarr.searcher import providers
from vettarr.searcher.fits import UNREADABLE, episode_of, fits, too_small
from vettarr.searcher.prowlarr_client import (
    ProwlarrClient,
    SearchResult,
    TorrentResult,
    clean_title,
)
from vettarr.searcher.qbittorrent_client import (
    AddOutcome,
    QBittorrentClient,
    _magnet_info_hash,
    before_add,
    category_for,
    torrent_info_hash,
)
from vettarr.searcher.tracker_guard import GuardedUnit3dClient, TrackerGuard
from vettarr.searcher.unit3d_client import Unit3dClient

log = logging.getLogger(__name__)

prowlarr = ProwlarrClient()
qbittorrent = QBittorrentClient()

# One client per provider, named by its key: the session, the direct search,
# the .torrent fetch, the thank and the keep-alive all go through it.
_trackers: list[Unit3dClient] = []
_trackers_initialized = False

# Book titles on the tracker read "Title - Author - Year - Series", and its
# search matches the keywords as one piece of the title in order, so a year
# appended to "Title - Author" finds nothing. Films carry "Title Year" and
# keep theirs.
_NO_YEAR_IN_QUERY = frozenset({MediaType.EBOOK, MediaType.AUDIOBOOK, MediaType.COMIC})

#: `SearchResult.error` when Prowlarr and every direct search failed.
ALL_UNAVAILABLE = "All search providers unavailable"
#: `SearchResult.error` when there is nothing to search with: no Prowlarr and
#: no provider with a direct search.
NO_SEARCH = "No search is configured"
PROWLARR_UNAVAILABLE = "Prowlarr search unavailable"


def has_search(config: Config | None = None) -> bool:
    """Whether anything is set up to search with: Prowlarr, or a provider's own search.

    `search_for`'s own condition, asked before a search is started, so a
    person's Search is not offered, or is refused, when it could only fail.
    """
    config = config or settings.config
    return config.integrations.enabled("prowlarr") or any(p.search != "none" for p in config.providers)


def search_failure(result: SearchResult) -> str | None:
    """What an item shows when no search completed, or None when one did.

    One wording for the worker and for a person's own search.
    """
    if result.error is None:
        return None
    return result.error if result.error in (ALL_UNAVAILABLE, NO_SEARCH) else PROWLARR_UNAVAILABLE


@dataclass
class ItemRef:
    id: int
    title: str | None
    year: int | None
    quality: str | None
    season: str | None
    media_type: MediaType
    telegram_message_id: int
    tmdb_id: int | None = None
    imdb_id: str | None = None
    tmdb_title: str | None = None
    tmdb_original_title: str | None = None
    external_links: list[str] = field(default_factory=list)
    #: ``MediaItem.origin_key``: says when the item is a Seerr request, which
    #: is approved in Seerr and never searched for.
    origin_key: str | None = None
    #: The episode the post asked for ("S02E05"); ``season`` keeps only its season.
    episode: str | None = None
    #: The policy doubts the TMDB match: nothing is searched for by it.
    match_doubted: bool = False


@dataclass
class SearchItem:
    """What `search_for` reads of an item. `ItemRef` carries the same fields."""

    title: str
    year: int | None
    season: str | None
    media_type: MediaType
    tmdb_title: str | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    tmdb_original_title: str | None = None
    episode: str | None = None


def asked_of(row: Any, check: Any) -> SearchItem:
    """What is searched for, and what a release is compared with, for an item's row and its content check."""
    from vettarr import delivery

    if check is not None and delivery._doubted_match(row) is not None:
        check = None
    return SearchItem(
        row.title, row.year, row.season, row.media_type,
        **{name: getattr(check, name, None) for name in ("tmdb_title", "tmdb_id", "imdb_id", "tmdb_original_title")},
        episode=episode_of(row),
    )


# --- providers -------------------------------------------------------------


def init_trackers() -> None:
    """Build one guarded client per configured provider, once."""
    global _trackers_initialized
    if _trackers_initialized:
        return
    _trackers_initialized = True
    for provider in settings.config.providers:
        auth = provider.auth
        cookie_path = auth.cookie_file or ""
        if auth.from_ == "cookie_file" and not Path(cookie_path).exists():
            log.info("Provider %s skipped (no cookie file at %s)", provider.key, cookie_path)
            continue
        guard = TrackerGuard(
            provider.key, cookie_path,
            error_limit=provider.guard.error_limit,
            base_backoff=provider.guard.backoff_minutes * 60.0,
            max_backoff=provider.guard.max_backoff_minutes * 60.0,
        )
        _trackers.append(GuardedUnit3dClient(
            provider.base_url, cookie_path, name=provider.key,
            username=auth.username or "",
            password=auth.password.get_secret_value() if auth.password else "",
            logged_out_marker=provider.logged_out_marker or "",
            software=provider.search,
            allowed=partial(providers.carries_session, provider),
            cookie_hosts=[host for host, _ in providers.hosts(provider)],
            guard=guard,
        ))
        log.info("Provider %s initialized (session from %s, search: %s)", provider.key, auth.from_, provider.search)


def get_trackers() -> list[Unit3dClient]:
    return _trackers


def _client(key: str) -> Unit3dClient | None:
    return next((t for t in _trackers if t.name == key), None)


def _provider(key: str, config: Config | None = None) -> Provider | None:
    return next((p for p in (config or settings.config).providers if p.key == key), None)


async def _with_session(provider: Provider) -> Unit3dClient | None:
    """The provider's client, holding Prowlarr's cookie when Prowlarr has the session."""
    init_trackers()
    client = _client(provider.key)
    if client is None:
        return None
    if provider.auth.from_ == "prowlarr":
        cookie = await prowlarr.cookie_for(provider)
        if cookie is None:
            log.info("No Prowlarr indexer is logged in to %s", provider.key)
            return None
        client.use_cookie_header(cookie)
    return client


async def thank_after_download(provider: Provider, torrent_id: str | None) -> None:
    """Thank the uploader once a download started, when the provider says so."""
    if not provider.thank.enabled or not torrent_id:
        return
    client = await _with_session(provider)
    if client is None:
        return
    thank = provider.thank
    try:
        ok = await asyncio.to_thread(client.thank, torrent_id, thank.path, thank.method, thank.body)
    except Exception:
        log.exception("Thank error for torrent %s on %s", torrent_id, provider.key)
        return
    if ok:
        log.info("Thanked torrent %s on %s", torrent_id, provider.key)
    else:
        log.warning("Thank failed for torrent %s on %s", torrent_id, provider.key)


async def keep_alive(key: str) -> bool:
    """Visit the provider's `keep_alive.path` with its session. The scheduler calls this."""
    provider = _provider(key)
    if provider is None:
        return False
    client = await _with_session(provider)
    if client is None:
        return False
    try:
        return await asyncio.to_thread(client.keep_alive, provider.keep_alive.path)
    except Exception:
        log.exception("Session keep-alive failed for %s", key)
        return False


async def check_session(key: str) -> bool | None:
    """Ask the provider now whether its session is live. None when the app has no client for it.

    One request to the tracker, through its guard, which sends nothing while
    a cooldown is open. For the Setup page's "Check now", never for a page load.
    """
    provider = _provider(key)
    if provider is None:
        return None
    client = await _with_session(provider)
    if client is None:
        return None
    try:
        return await asyncio.to_thread(client.check_session)
    except Exception:
        log.exception("Session check failed for %s", key)
        return False


# --- the linked torrent ----------------------------------------------------


@dataclass
class LinkedFetch:
    data: bytes
    url: str
    provider: Provider
    torrent_id: str


async def fetch_linked_torrent(links: list[str] | None) -> LinkedFetch | None:
    """The .torrent a post links to, through the provider whose link pattern reads it.

    None when no provider's pattern reads a link, when there is no session
    for that provider, or when the tracker answered with anything but a
    torrent. The caller searches then, as it always did.
    """
    linked = providers.linked_torrent(settings.config.providers, links)
    if linked is None:
        return None
    if dryrun.active():
        # The tracker counts the fetch as a download (`linked_not_fetched`).
        not_fetched(linked)
        return None
    client = await _with_session(linked.provider)
    if client is None:
        log.info("No session for %s; searching instead", linked.provider.key)
        return None
    try:
        data = await asyncio.to_thread(client.fetch_torrent, linked.download_url)
    except Exception as exc:
        log.warning(
            "Linked torrent %s could not be fetched: %s",
            providers.shown(linked.download_url), type(exc).__name__,
        )
        return None
    if not data:
        log.warning(
            "Linked torrent %s answered without a torrent; searching instead",
            providers.shown(linked.download_url),
        )
        return None
    return LinkedFetch(data, linked.download_url, linked.provider, linked.torrent_id)


def linked_not_fetched(links: list[str] | None) -> providers.LinkedTorrent | None:
    """Under ``dry_run``: the torrent a post links to that live would fetch, and a dry run does not.

    None when no provider's pattern reads a link, or when it is not a dry run.
    """
    if not dryrun.active():
        return None
    return providers.linked_torrent(settings.config.providers, links)


def not_fetched(linked: providers.LinkedTorrent, item_id: int | None = None) -> None:
    """Record the ``.torrent`` a dry run did not fetch from its tracker."""
    dryrun.would_have(
        linked.provider.key, "fetch .torrent", method="GET",
        path=providers.shown(linked.download_url), item_id=item_id, reason=dryrun.NOT_FETCHED,
    )


def not_fetched_refusal(provider_key: str) -> AddRefused:
    """Why a dry run adds nothing whose ``.torrent`` only the tracker has."""
    return AddRefused(f"{dryrun.NOT_FETCHED.capitalize()}: {provider_key} counts a fetch as a download.")


# --- the search ------------------------------------------------------------


# How many releases of a search are kept on the item for a person to pick from:
# all that one Prowlarr search answers with.
STORED_RELEASES = 25


def search_query(
    title: str,
    year: int | None,
    season: str | None,
    media_type: MediaType,
) -> str:
    """The one Prowlarr query for an item, whoever asks for the search."""
    if media_type in _NO_YEAR_IN_QUERY:
        year = None
    return prowlarr.build_query(title, year, season)


async def find_releases(
    title: str,
    year: int | None,
    season: str | None,
    media_type: MediaType,
    tmdb_title: str | None = None,
    enough: Callable[[SearchResult], bool] = lambda result: bool(result.results),
) -> SearchResult:
    """Search Prowlarr for the post's title, then for TMDB's when that differs.

    The second search runs when the first is not ``enough``. What both found
    is then returned, unless the second is.
    `error` is set only when no search completed: a fallback that fails after
    a first search that answered with nothing is still a search that found
    nothing, not an outage.
    """
    result = await prowlarr.search(search_query(title, year, season, media_type), media_type)
    if enough(result) or not tmdb_title:
        return result
    if clean_title(tmdb_title).lower() == clean_title(title).lower():
        return result
    log.info("Retrying Prowlarr with TMDB title '%s'", tmdb_title)
    fallback = await prowlarr.search(
        search_query(tmdb_title, year, season, media_type), media_type,
    )
    if enough(fallback) or not result.results and (fallback.error is None or result.error is not None):
        return fallback
    return _with_more(result, fallback.results)


def _with_more(result: SearchResult, more: list[TorrentResult]) -> SearchResult:
    """What was refused so far and what came after it, each release once."""
    seen = {r.guid for r in result.results}
    return replace(result, results=result.results + [r for r in more if not r.guid or r.guid not in seen])


def why_not(release: TorrentResult, item: Any) -> str | None:
    """Why this release is not taken for the item unattended, or None when it is."""
    return _doubt(release.title, release.size, item)


def _doubt(name: str | None, size: Any, item: Any) -> str | None:
    ok, why = fits(name, item)
    if ok and too_small(size, item.media_type):
        return f"it is only {max(1, size // 1024 ** 2)} MB"
    return None if ok else why


def still_best(title: str | None, size: Any, row: Any, check: Any) -> bool:
    """Whether a stored ``best_match_*`` is the item's title. An older version stored the first one found."""
    return bool(title) and _doubt(title, size, asked_of(row, check)) is None


def first_that_fits(result: SearchResult, item: Any) -> TorrentResult | None:
    return next((r for r in result.results if why_not(r, item) is None), None)


def _best_first(result: SearchResult, item: Any) -> SearchResult:
    """The release that is taken comes first, wherever the list is read. The rest keep their order."""
    result.results.sort(key=lambda r: too_small(r.size, item.media_type))
    best = first_that_fits(result, item)
    if best is not None:
        result.results.remove(best)
        result.results.insert(0, best)
    return result


async def search_for(item: Any, config: Config | None = None) -> SearchResult:
    """The one search for an item, for the worker, the web and the bot alike.

    Prowlarr first, when `integrations.prowlarr` is on, then TMDB's title when
    that differs. When nothing that was found is the item's title, each
    provider with a direct search (`search` is not `none`), in file order,
    until one has it. When none does, every release that was refused is
    returned, for a person to pick from. A direct search filters by the item's
    IMDb and TMDB ids when it has them, so `item` carries them whoever asks. The first release that is the item's
    title is moved to the front of what was found. `error` is set only when no
    search completed at all.
    """
    config = config or settings.config
    if config.integrations.enabled("prowlarr"):
        result = await find_releases(
            item.title, item.year, item.season, item.media_type, getattr(item, "tmdb_title", None),
            lambda found: first_that_fits(found, item) is not None,
        )
    else:
        # Nothing to ask: no request, and no failure to log either.
        result = SearchResult(
            query=search_query(item.title, item.year, item.season, item.media_type), error=NO_SEARCH,
        )
    if first_that_fits(result, item) is not None:
        return _best_first(result, item)
    searchers = [p for p in config.providers if p.search != "none"]
    if not searchers:
        return _best_first(result, item)

    cleaned = clean_title(item.title)
    log.info("Nothing that fits from Prowlarr for '%s', trying direct tracker search", cleaned)
    completed = result.error is None
    # What failed, and whether any of it may work later.
    problems = [result.problem] if result.problem else []
    again, waits = result.again, [result.retry_after or 0.0]
    for provider in searchers:
        client = await _with_session(provider)
        if client is None:
            continue
        try:
            found, error = await asyncio.to_thread(
                client.search_with_status, cleaned,
                imdb_id=getattr(item, "imdb_id", None), tmdb_id=getattr(item, "tmdb_id", None),
            )
        except Exception:
            log.exception("Tracker %s search failed for '%s'", provider.key, item.title)
            continue
        if error:
            error = _certificate(provider, client) or error
            log.warning("Tracker %s unavailable for '%s': %s", provider.key, item.title, error)
            problems.append(f"{provider.key}: {error}")
            wait = _outage(client)
            if wait is not None:
                again = True
                waits.append(wait)
            continue
        completed = True
        if found:
            log.info("Found on %s: %s", provider.key, found[0].name)
            answer = SearchResult(
                results=[
                    TorrentResult(
                        guid=r.detail_url or r.download_url, title=r.name, size=r.size_bytes,
                        seeders=r.seeders, leechers=r.leechers, indexer=provider.key,
                        download_url=r.download_url, info_url=r.detail_url,
                        provider=provider.key, provider_id=str(r.torrent_id),
                    )
                    for r in found
                ],
                query=cleaned,
            )
            if first_that_fits(answer, item) is not None:
                return _best_first(answer, item)
            result = _with_more(result, answer.results)
    if result.results:
        return _best_first(replace(result, error=None), item)
    if completed:
        return SearchResult(query=result.query)
    return SearchResult(
        query=result.query, error=ALL_UNAVAILABLE, problem="; ".join(problems) or None,
        again=again, retry_after=max(waits),
    )


def _outage(client: Any) -> float | None:
    """Seconds to leave a tracker alone when its last request met an outage, else None (`Unit3dClient.outage`)."""
    outage = getattr(client, "outage", None)
    return outage() if outage is not None else None


def _certificate(provider: Provider, client: Any) -> str | None:
    """What is wrong with a tracker's certificate, in words, when its last request met that."""
    why = getattr(getattr(client, "session", None), "certificate", None)
    return f"the certificate of {provider.key} was not accepted ({why})" if why else None


def store_search(session, item_id: int, result: SearchResult, best: TorrentResult | None) -> TorrentSearch:
    """Add the search's releases to the session, best first. Flush for its id.

    ``best`` is `first_that_fits`: with none, ``best_match_*`` stays empty and
    nothing is offered as the best one, while the list is there to pick from.
    The columns have a limit and the list has none, so what does not fit is cut there.
    """
    ts = TorrentSearch(
        media_item_id=item_id,
        prowlarr_results=[_stored(r) for r in result.results[:STORED_RELEASES]],
        result_count=len(result.results),
    )
    if best is not None:
        ts.best_match_guid = (best.guid or "")[:500] or None
        ts.best_match_title = (best.title or "")[:500] or None
        ts.best_match_size = best.size
        ts.best_match_seeders = best.seeders
        url = best.download_url or best.magnet_url
        ts.best_match_url = url if len(url or "") <= 1000 else None  # Half a link is none.
    session.add(ts)
    return ts


def _stored(r: TorrentResult) -> dict:
    row = {
        "guid": r.guid, "title": r.title, "size": r.size,
        "seeders": r.seeders, "indexer": r.indexer,
        "download_url": r.download_url, "magnet_url": r.magnet_url,
        "info_url": r.info_url,
    }
    if _field(r, "provider"):
        row["provider"] = r.provider
        row["provider_id"] = r.provider_id
    return row


# --- adding a release ------------------------------------------------------


#: Why an add failed, when the download client said no.
CLIENT_REFUSED = "qBittorrent did not take the torrent. Check it under Integrations in Setup."


@dataclass(frozen=True)
class AddRefused:
    """An add that did not happen, with why in a sentence a person reads.

    False, like the None it stands for, so every ``if add_result`` still reads
    it as a failure; `record_download` writes the reason on the item.
    """

    reason: str
    #: The same add may work later: something did not answer, or not now. The
    #: worker tries again; a person's own grab is told `reason`.
    again: bool = False
    retry_after: float | None = None
    #: The service that is down, when that is why (`retry.HandoverError`).
    down: str | None = None

    def __bool__(self) -> bool:
        return False


def refusal_of(add_result: Any) -> str:
    """The sentence an item shows for a failed add."""
    return getattr(add_result, "reason", None) or CLIENT_REFUSED


def _session_fix(provider: Provider) -> str:
    if provider.auth.from_ == "prowlarr":
        return "Sign its indexer in to Prowlarr again."
    if provider.auth.from_ == "cookie_file":
        return "Paste new cookies in Setup."
    return "Check its username and password in the config file."


def _field(release: Any, name: str) -> Any:
    return release.get(name) if isinstance(release, dict) else getattr(release, name, None)


def _origin(release: Any) -> tuple[Provider | None, str | None]:
    """The provider a release came from and its torrent id there, if known."""
    key = _field(release, "provider")
    if key:
        return _provider(key), _field(release, "provider_id")
    for name in ("info_url", "guid", "download_url"):
        url = _field(release, name)
        provider = providers.provider_for_url(settings.config.providers, url or "")
        if provider is not None:
            for candidate in ("info_url", "guid", "download_url"):
                tid = providers.torrent_id(provider, _field(release, candidate))
                if tid:
                    return provider, tid
            return provider, None
    return None, None


async def add_release(release: Any, media_type: MediaType):
    """Hand one release (a search result or a stored one) to qBittorrent.

    A release a provider's direct search found is fetched with that
    provider's session and added as a file; any other goes as its magnet or
    link. A torrent this add put in the client is thanked for when the
    provider asks for it. Whatever fails answers as an `AddRefused`.
    """
    provider, torrent_id = _origin(release)
    if _field(release, "provider"):
        if provider is None:
            log.error("The provider of '%s' is no longer in the config", _field(release, "title"))
            return AddRefused(f"{_field(release, 'provider')} is no longer in the config, so its .torrent cannot be fetched.")
        client = await _with_session(provider)
        if client is None:
            log.error("No session on %s to fetch '%s'", provider.key, _field(release, "title"))
            return AddRefused(f"The tracker refused the .torrent: {provider.key} has no session. {_session_fix(provider)}")
        data = await asyncio.to_thread(client.fetch_torrent, _field(release, "download_url"))
        if not data and dryrun.active():
            # Its file comes only from the tracker, which counts the fetch as a download.
            return not_fetched_refusal(provider.key)
        wait = _outage(client) if not data else None
        if wait is not None:
            return AddRefused(f"{provider.key} did not hand over the .torrent: it could not be reached.", True, wait, provider.key)
        if not data and (refused := _certificate(provider, client)):
            return AddRefused(f"The .torrent was not fetched: {refused}.")
        if not data:
            log.error("Could not fetch the .torrent of '%s' from its tracker", _field(release, "title"))
            return AddRefused(
                f"The tracker refused the .torrent: {provider.key} did not hand it over with its session. "
                f"{_session_fix(provider)}"
            )
        adding = qbittorrent.add_torrent_file(data, media_type)
    else:
        adding = qbittorrent.add_torrent(
            media_type,
            magnet_url=_field(release, "magnet_url"),
            download_url=_field(release, "download_url"),
            expected_title=_field(release, "title"),
        )
    try:
        add_result = await adding
    except retry.HandoverError as exc:
        return AddRefused(f"{exc}.", exc.again, exc.retry_after, exc.down)
    if add_result and add_result.created and provider is not None:
        await thank_after_download(provider, torrent_id)
    return add_result or AddRefused(CLIENT_REFUSED)


def still_ours(dl: Download, add_result: Any) -> Any:
    """The outcome of an add, for a row that may name this very torrent as the item's own already.

    Added again (the item was approved again after it broke), the torrent is
    found there by the add. It is still this item's to remove.
    """
    if add_result and add_result.hash and dl.created_torrent and dl.qbittorrent_hash == add_result.hash:
        return AddOutcome(hash=add_result.hash, created=True)
    return add_result


async def _added_late(session, item_id: int, item: Any, dl: Download | None, add_result: Any, write: Callable) -> None:
    """The client answered an add whose item somebody took: remove what it added, or leave it on record."""
    from vettarr import delivery

    undo = bool(add_result) and await delivery.answered_late(
        session, item_id, item, dl, dl is not None and dl.qbittorrent_hash == add_result.hash, write)
    # Before the client is asked: this lets go of the item.
    await session.commit()
    if not undo or not add_result.created or add_result.hash and await qbittorrent.remove_torrent(add_result.hash):
        return
    await delivery._note_taken_back(item_id, delivery.TakenBack(
        "qBittorrent had just been given its torrent, and it could not be removed. Remove it in qBittorrent.", failed=True,
    ), delivery.QBITTORRENT, add_result.hash)


async def record_download(
    session,
    item_id: int,
    add_result,
    *,
    op: str,
    media_type: MediaType,
    download_url: str | None,
    magnet_url: str | None = None,
    torrent_search_id: int | None = None,
) -> None:
    """Write what qBittorrent did with the add onto the item's download row.

    Every add goes through here: the worker's two paths and a person's grab.
    `op` is the stamp the caller claimed the item with, so the item only moves
    on if nobody else took it in the meantime. When somebody did, nothing is
    recorded as downloading and `retry.ClaimLost` is raised (`_added_late`).
    """
    from vettarr import delivery
    from vettarr.models import OP_MANUAL_DOWNLOAD

    # The item first, as a rejection locks them.
    item = await session.get(MediaItem, item_id, with_for_update=True)
    dl_result = await session.execute(
        select(Download).where(Download.media_item_id == item_id)
    )
    dl = dl_result.scalar_one_or_none()

    def write(dl: Download) -> None:
        dl.torrent_search_id = torrent_search_id
        dl.magnet_url = magnet_url
        dl.download_url = download_url
        dl.category = category_for(media_type) or None
        record_torrent_origin(dl, add_result)

    if dl is not None:
        add_result = still_ours(dl, add_result)
    if not delivery.held_by(item, op):
        await _added_late(session, item_id, item, dl, add_result, write)
        raise retry.ClaimLost(f"item {item_id}")
    if dl is None:
        dl = Download(media_item_id=item_id)
        session.add(dl)
    write(dl)
    dl.status = DownloadStatus.DOWNLOADING if add_result else DownloadStatus.ERROR
    dl.started_at = datetime.now(timezone.utc) if add_result else None
    # A failed add says why on the item. The claim marker it was taken with
    # is not a sentence, and was what the item showed as its error.
    values: dict[str, Any] = dict(retry.CLEARED)
    if not add_result:
        values["error_message"] = refusal_of(add_result)
    if op == OP_MANUAL_DOWNLOAD:
        values["reviewed_at"] = datetime.now(timezone.utc)
    await session.execute(
        update(MediaItem).where(
            MediaItem.id == item_id,
            MediaItem.status == ItemStatus.SEARCHING,
            MediaItem.error_message == op,
        )
        .values(
            status=ItemStatus.DOWNLOADING if add_result else ItemStatus.ERROR,
            **values,
        )
    )
    await session.commit()


# --- the worker ------------------------------------------------------------

#: What is down when Prowlarr and every direct search failed (`retry.not_while_down`).
_THE_SEARCH = "The search"
#: What `search_and_download` answers when a person has to look first.
HELD = "held"
_HELD_REASON = "held: "
_LINKED = f"{_HELD_REASON}the post links to "
_LINK_FAILED = (
    "The torrent the post links to could not be fetched, and it is the one you approved. "
    "Approve the item again to try once more, or search for another release.")
_APPROVE_AGAIN = "Approve the item again to download that torrent, or reject it"
#: Ends a reason about a torrent that cannot be had. Who approves the item with it in sight takes any other.
_TAKE_ANOTHER = "Approve the item to take another release, whose files are not checked, or reject it"
_FILES_GONE = f"the torrent whose files were checked is no longer there. {_TAKE_ANOTHER}"
_NAMES_SHOWN = 3


def _quoted(name: str | None) -> str:
    name = name or ""
    return f'"{name if len(name) <= 120 else name[:119] + "…"}"'


async def _linked_doubt(item: ItemRef, data: bytes) -> tuple[str | None, dict[str, Any] | None]:
    """Why the torrent the post links to waits for a person, or None when it is added, and its files as signals.

    It is added when every name it carries is the title that was checked and
    the item's rules have nothing against its files (`gather.judge_files`), or
    when a person approved the item with this very reason on it. The reason
    has the torrent's hash, so that approval is for no other torrent.
    """
    from vettarr.checker import gather
    from vettarr.checker.policy import unread_torrent

    names, size = await asyncio.to_thread(bencode.names_and_size, data)
    doubts = [(name, why) for name in names or [None] if (why := _doubt(name, size, item))]
    row = await _row(item)
    approved = _seen(row)
    against, files = await gather.judge_files(row, data, settings.config, seen=approved)
    if not doubts and not against:
        return None, files
    name, why = doubts[0] if doubts else (names[0], None)
    named = "a torrent" if why == UNREADABLE else f"the torrent {_quoted(name)}"
    info_hash = torrent_info_hash(data)
    reason = f"{_LINKED}{named} (hash {(info_hash or 'none')[:16]}), and {'; '.join(filter(None, [why, *against]))}. {_APPROVE_AGAIN}"
    if approved is not None:
        # The hold wrote down whose files it judged, so that torrent is not judged again and its reason reads shorter now.
        held = info_hash and (row.signals or {}).get(META_TORRENT_HASH) == info_hash and any(
            text.startswith(_LINKED) for text in approved)
        if reason in approved or held or (not names and not against and unread_torrent(row.reasons)):
            return None, files
    return reason, files


async def _row(item: Any) -> MediaItem | None:
    async with async_session() as session:
        return await session.get(MediaItem, item.id)


def _seen(row: MediaItem | None) -> list[str] | None:
    """The reasons on the item when a person approved it with them in sight, else None."""
    from vettarr import delivery

    if row is None or not delivery._approved_by_a_person(row):
        return None
    return [r["text"] for r in delivery._with_reasons(row, [])]


async def _keep_files(item: ItemRef, signals: dict[str, Any]) -> None:
    """Write the files that were judged on the item, while its approval still holds it."""
    from vettarr import delivery

    async with async_session() as session:
        await session.execute(delivery._claimed(item.id).values(signals=signals))
        await session.commit()


async def _only_that_torrent(item: ItemRef, row: MediaItem | None) -> bool:
    """Whether the item was approved for the files of one torrent, so that no other is added unasked.

    Not when a person approved it after they were told that this torrent
    cannot be had. What downloads then has files nobody read, and the item's
    signals say so.
    """
    from vettarr.checker import gather

    if not gather.files_read(row):
        return False
    if any(text.endswith(_TAKE_ANOTHER) for text in _seen(row) or []):
        signals = {k: v for k, v in row.signals.items() if k != META_TORRENT_HASH}
        await _keep_files(item, {**signals, **gather.files_unread("the torrent that was read cannot be had")})
        return False
    return True


async def own_torrent_doubt(item: ItemRef, row: MediaItem, data: bytes | None, magnet: str | None) -> str | None:
    """`HELD` when the torrent the post carries is not the one the rules were read against, else None."""
    from vettarr.checker import gather

    if data is None:
        known = (row.signals or {}).get(META_TORRENT_HASH)
        if (known and known == _magnet_info_hash(magnet or "")) or not await _only_that_torrent(item, row):
            return None
        return await hold(item, _FILES_GONE)
    seen = _seen(row)
    against, files = await gather.judge_files(row, data, settings.config, seen=seen)
    which = (torrent_info_hash(data) or "none")[:16]
    reason = f"{_HELD_REASON}its .torrent (hash {which}) is not the one that was checked, and {'; '.join(against)}. {_APPROVE_AGAIN}"
    if against and reason not in (seen or []):
        return await hold(item, reason, files)
    if files:
        await _keep_files(item, files)
    return None


def unchecked_files(row: Any, *, by_title: bool = False) -> str | None:
    """What to say when what downloads was not checked by the rules that read files, else None.

    ``by_title``: the target picks its own release, whatever torrent was read.
    """
    from vettarr.checker import gather

    rules = gather.file_rules(row, settings.config)
    if not rules or (gather.files_read(row) and not by_title):
        return None
    named = f"the rule {rules[0]}" if len(rules) == 1 else f"the rules {', '.join(rules)}"
    return f"the files of what downloads were not checked: nothing listed them for {named}"


async def note_unchecked_files(item_id: int) -> None:
    """Say on an item that just started to download that a file rule was never answered for it, when that is so.

    Never raises: the torrent is added, whether this can be written or not.
    """
    from vettarr import delivery

    try:
        async with async_session() as session:
            row = await session.get(MediaItem, item_id)
            if row is None or (why := unchecked_files(row)) is None:
                return
            await session.execute(
                update(MediaItem).where(MediaItem.id == item_id, MediaItem.status == ItemStatus.DOWNLOADING)
                .values(reasons=delivery._with_reasons(row, [why]))
            )
            await session.commit()
    except Exception:
        log.exception("Could not write that the files of item %d were not checked", item_id)


async def _close(item: ItemRef, message: str) -> None:
    """End the approval in an error with nothing added, unless somebody decided otherwise meanwhile."""
    async with async_session() as session:
        await session.execute(
            update(MediaItem).where(
                MediaItem.id == item.id,
                MediaItem.status == ItemStatus.SEARCHING,
                MediaItem.error_message == OP_APPROVAL,
            )
            .values(status=ItemStatus.ERROR, error_message=message, **retry.CLEARED)
        )
        await session.commit()


def _raise_if_linked_down(item: ItemRef) -> None:
    """Say so when the one torrent that was approved is on a tracker that did not answer, to try it again."""
    linked = providers.linked_torrent(settings.config.providers, item.external_links)
    client = _client(linked.provider.key) if linked else None
    if client is None:
        return
    key, wait = linked.provider.key, _outage(client)
    if wait is not None:
        raise retry.HandoverError(
            f"{key} did not answer for the torrent you approved", again=True, retry_after=wait, down=key)
    if refused := _certificate(linked.provider, client):
        raise retry.HandoverError(refused, again=False)


def _not_handed_over(item: ItemRef) -> retry.HandoverError | None:
    """The one torrent whose files were read did not come: ask again, and then a person. None when no link names it."""
    linked = providers.linked_torrent(settings.config.providers, item.external_links)
    if linked is None:
        return None
    key = linked.provider.key
    client = _client(key)
    wait = _outage(client) if client is not None else None
    refused = _certificate(linked.provider, client) if client is not None else None
    return retry.HandoverError(
        f"{key} did not hand over the torrent whose files were checked" + (f": {refused}" if refused else ""),
        # A certificate that is refused today is refused in an hour.
        again=refused is None, retry_after=wait, down=key if wait is not None else None, hold=_TAKE_ANOTHER,
    )


def _nothing_fits(item: ItemRef, found: list[TorrentResult]) -> str:
    shown = "; ".join(f"{_quoted(r.title)}: {why_not(r, item)}" for r in found[:_NAMES_SHOWN])
    count = "1 release" if len(found) == 1 else f"{len(found)} releases"
    more = f"; and {len(found) - _NAMES_SHOWN} more" if len(found) > _NAMES_SHOWN else ""
    return f"{_HELD_REASON}the search found {count}, and none to take unattended. {shown}{more}. Pick one, or reject the item"


async def hold(item: ItemRef, reason: str, signals: dict[str, Any] | None = None) -> str:
    """Give the approved item back to a person, with why, as the policy does with one it holds.

    ``signals`` replace the item's: the files the reason is about.
    """
    from vettarr import delivery, events, ingest

    if not reason.startswith(_HELD_REASON):
        reason = f"{_HELD_REASON}{reason}"
    async with async_session() as session:
        row = await session.get(MediaItem, item.id)
        # Only the last answer: what an earlier search found is not on offer any more.
        reasons = [
            r for r in delivery._with_reasons(row, [reason])
            if r["kind"] != delivery.REASON_KIND or r["text"] == reason or not r["text"].startswith(_HELD_REASON)
        ]
        moved = await session.execute(
            delivery._claimed(item.id)
            .values(
                status=ItemStatus.PENDING_REVIEW, error_message=None, reasons=reasons, **retry.CLEARED,
                **({"signals": signals} if signals else {}),
            )
            .returning(MediaItem.id)
        )
        held = moved.scalar_one_or_none() is not None
        await session.commit()
    if held:
        delivery._emit(events.NEEDS_YOU, item, delivery.QBITTORRENT, reasons=[reason])
        log.info("Item %d ('%s') waits for a person: %s", item.id, item.title, reason)
        await ingest.held_for_review(item.id)
    return HELD


@contextmanager
def _adding(**release: Any) -> Iterator[None]:
    """Hand what is being added to the worker's `before_add` note, beside the hash."""
    note = before_add.get()
    if note is None:
        yield
        return
    token = before_add.set(partial(note, **release))
    try:
        yield
    finally:
        before_add.reset(token)


async def search_and_download(item: ItemRef) -> str:
    """The post's linked torrent, else `search_for` and its first release that fits.

    Returns a status string: 'downloading', 'error', 'no_match', or `HELD`
    when what was found is not the title that was checked. 'no_match' leaves
    the item claimed: `delivery.no_release` ends it with its next date. Raises
    `HandoverError` when something it needs did not answer, with nothing
    written on the item: the caller tries again.
    """
    if not item.title:
        return "no_match"
    if item.match_doubted:
        item = replace(item, tmdb_id=None, imdb_id=None, tmdb_title=None, tmdb_original_title=None)

    init_trackers()

    # The post names its torrent. A search can pick a different release of
    # the same title, or nothing when the tracker's listing is down, so the
    # linked torrent comes first and the search is the fallback.
    linked = await fetch_linked_torrent(item.external_links)
    held = linked_not_fetched(item.external_links) if linked is None else None
    if linked or held is not None:
        if linked:
            doubt, files = await _linked_doubt(item, linked.data)
            if doubt:
                return await hold(item, doubt, files)
            if files:
                await _keep_files(item, files)
            with _adding(download_url=linked.url):
                add_result, url = await qbittorrent.add_torrent_file(linked.data, item.media_type), linked.url
        else:
            # Live adds the linked file. A search would pick another release,
            # so a dry run adds nothing, and the item says why.
            add_result, url = not_fetched_refusal(held.provider.key), held.download_url
        async with async_session() as session:
            await record_download(
                session, item.id, add_result, op=OP_APPROVAL,
                media_type=item.media_type, download_url=url,
            )
        log.info(
            "Linked torrent for '%s' (id=%d): %s",
            item.title, item.id, "ok" if add_result else "FAILED",
        )
        if add_result and add_result.created:
            await thank_after_download(linked.provider, linked.torrent_id)
        return "downloading" if add_result else "error"

    row = await _row(item)
    if item.external_links and any(text.startswith(_LINKED) for text in _seen(row) or []):
        # A person approved that one torrent, not whatever a search finds.
        _raise_if_linked_down(item)
        await _close(item, _LINK_FAILED)
        log.error("The linked torrent approved for '%s' (id=%d) could not be fetched", item.title, item.id)
        return "error"

    if await _only_that_torrent(item, row):
        # The rules let the files of one torrent through, not of whatever a search finds.
        if silent := _not_handed_over(item):
            if silent.again:
                raise silent
            return await hold(item, f"{silent}. {silent.hold}")
        return await hold(item, _FILES_GONE)

    retry.not_while_down(_THE_SEARCH)
    result = await search_for(item)
    message = search_failure(result)
    if message and result.problem:
        message = f"{message}: {result.problem}"
    if message and result.again:
        raise retry.HandoverError(message, again=True, retry_after=result.retry_after, down=_THE_SEARCH)

    async with async_session() as session:
        best = first_that_fits(result, item)
        ts = store_search(session, item.id, result, best)
        # Committed before the add: the note taken before it names this search.
        await session.commit()

        if best is not None:
            with _adding(
                download_url=best.download_url, magnet_url=best.magnet_url, torrent_search_id=ts.id,
            ):
                add_result = await add_release(best, item.media_type)
            if isinstance(add_result, AddRefused) and add_result.again:
                raise retry.HandoverError(
                    add_result.reason.rstrip("."), again=True, retry_after=add_result.retry_after, down=add_result.down,
                )
            await record_download(
                session, item.id, add_result, op=OP_APPROVAL,
                media_type=item.media_type,
                download_url=best.download_url, magnet_url=best.magnet_url,
                torrent_search_id=ts.id,
            )
            log.info("Auto-download for '%s' (id=%d): %s", item.title, item.id, "ok" if add_result else "FAILED")
            return "downloading" if add_result else "error"

    if result.results:
        return await hold(item, _nothing_fits(item, result.results))

    if message:
        await _close(item, message)
        log.error("%s for '%s' (id=%d)", message, item.title, item.id)
        return "error"
    log.info("No results anywhere for '%s' (id=%d)", item.title, item.id)
    return "no_match"
