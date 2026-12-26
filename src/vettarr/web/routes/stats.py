"""Stats (``/stats``) and Activity (``/activity``): what the policy and the providers did.

Both pages read the ``events`` table. Stats sums the last days of it (30, or
the period the page is asked for): decisions per day, why items were held, the
outcome per media type, how often a person agreed with shadow mode, and each
provider's pauses and downloads. Activity is the table itself, newest first,
filtered and paged.

Which rule stopped which item is read from the items: an event keeps a
decision's reasons as text only, and the item keeps the rule's id beside each.
``/stats/items`` lists the items behind each of those numbers, by the same read.

The sums are made here from plain rows, by functions that take rows and
return what the templates draw, so they are tested without a database. The
two things only Postgres can do cheaply (the provider of each download, the
page of the log) are the two queries at the end of each section.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import and_, func, not_, or_, select, text

from vettarr import dryrun, events
from vettarr.checker import policy as engine
from vettarr.checker.policy import AUTO_APPROVE_OFF, SCOPE_LEAD
from vettarr.config.runtime import get_config
from vettarr.config.schema import Policy
from vettarr.database import async_session
from vettarr.models import AutoDecision, Event, ItemStatus, MediaItem
from vettarr.web import cards, shell, words
from vettarr.web.ui import templates

router = APIRouter()

WINDOW_DAYS = 30
#: The periods the page offers, in days.
PERIODS = (7, 30, 90)
#: The most items the numbers per rule are counted from, the newest first. The page says when there were more.
RULE_ITEMS = 5000
PER_PAGE = 50
TOP_REASONS = 8

# What was done with an item, in the order the chart stacks it and every list
# names it. The colour of each is a chart token in app.css (chart-approve ...).
OUTCOMES = ("approve", "review", "wait", "reject")
OUTCOME_LABELS = {
    "approve": "Approved",
    "review": "Held for you",
    "wait": "Waiting for data",
    "reject": "Rejected",
}
_OUTCOME_WORDS = {
    "approve": "approved",
    "review": "held for you",
    "wait": "waiting for data",
    "reject": "rejected",
}

# How the first reason of a shadow review starts (checker/policy.py, ``act``).
SHADOW_LEAD = "shadow mode:"

# A person approved an item when it sits in one of these and the policy did
# not put it there.
_AFTER_APPROVAL = frozenset({
    ItemStatus.APPROVED, ItemStatus.SEARCHING, ItemStatus.DOWNLOADING,
    ItemStatus.COMPLETED, ItemStatus.NO_MATCH, ItemStatus.ERROR,
})


_local = cards.local


def _when(at: datetime) -> str:
    """A row's time in a log, short enough for its column."""
    at = _local(at)
    return f"{at.day} {at:%b %H:%M}"


# --- decisions ----------------------------------------------------------------


@dataclass(frozen=True)
class Decided:
    """One ``decision`` event, as much of it as the sums read."""

    at: datetime
    item_id: int | None
    done: str
    media_type: str
    reasons: tuple[str, ...] = ()


def decided_from(rows: Iterable[Any]) -> list[Decided]:
    """Event rows (``at``, ``item_id``, ``payload``) as decisions, oldest first.

    ``done`` is what was done with the item; an event written before that key
    existed only has ``outcome``. An outcome this page does not know is left
    out, not counted as something else.
    """
    out = []
    for row in rows:
        payload = row.payload if isinstance(row.payload, dict) else {}
        done = payload.get("done") or payload.get("outcome")
        if done not in OUTCOMES:
            continue
        reasons = payload.get("reasons")
        out.append(Decided(
            at=row.at,
            item_id=row.item_id,
            done=done,
            media_type=str(payload.get("media_type") or "unknown"),
            reasons=tuple(str(r) for r in reasons) if isinstance(reasons, list) else (),
        ))
    return sorted(out, key=lambda d: d.at)


def changes(decided: list[Decided]) -> list[Decided]:
    """The decisions that changed something.

    An item waiting for data is decided again every hour and gets ``wait``
    each time; counted as they come, those repeats would bury every other
    number. A decision counts when it is the item's first here or differs
    from the one before it.
    """
    last: dict[int, str] = {}
    out = []
    for d in decided:
        if d.item_id is not None:
            if last.get(d.item_id) == d.done:
                continue
            last[d.item_id] = d.done
        out.append(d)
    return out


def latest_per_item(decided: list[Decided]) -> list[Decided]:
    """Each item's newest decision; an event whose item is gone stands for itself."""
    newest: dict[int, Decided] = {}
    loose = []
    for d in decided:
        if d.item_id is None:
            loose.append(d)
        else:
            newest[d.item_id] = d
    return [*newest.values(), *loose]


@dataclass(frozen=True)
class Segment:
    outcome: str
    count: int
    y: float
    height: float
    title: str


@dataclass(frozen=True)
class Day:
    date: date
    counts: dict[str, int]
    x: float = 0.0
    segments: tuple[Segment, ...] = ()

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def label(self) -> str:
        return f"{self.date.day} {self.date:%b}"


