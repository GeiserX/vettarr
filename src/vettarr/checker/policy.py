"""The policy engine: ``evaluate(item, signals, policy)`` returns a ``Decision``.

Pure: no database, no network, no clock of its own. The pipeline gathers the
signals (``vettarr.checker.gather``), hands them here with the item and
the ``policy`` block of config.yaml, and acts on what comes back. The same
function re-runs stored signals for ``preview_impact``, so a decision can be
replayed without fetching anything again.

How a decision is reached, in order:

1. The scope: the first ``policy.scopes`` entry whose ``when`` is true for
   the item's source, sender and clock gives the type policies and rules
   below; otherwise the base policy. Every reason list ends with the scope
   that decided.
2. A TMDB match a person set goes to a person when what would download is
   the post's own torrent and the post seems to name another title: in every
   mode, because the type, the rules and the ratings all speak of the title
   that was set. Then a duplicate of something already settled goes to a person.
3. The type policy: ``always`` approves, ``never`` goes to a person. So
   does a type in mode ``rules`` that no rule applies to: nothing was
   checked, and nothing unchecked is approved.
4. An item with no title goes to a person; a TMDB match that is not the
   title the post asked for goes to a person whenever a rule reads the TMDB
   record or IMDb data (that data would be another title's).
5. The rules that apply to the type: the scope's own first, then the base
   rules it does not skip, each list in file order. A rule whose condition
   is true *hits*: ``reject`` and ``review`` hits are all collected,
   ``notify`` hits are recorded and change nothing, and the first
   ``approve`` hit ends the walk when no earlier rule hit or lacked its
   data. A rule that combines conditions (``all``, ``any``, ``not``) hits
   when the combination is true; it lacks its data when the combination
   cannot be settled without a missing part.
6. Any reject hit rejects; any review hit reviews; an approve hit approves.
7. Otherwise, a rule whose data is missing (or whose integration is off)
   is held by its ``when_missing``, by default the type's
   ``when_data_missing``: any such rule saying ``review`` reviews; otherwise
   any saying ``wait`` waits, until ``max_wait_hours`` have passed since the
   item arrived, and then reviews. IMDb votes count only from the day after
   the title came out (``_released_on``): before then every voted signal is
   missing, and a wait on voted signals alone runs its ``max_wait_hours``
   from that day, not from the item's arrival; a rule saying ``approve`` holds nothing,
   and its missing data is recorded as a reason.
8. Otherwise nothing holds the item, and it is approved.
9. Two things hold whatever the steps above said. While nobody could say
   whether the item is a film or a series, it is neither approved nor
   rejected: it waits as for missing data, then goes to a person. And one
   episode for which the target would order a whole series is not approved:
   it goes to a person.

The data a type needs is exactly what its rules read: a policy with no
keyword rule never waits for keywords. A scope's ``when`` reads only the
signals known before any lookup, so the scope, and with it what to fetch,
is settled before anything is fetched.

A signal snapshot is a JSON-ready mapping, signal name to value:

- a number, a bool, a list of terms, ``"HH:MM"`` for ``time_window``,
  ``{"US": "R", ...}`` for ``certification``, ``"1080p"`` for ``resolution``
- voted signals: ``{"severity": "mild" | None, "votes": int, "breakdown": {...}}``
- ``{"partial": [...]}``: a list too thin to clear anything; a match in it
  still hits, no match counts as missing
- ``{"missing": "why"}`` or no key at all: the data is not in
- ``{"unavailable": "<integration>"}``: the integration that feeds it is off

plus keys starting with ``_`` that are not signals: ``_duplicate``
(what this item duplicates), ``_identity`` (``{"ok": bool, "text": str}``,
whether the TMDB match is the title), ``_match_set`` (the title a person set
as the match), ``_no_title``, ``_episode`` and ``_film_or_series`` (step 9,
each the reason in words), ``_released_on``
(the first day anyone could watch it) and ``_certifications``
(``{"US": ["R", "PG-13"], ...}``, every rating a country lists, where
``certification`` holds the strictest; the rules read them all).
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from vettarr.checker import folding
from vettarr.checker.content_rules import IDENTITY_UNCONFIRMED
from vettarr.config.schema import Condition, Policy, Rule, Scope, TypePolicy
from vettarr.config.signals import (
    MEDIA_TYPES,
    RECORD_LISTS,
    RESOLUTIONS,
    SEVERITIES,
    SIGNALS,
    certification_rank,
    integration_label,
    signal_label,
)

APPROVE = "approve"
REVIEW = "review"
REJECT = "reject"
WAIT = "wait"
OUTCOMES = (APPROVE, REVIEW, REJECT, WAIT)

# Reason kinds. `rule` is a rule that hit; `missing` and `unavailable` a rule
# that could not be checked; `clear` what an approval rested on; `scope` the
# scope a decision was made under, always the last reason; `legacy` a reason
# written before reasons were structured; `unread` a .torrent too large to
# check, found at intake or while deciding.
RULE = "rule"
MISSING = "missing"
UNAVAILABLE = "unavailable"
NOTIFY = "notify"
DUPLICATE = "duplicate"
IDENTITY = "identity"
TYPE = "type"
SETTING = "setting"
SHADOW = "shadow"
EXPIRED = "expired"
CLEAR = "clear"
SCOPE = "scope"
LEGACY = "legacy"
UNREAD = "unread"
#: One episode, where the target would be asked for the whole series (``META_EPISODE``).
EPISODE = "episode"

# Rule explanation outcomes (CLEAR and MISSING are defined above).
HIT = "hit"
SILENT = "silent"
NOT_REACHED = "not_reached"

# Reasons a review came from the settings, not from anything found about the
# item. The backlog re-run re-decides exactly these.
SETTINGS_KINDS = frozenset({SETTING, SHADOW, TYPE})

META_DUPLICATE = "_duplicate"
META_IDENTITY = "_identity"
#: When the daily search first found a copy (``META_DUPLICATE``) of an item that was approved without one.
META_COPY_SINCE = "_copy_since"
META_NO_TITLE = "_no_title"
#: Why the .torrent this item downloads was not read, when it is over a limit.
META_UNREAD = "_unread"
#: The info hash of the torrent ``file_count`` and ``file_extensions`` were read from.
META_TORRENT_HASH = "_torrent_hash"
#: Why delivering this one episode would order a whole series, when it would.
META_EPISODE = "_episode"
#: Why it is not known whether the item is a film or a series, while it is not.
META_FILM_OR_SERIES = "_film_or_series"
#: The first day anyone could watch the title, ``YYYY-MM-DD`` (TMDB).
META_RELEASED_ON = "_released_on"
#: Country -> every distinct rating TMDB lists for it.
META_CERTIFICATIONS = "_certifications"
#: The TMDB title a person set for the item, and what stood there before (``gather.match_set``).
META_MATCH_SET = "_match_set"
#: Effective minimum IMDb votes when the item was decided.
META_MIN_VOTES = "_min_votes"

AUTO_APPROVE_OFF = "auto-approval is switched off"
# How the reason of a decision made under a scope starts; the scope's id follows.
SCOPE_LEAD = "decided under the scope "
NO_TITLE = "the post carries no title"
# How 0.11 worded a review for a type outside its auto-approve list:
# "<type> is not in the auto-approve list".
LEGACY_NOT_IN_TYPE_LIST = " is not in the auto-approve list"
# Signals outside the title and parents-guide groups that are also read from
# the matched TMDB record, so a wrong match answers them for another title.
_TMDB_RECORD_SIGNALS = frozenset({"status", "episode_count", "in_library"})
# Reasons that say something was found about the item itself.
_FINDING_KINDS = frozenset({RULE, DUPLICATE, IDENTITY, UNREAD})

_SEVERITY_RANK = {name: n for n, name in enumerate(SEVERITIES)}
_RESOLUTION_RANK = {name: n for n, name in enumerate(RESOLUTIONS)}


@dataclass(frozen=True)
class Reason:
    kind: str
    rule: str | None
    text: str

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "rule": self.rule, "text": self.text}

    @classmethod
    def from_json(cls, data: Any) -> Reason:
        if isinstance(data, Mapping):
            return cls(str(data.get("kind") or LEGACY), data.get("rule"), str(data.get("text") or ""))
        return cls(LEGACY, None, str(data))


@dataclass(frozen=True)
class Decision:
    outcome: str
    reasons: tuple[Reason, ...] = field(default_factory=tuple)
    policy_version: str = ""

    @property
    def texts(self) -> list[str]:
        return [r.text for r in self.reasons]

    @property
    def hits(self) -> list[Reason]:
        return [r for r in self.reasons if r.kind == RULE]

    def reasons_json(self) -> list[dict[str, Any]]:
        return [r.to_json() for r in self.reasons]


def _waits_for_a_rating(rule: Rule, lists: Mapping[str, list[str]]) -> bool:
    """Whether this rule reads a title with no age rating otherwise than it did up to 1.6.

    Then it was a clean "nothing listed" for ``any_of``, and ``NR`` alone was
    a rating for ``none_of`` in a rule that lets through. A check on an empty
    list never reads the rating, so it reads nothing otherwise.
    """
    return any(
        leaf.check == "certification"
        and (leaf.operator == "any_of" or (leaf.operator == "none_of" and (rule.on_hit == APPROVE or not wanted)))
        and _words(leaf.value, lists)
        for leaf, wanted in _leaves_that_hit_when(rule)
    )


def _lists_a_resolution_in_capitals(rule: Rule, lists: Mapping[str, list[str]]) -> bool:
    """A named list with ``1080P`` in it matched nothing up to version 1.6."""
    return any(
        SIGNALS[leaf.check].kind == "resolution" and leaf.operator in ("any_of", "none_of") and isinstance(leaf.value, str)
        and any(v not in RESOLUTIONS and v.strip().lower() in RESOLUTIONS for v in map(str, lists.get(leaf.value, ())))
        for leaf in rule.leaves()
    )


#: Fields a condition or a rule got after versions were stored, with what they are when nobody wrote them.
_ADDED_LATER: dict[str, Any] = {"fallback": None, "empty_is_missing": False}


def _without_unset(node: Any) -> Any:
    """The dumped policy without the ``_ADDED_LATER`` fields it does not use, so its version stays."""
    if isinstance(node, dict):
        return {key: _without_unset(value) for key, value in node.items()
                if not (key in _ADDED_LATER and value == _ADDED_LATER[key])}
    return [_without_unset(value) for value in node] if isinstance(node, list) else node


def policy_version(policy: Policy) -> str:
    """A short hash of the policy block: equal blocks, equal versions.

    A policy whose rules now read the same data otherwise gets a version of
    its own: what it decided before was not decided by this policy.
    """
    dumped = _without_unset(policy.model_dump(mode="json", by_alias=True))
    rules = [*policy.rules, *(rule for scope in policy.scopes for rule in scope.rules)]
    changed: list[str] = []
    if any(_waits_for_a_rating(rule, policy.lists) for rule in rules):
        changed.append("no age rating is missing data")
    if any(_lists_a_resolution_in_capitals(rule, policy.lists) for rule in rules):
        changed.append("1080P is 1080p")
    if changed:
        dumped["_reads"] = changed
    blob = json.dumps(dumped, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def legacy_reasons(reasons: Any, auto_reasons: Iterable[str] | None) -> list[Reason]:
    """Reasons as stored: structured when the row has them, else read from 0.11's words.

    A row decided before reasons were structured carries only the plain
    strings in ``auto_reasons``. Two of those say outright that a setting
    made the review, and 0.11 wrote each as the first reason of its row: the
    switch being off (``setting``) and a type outside the auto-approve list
    (``type``). Every other string becomes a ``legacy`` reason, which cannot
    say whether a setting or a finding sent the item to review.
    """
    if isinstance(reasons, list):
        return [Reason.from_json(r) for r in reasons]
    out = []
    for text in auto_reasons or ():
        text = str(text)
        if text == AUTO_APPROVE_OFF:
            kind = SETTING
        elif text.endswith(LEGACY_NOT_IN_TYPE_LIST):
            kind = TYPE
        else:
            kind = LEGACY
        out.append(Reason(kind, None, text))
    return out


def unread_reason(why: str) -> Reason:
    """The reason that keeps an item from the policy from now on (``unread_torrent``)."""
    return Reason(UNREAD, None, f"The .torrent was not read: {why}. Nothing in it was checked.")


def unread_torrent(reasons: Any) -> str | None:
    """Why the item's ``.torrent`` was not read, when it was not.

    Such an item is a person's alone: what the policy would decide it on is
    the name its sender gave the file. The reason stays on the row whatever
    its status and ``error_message`` become.
    """
    return next((r.text for r in legacy_reasons(reasons, None) if r.kind == UNREAD), None)


def unavailable(integration: str, why: str | None = None) -> dict[str, str]:
    """The integration that feeds a signal is off; ``why`` says so in other words when it is not a setting."""
    return {"unavailable": integration, **({"why": why} if why else {})}


def missing(why: str) -> dict[str, str]:
    return {"missing": why}


# --- reading values ----------------------------------------------------------


def fold(text: Any) -> str:
    """A term as ``any_of`` and ``none_of`` compare it: "" when nothing in it can be read."""
    return folding.fold(text, keep="+:.-")


def _words(value: Any, lists: Mapping[str, list[str]]) -> list[str]:
    if isinstance(value, str):
        return list(lists[value])
    return [str(v) for v in value]


@functools.lru_cache(maxsize=512)
def _loose_str(text: str) -> str:
    return " ".join(re.sub(f"([a-z0-9{folding.LATIN}]+|\\d+)", r" \1 ", folding.fold(text)).split())


def _loose(text: Any) -> str:
    """``fold`` with every punctuation mark a space: "sea-monster" reads "sea monster".

    A run of Latin letters and digits is a word of its own, also right beside
    another script: "SF映画" reads "sf 映画".
    """
    return _loose_str(str(text))


@functools.lru_cache(maxsize=256)
def _matches_pattern_cached(words: tuple[str, ...]) -> re.Pattern[str] | None:
    ordered = sorted({_loose(w) for w in words if _loose(w)}, key=len, reverse=True)
    if not ordered:
        return None
    return re.compile(r"(?<!\S)(?:" + "|".join(re.escape(w) for w in ordered) + r")(?!\S)")


def _matches_pattern(words: list[str]) -> re.Pattern[str] | None:
    """Whole-word matcher for ``matches_any``; None when the list holds no word."""
    return _matches_pattern_cached(tuple(words))


def _share(breakdown: Mapping[str, Any] | None, threshold: str, above: bool) -> float | None:
    """Share of the votes at or above (or at or below) a severity; None without votes."""
    if not isinstance(breakdown, Mapping):
        return None
    line = _SEVERITY_RANK[threshold]
    total = inside = 0
    for label, votes in breakdown.items():
        rank = _SEVERITY_RANK.get(str(label).strip().lower())
        if rank is None or not isinstance(votes, int) or isinstance(votes, bool) or votes <= 0:
            continue
        total += votes
        if (rank >= line) if above else (rank <= line):
            inside += votes
    return inside / total if total > 0 else None


def _split_cert(value: str) -> tuple[str, str]:
    country, _, rating = value.partition(":")
    return country.strip().upper(), rating.strip()


Outcome = tuple[bool | None, str]


def _check_voted(rule: Condition, value: Any, min_votes: int) -> Outcome:
    name = rule.check
    if not isinstance(value, Mapping):
        return None, f"{name}: no parents guide"
    votes = value.get("votes") or 0
    if votes < min_votes:
        return None, f"{name}: only {votes} votes, need {min_votes}"
    severity = value.get("severity")
    if severity not in _SEVERITY_RANK:
        return None, f"{name}: no severity recorded"
    threshold = rule.value
    above = rule.operator == "at_least"
    rank, line = _SEVERITY_RANK[severity], _SEVERITY_RANK[threshold]
    if (rank >= line) if above else (rank <= line):
        return True, f"{name}: {severity}"
    if rule.split_vote is not None:
        share = _share(value.get("breakdown"), threshold, above)
        if share is not None and share >= rule.split_vote:
            side = "or worse" if above else "or milder"
            return True, f"{name}: labelled {severity}, but {share:.0%} of the votes are {threshold} {side}"
    return False, ""


def _check_number(rule: Condition, value: Any) -> Outcome:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{rule.check}: no data"
    op, want = rule.operator, rule.value
    if op == "at_least":
        hit = value >= want
    elif op == "at_most":
        hit = value <= want
    else:
        hit = want[0] <= value <= want[1]
    shown = round(value, 2) if isinstance(value, float) else value
    return hit, f"{rule.check}: {shown}"


def _check_bool(rule: Condition, value: Any) -> Outcome:
    if not isinstance(value, bool):
        return None, f"{rule.check}: no data"
    return value is rule.value, f"{rule.check}: {'yes' if value else 'no'}"


def _check_terms(rule: Condition, value: Any, lists: Mapping[str, list[str]]) -> Outcome:
    partial = isinstance(value, Mapping) and "partial" in value
    items = value["partial"] if partial else value
    if not isinstance(items, list):
        return None, f"{rule.check}: no data"
    # A value with nothing to read is no value: it neither hits nor clears.
    items = [i for i in items if folding.fold(i)]
    words = [w for w in _words(rule.value, lists) if folding.fold(w)]
    op = rule.operator
    if not words:
        # An empty named list names nothing, so nothing is in it and nothing
        # is measured against it: the rule never hits. `config check` warns.
        return False, ""
    if op == "matches_any":
        pattern = _matches_pattern(words)
        found = [str(i) for i in items if pattern is not None and pattern.search(_loose(i))]
    else:
        wanted = {fold(w) for w in words}
        found = [str(i) for i in items if fold(i) in wanted]
    if op == "none_of":
        if partial or not items:
            return None, f"{rule.check}: too little data to rule anything out"
        if found:
            return False, ""
        return True, f"{rule.check}: {', '.join(str(i) for i in items)} is none of the listed"
    if found:
        return True, f"{rule.check}: {', '.join(found)}"
    if partial:
        return None, f"{rule.check}: only {len(items)} known, too few to clear it"
    return False, ""


#: What a release nobody rated is listed as. Beside a real rating it says nothing.
_NOT_RATED = frozenset({"NR", "NOT RATED"})
#: What stands where a rating would and, alone, rates nothing.
UNRATED = _NOT_RATED | {"UNRATED", "N/A"}


def _telling(country: str, ratings: list[str]) -> list[str]:
    """What decides whether a title may pass: its strictest rating, first, and each one its scale cannot order.

    "Unrated" beside a PG-13 can be a stronger cut, so it is not dropped.
    """
    ranked = [(rank, r) for r in ratings if (rank := certification_rank(country, r)) is not None]
    if not ranked:
        return ratings
    return [max(ranked)[1]] + [
        r for r in ratings if certification_rank(country, r) is None and r.upper() not in _NOT_RATED
    ]


def _rated(certs: Mapping[str, list[str]]) -> set[str]:
    """The countries with a real rating: ``UNRATED`` alone is none."""
    return {country for country, have in certs.items() if any(r.strip() and r.strip().upper() not in UNRATED for r in have)}


def _deciding(rule: Condition, certs: Mapping[str, list[str]]) -> tuple[str, str]:
    """The country and rating ``at_least`` compares a title with.

    The check's own, else the first of ``fallback`` whose country gave the
    title a rating that can be ordered; its own again when none did.
    """
    thresholds = [_split_cert(v) for v in (rule.value, *(rule.fallback or ()))]
    return next(
        ((country, rating) for country, rating in thresholds
         if any(certification_rank(country, r) is not None for r in certs.get(country, ()))),
        thresholds[0],
    )


def _fallback_countries(rule: Condition) -> str:
    return ", ".join(_split_cert(v)[0] for v in rule.fallback or ())


def _check_certification(
    rule: Condition, value: Any, lists: Mapping[str, list[str]], stops: bool, turned: bool
) -> Outcome:
    if not isinstance(value, Mapping):
        return None, "certification: no data"
    # Country -> its ratings: one as stored, or every one TMDB lists.
    certs = {str(k).upper(): [str(r) for r in (v if isinstance(v, list) else [v])] for k, v in value.items() if v}
    op = rule.operator
    if op == "at_least":
        own = _split_cert(rule.value)[0]
        country, rating = _deciding(rule, certs)
        have = certs.get(country)
        nor = ""
        if country != own:
            nor = f" (at least {country}:{rating} decides, with no {own} rating to compare)"
        elif rule.fallback and not any(certification_rank(own, r) is not None for r in have or ()):
            nor = f", and no rating to compare from {_fallback_countries(rule)}"
        if have is None:
            # No rating in the rule's country says nothing about the title.
            return None, f"certification: none for {country}{nor}"
        line = certification_rank(country, rating)
        telling = _telling(country, have)
        rank = certification_rank(country, telling[0])
        if rank is not None and line is not None and (rank >= line or len(telling) == 1):
            return rank >= line, f"certification: {country}:{telling[0]}{nor}"
        return None, f"certification: {country}:{telling[-1]} cannot be ordered against {rating}{nor}"
    wanted = [_split_cert(v) for v in _words(rule.value, lists)]
    if not wanted:
        return False, ""
    listed = {(c, r.upper()) for c, r in wanted}
    found = [f"{c}:{have}" for c, r in wanted for have in certs.get(c, ()) if have.upper() == r.upper()]
    if (op == "any_of") != stops:
        # A listed rating lets the title through here, so a mild release must
        # not speak for a strict one, nor for one nobody can order.
        clear = {c for c, have in certs.items() if all((c, r.upper()) in listed for r in _telling(c, have))}
        found = [text for text in found if text.partition(":")[0] in clear]
    named = {c for c, _ in wanted}
    if found:
        return (True, f"certification: {', '.join(found)}") if op == "any_of" else (False, "")
    if not named & _rated(certs):
        # Nobody rated it, so it is not clear of the listed ratings either.
        # Only a rule that keeps out whatever is not listed (`none_of`, or `not`
        # around `any_of`) reads "NR" as not listed: that stops the title.
        keeps_out = stops != turned and turned == (op == "any_of")
        if not (keeps_out and named & set(certs)):
            return None, f"certification: none for {', '.join(sorted(named))}"
    if op == "any_of":
        return False, ""
    shown = ", ".join(f"{c}:{have}" for c in sorted(named & set(certs)) for have in certs[c]
                      if (c, have.upper()) not in listed)
    return True, f"certification: {shown} is none of the listed"


def _check_resolution(rule: Condition, value: Any, lists: Mapping[str, list[str]]) -> Outcome:
    if value not in _RESOLUTION_RANK:
        return None, "resolution: no data"
    op = rule.operator
    if op in ("at_least", "at_most"):
        rank, line = _RESOLUTION_RANK[value], _RESOLUTION_RANK[rule.value]
        return (rank >= line if op == "at_least" else rank <= line), f"resolution: {value}"
    listed = {str(v).strip().lower() for v in _words(rule.value, lists)}
    if not listed:
        return False, ""
    inside = value in listed
    return (inside if op == "any_of" else not inside), f"resolution: {value}"


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _check_time(rule: Condition, value: Any) -> Outcome:
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        return None, "time_window: no clock"
    start, end = (_minutes(v) for v in rule.value)
    now = _minutes(value)
    inside = start <= now <= end if start <= end else (now >= start or now <= end)
    return inside, f"time_window: {value}"


def check_rule(
    rule: Condition, value: Any, lists: Mapping[str, list[str]], min_votes: int, stops: bool = True,
    turned: bool = False,
) -> Outcome:
    """Whether one rule hits on one value: True, False, or None for missing data.

    ``stops`` says what a hit does: stop the title (or tell someone), or let
    it through. ``turned`` says that an odd number of ``not`` stands around
    it. Only a certification reads differently for them: a country with
    several ratings, or with none but ``UNRATED``.
    """
    if isinstance(value, Mapping) and "unavailable" in value:
        if value.get("why"):
            return None, f"{rule.check}: {value['why']}"
        return None, f"{rule.check}: integrations.{value['unavailable']} is not enabled"
    if isinstance(value, Mapping) and "missing" in value:
        return None, f"{rule.check}: {value['missing']}"
    if value is None:
        return None, f"{rule.check}: no data"
    signal = SIGNALS[rule.check]
    if signal.voted:
        return _check_voted(rule, value, min_votes)
    kind = signal.kind
    if kind == "number":
        return _check_number(rule, value)
    if kind == "bool":
        return _check_bool(rule, value)
    if kind == "certification":
        return _check_certification(rule, value, lists, stops, turned)
    if kind == "resolution":
        return _check_resolution(rule, value, lists)
    if kind == "time":
        return _check_time(rule, value)
    return _check_terms(rule, value, lists)


def _signal(name: str, signals: Mapping[str, Any]) -> Any:
    """What a check reads: the signal, and for ``certification`` every rating kept beside it."""
    value = signals.get(name)
    every = signals.get(META_CERTIFICATIONS)
    if name != "certification" or not isinstance(value, Mapping) or not isinstance(every, Mapping):
        return value
    return value if "missing" in value or "unavailable" in value else {**value, **every}


def _silence(cond: Condition, value: Any, lists: Mapping[str, list[str]]) -> str | None:
    """Why a check that did not hit has nothing to clear a title with, or None when it has.

    A decision lets an empty list pass ``any_of``: nothing listed was found in
    it. That is TMDB's silence about the title, not an answer.
    """
    if cond.check == "certification" and isinstance(value, Mapping):
        if cond.operator == "at_least":
            return None  # it already reads a country without a rating as missing
        named = {country for country, _ in map(_split_cert, _words(cond.value, lists))}
        rated = _rated({
            str(country).upper(): [str(r) for r in (ratings if isinstance(ratings, list) else [ratings]) if r]
            for country, ratings in value.items()
        })
        return f"certification: none for {', '.join(sorted(named))}" if named and not named & rated else None
    if isinstance(value, list) and not any(folding.fold(v) for v in value):
        return f"{cond.check}: TMDB lists none"
    return None


def _condition(
    cond: Condition, signals: Mapping[str, Any], lists: Mapping[str, list[str]], min_votes_default: int,
    stops: bool = True, silence_clears: bool = True, turned: bool = False,
) -> tuple[bool | None, str, Condition | None]:
    """``check_condition``, plus the leaf whose missing data a missing outcome names.

    With ``silence_clears`` off, a check that found nothing in nothing
    (``_silence``) is missing data, not False.
    """
    if not cond.is_group:
        min_votes = cond.min_votes if cond.min_votes is not None else min_votes_default
        value = _signal(cond.check, signals)
        hit, text = check_rule(cond, value, lists, min_votes, stops, turned)
        if hit is False and not silence_clears and (silence := _silence(cond, value, lists)):
            hit, text = None, silence
        return hit, text, cond if hit is None else None
    # Every child is checked, none skipped: False settles `all` and True
    # settles `any` whatever a missing child would say, and the text needs
    # every child that hit.
    # `not` turns a hit into its opposite, so what it holds is read for the opposite effect.
    flips = cond.not_ is not None
    outcomes = [
        _condition(child, signals, lists, min_votes_default, stops != flips, silence_clears, turned != flips)
        for child in cond.children
    ]
    first_missing = next(((text, leaf) for hit, text, leaf in outcomes if hit is None), None)
    if cond.not_ is not None:
        hit, text, leaf = outcomes[0]
        if hit is None:
            return None, text, leaf
        if hit:
            return False, "", None
        child = cond.not_
        return True, text or f"not {child.check if not child.is_group else _group_word(child)}", None
    hits = [hit for hit, _, _ in outcomes]
    if cond.all_ is not None:
        if False in hits:
            return False, "", None
        if first_missing is None:
            return True, "; ".join(text for _, text, _ in outcomes if text), None
    else:
        if True in hits:
            return True, "; ".join(text for hit, text, _ in outcomes if hit and text), None
        if first_missing is None:
            return False, "", None
    return None, *first_missing


def _votes_from(released_on: Any) -> datetime | None:
    """Midnight UTC of the day after ``YYYY-MM-DD``: when IMDb votes start to count."""
    if not isinstance(released_on, str):
        return None
    try:
        day = datetime.strptime(released_on[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return day + timedelta(days=1)


def _waits_on_votes(rule: Rule, leaf: Condition | None, raw: Mapping[str, Any], masked: bool) -> bool:
    """True when this rule waits only for IMDb votes: its guide is in, short of
    votes or a severity, or held back until the first full day out.

    A guide that could not be fetched is not a vote shortfall, and a combined
    rule may also wait on a check that is not a vote, so neither counts.
    """
    if rule.is_group or leaf is None or leaf.is_group or not SIGNALS[leaf.check].voted:
        return False
    value = raw.get(leaf.check)
    if not isinstance(value, Mapping) or "missing" in value or "unavailable" in value:
        return False
    return masked or "votes" in value


def _without_votes(signals: Mapping[str, Any], why: str) -> dict[str, Any]:
    """The snapshot with every voted signal that is in turned into missing data."""
    out = dict(signals)
    for name, value in signals.items():
        spec = SIGNALS.get(name)
        if spec is None or not spec.voted:
            continue
        if isinstance(value, Mapping) and ("missing" in value or "unavailable" in value):
            continue
        out[name] = {"missing": why}
    return out


def _votes_that_count(
    signals: Mapping[str, Any], now: datetime | None
) -> tuple[Mapping[str, Any], datetime | None, bool]:
    """The snapshot as of ``now``, when votes start to count, and whether some were left out for it."""
    votes_from = _votes_from(signals.get(META_RELEASED_ON))
    if votes_from is None or now is None or _as_utc(now) >= votes_from:
        return signals, votes_from, False
    # Votes cast before anyone could watch it say nothing about the title.
    why = f"votes count from {votes_from.date().isoformat()}, its first full day out"
    return _without_votes(signals, why), votes_from, True


def _group_word(cond: Condition) -> str:
    return "all" if cond.all_ is not None else "any" if cond.any_ is not None else "not"


def check_condition(
    cond: Condition, signals: Mapping[str, Any], lists: Mapping[str, list[str]], min_votes_default: int
) -> Outcome:
    """Whether a rule's condition holds on a snapshot: True, False, or None for missing data.

    A leaf is ``check_rule`` on its own signal, with its own ``min_votes`` or
    the default. ``all`` is True when every condition is, False when any is;
    ``any`` is True when any condition is, False when every one is; ``not``
    swaps True and False. Anything else is missing, and says why with the
    first condition that is.
    """
    hit, text, _ = _condition(cond, signals, lists, min_votes_default)
    return hit, text


# --- the decision ------------------------------------------------------------


def _media_type(item: Any) -> str:
    media_type = getattr(item, "media_type", None)
    return str(getattr(media_type, "value", media_type) or "unknown")


def applying_scope(policy: Policy, signals: Mapping[str, Any]) -> Scope | None:
    """The first scope whose ``when`` is true for these signals; None means the base policy.

    A ``when`` that cannot be settled (its signal is missing) does not pick
    its scope: only a true one does.
    """
    for scope in policy.scopes:
        if check_condition(scope.when, signals, policy.lists, 0)[0] is True:
            return scope
    return None


def type_policy(policy: Policy, media_type: str, scope: Scope | None = None) -> TypePolicy:
    if media_type not in MEDIA_TYPES:
        return TypePolicy(mode="never")
    return policy.type_policy(media_type, scope)


def no_rules_text(media_type: str) -> str:
    return f"no rule applies to {media_type}, so nothing was checked"


def applicable_rules(policy: Policy, media_type: str, scope: Scope | None = None) -> list[Rule]:
    """The rules that read a signal of this type: a scope's own first, then the base rules it does not skip."""
    rules = policy.rules
    if scope is not None:
        rules = [*scope.rules, *(rule for rule in policy.rules if rule.id not in scope.skip)]
    return [rule for rule in rules if media_type in rule.media_types]


