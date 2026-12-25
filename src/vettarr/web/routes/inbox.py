"""Inbox (``/``): the list of items by tab, and the actions taken from a row or on several rows.

Every answer to an action is a fragment: the row as it is now, and the tab
counts beside it. An action that did not run answers 409, 404 or 422 with one
line, which the page shows as a toast.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from vettarr import actions
from vettarr.checker import policy
from vettarr.config import settings
from vettarr.models import REVIEWABLE_STATUSES, MediaType
from vettarr.web import cards, shell
from vettarr.web.ui import ID_MAX, ItemId, ItemRoute, templates

log = logging.getLogger(__name__)

router = APIRouter(route_class=ItemRoute)

# The most ids one bulk request acts on: a page of rows, with room to spare.
BULK_MAX = 100


def _page(value: str | None) -> int:
    """The page asked for. Anything that is not a page number is the first."""
    if value and value.isascii() and value.isdigit() and len(value) < 7:
        return max(1, int(value))
    return 1


def _per(value: str | None) -> int:
    """The page size the browser measured (the ``per`` cookie app.js sets): the
    whole lines of posters its screen holds. Anything else is the default."""
    if value and value.isascii() and value.isdigit() and len(value) < 4 and 1 <= int(value) <= cards.PER_MAX:
        return int(value)
    return cards.PER_PAGE


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, tab: str | None = None, page: str | None = None):
    current = cards.tab_of(tab)
    filters = cards.Filters.read(request.query_params)
    inbox = await cards.load_inbox(current, filters, _page(page), _per(request.cookies.get("per")))
    return templates.TemplateResponse(request, "inbox.html", {
        "tab": current,
        "tabs": cards.TABS,
        "filters": filters,
        "inbox": inbox,
        "media_types": [t.value for t in MediaType],
        "outcomes": policy.OUTCOMES,
        # A new install: no item, and no source one could come from.
        "no_source": not (inbox.counts["all"] or filters.any or settings.config.sources),
    })


async def _rows(
    request: Request, ids: Sequence[int], *, oob: bool,
    headers: dict[str, str] | Callable[[list[cards.Card]], dict[str, str]] | None = None,
):
    """The rows of ``ids`` as they are now, and the tab counts out of band.

    ``oob`` sends every row out of band too, for an answer to the bulk bar,
    which has no row of its own to replace. ``headers`` may be made from the
    rows, for an answer that says what they are now.
    """
    tab, filters = cards.where(request)
    loaded, counts = await cards.load_rows(ids, filters)
    if callable(headers):
        headers = headers(loaded)
    # With the tab, a row whose item has left it shrinks to one line.
    parts = [cards.render("partials/inbox_row.html", card=card, oob=oob, tab=tab) for card in loaded]
    parts.append(cards.render(
        "partials/inbox_tabs.html", tab=tab, tabs=cards.TABS, filters=filters, counts=counts, oob=True,
    ))
    return HTMLResponse("\n".join(parts), headers=headers)


@router.get("/inbox/count", response_class=HTMLResponse)
async def count(request: Request):
    """The nav's count of items waiting for a person, read again after an action."""
    # The layout reads it from the request, and a template's context processor wins over its context.
    request.state.needs_you = await shell.needs_you()
    return templates.TemplateResponse(request, "_nav_count.html", {})


@router.get("/inbox/row/{item_id}", response_class=HTMLResponse)
async def row(request: Request, item_id: ItemId):
    """One row, read again. An item that is gone answers nothing, and its row goes."""
    return await _rows(request, [item_id], oob=False)


@router.post("/inbox/{item_id}/{action}", response_class=HTMLResponse)
async def act(request: Request, item_id: ItemId, action: str, card: str | None = Form(None)):
    result = await cards.act(action, item_id, request.app.state.posts, card)
    if result is None:
        return HTMLResponse("Not found", status_code=404)
    refusal = cards.refusal(result)
    if refusal is not None:
        return refusal
    return await _rows(
        request, [item_id], oob=False,
        headers=cards.announce(result.message, cards.toast_kind(result)),
    )