@dataclass(frozen=True)
class Chart:
    """Decisions per day, with the geometry of its bars.

    The SVG is ``width`` by ``height`` units and is stretched to the card, so
    the units are not pixels: a day is ``BAND`` wide whatever the screen. The
    numbers and dates around it are HTML, which keeps their size on a phone.
    """

    BAND = 10.0
    BAR = 6.0
    HEIGHT = 80.0
    GAP = 1.0  # between two segments of a bar, the card showing through

    days: tuple[Day, ...]
    top: int  # the value the full height stands for
    totals: dict[str, int] = field(default_factory=dict)

    @property
    def width(self) -> float:
        return self.BAND * len(self.days)

    @property
    def total(self) -> int:
        return sum(self.totals.values())

    @property
    def ticks(self) -> tuple[int, ...]:
        return (self.top, self.top // 2, 0) if self.top % 2 == 0 else (self.top, 0)

    @property
    def summary(self) -> str:
        """The chart in one sentence, for whoever cannot see it."""
        if not self.total:
            return f"Decisions per day, last {len(self.days)} days: none."
        parts = ", ".join(
            f"{self.totals[o]} {_OUTCOME_WORDS[o]}" for o in OUTCOMES if self.totals.get(o)
        )
        busiest = max(self.days, key=lambda d: d.total)
        return (
            f"Decisions per day, last {len(self.days)} days: {parts}. "
            f"The busiest day was {busiest.label} with {busiest.total}."
        )


def nice_top(value: int) -> int:
    """The axis top for a tallest bar of ``value``: even, so the middle line is a whole number.

    Up to ten it is the next even number; above, 1, 2 or 5 times a power of ten.
    """
    if value <= 10:
        return max(2, value + value % 2)
    power = 10 ** math.floor(math.log10(value))
    return next(step * power for step in (1, 2, 5, 10) if step * power >= value)


def chart_of(decided: list[Decided], today: date, days: int = WINDOW_DAYS) -> Chart:
    """The bar chart: ``days`` days ending today, each stacked by what was done."""
    first = today - timedelta(days=days - 1)
    counts: dict[date, Counter] = {first + timedelta(days=n): Counter() for n in range(days)}
    for d in changes(decided):
        day = _local(d.at).date()
        if day in counts:
            counts[day][d.done] += 1
    top = nice_top(max((sum(c.values()) for c in counts.values()), default=0))
    unit = Chart.HEIGHT / top
    drawn = []
    for n, (day, count) in enumerate(counts.items()):
        y = Chart.HEIGHT
        segments = []
        label = f"{day:%a} {day.day} {day:%b}"
        for outcome in OUTCOMES:
            c = count[outcome]
            if not c:
                continue
            full = c * unit
            y -= full
            # The gap is taken off the segment's own foot, never off a sliver.
            gap = Chart.GAP if full > 2 * Chart.GAP and segments else 0.0
            segments.append(Segment(
                outcome, c, round(y, 2), round(max(full - gap, 0.6), 2),
                f"{label}: {c} {_OUTCOME_WORDS[outcome]}",
            ))
        drawn.append(Day(
            day, {o: count[o] for o in OUTCOMES},
            x=n * Chart.BAND + (Chart.BAND - Chart.BAR) / 2, segments=tuple(segments),
        ))
    totals = {o: sum(d.counts[o] for d in drawn) for o in OUTCOMES}
    return Chart(tuple(drawn), top, totals)


@dataclass(frozen=True)
class Share:
    """One row with a bar: a reason, a media type's outcome."""

    label: str
    count: int
    percent: float


def _why(reasons: tuple[str, ...]) -> tuple[str, ...]:
    """The reasons that kept an item from being approved.

    A review the settings made (shadow mode, auto-approval switched off) leads
    with that and then lists what the policy found, which is often why it
    would have approved. Only the lead is why the item was held. The scope a
    decision was made under is where, never why, and is left out.
    """
    if reasons and (reasons[0].startswith(SHADOW_LEAD) or reasons[0] == AUTO_APPROVE_OFF):
        return reasons[:1]
    return tuple(r for r in reasons if not r.startswith(SCOPE_LEAD))


def top_reasons(decided: list[Decided], limit: int = TOP_REASONS) -> list[Share]:
    """Why items were held, rejected or left waiting: each item's latest reasons, most common first."""
    held = [d for d in latest_per_item(decided) if d.done != "approve"]
    # In words, so five categories waiting for the same parents guide are one line.
    counts = Counter(reason for d in held for reason in dict.fromkeys(words.reason(r) for r in _why(d.reasons)))
    most = counts.most_common(limit)
    biggest = most[0][1] if most else 1
    return [Share(reason, n, round(100 * n / biggest, 1)) for reason, n in most]


@dataclass(frozen=True)
class TypeSplit:
    media_type: str
    total: int
    parts: tuple[Share, ...]  # one per outcome that happened, in OUTCOMES order

    @property
    def words(self) -> str:
        return " · ".join(f"{p.count} {_OUTCOME_WORDS[p.label]}" for p in self.parts)


def per_type(decided: list[Decided]) -> list[TypeSplit]:
    """What became of each media type's items, by each item's latest decision."""
    counts: dict[str, Counter] = {}
    for d in latest_per_item(decided):
        counts.setdefault(d.media_type, Counter())[d.done] += 1
    out = []
    for media_type, count in counts.items():
        total = sum(count.values())
        parts = tuple(
            Share(o, count[o], round(100 * count[o] / total, 1)) for o in OUTCOMES if count[o]
        )
        out.append(TypeSplit(media_type, total, parts))
    return sorted(out, key=lambda t: (-t.total, t.media_type))


# --- shadow agreement ---------------------------------------------------------


@dataclass(frozen=True)
class Shadow:
    """What a person did with the items shadow mode would have decided one way."""

    would: str
    total: int = 0
    approved: int = 0
    rejected: int = 0

    @property
    def undecided(self) -> int:
        return self.total - self.approved - self.rejected

    @property
    def sentence(self) -> str:
        verb = {"approve": "approved", "reject": "rejected", "wait": "waited for data on"}[self.would]
        said = [f"you approved {self.approved}", f"rejected {self.rejected}"]
        if self.undecided:
            said.append(f"{self.undecided} still wait{'s' if self.undecided == 1 else ''} for you")
        return f"Would have {verb} {self.total}: {', '.join(said)}."


@dataclass(frozen=True)
class Agreement:
    rows: tuple[Shadow, ...]
    agreed: int
    decided: int

    @property
    def total(self) -> int:
        return sum(r.total for r in self.rows)

    @property
    def percent(self) -> int | None:
        return round(100 * self.agreed / self.decided) if self.decided else None


def _person_did(status: Any, reviewed_at: Any, auto_decision: Any) -> str | None:
    """``approve`` or ``reject`` when a person decided the item, else None.

    An item the policy approved later (shadow mode was switched off and the
    item decided again) is nobody's decision.
    """
    if reviewed_at is None:
        return None
    if status == ItemStatus.REJECTED:
        return "reject"
    if status in _AFTER_APPROVAL and auto_decision != AutoDecision.AUTO_APPROVE:
        return "approve"
    return None


def agreement_of(rows: Iterable[Any]) -> Agreement:
    """Shadow agreement from ``would_have`` rows joined to their items, oldest first.

    Each row is (``item_id``, ``payload``, ``status``, ``reviewed_at``,
    ``auto_decision``). An item decided in shadow more than once counts by
    its latest; an item that is gone cannot be compared and is left out.
    """
    latest: dict[int, Any] = {}
    for row in rows:
        # A dry run's would-have is a write it did not send, not a decision.
        if row.item_id is not None and not dryrun.is_dry_run_event(row.payload):
            latest[row.item_id] = row
    counts = {would: Counter() for would in ("approve", "reject", "wait")}
    for row in latest.values():
        would = (row.payload or {}).get("outcome") if isinstance(row.payload, dict) else None
        if would not in counts:
            continue
        counts[would][_person_did(row.status, row.reviewed_at, row.auto_decision) or "undecided"] += 1
    shown = tuple(
        Shadow(would, sum(c.values()), c["approve"], c["reject"])
        for would, c in counts.items() if c
    )
    # Agreeing is doing what the policy would have: only an approval or a
    # rejection can be agreed with.
    agreed = counts["approve"]["approve"] + counts["reject"]["reject"]
    decided = sum(counts[w]["approve"] + counts[w]["reject"] for w in ("approve", "reject"))
    return Agreement(shown, agreed, decided)


# --- the rules ----------------------------------------------------------------

_GAPS = frozenset({engine.MISSING, engine.UNAVAILABLE})


def stopped_by(outcome: str | None, reasons: Any) -> dict[str, bool]:
    """The rules that kept an item from being approved: id -> True when its data was missing.

    ``outcome`` is what the policy decided and ``reasons`` what the item
    stores. A rule is named on an item it did not stop too (a rule that
    approves, on an item held as one episode), so what counts is the reason
    the engine leads with: a hit, or data that is not in. An item held for
    anything else (a copy, a doubtful match, its type) was stopped by no rule.
    With ``auto_approve: off`` nothing is looked up, so missing data is the
    switch's doing, not a rule's. A stored gap does not say whether the rule
    let it pass (``when_missing: approve``) beside another that did not:
    both count.
    """
    if outcome not in (engine.REVIEW, engine.REJECT, engine.WAIT) or not isinstance(reasons, list):
        return {}
    stored = [engine.Reason.from_json(r) for r in reasons]
    said = [r for r in stored if r.kind not in (engine.SETTING, engine.SHADOW)]
    lead = said[0].kind if said else None
    if lead == engine.RULE:
        return {str(r.rule): False for r in said if r.kind == engine.RULE and r.rule}
    switched_off = stored[0].kind == engine.SETTING if stored else False
    if (lead in _GAPS or lead == engine.EXPIRED) and not switched_off:
        return {str(r.rule): True for r in said if r.kind in _GAPS and r.rule}
    return {}


@dataclass(frozen=True)
class Judged:
    """One decided item: which rules stopped it, and what became of it."""

    item_id: int
    rules: dict[str, bool]
    #: approved, rejected (by a person), waiting, or kept (the policy's rejection stands).
    answer: str
    #: The policy approved it and that was acted on.
    automatic: bool


def judged_from(rows: Iterable[Any]) -> list[Judged]:
    """Item rows (``judged_query``) as what the policy and then a person did with each."""
    out = []
    for row in rows:
        person = _person_did(row.status, row.reviewed_at, row.auto_decision)
        if person is not None:
            answer = "approved" if person == "approve" else "rejected"
        else:
            answer = "kept" if row.status == ItemStatus.REJECTED else "waiting"
        automatic = row.auto_decision == AutoDecision.AUTO_APPROVE
        out.append(Judged(row.id, {} if automatic else stopped_by(row.policy_outcome, row.reasons), answer, automatic))
    return out


def judged_query(since: datetime):
    """The items decided since then, the newest decision first: one more than is counted, to know there are more."""
    return (
        select(
            MediaItem.id, MediaItem.status, MediaItem.reviewed_at, MediaItem.auto_decision,
            MediaItem.policy_outcome, MediaItem.reasons,
        )
        .where(MediaItem.auto_decided_at >= since)
        .order_by(MediaItem.auto_decided_at.desc(), MediaItem.id.desc())
        .limit(RULE_ITEMS + 1)
    )


#: What a number of the table counts -> which items that is. ``rule`` narrows the first five to one rule.
SHOWS = {
    "stopped": lambda j: bool(j.rules),
    "approved": lambda j: bool(j.rules) and j.answer == "approved",
    "rejected": lambda j: bool(j.rules) and j.answer == "rejected",
    "waiting": lambda j: bool(j.rules) and j.answer == "waiting",
    "kept": lambda j: bool(j.rules) and j.answer == "kept",
    "other": lambda j: not j.rules and not j.automatic,
    "automatic": lambda j: j.automatic,
    "slipped": lambda j: j.automatic and j.answer == "rejected",
}
#: The table's columns after the rule: the key above, the heading, and the same after "stopped by <rule>".
COLUMNS = (
    ("stopped", "Stopped", ""),
    ("approved", "You approved", ", then approved by a person"),
    ("rejected", "You rejected", ", then rejected by a person"),
    ("waiting", "Still waiting", ", still waiting"),
    ("kept", "Left rejected", ", rejected by the policy and left so"),
)


def shown(judged: Iterable[Judged], show: str, rule: str = "") -> list[Judged]:
    """The items one number of the table counts."""
    return [j for j in judged if SHOWS[show](j) and (not rule or rule in j.rules)]


@dataclass(frozen=True)
class RuleRow:
    rule: str
    name: str
    #: False for a rule the running policy does not have: renamed or removed since.
    known: bool
    counts: dict[str, int]
    #: How many it stopped only because its data was missing.
    gaps: int = 0


@dataclass(frozen=True)
class RuleTable:
    rows: tuple[RuleRow, ...]
    #: Every item once, however many rules stopped it.
    totals: dict[str, int]
    #: The rules of the policy that hold or reject, and stopped nothing.
    quiet: tuple[str, ...] = ()
    #: True when only the newest ``RULE_ITEMS`` items were counted.
    cut: bool = False


def rule_names(policy: Policy | None) -> dict[str, str]:
    """Rule id -> what the policy calls it, the scopes' own rules included.

    A reason holds only the id, so rules that share one are counted together
    and are named together.
    """
    named: dict[str, dict[str, None]] = {}
    if policy is not None:
        for r in (*policy.rules, *(r for scope in policy.scopes for r in scope.rules)):
            named.setdefault(r.id, {})[r.name or r.id] = None
    return {rule: " / ".join(names) for rule, names in named.items()}


def rule_table(judged: list[Judged], policy: Policy | None = None, cut: bool = False) -> RuleTable:
    """The numbers per rule, the rule that stopped the most first."""
    counts: dict[str, Counter] = {}
    for j in judged:
        for rule, gap in j.rules.items():
            row = counts.setdefault(rule, Counter())
            row["stopped"] += 1
            row[j.answer] += 1
            row["gaps"] += gap
    names = rule_names(policy)
    rows = [
        RuleRow(rule, names.get(rule, rule), rule in names, {key: c[key] for key, _, _ in COLUMNS}, c["gaps"])
        for rule, c in counts.items()
    ]
    stops = () if policy is None else (*policy.rules, *(r for scope in policy.scopes for r in scope.rules))
    quiet = dict.fromkeys(names[r.id] for r in stops if r.on_hit in ("review", "reject") and r.id not in counts)
    return RuleTable(
        tuple(sorted(rows, key=lambda r: (-r.counts["stopped"], r.name.lower(), r.rule))),
        {show: len(shown(judged, show)) for show in SHOWS},
        tuple(quiet), cut,
    )


async def _judged(session, since: datetime) -> tuple[list[Judged], bool]:
    rows = (await session.execute(judged_query(since))).all()
    return judged_from(rows[:RULE_ITEMS]), len(rows) > RULE_ITEMS


def _policy() -> Policy | None:
    try:
        return get_config().policy
    except Exception:
        return None


def _period(value: str | None) -> int:
    """The days asked for, when the page offers them; anything else is the usual 30."""
    return next((days for days in PERIODS if str(days) == value), WINDOW_DAYS)


def items_link(days: int, show: str, rule: str = "", page: int = 1) -> str:
    """``/stats/items`` for one number of the table."""
    params = {"show": show, "rule": rule, "days": days, "page": page if page > 1 else ""}
    return "/stats/items?" + urlencode({k: v for k, v in params.items() if v})


def items_title(show: str, rule: str, names: dict[str, str]) -> str:
    """What a list of ``/stats/items`` holds, in words."""
    if show == "other":
        return "Held by something other than a rule"
    if show == "automatic":
        return "Approved automatically"
    if show == "slipped":
        return "Approved automatically, then rejected by a person"
    by = f"\u201c{names.get(rule, rule)}\u201d" if rule else "a rule"
    return f"Stopped by {by}{next(said for key, _, said in COLUMNS if key == show)}"


# --- providers ----------------------------------------------------------------


@dataclass(frozen=True)
class GuardRow:
    """One provider's pauses: the times its guard stopped sending to it."""

    name: str
    pauses: int = 0
    expired: int = 0
    paused_minutes: int | None = None  # set while a pause is open
    last_at: datetime | None = None
    last_reason: str = ""

    @property
    def state(self) -> str:
        if self.paused_minutes is not None:
            return f"Paused, {self.paused_minutes} min left"
        return "Working"


def guard_history(rows: Iterable[Any], now: datetime, configured: Iterable[str] = ()) -> list[GuardRow]:
    """Each provider's pauses, from ``guard`` and ``cookie_expired`` rows, newest first.

    A provider of the config with no event is listed too: no trouble is an answer.
    """
    rows = list(rows)
    open_now = {f.name: f.minutes for f in shell.failing_from(
        [r for r in rows if r.kind == events.GUARD], now,
    )}
    found: dict[str, dict[str, Any]] = {name: {} for name in configured}
    for row in rows:
        payload = row.payload if isinstance(row.payload, dict) else {}
        name = payload.get("provider")
        if not name:
            continue
        entry = found.setdefault(str(name), {})
        if row.kind == events.COOKIE_EXPIRED:
            entry["expired"] = entry.get("expired", 0) + 1
        elif row.kind == events.GUARD and payload.get("state") == "cooldown":
            entry["pauses"] = entry.get("pauses", 0) + 1
            if "last_at" not in entry:
                entry["last_at"] = _local(row.at)
                entry["last_reason"] = str(payload.get("reason") or "not answering")
    return [
        GuardRow(
            name, entry.get("pauses", 0), entry.get("expired", 0), open_now.get(name),
            entry.get("last_at"), entry.get("last_reason", ""),
        )
        for name, entry in sorted(found.items())
    ]


@dataclass(frozen=True)
class DownloadRow:
    provider: str
    total: int = 0
    completed: int = 0
    running: int = 0
    failed: int = 0
    size: int = 0


DIRECT = "Not from a search"

# The provider of a download is the release it was picked from: the stored
# search's entry with the same link. A download with no such entry (the post's
# own magnet or .torrent, a search since deleted) has none.
_DOWNLOADS_SQL = text("""
    SELECT coalesce(r.value->>'provider', r.value->>'indexer') AS provider,
           d.status::text AS status,
           count(*) AS downloads,
           coalesce(sum((r.value->>'size')::numeric), 0) AS size
    FROM downloads d
    LEFT JOIN torrent_searches s ON s.id = d.torrent_search_id
    LEFT JOIN LATERAL (
        SELECT value
        FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(s.prowlarr_results) = 'array' THEN s.prowlarr_results ELSE '[]'::jsonb END
        )
        WHERE (d.download_url IS NOT NULL AND value->>'download_url' = d.download_url)
           OR (d.magnet_url IS NOT NULL AND value->>'magnet_url' = d.magnet_url)
        LIMIT 1
    ) r ON true
    GROUP BY 1, 2
""")


def downloads_of(rows: Iterable[Any]) -> list[DownloadRow]:
    """Download totals per provider from (``provider``, ``status``, ``downloads``, ``size``) rows.

    The size is what finished or is on its way; a failed or cancelled add
    brought nothing.
    """
    found: dict[str, Counter] = {}
    for row in rows:
        entry = found.setdefault(row.provider or DIRECT, Counter())
        status = str(row.status or "").lower()
        n = int(row.downloads or 0)
        entry["total"] += n
        if status == "completed":
            entry["completed"] += n
        elif status in ("downloading", "pending"):
            entry["running"] += n
        else:
            entry["failed"] += n
        if status in ("completed", "downloading"):
            entry["size"] += int(row.size or 0)
    out = [
        DownloadRow(name, c["total"], c["completed"], c["running"], c["failed"], c["size"])
        for name, c in found.items()
    ]
    # The providers by how much they brought; what came from no search goes last.
    return sorted(out, key=lambda r: (r.provider == DIRECT, -r.total, r.provider))


# --- the stats page -----------------------------------------------------------


def _providers() -> list[str]:
    try:
        return [p.key for p in get_config().providers]
    except Exception:
        return []


@router.get("/stats", response_class=HTMLResponse)
async def stats_page(request: Request, days: str = ""):
    period = _period(days)
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=period)
    async with async_session() as session:
        decision_rows = (await session.execute(
            select(Event.at, Event.item_id, Event.payload)
            .where(Event.kind == events.DECISION, Event.at >= since)
            .order_by(Event.at, Event.id)
        )).all()
        shadow_rows = (await session.execute(
            select(
                Event.item_id, Event.payload,
                MediaItem.status, MediaItem.reviewed_at, MediaItem.auto_decision,
            )
            .join(MediaItem, MediaItem.id == Event.item_id)
            .where(Event.kind == events.WOULD_HAVE, Event.at >= since)
            .order_by(Event.at, Event.id)
        )).all()
        guard_rows = (await session.execute(
            select(Event.at, Event.kind, Event.payload)
            .where(Event.kind.in_((events.GUARD, events.COOKIE_EXPIRED)), Event.at >= since)
            .order_by(Event.at.desc(), Event.id.desc())
        )).all()
        download_rows = (await session.execute(_DOWNLOADS_SQL)).all()
        judged, cut = await _judged(session, since)

    decided = decided_from(decision_rows)
    return templates.TemplateResponse(request, "stats.html", {
        "days": period,
        "periods": PERIODS,
        "chart": chart_of(decided, _local(now).date(), period),
        "outcomes": [(o, OUTCOME_LABELS[o]) for o in OUTCOMES],
        "outcome_labels": OUTCOME_LABELS,
        "outcome_words": _OUTCOME_WORDS,
        "reasons": top_reasons(decided),
        "types": per_type(decided),
        "agreement": agreement_of(shadow_rows),
        "guards": guard_history(guard_rows, now, _providers()),
        "downloads": downloads_of(download_rows),
        "rules": rule_table(judged, _policy(), cut),
        "columns": COLUMNS,
        "rule_items": RULE_ITEMS,
        "items_link": items_link,
    })