def needed_signals(policy: Policy, media_type: str, signals: Mapping[str, Any] | None = None) -> set[str]:
    """The signals a decision about this type reads; nothing else is fetched.

    With ``signals`` (at least the scope signals), what the applying scope
    reads. Without, everything the base policy or any scope would read: a
    caller that cannot tell the scope fetches enough for any of them.
    """
    scopes = [applying_scope(policy, signals)] if signals is not None else [None, *policy.scopes]
    return {
        leaf.check
        for scope in scopes if type_policy(policy, media_type, scope).mode == "rules"
        for rule in applicable_rules(policy, media_type, scope) for leaf in rule.leaves()
    }


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


@dataclass(frozen=True)
class _RuleStep:
    rule: Rule
    hit: bool | None
    text: str
    short: Condition | None
    #: True when the rule did not hit, yet had nothing to read (``_silence``).
    silent: bool = False
    #: True when an earlier ``approve`` rule already ended the walk.
    not_reached: bool = False
    #: True when this hit is one ``evaluate`` records in ``decision.hits``.
    decided: bool = False


def _as_read(rule: Rule, signals: Mapping[str, Any]) -> Mapping[str, Any]:
    """The snapshot as ``rule`` reads it: with ``empty_is_missing``, a record's empty list is missing data."""
    if not rule.empty_is_missing:
        return signals
    empty = [
        name for name in RECORD_LISTS
        if isinstance(value := signals.get(name), list) and not any(folding.fold(v) for v in value)
    ]
    return {**signals, **dict.fromkeys(empty, missing("TMDB lists none"))}


