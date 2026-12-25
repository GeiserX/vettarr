"""The one reader of ``.torrent`` files.

Whoever posted a file chose every byte of it, so it is read in one pass, with
no recursion and within fixed limits.
"""

from __future__ import annotations

import re
from typing import Any

#: How many values a file may hold: every string, number, list, dictionary and
#: dictionary key counts as one. A file costs 7 in a plain torrent and about 28
#: in the costliest honest shape (v1 and v2 lists at once, a padding file after
#: each), so this admits 200,000 files of the first and 50,000 of the second.
#: Refusing a 20 MB flood of empty values takes about half a second.
MAX_NODES = 1_500_000
#: How deep lists and dictionaries may nest. Only the folders of a v2 torrent
#: nest at all; the recursive reader before this one gave up at about this depth.
MAX_DEPTH = 1000

# 20 digits hold any 64-bit number; 10 any length a file could have.
_INTEGER = re.compile(rb"i(-?\d{1,20})e")
_LENGTH = re.compile(rb"(\d{1,10}):")


class TooLarge(ValueError):
    """A file over a limit: perhaps an honest torrent, so a person is told."""


def decode(data: bytes, *, until_info: bool = False) -> tuple[Any, tuple[int, int] | None]:
    """The first bencoded value in ``data``, and where its ``info`` value lies.

    The span is of the original bytes (``data[start:end]``), which is what an
    info hash is taken of; None when the value has no ``info`` key. With
    ``until_info`` reading stops there, and whatever follows is not checked.
    Of a key written twice the first counts, as in the download client.

    Raises ValueError for anything malformed, and TooLarge past MAX_NODES.
    """
    size, limit = len(data), MAX_NODES
    pos = nodes = 0
    # The container being filled, and the ones around it with the key each
    # was reached by. `key` is None in a dictionary that expects a key next.
    box: Any = None
    in_dict = False
    key: bytes | None = None
    around: list[tuple[Any, bool, bytes | None]] = []
    info_start = None
    span = None
    while True:
        if pos >= size:
            raise ValueError("cut short")
        token = data[pos]
        if token == 0x65:  # e
            if box is None or key is not None:
                raise ValueError("an end where a value belongs")
            value = box
            box, in_dict, key = around.pop()
            pos += 1
        else:
            nodes += 1
            if nodes > limit:
                raise TooLarge(f"it holds more entries than this app reads ({limit:,})")
            if 0x30 <= token <= 0x39:  # a string
                m = _LENGTH.match(data, pos)
                if m is None:
                    raise ValueError("a string with no length")
                start = m.end()
                pos = start + int(m[1])
                if pos > size:
                    raise ValueError("a string cut short")
                value = data[start:pos]
                if in_dict and key is None:
                    key = value
                    if key == b"info" and len(around) == 1 and info_start is None:
                        info_start = pos
                    continue
            elif in_dict and key is None:
                raise ValueError("a dictionary key that is not a string")
            elif token == 0x69:  # i
                m = _INTEGER.match(data, pos)
                if m is None:
                    raise ValueError("not an integer")
                value = int(m[1])
                pos = m.end()
            elif token == 0x6C or token == 0x64:  # l, d
                if len(around) >= MAX_DEPTH:
                    raise ValueError("nested too deep")
                around.append((box, in_dict, key))
                in_dict = token == 0x64
                box, key = {} if in_dict else [], None
                pos += 1
                continue
            else:
                raise ValueError("not bencoded")
        # `value` is whole: into the container it belongs to.
        if box is None:
            return value, span
        if in_dict:
            box.setdefault(key, value)
            if info_start is not None and span is None and len(around) == 1:
                span = info_start, pos
                if until_info:
                    return box, span
            key = None
        else:
            box.append(value)


def _text(value: bytes) -> str:
    return value.decode("utf-8", "replace")


def _same_file(utf8: bytes, plain: bytes) -> bool:
    """Whether a UTF-8 name and the plain one beside it say the same.

    A plain name in an old encoding is not a second name. One with another
    extension, or with one where the other has none, is, whatever its encoding.
    """
    if utf8 == plain:
        return True
    try:
        plain.decode("utf-8")
    except UnicodeDecodeError:
        return utf8.lower().rpartition(b".")[1:] == plain.lower().rpartition(b".")[1:]
    return False


def _names(info: dict) -> list[bytes]:
    """``name.utf-8``, then ``name`` when it says something else."""
    names = [v for v in (info.get(b"name.utf-8"), info.get(b"name")) if isinstance(v, bytes) and v]
    return names[:1] if len(names) == 2 and _same_file(*names) else names


def torrent_name(info: dict) -> str | None:
    """The name the download client shows: ``name.utf-8``, else ``name``."""
    names = _names(info)
    return _text(names[0]) if names else None


def file_names(info: dict, *, strict: bool = False) -> list[str] | None:
    """The name of every file any client could see in this torrent, without folders.

    The v1 list under both its encodings and the v2 tree, each file once; else
    the torrent's own name. None when it names nothing. An entry of the v1
    list with no readable path is left out, or raises ValueError if ``strict``.
    """
    found: list[bytes] = []
    # A folder is a number, by its parent's and its name, so that a path
    # nested a thousand deep is compared without being written out.
    folders: dict[tuple[int, Any], int] = {}
    listed: set[tuple[int, bytes]] = set()

    def folder(parent: int, name: Any) -> int:
        return folders.setdefault((parent, name), len(folders) + 1)

    entries = info.get(b"files")
    if strict and entries is not None and not isinstance(entries, list):
        raise ValueError("a file list that is not a list")
    if isinstance(entries, list):
        for entry in entries:
            paths = [entry.get(b"path.utf-8"), entry.get(b"path")] if isinstance(entry, dict) else []
            paths = [p for p in paths if isinstance(p, list) and p and isinstance(p[-1], bytes)]
            if strict and not paths:
                raise ValueError("a file with no path")
            for path in paths:
                parent = 0
                for part in path[:-1]:
                    parent = folder(parent, part if isinstance(part, bytes) else None)
                listed.add((parent, path[-1]))
            names = [path[-1] for path in paths]
            found += names[:1] if len(names) == 2 and _same_file(*names) else names
    elif b"length" in info:
        found = _names(info)
        listed = {(0, name) for name in found}

    tree = info.get(b"file tree")
    waiting = [(0, tree)] if isinstance(tree, dict) else []
    while waiting:
        parent, nodes = waiting.pop()
        for name, node in nodes.items():
            if not name or not isinstance(node, dict):
                continue
            # A file is a node with an entry of no name.
            if isinstance(node.get(b""), dict) and (parent, name) not in listed:
                found.append(name)
            waiting.append((folder(parent, name), node))

    if not found and not isinstance(entries, list):
        found = _names(info)
        if not found:
            return None
    return [_text(name) for name in found]