@router.get("/stats/items", response_class=HTMLResponse)
async def stats_items(
    request: Request, show: str = "stopped", rule: str = Query("", max_length=200), days: str = "", page: str = "1",
):
    """The items one number of the table per rule counts, the newest decision first."""
    period = _period(days)
    show = show if show in SHOWS else "stopped"
    if show in ("other", "automatic", "slipped"):
        rule = ""  # No rule stopped these, so none can narrow them.
    current = _policy()
    since = datetime.now(timezone.utc) - timedelta(days=period)
    async with async_session() as session:
        judged, cut = await _judged(session, since)
        found = [j.item_id for j in shown(judged, show, rule)]
        pages = max(1, math.ceil(len(found) / PER_PAGE))
        number = min(int(page) if page.isascii() and page.isdigit() and len(page) < 7 else 1, pages) or 1
        ids = found[(number - 1) * PER_PAGE:number * PER_PAGE]
        items = {}
        if ids:
            items = {i.id: i for i in (await session.execute(select(MediaItem).where(MediaItem.id.in_(ids)))).scalars()}
    return templates.TemplateResponse(request, "stats_items.html", {
        "days": period,
        "heading": items_title(show, rule, rule_names(current)),
        "cards": [cards.Card(items[i], policy=current) for i in ids if i in items],
        "decided": {i: _when(item.auto_decided_at) for i, item in items.items()},
        "total": len(found),
        "cut": cut,
        "rule_items": RULE_ITEMS,
        "page": number,
        "pages": pages,
        "previous": items_link(period, show, rule, number - 1) if number > 1 else None,
        "next": items_link(period, show, rule, number + 1) if number < pages else None,
    })