def _walk_rules(
    rules: Sequence[Rule],
    signals: Mapping[str, Any],
    lists: Mapping[str, list[str]],
    min_votes_default: int,
    *,
    stop_on_approve: bool = False,
    include_not_reached: bool = False,
    check_silence: bool = False,
) -> list[_RuleStep]:
    """Walk ``rules`` once using ``_condition`` (the core of ``check_condition``).

    Shared by ``evaluate``, ``check_title`` and ``explain`` so no second
    evaluator can disagree with the first.
    """
    steps: list[_RuleStep] = []
    blocked_or_gap = False
    stopped = False
    for rule in rules:
        if stopped:
            if not include_not_reached:
                break
            steps.append(_RuleStep(rule, False, "", None, not_reached=True))
            continue
        stops = rule.on_hit != APPROVE
        read = _as_read(rule, signals)
        hit, text, short = _condition(rule, read, lists, min_votes_default, stops)
        silent = False
        if hit is False and check_silence:
            if not rule.is_group:
                silence = _silence(rule, _signal(rule.check, read), lists)
                if silence is not None:
                    silent, text, short = True, silence, rule
            else:
                strict_hit, strict_text, strict_short = _condition(
                    rule, read, lists, min_votes_default, stops, silence_clears=False,
                )
                if strict_hit is None:
                    silent, text, short = True, strict_text, strict_short
        decided = False
        if hit is None:
            blocked_or_gap = True
        elif hit:
            if rule.on_hit in (REVIEW, REJECT):
                blocked_or_gap = True
                decided = True
            elif rule.on_hit == APPROVE and not blocked_or_gap:
                decided = True
                if stop_on_approve:
                    stopped = True
        steps.append(_RuleStep(rule, hit, text, short, silent=silent, decided=decided))
    return steps


