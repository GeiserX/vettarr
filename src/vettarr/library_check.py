"""``vettarr library-check``: what the rules say about the titles already in Jellyfin.

The rules guard the door, and most libraries were filled before they existed.
This lists every film and series Jellyfin holds, reads each one's TMDB record
by the id Jellyfin has for it, and prints which the rules would refuse, which
they would ask about, which could not be checked and which are clear.

It only reads: no database, no event, no file, and nothing but GET to
Jellyfin. The rules are checked by ``policy.check_title``.

Exit codes: 0 every title was looked at and every lookup was answered, 1 not
configured, stopped halfway or a lookup went unanswered, 2 bad usage.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from vettarr.checker import gather
from vettarr.checker.folding import normalise
from vettarr.checker.imdb_client import ParentsGuide, fetch_parents_guide
from vettarr.checker.jellyfin_client import JellyfinClient, LibraryTitle, LibraryUnread
from vettarr.checker.policy import (
    ASKED,
    CLEAR,
    META_RELEASED_ON,
    MISSING,
    REFUSED,
    UNCHECKED,
    UNRATED,
    Reason,
    check_title,
    missing,
    title_rules,
)
from vettarr.checker.tmdb_client import TMDBClient, TMDBResult
from vettarr.config.runtime import get_config
from vettarr.config.schema import Config, Policy, Rule, Scope
from vettarr.config.signals import SIGNALS, VIDEO
from vettarr.models import MediaType

# Titles in a row without an answer before the run stops: by then it is an outage.
_GIVE_UP_AFTER = 3
_NO_GUIDE = "not checked (no --with-guide)"
# What IMDb says of a title it has no guide for. Any other error is no answer.
_GUIDE_HAS_NONE = "title not found"

_GROUPS = (
    (REFUSED, "Would be refused"),
    (ASKED, "Would be asked about"),
    (UNCHECKED, "Could not be checked"),
    (CLEAR, "Clear"),
)
_KINDS = {"movie": "film", "series": "series"}


@dataclass(frozen=True)
class Checked:
    title: LibraryTitle
    group: str
    reasons: tuple[Reason, ...]
    tmdb: TMDBResult | None = None

    @property
    def unrated(self) -> bool:
        return (self.title.rating or "NR").upper() in UNRATED

    @property
    def differs(self) -> bool:
        """TMDB's record carries another title or year, so its id may be another title's."""
        if self.tmdb is None:
            return False
        names = {normalise(name) or name for name in (self.tmdb.title, self.tmdb.original_title) if name}
        ours = normalise(self.title.title) or self.title.title
        years = {self.title.year, self.tmdb.year} - {None}
        return (bool(names) and ours not in names) or len(years) > 1


@dataclass
class Report:
    scope: Scope | None
    with_guide: bool
    #: Rule id -> why it is not checked here.
    not_checked: dict[str, str]
    #: The rules that lack the parents guide because it was not asked for.
    guide_rules: list[str]
    total: int | None = None
    #: How many titles were listed, when the list itself broke off.
    listed: int | None = None
    checked: list[Checked] = field(default_factory=list)
    unanswered: int = 0
    stopped: str | None = None

    @property
    def problem(self) -> str | None:
        """Why this is not the whole answer; None when it is."""
        if self.listed is not None:
            of = "an unknown number of" if self.total is None else self.total
            return f"stopped after {self.listed} of {of} titles: {self.stopped}. None was checked"
        if self.stopped:
            return f"stopped after {len(self.checked)} of {self.total} titles: {self.stopped}. The rest were not checked"
        if self.unanswered:
            return f"{self.unanswered} of {self.total} titles got no answer. Run it again to check them"
        return None

    def group(self, name: str) -> list[Checked]:
        return sorted(
            (c for c in self.checked if c.group == name), key=lambda c: (c.title.title.casefold(), c.title.year or 0)
        )


# --- one title ---------------------------------------------------------------


async def _check(
    title: LibraryTitle, cfg: Config, scope: Scope | None, tmdb_client: TMDBClient, with_guide: bool
) -> tuple[Checked, str | None]:
    """The title's group and reasons, and who did not answer about it, if anyone."""
    now = datetime.now(timezone.utc)
    record: TMDBResult | None = None
    guide: ParentsGuide | None = None
    silent = problem = None
    if title.tmdb_id is None:
        problem = "Jellyfin has no TMDB id for it"
    else:
        record = await tmdb_client.by_id(title.tmdb_id, MediaType(title.media_type))
        if record.lookup_failed:
            silent, problem = "TMDB", "TMDB did not answer"
        elif not record.tmdb_id:
            problem = f"TMDB has no record with its id, {title.tmdb_id}"
    if problem:
        record = None
        signals: dict[str, Any] = {
            name: missing(problem) for name, signal in SIGNALS.items() if signal.group in ("title", "parents_guide")
        }
    else:
        guide_on = cfg.integrations.enabled("imdb_guide")
        if with_guide:
            if guide_on and record.imdb_id:
                guide = await fetch_parents_guide(record.imdb_id)
                if not guide.fetched and guide.error != _GUIDE_HAS_NONE:
                    silent = "IMDb"
            guide_values = gather.guide_signals(guide, record, enabled=guide_on)
        else:
            guide_values = {name: missing(_NO_GUIDE) for name in gather.GUIDE_SIGNALS}
        year = record.year or title.year
        signals = {
            **gather.title_signals(record, today=now.date()),
            **guide_values,
            "year": year if year else missing("no year"),
            **({META_RELEASED_ON: record.released_on} if record.released_on else {}),
        }
    group, reasons = check_title(
        title.media_type, signals, cfg.policy, scope, now=now,
        default_min_votes=cfg.integrations.imdb_guide.min_votes,
    )
    if problem and group == UNCHECKED:
        # Every rule lacks its data for this one reason.
        reasons = (Reason(MISSING, None, problem),)
    return Checked(title, group, reasons, record), silent