# --- activity -----------------------------------------------------------------

KIND_LABELS = {
    events.DECISION: "Decision",
    events.WOULD_HAVE: "Shadow decision",
    events.NEEDS_YOU: "Needs you",
    events.GUARD: "Provider",
    events.COOKIE_EXPIRED: "Session expired",
    events.BOT_ADDED: "Added by bot",
    events.DELIVERED: "Delivered",
    events.COMPLETED: "Completed",
    events.DELIVERY_FAILED: "Delivery failed",
    events.DECLINED: "Declined at the target",
    events.MATCH_SET: "Match set",
    events.WEBHOOK_TEST: "Webhook test",
    events.BOT_CHAT: "Bot chat",
}
# How the kind's badge looks. The badge always carries the label; the colour repeats it.
_KIND_BADGE = {
    events.NEEDS_YOU: "badge-warn",
    events.COOKIE_EXPIRED: "badge-flag",
    events.DELIVERY_FAILED: "badge-flag",
    events.COMPLETED: "badge-ok",
}
# The two kinds the hourly re-check writes again for an item that is still waiting.
_REPEATING = (events.DECISION, events.WOULD_HAVE)
SINCE = (("", "Any time", None), ("day", "Last 24 hours", 1), ("week", "Last 7 days", 7), ("month", "Last 30 days", 30))
_SINCE_DAYS = {key: days for key, _label, days in SINCE}