def _prepare(
    item: Any, signals: Mapping[str, Any], policy: Policy
) -> tuple[Scope | None, TypePolicy, list[Rule], bool, tuple[str, tuple[Reason, ...], bool] | None]:
    """Shared pre-rule checks for ``evaluate`` and ``explain``.

    Returns ``(scope, type_policy, rules, reads_title, early)``. When ``early``
    is set, it holds ``(outcome, reasons, rules_not_reached)`` and no rule ran.
    """
    media_type = _media_type(item)
    scope = applying_scope(policy, signals)
    tp = type_policy(policy, media_type, scope)

    duplicate = signals.get(META_DUPLICATE)
    copy = (Reason(DUPLICATE, None, str(duplicate)),) if duplicate else ()
    identity = signals.get(META_IDENTITY)
    doubted = isinstance(identity, Mapping) and not identity.get("ok")
    another = (
        Reason(IDENTITY, None, IDENTITY_UNCONFIRMED), Reason(IDENTITY, None, str(identity.get("text") or "")),
    ) if doubted else ()
    if doubted and signals.get(META_MATCH_SET):
        return scope, tp, [], False, (REVIEW, (*another, *copy), True)
    if copy:
        return scope, tp, [], False, (REVIEW, copy, True)
    if tp.mode == "always":
        return scope, tp, [], False, (APPROVE, (Reason(TYPE, None, f"{media_type} is always approved"),), False)
    if tp.mode == "never":
        return scope, tp, [], False, (REVIEW, (Reason(TYPE, None, f"{media_type} is always reviewed by hand"),), False)

    rules = applicable_rules(policy, media_type, scope)
    if not rules:
        # Mode `rules` with nothing to check: approving would approve unseen.
        return scope, tp, [], False, (REVIEW, (Reason(TYPE, None, no_rules_text(media_type)),), False)

    if signals.get(META_NO_TITLE):
        return scope, tp, rules, False, (REVIEW, (Reason(IDENTITY, None, NO_TITLE),), True)

    reads_title = any(
        SIGNALS[leaf.check].group in ("title", "parents_guide") or leaf.check in _TMDB_RECORD_SIGNALS
        for rule in rules for leaf in rule.leaves()
    )
    if reads_title and doubted:
        return scope, tp, rules, reads_title, (REVIEW, another, True)
    return scope, tp, rules, reads_title, None


