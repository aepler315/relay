"""Filesystem operations on linked worktrees, including Windows reparse points."""

import errno
import os
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path


def extended_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    absolute = str(path.absolute())
    if absolute.startswith("\\\\?\\"):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _directory_reparse(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or _directory_reparse(info)


def is_directory_reparse(path: Path) -> bool:
    return _directory_reparse(path.lstat())


def first_link(root: Path, path: Path) -> Path:
    """Stop at the first link, allowing callers to remove it without following it."""
    ancestor = root
    for part in path.relative_to(root).parts:
        ancestor /= part
        if is_link(ancestor):
            return ancestor
    return path


def _raise(exc: OSError) -> None:
    raise exc


def walk_directories(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Walk ordinary directories, allowing callers to prune additional subtrees."""
    for directory, dirs, files in os.walk(root, onerror=_raise):
        yield Path(directory), dirs, files
        dirs[:] = [name for name in dirs if not is_link(Path(directory) / name)]


def _clear_readonly(path: Path) -> None:
    info = path.lstat()
    if not (stat.S_ISLNK(info.st_mode) or _directory_reparse(info)):
        path.chmod(info.st_mode | stat.S_IWRITE)


def _retry(action: Callable[[], None]) -> None:
    for attempt in range(5):
        try:
            action()
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.02 * 2**attempt)


def _remove_entry(path: Path) -> None:
    remove = path.rmdir if _directory_reparse(path.lstat()) else path.unlink

    def attempt() -> None:
        try:
            remove()
        except PermissionError:
            _clear_readonly(path)
            raise

    _retry(attempt)


def remove_tree(path: Path) -> None:
    """Delete an owned path using long paths and without following links."""
    path = extended_path(path)

    def onexc(
        function: Callable[[str], object], name: str, error: BaseException
    ) -> None:
        if not isinstance(error, PermissionError):
            raise error
        _clear_readonly(Path(name))
        function(name)

    def attempt() -> None:
        try:
            if is_link(path) or not path.is_dir():
                _remove_entry(path)
            else:
                shutil.rmtree(path, onexc=onexc)
        except FileNotFoundError:
            if path.exists(follow_symlinks=False):
                raise

    _retry(attempt)


def _prune_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError as exc:
        # Windows can report WinError 145 without mapping it to ENOTEMPTY.
        if exc.errno != errno.ENOTEMPTY and getattr(exc, "winerror", None) != 145:
            raise


def clean_tree(
    root: Path,
    excluded: Callable[[Path], bool],
    *,
    remove_contents: bool = False,
    remove_junctions: bool = False,
) -> None:
    """Prune empty directories and optionally remove all non-excluded contents."""
    directories: list[Path] = []
    for path, dirs, files in walk_directories(root):
        if remove_contents or path != root:
            directories.append(path)
        for name in dirs[:]:
            child = path / name
            if excluded(child):
                dirs.remove(name)
            elif (remove_contents and is_link(child)) or (
                remove_junctions and is_directory_reparse(child)
            ):
                _remove_entry(child)
                dirs.remove(name)
        if remove_contents:
            for name in files:
                child = path / name
                if not excluded(child):
                    _remove_entry(child)
    for path in reversed(directories):
        _retry(lambda: _prune_empty(path))