@dataclass(frozen=True)
class LogRow:
    at: datetime
    kind: str
    label: str
    badge: str
    text: str
    item_id: int | None
    title: str | None
    #: Where the fix is, for a provider's row: its card in Setup.
    fix: str | None = None

    @property
    def when(self) -> str:
        return _when(self.at)

    @property
    def iso(self) -> str:
        return _local(self.at).isoformat(timespec="seconds")


_DECIDED = {
    "approve": "The policy approved it",
    "review": "The policy held it for you",
    "wait": "The policy is waiting for data",
    "reject": "The policy rejected it",
}


def _sentence(kind: str, payload: dict[str, Any]) -> str:
    """One event in words. Reads only what the payload carries; never raises."""
    reasons = payload.get("reasons")
    why = "; ".join(words.reason(str(r)) for r in reasons) if isinstance(reasons, list) and reasons else ""
    provider = str(payload.get("provider") or "A provider")
    reason = str(payload.get("reason") or "")
    if kind == events.DECISION:
        said = _DECIDED.get(payload.get("done") or payload.get("outcome"), "The policy decided it")
        return f"{said}: {why}." if why else f"{said}."
    if kind == events.WOULD_HAVE and dryrun.is_dry_run_event(payload):
        return f"{cards.dryrun_line(payload)}."
    if kind == events.WOULD_HAVE:
        would = {"approve": "approved it", "reject": "rejected it", "wait": "waited for data"}.get(
            payload.get("outcome"), "decided it",
        )
        return f"Shadow mode: the policy would have {would}, and left it to you."
    if kind == events.NEEDS_YOU:
        return f"Held for you: {why}." if why else "Held for you."
    if kind == events.GUARD:
        if payload.get("state") == "cooldown":
            minutes = max(1, round(int(payload.get("seconds") or 0) / 60))
            return f"{provider} paused for {minutes} min: {reason or 'not answering'}."
        return f"{provider} is working again."
    if kind == events.COOKIE_EXPIRED:
        return f"{provider}: the session ended{': ' + reason if reason else ''}. It needs a new cookie."
    if kind == events.BOT_ADDED:
        source = payload.get("source")
        return f"Added through the bot{' (' + str(source) + ')' if source else ''}."
    delivered = cards.delivery_line(kind, payload)
    if delivered:
        return f"{delivered}."
    if kind == events.MATCH_SET:
        return f"{cards.match_line(payload)}."
    if kind == events.WEBHOOK_TEST:
        source = payload.get("source")
        app = payload.get("app") or "Seerr"
        return f"{app}'s test notification reached {'the source ' + str(source) if source else 'a source'}."
    if kind == events.BOT_CHAT:
        if payload.get("state") == "left":
            return "The bot left a chat."
        title = payload.get("title")
        admin = " as an admin" if payload.get("is_admin") else ""
        return f"The bot was added to {str(title) if title else 'a chat'}{admin}."
    return ""