def evaluate(
    item: Any,
    signals: Mapping[str, Any],
    policy: Policy,
    *,
    now: datetime | None = None,
    default_min_votes: int = 20,
) -> Decision:
    """Decide one item from its signals. See the module docstring for the order."""
    version = policy_version(policy)
    scope, tp, rules, reads_title, early = _prepare(item, signals, policy)
    # Last, so what leads a decision is what it leads with without scopes.
    under = (Reason(SCOPE, scope.id, f"{SCOPE_LEAD}{scope.id}"),) if scope is not None else ()

    created = getattr(item, "created_at", None)
    waited_out = (
        isinstance(created, datetime) and now is not None
        and _as_utc(now) - _as_utc(created) >= timedelta(hours=tp.max_wait_hours)
    )

    def done(outcome: str, *reasons: Reason) -> Decision:
        if doubt := signals.get(META_FILM_OR_SERIES):
            # Not even which rules apply is known, so none of them settles it.
            if outcome in (APPROVE, REJECT):
                outcome = REVIEW if waited_out or tp.when_data_missing == "review" else WAIT
            reasons = (Reason(IDENTITY, None, str(doubt)), *reasons)
        if (too_much := signals.get(META_EPISODE)) and outcome in (APPROVE, REVIEW):
            why = Reason(EPISODE, None, str(too_much))
            # An approval is held for it. Whatever else a review is for comes first.
            reasons = (why, *reasons) if outcome == APPROVE else (*reasons, why)
            outcome = REVIEW
        return Decision(outcome, (*reasons, *under), version)

    if early is not None:
        outcome, reasons, _ = early
        return done(outcome, *reasons)

    identity = signals.get(META_IDENTITY)
    min_votes_default = policy.min_votes if policy.min_votes is not None else default_min_votes
    raw_signals = signals
    signals, votes_from, masked = _votes_that_count(signals, now)
    # True while every gap is a voted signal: then the wait runs from the day
    # votes start to count, not from the item's arrival.
    voted_only = True
    blocks: list[tuple[str, Reason]] = []
    gaps: list[Reason] = []
    # What each gap asks for: the rule's when_missing, else the type's.
    held: list[str] = []
    notes: list[Reason] = []
    approved_by: Reason | None = None
    for step in _walk_rules(rules, signals, policy.lists, min_votes_default, stop_on_approve=True):
        rule, hit, text, short = step.rule, step.hit, step.text, step.short
        if hit is None:
            value = signals.get(short.check) if short is not None else None
            off = isinstance(value, Mapping) and "unavailable" in value
            mode = rule.when_missing or tp.when_data_missing
            gaps.append(Reason(UNAVAILABLE if off else MISSING, rule.id, text))
            held.append(mode)
            if mode == "wait" and not _waits_on_votes(rule, short, raw_signals, masked):
                voted_only = False
            continue
        if not hit:
            continue
        reason = Reason(RULE, rule.id, text)
        if rule.on_hit == "notify":
            notes.append(Reason(NOTIFY, rule.id, text))
        elif rule.on_hit == "approve":
            if step.decided:
                approved_by = reason
        else:
            blocks.append((rule.on_hit, reason))

    if any(on_hit == "reject" for on_hit, _ in blocks):
        ordered = [r for o, r in blocks if o == "reject"] + [r for o, r in blocks if o != "reject"]
        return done(REJECT, *ordered, *notes)
    if blocks:
        return done(REVIEW, *(r for _, r in blocks), *notes)
    if approved_by is not None:
        return done(APPROVE, approved_by, *notes)
    if gaps:
        if signals.get(META_UNREAD):
            # Not data that is late or was never there: the file was in hand
            # and refused, so no `when_missing` speaks for it.
            return done(REVIEW, unread_reason(str(signals[META_UNREAD])), *gaps, *notes)
        # A review now beats a wait, which ends in review at the latest.
        if "review" in held:
            # The gaps that asked for a person lead, so the card names them.
            asked = [g for g, mode in zip(gaps, held) if mode == "review"]
            rest = [g for g, mode in zip(gaps, held) if mode != "review"]
            return done(REVIEW, *asked, *rest, *notes)
        if "wait" not in held:
            return done(APPROVE, *gaps, *notes)
        if voted_only and votes_from is not None and now is not None:
            if _as_utc(now) - votes_from >= timedelta(hours=tp.max_wait_hours):
                return done(
                    REVIEW,
                    Reason(EXPIRED, None, f"too few votes {tp.max_wait_hours} hours into its first full day out"),
                    *gaps, *notes,
                )
        elif waited_out:
            return done(
                REVIEW,
                Reason(EXPIRED, None, f"no data after {tp.max_wait_hours} hours"),
                *gaps, *notes,
            )
        return done(WAIT, *gaps, *notes)

    cleared: list[Reason] = []
    if reads_title and isinstance(identity, Mapping) and identity.get("text"):
        cleared.append(Reason(CLEAR, None, str(identity["text"])))
    cleared.append(Reason(CLEAR, None, f"no rule hit ({len(rules)} checked)"))
    return done(APPROVE, *cleared, *notes)


# --- explaining every rule that applied --------------------------------------

_ON_HIT_VERB = {
    REJECT: "refuse",
    REVIEW: "ask you",
    APPROVE: "approve",
    NOTIFY: "note",
}
_HIT_TONE = {
    REJECT: "flag",
    REVIEW: "warn",
    APPROVE: "ok",
    NOTIFY: "muted",
}
_LIST_LIMIT = 4


@dataclass(frozen=True)
class RuleExplanation:
    """One line per applicable rule, worked out from the item's stored signals."""

    rule_id: str
    rule_name: str | None
    on_hit: str
    outcome: str
    expects: str
    found: str
    verdict: str
    tone: str
    #: True when this hit is one ``evaluate`` records in ``decision.hits``.
    decided: bool = False

    @property
    def title(self) -> str:
        return self.rule_name or self.rule_id


@dataclass(frozen=True)
class Explanation:
    """What every rule that applied to an item checked and found."""

    scope: Scope | None
    rules: tuple[RuleExplanation, ...] = field(default_factory=tuple)
    policy_version: str = ""
    #: True when the decision stopped before any rule ran (duplicate, no title, doubtful match).
    rules_not_reached: bool = False


def _short_list(values: Sequence[Any], limit: int = _LIST_LIMIT) -> str:
    items = [str(v) for v in values]
    if len(items) <= limit:
        return ", ".join(items)
    return f"{', '.join(items[:limit])} (+{len(items) - limit} more)"


def _describe_list(value: Any, lists: Mapping[str, list[str]]) -> str:
    if isinstance(value, str):
        words = lists.get(value, [])
        if not words:
            return f'list "{value}" (empty)'
        return f'list "{value}" ({_short_list(words)})'
    return _short_list(value)


