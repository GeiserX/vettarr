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

    #: What the torrent calls itself, when whoever caught this looked (``name_of``).
    name: str | None = None


def value_span(data: bytes, wanted: bytes, pos: int = 0) -> tuple[int, int] | None:
    """Where the value of a key lies in the dictionary at ``pos``: an info hash is taken of those very bytes.

    None when it has no such key. Nothing is stored, so it has no limit of entries: a
    torrent too large to check can still be named to the download client. Reading stops
    after that value, the first one if there are two, as in the download client.

    Raises ValueError for anything malformed on the way there.
    """
    size = len(data)
    start = None
    # The containers around `pos`: None for a list, and for a dictionary
    # whether it expects a key next.
    around: list[bool | None] = []
    while pos < size:
        token = data[pos]
        wants_key = around[-1] if around else None
        if 0x30 <= token <= 0x39:  # a string
            m = _LENGTH.match(data, pos)
            if m is None:
                raise ValueError("a string with no length")
            pos = m.end() + int(m[1])
            if pos > size:
                raise ValueError("a string cut short")
            if wants_key:
                around[-1] = False
                if len(around) == 1 and pos - m.end() == len(wanted) and data[m.end():pos] == wanted:
                    start = pos
                continue
        elif token == 0x65:  # e
            if not around or wants_key is False:
                raise ValueError("an end where a value belongs")
            around.pop()
            pos += 1
        elif wants_key:
            raise ValueError("a dictionary key that is not a string")
        elif token == 0x69:  # i
            m = _INTEGER.match(data, pos)
            if m is None:
                raise ValueError("not an integer")
            pos = m.end()
        elif token == 0x6C or token == 0x64:  # l, d
            if len(around) >= MAX_DEPTH:
                raise ValueError("nested too deep")
            around.append(True if token == 0x64 else None)
            pos += 1
            continue
        else:
            raise ValueError("not bencoded")
        # A value is whole.
        if not around:
            return None
        if around[-1] is False:
            if start is not None and len(around) == 1:
                return start, pos
            around[-1] = True
    raise ValueError("cut short")


def decode(data: bytes) -> Any:
    """The first bencoded value in ``data``. Of a key written twice the first counts.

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
            return value
        if in_dict:
            box.setdefault(key, value)
            key = None
        else:
            box.append(value)


def _text(value: bytes) -> str:
    # Postgres stores no NUL, and no file system has one in a name.
    return value.decode("utf-8", "replace").replace("\0", "\ufffd")


def _same_file(utf8: bytes, plain: bytes) -> bool:
    """Whether a UTF-8 name and the plain one beside it say the same.

    A plain name in an old encoding is not a second name when all of it that
    can be read, its ASCII words, is in the other as well. One with another
    extension, or with one where the other has none, is a second name:
    ".exe" has none, being all name.
    """
    if utf8 == plain:
        return True
    try:
        plain.decode("utf-8")
    except UnicodeDecodeError:
        if re.findall(rb"[a-z0-9]+", utf8.lower()) != re.findall(rb"[a-z0-9]+", plain.lower()):
            return False
        (utf8, *kind), (plain, *other) = utf8.lower().rpartition(b"."), plain.lower().rpartition(b".")
        return kind == other and bool(utf8) == bool(plain)
    return False


def _names(info: dict) -> list[bytes]:
    """``name.utf-8``, then ``name`` when it says something else."""
    names = [v for v in (info.get(b"name.utf-8"), info.get(b"name")) if isinstance(v, bytes) and v]
    return names[:1] if len(names) == 2 and _same_file(*names) else names


def torrent_name(info: dict) -> str | None:
    """The name the download client shows: ``name.utf-8``, else ``name``."""
    names = _names(info)
    return _text(names[0]) if names else None


def names_and_size(data: bytes) -> tuple[list[str], int]:
    """Every name a torrent carries, and the bytes of all its files (0 when it does not say)."""
    try:
        meta = decode(data)
    except ValueError:
        return [], 0
    info = meta.get(b"info") if isinstance(meta, dict) else None
    if not isinstance(info, dict):
        return [], 0

    def length(entry: Any) -> int:
        size = entry.get(b"length") if isinstance(entry, dict) else None
        return size if isinstance(size, int) and size > 0 else 0

    entries, tree = info.get(b"files"), info.get(b"file tree")
    listed = length(info) + sum(map(length, entries if isinstance(entries, list) else ()))
    in_tree, waiting = 0, [tree]
    while waiting:
        node = waiting.pop()
        if isinstance(node, dict):
            in_tree += length(node.get(b""))
            waiting += [child for name, child in node.items() if name]
    # A torrent with both lists the same files twice.
    return [_text(name) for name in _names(info)], max(listed, in_tree)


def file_names(info: dict) -> list[str] | None:
    """The name of every file any client could see in this torrent, without folders.

    The v1 list under both its encodings and the v2 tree, each file once; else
    the torrent's own name. None when it names nothing. An entry of the v1
    list with no readable path raises ValueError: a list with a gap would say less than the torrent holds.
    """
    found: list[bytes] = []
    # A folder is a number, by its parent's and its name, so that a path
    # nested a thousand deep is compared without being written out.
    folders: dict[tuple[int, Any], int] = {}
    listed: set[tuple[int, bytes]] = set()

    def folder(parent: int, name: Any) -> int:
        return folders.setdefault((parent, name), len(folders) + 1)

    entries = info.get(b"files")
    if entries is not None and not isinstance(entries, list):
        raise ValueError("a file list that is not a list")
    if isinstance(entries, list):
        for entry in entries:
            paths = [entry.get(b"path.utf-8"), entry.get(b"path")] if isinstance(entry, dict) else []
            paths = [p for p in paths if isinstance(p, list) and p and isinstance(p[-1], bytes)]
            if not paths:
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


def name_of(data: bytes, limit: int) -> str | None:
    """``torrent_name`` of a torrent too large to decode, cut at ``limit`` characters."""
    try:
        info = value_span(data, b"info")
        for key in (b"name.utf-8", b"name") if info else ():
            span = value_span(data, key, info[0])
            size = _LENGTH.match(data, span[0]) if span else None
            if size and span[1] > size.end():
                return _text(data[size.end():span[1]][:limit * 4])[:limit]
    except ValueError:
        pass
    return None