def log_row(event: Any, item_title: str | None = None) -> LogRow:
    payload = event.payload if isinstance(event.payload, dict) else {}
    # A bot_chat event's title is a chat's, not an item's: the sentence names it.
    title = item_title or (payload.get("title") if event.kind != events.BOT_CHAT else None)
    label = KIND_LABELS.get(event.kind, event.kind)
    badge = _KIND_BADGE.get(event.kind, "badge-kind")
    if event.kind == events.WOULD_HAVE and dryrun.is_dry_run_event(payload):
        label, badge = "Dry run", "badge-warn"
    if event.kind == events.DECISION and (payload.get("done") or payload.get("outcome")) == "review":
        # The review-queue event the policy writes beside it is left out of the log: this row says both.
        label, badge = KIND_LABELS[events.NEEDS_YOU], _KIND_BADGE[events.NEEDS_YOU]
    provider = payload.get("provider")
    fix = f"/setup#provider-{provider}" if provider and event.kind in (events.GUARD, events.COOKIE_EXPIRED) else None
    return LogRow(
        at=event.at,
        kind=event.kind,
        label=label,
        badge=badge,
        text=_sentence(event.kind, payload),
        item_id=event.item_id,
        title=str(title) if title else None,
        fix=fix,
    )


def policy_holds():
    """The review-queue events the policy wrote beside a decision, which says the same.

    The policy's carries the decision's payload (``outcome``); one a delivery
    wrote, for an item it hands back to a person, does not, and stays.
    """
    return and_(Event.kind.in_([events.NEEDS_YOU]), Event.payload["outcome"].astext.is_not(None))