def _describe_leaf(cond: Condition, lists: Mapping[str, list[str]], *, include_label: bool = True) -> str:
    sig = SIGNALS[cond.check]
    label = signal_label(cond.check)
    op, val = cond.operator, cond.value
    if sig.voted:
        if op == "at_least":
            threshold = val if val == "severe" else f"{val} or above"
        else:
            threshold = val if val == "none" else f"{val} or below"
        split = (
            f", or when {cond.split_vote:.0%} of IMDb votes say {threshold}"
            if cond.split_vote is not None else ""
        )
        if not include_label:
            return f"at {threshold}{split}"
        return f"when {label} is {threshold}{split}"
    if sig.kind == "certification":
        if op == "at_least":
            other = (
                f" (with no {_split_cert(val)[0]} rating to compare: {', then '.join(cond.fallback)})" if cond.fallback else ""
            )
            return f"at {val} or above{other}" if not include_label else f"when {label} is {val} or above{other}"
        if op == "any_of":
            return f"at any of {_describe_list(val, lists)}" if not include_label else f"when {label} is any of {_describe_list(val, lists)}"
        return f"when {label} is none of {_describe_list(val, lists)}"
    if sig.kind == "resolution":
        if op == "at_least":
            return f"at {val} or above" if not include_label else f"when {label} is {val} or above"
        if op == "at_most":
            return f"at {val} or below" if not include_label else f"when {label} is {val} or below"
        if op == "any_of":
            return f"at any of {_describe_list(val, lists)}" if not include_label else f"when {label} is any of {_describe_list(val, lists)}"
        return f"when {label} is none of {_describe_list(val, lists)}"
    if sig.kind == "number":
        if op == "at_least":
            return f"when {label} is at least {val}"
        if op == "at_most":
            return f"when {label} is at most {val}"
        return f"when {label} is between {val[0]} and {val[1]}"
    if sig.kind == "bool":
        return f"when {label} is {'yes' if val else 'no'}"
    if sig.kind == "time":
        return f"when the time is between {val[0]} and {val[1]}"
    # terms
    if op == "any_of":
        return f"when {label} is any of {_describe_list(val, lists)}"
    if op == "none_of":
        return f"when {label} is none of {_describe_list(val, lists)}"
    return f"when {label} matches {_describe_list(val, lists)}"


def _describe_condition(cond: Condition, lists: Mapping[str, list[str]]) -> str:
    if not cond.is_group:
        phrase = _describe_leaf(cond, lists, include_label=True)
        return phrase[5:] if phrase.startswith("when ") else phrase
    if cond.not_ is not None:
        return f"not ({_describe_condition(cond.not_, lists)})"
    if cond.all_ is not None:
        return "all of (" + "; ".join(_describe_condition(c, lists) for c in cond.all_) + ")"
    return "any of (" + "; ".join(_describe_condition(c, lists) for c in cond.any_) + ")"


def _describe_expects(rule: Rule, lists: Mapping[str, list[str]]) -> str:
    verb = _ON_HIT_VERB.get(rule.on_hit, rule.on_hit)
    empty = " (an empty list on TMDB is missing data)" if rule.empty_is_missing else ""
    if rule.is_group:
        return f"{verb} when {_describe_condition(rule, lists)}{empty}"
    sig = SIGNALS[rule.check]
    short_label = False
    if sig.kind in ("certification", "resolution"):
        short_label = True
    elif sig.voted and rule.name:
        category = rule.check.split(".", 1)[-1].replace("_", " ")
        short_label = category in rule.name.lower()
    return f"{verb} {_describe_leaf(rule, lists, include_label=not short_label)}{empty}"


def _leaf_list_is_empty(cond: Condition, lists: Mapping[str, list[str]]) -> bool:
    if cond.operator not in ("any_of", "none_of", "matches_any"):
        return False
    raw = _words(cond.value, lists)
    if SIGNALS[cond.check].kind == "terms":
        return not any(folding.fold(w) for w in raw)
    return not raw


def _is_silent_clear(
    cond: Condition,
    signals: Mapping[str, Any],
    lists: Mapping[str, list[str]],
    min_votes_default: int,
    stops: bool,
) -> bool:
    """True when a ``False`` condition cleared only because a list had nothing readable.

    Used by ``explain`` only so ``_silence`` and ``check_title`` stay unchanged.
    """
    if not cond.is_group:
        return _leaf_list_is_empty(cond, lists) or _silence(cond, _signal(cond.check, signals), lists) is not None
    if cond.not_ is not None:
        return all(_leaf_list_is_empty(leaf, lists) for leaf in cond.leaves())
    if cond.all_ is not None:
        # `all` is genuinely clear only if at least one child genuinely evaluated False.
        for child in cond.all_:
            hit, _, _ = _condition(child, signals, lists, min_votes_default, stops)
            if hit is False and not _is_silent_clear(child, signals, lists, min_votes_default, stops):
                return False
        return True
    # `any`: every child was False; silent if any child was silent/empty-list.
    return any(
        _is_silent_clear(child, signals, lists, min_votes_default, stops)
        for child in cond.any_
    )


def _describe_found_leaf(
    cond: Condition,
    signals: Mapping[str, Any],
    lists: Mapping[str, list[str]],
    min_votes_default: int,
    *,
    hit: bool | None = None,
) -> str:
    value = _signal(cond.check, signals)
    if isinstance(value, Mapping) and "unavailable" in value:
        return str(value["why"]) if value.get("why") else f"{integration_label(str(value['unavailable']))} is switched off"
    if isinstance(value, Mapping) and "missing" in value:
        return str(value["missing"])
    if value is None:
        return "No data"
    sig = SIGNALS[cond.check]
    if sig.voted:
        if not isinstance(value, Mapping):
            return "No parents guide"
        votes = value.get("votes") or 0
        min_votes = cond.min_votes if cond.min_votes is not None else min_votes_default
        severity = value.get("severity")
        if votes < min_votes:
            unit = "vote" if votes == 1 else "votes"
            return f"Only {votes} {unit}, need {min_votes}"
        if severity not in _SEVERITY_RANK:
            return f"No severity recorded ({votes} votes)"
        unit = "vote" if votes == 1 else "votes"
        parts = [f"Found {severity}", f"{votes} {unit}"]
        if cond.split_vote is not None:
            above = cond.operator == "at_least"
            share = _share(value.get("breakdown"), cond.value, above)
            if share is not None:
                if above:
                    tag = cond.value if cond.value == "severe" else f"{cond.value}+"
                else:
                    tag = cond.value if cond.value == "none" else f"{cond.value} or below"
                parts.append(f"{share:.0%} {tag}")
        return ", ".join(parts)
    if sig.kind == "certification":
        if not isinstance(value, Mapping):
            return "No certification data"
        certs = {
            str(k).upper(): [str(r) for r in (v if isinstance(v, list) else [v])]
            for k, v in value.items() if v
        }
        if cond.operator == "at_least":
            own = _split_cert(cond.value)[0]
            country, rating = _deciding(cond, certs)
            have = certs.get(country)
            nor = f", with no {own} rating to compare" if country != own else ""
            if have is None:
                return f"No {country} rating" + (f", nor one from {_fallback_countries(cond)}" if cond.fallback else "")
            telling = _telling(country, have)
            line = certification_rank(country, rating)
            rank = certification_rank(country, telling[0])
            if rank is not None and line is not None and (rank >= line or len(telling) == 1):
                return f"Found {country}:{telling[0]}{nor}"
            return f"Found {country}:{telling[-1]} (cannot be ordered against {rating}){nor}"
        wanted = [_split_cert(v) for v in _words(cond.value, lists)]
        if not wanted:
            return "The list in this rule is empty"
        named = sorted({c for c, _ in wanted})
        listed = {(c, r.upper()) for c, r in wanted}
        matched = [f"{c}:{have}" for c, r in wanted for have in certs.get(c, ()) if have.upper() == r.upper()]
        if cond.operator == "any_of":
            if matched:
                return f"Found {_short_list(matched)}"
            present = [
                f"{c}:{r}" for c in named for r in certs.get(c, ())
                if r and r.upper() not in UNRATED
            ]
            if not present:
                countries = " or ".join(named) if len(named) <= 2 else _short_list(named)
                return f"No {countries} rating"
            return f"Found {_short_list(present)}"
        # none_of: show ratings that are NOT in listed first (including NR/Unrated).
        unlisted = [
            f"{c}:{r}" for c in named for r in certs.get(c, ())
            if r and (c, r.upper()) not in listed
        ]
        if unlisted:
            return f"Found {_short_list(unlisted)}"
        if matched:
            return f"Found {_short_list(matched)}"
        countries = " or ".join(named) if len(named) <= 2 else _short_list(named)
        return f"No {countries} rating"
    if sig.kind == "resolution":
        if cond.operator in ("any_of", "none_of") and not _words(cond.value, lists):
            return "The list in this rule is empty"
        if value not in _RESOLUTION_RANK:
            return "No resolution data"
        return f"Found {value}"
    if sig.kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "No data"
        shown = round(value, 2) if isinstance(value, float) else value
        return f"Found {shown}"
    if sig.kind == "bool":
        if not isinstance(value, bool):
            return "No data"
        return f"Found {'yes' if value else 'no'}"
    if sig.kind == "time":
        if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
            return "No clock"
        return f"Found {value}"
    # terms
    partial = isinstance(value, Mapping) and "partial" in value
    raw_items = value["partial"] if partial else value
    if not isinstance(raw_items, list):
        return "No data"
    items = [str(i) for i in raw_items if folding.fold(i)]
    words = [w for w in _words(cond.value, lists) if folding.fold(w)]
    if not words:
        return "The list in this rule is empty"
    matched: list[str] = []
    if hit is not False or cond.operator == "none_of":
        if cond.operator == "matches_any":
            pattern = _matches_pattern(words)
            matched = [i for i in items if pattern is not None and pattern.search(_loose(i))]
        else:
            wanted_set = {fold(w) for w in words}
            matched = [i for i in items if fold(i) in wanted_set]
    if matched:
        return f"Found {_short_list(matched)}"
    if partial:
        return f"Only {len(items)} known ({_short_list(items)}), too few to clear" if items else "Partial list is empty, too few to clear"
    if not items:
        return "Nothing listed"
    return f"Found {_short_list(items)}"


