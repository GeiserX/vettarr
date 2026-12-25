"""Write a file that holds a session: a tracker's cookies are as good as its password."""

from __future__ import annotations

import errno
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

# The directory takes no new file, or the file is a mount of its own: it can be written, not replaced.
_IN_PLACE = {errno.EBUSY, errno.EXDEV, errno.EACCES, errno.EPERM, errno.EROFS}


def write(path: str | os.PathLike[str], fill: Callable[[str], object]) -> None:
    """Have ``fill`` write the file at the path it is given, then put that file at ``path``, mode 0600.

    ``fill`` gets an empty 0600 file in the same directory, which then replaces
    ``path`` in one step, so no reader sees half of it. A symlink stays: the
    file it points at is replaced. Where a rename cannot work (a single file
    mounted into a container, a directory that is read-only), the existing
    file is tightened to 0600 and written in place; ``OSError``, with the file
    as it was, when it stays open to other users.
    """
    path = os.path.realpath(path)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=f".{os.path.basename(path)}.", suffix=".tmp")
        os.close(fd)
        fill(tmp)
        os.replace(tmp, path)
    except BaseException as exc:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)
        if not (isinstance(exc, OSError) and exc.errno in _IN_PLACE and os.path.isfile(path)):
            raise
        # A file that belongs to another user can be writable and still refuse a chmod: it takes no session others can read.
        try:
            os.chmod(path, 0o600)
        except OSError:
            if os.stat(path).st_mode & 0o077:
                raise
        fill(path)