async def _selected(request: Request, name: str = "ids") -> list[int]:
    form = await request.form()
    ids: list[int] = []
    for value in form.getlist(name):
        # ASCII digits only: "²" is a digit to str.isdigit and an error to int.
        # And an id a row can have: one past int4 would fail the whole batch.
        if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) < 11 \
                and 0 < int(value) <= ID_MAX and int(value) not in ids:
            ids.append(int(value))
    return ids[:BULK_MAX]


async def _shown(request: Request) -> dict[int, str]:
    """What each ticked row was drawn with (``<id>:<stamp>``, ``actions.seen``), by item."""
    pairs = [str(v).partition(":") for v in (await request.form()).getlist("shown")[:BULK_MAX]]
    return {int(i): stamp for i, _, stamp in pairs if i.isascii() and i.isdigit() and len(i) < 11}


def _left_out(asked: int, done: int) -> str:
    left = asked - done
    if not left:
        return ""
    return f" {left} {'was' if left == 1 else 'were'} left as {'it is' if left == 1 else 'they are'}: already decided or being processed."


def _not_approved(
    ids: Sequence[int], done: Sequence[int], loaded: Sequence[cards.Card], confirmed: Sequence[int],
    shown: Mapping[int, str],
) -> str:
    """How many of the ticked items were not approved, and why."""
    left = [card for card in loaded if card.id not in done]
    # Said first, and only once: what else is true of it, the row now shows.
    changed = {c.id for c in left if c.can_approve and c.id in shown and shown[c.id] != c.seen}
    left = [card for card in left if card.id not in changed]
    rejected = sum(card.rejected_by_policy for card in left)
    untitled = sum(card.item.status in REVIEWABLE_STATUSES and not card.can_approve for card in left)
    waiting = sum(card.held == "wait" and card.can_approve and card.id not in confirmed for card in left)
    whole = sum(card.held == "episode" for card in left)
    # Without a stamp nobody knows what the row said: the page is from before an update.
    old = sum(
        card.can_approve and card.id not in shown and (not card.held or (card.held == "wait" and card.id in confirmed))
        for card in left)
    said = ""
    if old:
        said += f" {old} left out: this page is out of date. Reload it and try again."
    if changed:
        said += f" {len(changed)} left out: changed since this page was drawn. Look at it again."
    if waiting:
        said += (
            f" {waiting} left out: waiting for data since this page was drawn."
            " Use Approve on the item itself to go on without that data."
        )
    if rejected:
        said += f" {rejected} left out: rejected by the policy. Use Approve anyway on the item itself."
    if whole:
        said += f" {whole} left out: one episode that would order its whole series. Use Approve on the item itself."
    if untitled:
        said += f" {untitled} left out: no title to search for."
    return said + _left_out(len(ids) - len(changed) - old - waiting - rejected - whole - untitled, len(done))


@router.post("/bulk/approve", response_class=HTMLResponse)
async def bulk_approve(request: Request):
    ids = await _selected(request)
    if not ids:
        return HTMLResponse("Select at least one item.", status_code=422)
    # The ticked rows the page drew as waiting for data, which its dialog named.
    confirmed = await _selected(request, "waiting")
    shown = await _shown(request)
    done = await actions.approve_many(ids, waiting=confirmed, shown=shown)

    def said(loaded: list[cards.Card]) -> dict[str, str]:
        text = f"{actions.queued_word()} {len(done)} for download." + _not_approved(ids, done, loaded, confirmed, shown)
        return cards.announce(text, "ok" if done else "error")

    return await _rows(request, ids, oob=True, headers=said)


@router.post("/bulk/reject", response_class=HTMLResponse)
async def bulk_reject(request: Request):
    ids = await _selected(request)
    if not ids:
        return HTMLResponse("Select at least one item.", status_code=422)
    posts = request.app.state.posts
    done = 0
    # What a rejection could not undo at Radarr, Sonarr or Seerr: that target
    # still has the title, so the toast says which and is an error.
    kept: list[str] = []
    for item_id in ids:
        try:
            result = await actions.reject(item_id, posts)
        except Exception:
            log.exception("Rejection failed for item %d", item_id)
            continue
        done += result.ok
        if result.ok and getattr(result, "remote_failed", False) and result.remote_note:
            kept.append(result.remote_note)
    text = " ".join([f"Rejected {done}." + _left_out(len(ids), done), *kept])
    return await _rows(request, ids, oob=True, headers=cards.announce(text, "ok" if done and not kept else "error"))