def _leaves_that_hit_when(cond: Condition, hits: bool = True) -> list[tuple[Condition, bool]]:
    """Every leaf, with the result of its own that makes ``cond`` hit: a ``not`` turns it round."""
    if not cond.is_group:
        return [(cond, hits)]
    return [found for child in cond.children
            for found in _leaves_that_hit_when(child, hits if cond.not_ is None else not hits)]


def _describe_found(
    cond: Condition,
    signals: Mapping[str, Any],
    lists: Mapping[str, list[str]],
    min_votes_default: int,
    *,
    hit: bool | None = None,
    stops: bool = True,
) -> str:
    if not cond.is_group:
        return _describe_found_leaf(cond, signals, lists, min_votes_default, hit=hit)
    leaves = _leaves_that_hit_when(cond)
    if len(leaves) == 1:
        return _describe_found_leaf(leaves[0][0], signals, lists, min_votes_default, hit=None if cond.is_group else hit)
    # What made the rule hit comes first, so it is never hidden behind (+N more).
    ranked: list[tuple[int, Condition, bool | None]] = []
    for leaf, wanted in leaves:
        leaf_hit, _, _ = _condition(
            leaf, signals, lists, min_votes_default, stops if wanted else not stops, turned=not wanted,
        )
        priority = 1 if leaf_hit is None else 0 if leaf_hit is wanted else 2
        ranked.append((priority, leaf, leaf_hit))
    ranked.sort(key=lambda entry: entry[0])
    parts = [
        f"{signal_label(leaf.check)}: {_describe_found_leaf(leaf, signals, lists, min_votes_default, hit=leaf_hit)}"
        for _, leaf, leaf_hit in ranked[:_LIST_LIMIT]
    ]
    if len(ranked) > _LIST_LIMIT:
        parts.append(f"+{len(ranked) - _LIST_LIMIT} more")
    return "; ".join(parts)


def explain(
    item: Any,
    signals: Mapping[str, Any],
    policy: Policy,
    *,
    now: datetime | None = None,
    default_min_votes: int = 20,
    version: str | None = None,
) -> Explanation:
    """Explain every rule that applied to ``item``, using the same walk as ``evaluate``."""
    ver = version if version is not None else policy_version(policy)
    scope, _tp, rules, _reads_title, early = _prepare(item, signals, policy)
    if early is not None:
        _, _, not_reached = early
        return Explanation(scope, (), ver, rules_not_reached=not_reached)

    min_votes_default = policy.min_votes if policy.min_votes is not None else default_min_votes
    effective_signals, _, _ = _votes_that_count(signals, now)
    steps = _walk_rules(
        rules, effective_signals, policy.lists, min_votes_default,
        stop_on_approve=True, include_not_reached=True, check_silence=True,
    )

    explained: list[RuleExplanation] = []
    for step in steps:
        rule = step.rule
        expects = _describe_expects(rule, policy.lists).rstrip(".")
        if step.not_reached:
            explained.append(RuleExplanation(
                rule_id=rule.id,
                rule_name=rule.name,
                on_hit=rule.on_hit,
                outcome=NOT_REACHED,
                expects=expects,
                found="",
                verdict="Not reached",
                tone="muted",
                decided=False,
            ))
            continue
        stops = rule.on_hit != APPROVE
        read = _as_read(rule, effective_signals)
        found = _describe_found(
            rule, read, policy.lists, min_votes_default, hit=step.hit, stops=stops,
        ).rstrip(".")
        found = found[:1].upper() + found[1:]
        if step.hit is True:
            outcome, verdict, tone = HIT, "Hit", _HIT_TONE.get(rule.on_hit, "warn")
        elif step.hit is None:
            value = effective_signals.get(step.short.check) if step.short is not None else None
            off = isinstance(value, Mapping) and "unavailable" in value
            outcome = MISSING
            verdict = "Not read" if off else "Missing data"
            tone = "muted"
        elif step.silent or _is_silent_clear(rule, read, policy.lists, min_votes_default, stops):
            outcome = SILENT
            verdict = "Did not apply, nothing to read" if rule.on_hit == APPROVE else "Clear, but nothing to read"
            tone = "muted"
        elif rule.on_hit == APPROVE:
            outcome, verdict, tone = CLEAR, "Did not apply", "muted"
        else:
            outcome, verdict, tone = CLEAR, "Clear", "ok"
        explained.append(RuleExplanation(
            rule_id=rule.id,
            rule_name=rule.name,
            on_hit=rule.on_hit,
            outcome=outcome,
            expects=expects,
            found=found,
            verdict=verdict,
            tone=tone,
            decided=step.decided,
        ))
    return Explanation(scope, tuple(explained), ver)


# --- a title already in the library -------------------------------------------

# What the rules say about a title that is already there. ``CLEAR`` is the fifth.
REFUSED = "refused"
ASKED = "asked"
UNCHECKED = "unchecked"
CLEAR_WITHOUT_GUIDE = "clear_without_guide"
#: Why a parents-guide signal is missing when the guide is there to ask and nobody did.
GUIDE_NOT_ASKED = "parents guide not asked"


def title_rules(policy: Policy, media_type: str, scope: Scope | None = None) -> tuple[list[Rule], list[Rule]]:
    """The rules of this type that ``check_title`` checks, and the ones it does not.

    It checks a ``review`` or ``reject`` rule whose every condition reads the
    title or its parents guide. A title on the shelf has no post, no release
    and no sender, and it is always in the library.
    """
    checked: list[Rule] = []
    others: list[Rule] = []
    for rule in applicable_rules(policy, media_type, scope):
        about_title = all(SIGNALS[leaf.check].group in ("title", "parents_guide") for leaf in rule.leaves())
        (checked if about_title and rule.on_hit in (REVIEW, REJECT) else others).append(rule)
    return checked, others


def _open_leaves(
    cond: Condition, signals: Mapping[str, Any], lists: Mapping[str, list[str]], min_votes: int, stops: bool = True,
    turned: bool = False,
) -> list[Condition]:
    """Every leaf whose missing data leaves this condition open; a leaf in a settled part is none of them."""
    if not cond.is_group:
        return [cond]
    flips = cond.not_ is not None
    return [
        leaf for child in cond.children
        if _condition(child, signals, lists, min_votes, stops != flips, False, turned != flips)[0] is None
        for leaf in _open_leaves(child, signals, lists, min_votes, stops != flips, turned != flips)
    ]