# --- the run -----------------------------------------------------------------


def _reads_guide(rule: Rule) -> bool:
    return any(SIGNALS[leaf.check].group == "parents_guide" for leaf in rule.leaves())


def _plan(policy: Policy, scope: Scope | None, media_types: tuple[str, ...], with_guide: bool) -> Report:
    """The rules this run leaves out, each named once."""
    others: dict[str, str] = {}
    guide_rules: list[str] = []
    for media_type in media_types:
        checked, left = title_rules(policy, media_type, scope)
        for rule in left:
            reads = ", ".join(dict.fromkeys(leaf.check for leaf in rule.leaves()))
            others[rule.id] = f"{rule.on_hit} on {reads}"
        guide_rules += [r.id for r in checked if _reads_guide(r) and r.id not in guide_rules]
    return Report(scope, with_guide, others, guide_rules)


async def run(cfg: Config, scope: Scope | None, media_types: tuple[str, ...], with_guide: bool) -> Report:
    report = _plan(cfg.policy, scope, media_types, with_guide)
    # IMDb is asked only about a type whose rules read it.
    guide_types = {t for t in media_types if with_guide and any(map(_reads_guide, title_rules(cfg.policy, t, scope)[0]))}
    block = cfg.integrations.jellyfin
    jellyfin = JellyfinClient(block.url, block.api_key.get_secret_value())
    tmdb_client = TMDBClient()
    in_a_row = 0
    try:
        try:
            titles = await jellyfin.library(media_types)
        except LibraryUnread as exc:
            report.listed, report.total, report.stopped = exc.read, exc.total, str(exc)
            return report
        report.total = len(titles)
        for title in titles:
            checked, silent = await _check(title, cfg, scope, tmdb_client, title.media_type in guide_types)
            report.checked.append(checked)
            if silent:
                report.unanswered += 1
                in_a_row += 1
                if in_a_row == _GIVE_UP_AFTER:
                    report.stopped = f"{silent} did not answer {in_a_row} times in a row"
                    break
            elif title.tmdb_id is not None:
                in_a_row = 0
        return report
    finally:
        await jellyfin.close()
        await tmdb_client.close()


# --- what is printed ---------------------------------------------------------