def repeats():
    """The ids of the decisions that only say again what the one before them said.

    The hourly re-check decides every waiting item again and writes a
    ``decision`` (and in shadow mode a ``would_have``) each time. Listed as
    they come, those repeats bury everything else in the log; the chart leaves
    them out by the same rule (``changes``): an event is a repeat when the
    item's previous event of the same kind did the same thing.
    """
    done = Event.payload["done"].astext
    outcome = Event.payload["outcome"].astext
    order = (Event.at, Event.id)
    marked = (
        select(
            Event.id.label("id"), done.label("done"), outcome.label("outcome"),
            func.lag(done).over(partition_by=(Event.item_id, Event.kind), order_by=order).label("done_before"),
            func.lag(outcome).over(partition_by=(Event.item_id, Event.kind), order_by=order).label("outcome_before"),
            func.row_number().over(partition_by=(Event.item_id, Event.kind), order_by=order).label("n"),
        )
        # A dry run's would-haves are each a different write, never a repeat.
        .where(Event.kind.in_(_REPEATING), Event.item_id.is_not(None), Event.payload["dry_run"].astext.is_(None))
        .subquery()
    )
    return select(marked.c.id).where(
        marked.c.n > 1,
        marked.c.done.is_not_distinct_from(marked.c.done_before),
        marked.c.outcome.is_not_distinct_from(marked.c.outcome_before),
    )


