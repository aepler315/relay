"""Exclusive writer lock for a main checkout."""

import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO

from relay._git_fs import is_link

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class RepoLockedError(RuntimeError):
    """Another process holds the repository's writer lock."""


@contextmanager
def repo_lock(repo_root: Path) -> Iterator[BinaryIO]:
    """Acquire the main checkout's lock without waiting."""
    path = repo_root / ".relay" / "relay.lock"
    if path.parent.exists(follow_symlinks=False) and is_link(path.parent):
        raise ValueError(f"Relay lock directory crosses a link: {path.parent}")
    path.parent.mkdir(exist_ok=True)
    if path.exists(follow_symlinks=False) and not S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular Relay lock file: {path}")
    with path.open("a+b") as file:
        fd = file.fileno()
        os.set_inheritable(fd, False)
        file.seek(0)
        try:
            if sys.platform == "win32":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                raise
            raise RepoLockedError(f"Relay is already locked at {path}") from exc

        try:
            yield file
        finally:
            if sys.platform == "win32":
                file.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