def _plain(text: str) -> str:
    """One line of printable text: a title comes from outside, and a terminal obeys control characters."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _named(title: str | None, year: int | None) -> str:
    return f"{_plain(title or '') or '(no title)'} ({year or 'no year'})"


def _line(checked: Checked) -> str:
    title = checked.title
    rating = "no rating in Jellyfin" if checked.unrated else f"{_plain(title.rating or '')} in Jellyfin"
    why = "; ".join(f"{r.rule}: {r.text}" if r.rule else r.text for r in checked.reasons)
    line = f"  {_named(title.title, title.year)} [{_KINDS[title.media_type]}, {rating}] {_plain(why)}"
    if checked.differs:
        line += f" [id {title.tmdb_id} is {_named(checked.tmdb.title, checked.tmdb.year)} at TMDB]"
    return line


def as_text(report: Report) -> str:
    under = f"the scope {report.scope.id}" if report.scope is not None else "the base policy"
    lines = [f"Checked {len(report.checked)} titles against {under}."]
    if report.problem:
        lines.append(f"Not complete: {report.problem}.")
    if report.not_checked:
        lines.append("Not checked here: " + ", ".join(f"{rule} ({why})" for rule, why in report.not_checked.items()) + ".")
    if report.guide_rules and not report.with_guide:
        lines.append(f"Parents guide not read, so not checked: {', '.join(report.guide_rules)}. Add --with-guide.")
    for name, heading in _GROUPS:
        found = report.group(name)
        lines += ["", f"{heading} ({len(found)})", *map(_line, found)]
    notes = []
    if unrated := sum(c.unrated for c in report.checked):
        notes.append(f"No rating in Jellyfin: {unrated}. A rating limit there may not hide them.")
    if differing := sum(c.differs for c in report.checked):
        notes.append(f"Another title or year at TMDB: {differing}. A wrong id gives another title's answer.")
    return "\n".join([*lines, *([""] if notes else []), *notes])


def as_json(report: Report) -> str:
    def row(checked: Checked) -> dict[str, Any]:
        title, record = checked.title, checked.tmdb
        return {
            "type": title.media_type,
            "title": title.title,
            "year": title.year,
            "tmdb_id": title.tmdb_id,
            "jellyfin_rating": title.rating,
            "unrated": checked.unrated,
            "tmdb": {"title": record.title, "year": record.year} if record is not None else None,
            "differs": checked.differs,
            "reasons": [{"rule": r.rule, "text": r.text} for r in checked.reasons],
        }

    return json.dumps({
        "scope": report.scope.id if report.scope is not None else None,
        "complete": report.problem is None,
        "problem": report.problem,
        "total": report.total,
        "checked": len(report.checked),
        "with_guide": report.with_guide,
        "not_checked_here": [{"rule": rule, "why": why} for rule, why in report.not_checked.items()],
        **{name: [row(c) for c in report.group(name)] for name, _ in _GROUPS},
    }, indent=2)


# --- the command -------------------------------------------------------------


def _fail(text: str, code: int) -> int:
    print(f"library-check: {text}", file=sys.stderr)
    return code


def _scope_named(policy: Policy, wanted: str) -> Scope | None:
    """The scope with this id, else the only one with this name."""
    by_id = [s for s in policy.scopes if s.id == wanted]
    by_name = [s for s in policy.scopes if s.name == wanted]
    return by_id[0] if by_id else by_name[0] if len(by_name) == 1 else None


def main(argv: list[str] | None = None, load_config: Callable[[], Config] = get_config) -> int:
    """``load_config`` is the entry point's loader, which prints a config's errors and exits 1."""
    parser = argparse.ArgumentParser(
        prog="vettarr library-check",
        description="Print which films and series already in Jellyfin your rules would stop. Changes nothing.",
    )
    parser.add_argument("--scope", metavar="NAME", help="check against this policy scope; default: the base policy")
    parser.add_argument("--type", choices=VIDEO, help="only films (movie) or only series; default: both")
    parser.add_argument(
        "--with-guide", action="store_true",
        help="also read the IMDb parents guide, at least two seconds a title",
    )
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    cfg = load_config()

    scope = None
    if args.scope is not None:
        scope = _scope_named(cfg.policy, args.scope)
        if scope is None:
            known = ", ".join(f"{s.id} ({s.name})" if s.name else s.id for s in cfg.policy.scopes)
            return _fail(f"no scope is called {args.scope!r}; scopes: {known or 'none in the config'}", 2)
    for name, label in (("jellyfin", "Jellyfin"), ("tmdb", "TMDB")):
        if not cfg.integrations.enabled(name):
            return _fail(f"{label} is not configured; it needs integrations.{name} in the config", 1)

    try:
        report = asyncio.run(run(cfg, scope, (args.type,) if args.type else VIDEO, args.with_guide))
    except KeyboardInterrupt:
        return _fail("interrupted, so nothing is reported", 130)
    print(as_json(report) if args.json else as_text(report))
    # Said last too: the top of a long report has scrolled away.
    return _fail(report.problem, 1) if report.problem else 0
