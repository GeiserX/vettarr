"""The policy's signal names and reasons, in the words a person reads.

The engine writes ``imdb.violence: severe`` and ``keyword``; the pages say
``Violence (IMDb): severe`` and ``Keyword``. The stored reasons and the
config keep the engine's names: this only changes what is shown.
"""

from __future__ import annotations

import re

from vettarr.config.signals import SIGNALS, signal_label


_LEADS = re.compile(r"^([a-z][a-z0-9_]*(?:\.[a-z_]+)?): (.*)$", re.S)
_NOT_FETCHED = re.compile(r"^parents guide not fetched(.*)$", re.S)


def reason(text: str, *, rule_name: str | None = None) -> str:
    """A stored reason as a sentence: the signal named in words, a wait said as one.

    ``imdb.violence: parents guide not fetched (not listed yet)`` is
    ``Waiting for IMDb's parents guide (not listed yet)``; ``imdb.nudity:
    severe`` is ``Nudity (IMDb): severe``. A rule that combines checks joins
    their texts with ``; ``, and each is worded on its own. When ``rule_name``
    is given, a single-check non-waiting reason leads with the rule's own name
    instead of the signal name, and a combined reason prefixes the rule's name.
    Text that names no signal is as it was.
    """
    parts = (text or "").split("; ")
    if len(parts) > 1:
        body = "; ".join(_part(part) for part in parts)
        return f"{rule_name}: {body}" if rule_name else body
    return _part(parts[0], rule_name=rule_name)


def _part(text: str, *, rule_name: str | None = None) -> str:
    found = _LEADS.match(text)
    if found is None or found[1] not in SIGNALS:
        return f"{rule_name}: {text}" if rule_name and text else text
    name, rest = found[1], found[2]
    waiting = _NOT_FETCHED.match(rest)
    if waiting is not None:
        return f"Waiting for IMDb's parents guide{waiting[1]}"
    if rule_name:
        if " " not in rest and rest.lower() in re.findall(r"[a-z0-9]+", rule_name.lower()):
            return rule_name
        return f"{rule_name}: {rest}"
    return f"{signal_label(name)}: {rest}"