def log_query(kind: str = "", item: str = "", since: str = "", waiting: bool = False, now: datetime | None = None):
    """The log's rows, unordered: events with their item's title, under the filters.

    ``item`` is an item's number or part of a title (or of a provider's name).
    ``waiting`` keeps the events of items still waiting for a person, by the
    same query the nav badge counts (``shell.waiting_items``).
    """
    query = (
        select(Event, MediaItem.title)
        .outerjoin(MediaItem, MediaItem.id == Event.item_id)
        .where(Event.id.not_in(repeats()))
    )
    if kind in events.KINDS:
        query = query.where(Event.kind == kind)
    if kind != events.NEEDS_YOU:
        query = query.where(not_(policy_holds()))
    # Postgres refuses a NUL in a text parameter.
    item = item.replace("\x00", "").strip()
    number = item.lstrip("#")
    words = or_(
        MediaItem.title.icontains(item, autoescape=True),
        Event.payload["title"].astext.icontains(item, autoescape=True),
        Event.payload["provider"].astext.icontains(item, autoescape=True),
    )
    # Nine digits at most: a longer number is no item's id, and Postgres refuses it as one.
    # A number is an item's id or a title made of digits (1917, 2012).
    if number.isascii() and number.isdecimal() and len(number) <= 9:
        query = query.where(or_(Event.item_id == int(number), words))
    elif item:
        query = query.where(words)
    days = _SINCE_DAYS.get(since)
    if days:
        query = query.where(Event.at >= (now or datetime.now(timezone.utc)) - timedelta(days=days))
    if waiting:
        query = query.where(Event.item_id.in_(shell.waiting_items()))
    return query


def page_link(page: int, kind: str, item: str, since: str, waiting: bool) -> str:
    """``/activity`` with the filters as they are and this page."""
    params = {"kind": kind, "item": item.strip(), "since": since, "waiting": "1" if waiting else "", "page": page if page > 1 else ""}
    query = urlencode({k: v for k, v in params.items() if v})
    return "/activity" + (f"?{query}" if query else "")


@router.get("/activity", response_class=HTMLResponse)
async def activity_page(
    request: Request,
    kind: str = "",
    item: str = Query("", max_length=200),
    since: str = "",
    waiting: str = "",
    page: str = "1",
):
    # Not a number, or past the end: the nearest page there is, never an error.
    try:
        page = max(1, int(page[:9]))
    except ValueError:
        page = 1
    kind = kind if kind in events.KINDS else ""
    item = item.replace("\x00", "")
    since = since if since in _SINCE_DAYS else ""
    only_waiting = waiting == "1"
    query = log_query(kind, item, since, only_waiting)
    async with async_session() as session:
        total = (await session.execute(
            select(func.count()).select_from(query.subquery())
        )).scalar() or 0
        pages = max(1, math.ceil(total / PER_PAGE))
        page = min(page, pages)
        found = (await session.execute(
            query.order_by(Event.at.desc(), Event.id.desc())
            .offset((page - 1) * PER_PAGE).limit(PER_PAGE)
        )).all()

    def link(n: int) -> str:
        return page_link(n, kind, item, since, only_waiting)

    return templates.TemplateResponse(request, "activity.html", {
        "rows": [log_row(event, title) for event, title in found],
        "total": total,
        "page": page,
        "pages": pages,
        "previous": link(page - 1) if page > 1 else None,
        "next": link(page + 1) if page < pages else None,
        "kinds": [(k, KIND_LABELS[k]) for k in events.KINDS],
        "sinces": [(key, label) for key, label, _days in SINCE],
        "kind": kind,
        "item": item.strip(),
        "since": since,
        "waiting": only_waiting,
        "filtered": bool(kind or item.strip() or since or only_waiting),
        "waiting_link": page_link(1, "", "", "", True),
    })