def check_title(
    media_type: str,
    signals: Mapping[str, Any],
    policy: Policy,
    scope: Scope | None = None,
    *,
    now: datetime | None = None,
    default_min_votes: int = 20,
) -> tuple[str, tuple[Reason, ...]]:
    """What the rules about the title itself say of one already in the library.

    ``REFUSED``, ``ASKED``, ``UNCHECKED``, ``CLEAR_WITHOUT_GUIDE`` or
    ``CLEAR``, with the reasons. The hits are the ones ``evaluate`` finds,
    but for one that only an empty list makes: that is missing data here.
    Missing data is read more strictly: here nothing waits and no
    ``when_missing`` lets a title through, so ``CLEAR`` means every one of
    these rules had its data and none hit. ``CLEAR_WITHOUT_GUIDE`` is that,
    but for the parents guide nobody asked for (``GUIDE_NOT_ASKED``).
    """
    mode = type_policy(policy, media_type, scope).mode
    if mode == "never":
        return ASKED, (Reason(TYPE, None, f"{media_type} is always reviewed by hand"),)
    if mode == "always":
        return UNCHECKED, (Reason(TYPE, None, f"{media_type} is always approved, so no rule was checked"),)
    rules, others = title_rules(policy, media_type, scope)
    if not rules:
        if not others:
            return ASKED, (Reason(TYPE, None, no_rules_text(media_type)),)
        return UNCHECKED, (Reason(TYPE, None, f"no rule for {media_type} can be checked here"),)

    min_votes = policy.min_votes if policy.min_votes is not None else default_min_votes
    signals, _, _ = _votes_that_count(signals, now)
    found: dict[str, list[Reason]] = {REJECT: [], REVIEW: []}
    gaps: list[Reason] = []
    only_the_guide = True
    for step in _walk_rules(rules, signals, policy.lists, min_votes, check_silence=True):
        hit, text = step.hit, step.text
        read = _as_read(step.rule, signals)
        if hit and step.rule.is_group:
            # `not` turns "nothing was found" into a hit, also when there was nothing to find it in.
            strict, said, _ = _condition(
                step.rule, read, policy.lists, min_votes, step.rule.on_hit != APPROVE, silence_clears=False)
            if strict is None:
                hit, text = None, said
        if hit:
            found[step.rule.on_hit].append(Reason(RULE, step.rule.id, text))
            continue
        if hit is None or step.silent:
            gaps.append(Reason(MISSING, step.rule.id, text))
            only_the_guide = only_the_guide and all(
                signals.get(leaf.check) == missing(GUIDE_NOT_ASKED)
                for leaf in _open_leaves(step.rule, read, policy.lists, min_votes)
            )
    if found[REJECT]:
        return REFUSED, (*found[REJECT], *found[REVIEW])
    if found[REVIEW]:
        return ASKED, tuple(found[REVIEW])
    if gaps and only_the_guide:
        checked = f"{len(rules) - len(gaps)} of {len(rules)} checked"
        return CLEAR_WITHOUT_GUIDE, (Reason(CLEAR, None, f"no rule hit ({checked})"),)
    if gaps:
        return UNCHECKED, tuple(gaps)
    return CLEAR, (Reason(CLEAR, None, f"no rule hit ({len(rules)} checked)"),)


@dataclass(frozen=True)
class Applied:
    """What the pipeline does with a decision under ``auto_approve``."""

    outcome: str
    reasons: tuple[Reason, ...]
    #: True when the decision was recorded but not acted on.
    shadow: bool = False


def act(decision: Decision, auto_approve: str) -> Applied:
    """``on`` acts on the decision; ``off`` and ``shadow`` hand everything to a person.

    A review is a review in every mode, so its reasons stay as they are. Any
    other outcome under ``off`` or ``shadow`` becomes a review whose first
    reason says why, and the backlog re-run can find it by that reason.

    One review is the switch's doing too: under ``off`` no lookup runs, so a
    review that rests only on data nobody fetched (``when_data_missing:
    review``, or a rule's ``when_missing: review``) leads with the same
    reason, and is decided again once the switch is on.
    """
    if auto_approve == "off" and decision.outcome == REVIEW:
        found = any(r.kind in _FINDING_KINDS or r.kind == TYPE for r in decision.reasons)
        if not found and any(r.kind in (MISSING, UNAVAILABLE) for r in decision.reasons):
            return Applied(REVIEW, (Reason(SETTING, None, AUTO_APPROVE_OFF), *decision.reasons))
    if auto_approve == "on" or decision.outcome == REVIEW:
        return Applied(decision.outcome, decision.reasons, shadow=auto_approve == "shadow")
    if auto_approve == "shadow":
        verb = {APPROVE: "approved", REJECT: "rejected", WAIT: "waited for data"}[decision.outcome]
        lead = Reason(SHADOW, None, f"shadow mode: would have {verb}")
        return Applied(REVIEW, (lead, *decision.reasons), shadow=True)
    return Applied(REVIEW, (Reason(SETTING, None, AUTO_APPROVE_OFF), *decision.reasons))


def is_settings_review(reasons: Any, auto_reasons: Iterable[str] | None = None) -> bool:
    """True when a stored review came from the settings, not from anything found.

    ``auto_reasons`` is the row's 0.11 column, read only when the row has no
    structured ``reasons``: a row 0.11 held because its switch was off, or
    because the type was not on its list, is a settings review too
    (``legacy_reasons``).
    """
    stored = legacy_reasons(reasons, auto_reasons)
    return bool(stored) and stored[0].kind in SETTINGS_KINDS


def worth_rerunning(
    reasons: Any,
    auto_reasons: Iterable[str] | None,
    decided_version: str | None,
    media_type: Any,
    policy: Policy,
) -> bool:
    """Whether deciding a held item again could end anywhere else.

    Only a settings review qualifies, and only when the setting that made it
    has moved. Nothing under ``off``: every decision is held again with the
    same words. A type review only when the type would no longer be held by
    its mode: it is ``always`` now, or in ``rules`` with a rule that applies,
    under the base policy or any scope (the re-run decides under its own).
    A shadow review made by this same policy not while still in ``shadow``.
    """
    if policy.auto_approve == "off" or not is_settings_review(reasons, auto_reasons):
        return False
    kind = legacy_reasons(reasons, auto_reasons)[0].kind
    if kind == TYPE:
        name = str(getattr(media_type, "value", media_type) or "unknown")
        for scope in (None, *policy.scopes):
            mode = type_policy(policy, name, scope).mode
            if mode == "always" or (mode == "rules" and applicable_rules(policy, name, scope)):
                return True
        return False
    if kind == SHADOW and policy.auto_approve == "shadow":
        return decided_version != policy_version(policy)
    return True


# --- preview impact ----------------------------------------------------------


@dataclass
class Impact:
    """What a candidate policy would change over stored items."""

    counts: dict[str, int] = field(default_factory=lambda: {o: 0 for o in OUTCOMES})
    #: item_id, title, before, after, reasons (texts) of every changed item.
    changed: list[dict[str, Any]] = field(default_factory=list)
    compared: int = 0
    #: Rows with no stored signals or no stored outcome: decided before the
    #: policy engine, or never decided. Never re-fetched to compare them.
    not_comparable: int = 0


def compare(
    rows: Iterable[Any],
    policy: Policy,
    *,
    now: datetime | None = None,
    default_min_votes: int = 20,
) -> Impact:
    """Re-evaluate stored rows against ``policy``. Pure.

    Each row needs ``id``, ``title``, ``media_type``, ``created_at``,
    ``signals`` (the stored snapshot) and ``policy_outcome`` (what the policy
    decided when the row was decided).

    Each row is decided as of the moment it was decided (``auto_decided_at``),
    the moment its snapshot was read. Measured against today's clock, every
    stored wait older than ``max_wait_hours`` would read as expired, and an
    unchanged policy would report it as a change. ``now`` is used only for a
    row that does not record when it was decided.
    """
    impact = Impact()
    for row in rows:
        before = getattr(row, "policy_outcome", None)
        snapshot = getattr(row, "signals", None)
        if not isinstance(snapshot, Mapping) or before not in OUTCOMES:
            impact.not_comparable += 1
            continue
        decided_at = getattr(row, "auto_decided_at", None)
        at = decided_at if isinstance(decided_at, datetime) else now
        decision = evaluate(row, snapshot, policy, now=at, default_min_votes=default_min_votes)
        impact.compared += 1
        impact.counts[decision.outcome] += 1
        if decision.outcome != before:
            impact.changed.append({
                "item_id": getattr(row, "id", None),
                "title": getattr(row, "title", None),
                "before": before,
                "after": decision.outcome,
                "reasons": decision.texts,
            })
    return impact


async def preview_impact(policy_candidate: Policy | Mapping[str, Any], limit: int = 200) -> Impact:
    """Re-evaluate the last ``limit`` stored items under a candidate policy.

    Reads only what each item stored when it was decided: no TMDB, IMDb or
    catalogue request is made. A candidate given as a mapping is validated
    the way config.yaml's ``policy`` block is.
    """
    from sqlalchemy import select

    from vettarr.config.runtime import get_config
    from vettarr.config.schema import Config, cross_check
    from vettarr.database import async_session
    from vettarr.models import MediaItem

    cfg = get_config()
    if isinstance(policy_candidate, Policy):
        policy = policy_candidate
    else:
        policy = Policy.model_validate(dict(policy_candidate))
    candidate = Config(sources=cfg.sources, policy=policy)
    errors = [message for loc, message in cross_check(candidate) if loc and loc[0] == "policy"]
    if errors:
        raise ValueError("; ".join(errors))

    async with async_session() as session:
        rows = (
            await session.execute(select(MediaItem).order_by(MediaItem.id.desc()).limit(limit))
        ).scalars().all()
    return compare(
        rows, policy,
        now=datetime.now(timezone.utc),
        default_min_votes=cfg.integrations.imdb_guide.min_votes,
    )
