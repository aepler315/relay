"""Atomic state documents and crash-recoverable JSONL journals."""

import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Never, overload

from pydantic import BaseModel

_IS_WINDOWS = sys.platform == "win32"
_ERROR_SHARING_VIOLATION = 32


def _replace(source: str, destination: Path) -> None:
    retries = 5
    for attempt in range(retries + 1):
        try:
            os.replace(source, destination)
        except PermissionError as exc:
            if (
                not _IS_WINDOWS
                or getattr(exc, "winerror", None) != _ERROR_SHARING_VIOLATION
                or attempt == retries
            ):
                raise
            time.sleep(0.02 * 2**attempt)
        else:
            return


def _flush(file: BinaryIO) -> None:
    file.flush()
    os.fsync(file.fileno())


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Write a complete replacement, optionally retaining POSIX permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    try:
        with temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        if mode is not None and not _IS_WINDOWS:
            os.chmod(temporary.name, mode)
        _replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, value: object) -> None:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)
    atomic_write_text(path, text + "\n")


class JournalCorruptionError(ValueError):
    """A journal contains an invalid record which cannot be repaired as a torn write."""


@dataclass(frozen=True)
class TrailingTruncation:
    path: Path
    complete_bytes: int

    @property
    def detail(self) -> str:
        return f"{self.path}: incomplete JSONL record after {self.complete_bytes} complete bytes"


@dataclass(frozen=True)
class JournalRead[T]:
    records: list[T]
    trailing_truncation: TrailingTruncation | None = None


def _json_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _reject_constant(value: str) -> Never:
    raise ValueError(f"non-finite JSON value {value}")


def _read_records[T](
    path: Path, data: bytes, validate: Callable[[object], T]
) -> JournalRead[T]:
    records: list[T] = []
    complete_bytes = 0
    lines = data.split(b"\n")
    for line_number, line in enumerate(lines[:-1], 1):
        try:
            value = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if line_number == len(lines) - 1 and not lines[-1]:
                return JournalRead(records, TrailingTruncation(path, complete_bytes))
            raise JournalCorruptionError(
                f"{path}: invalid JSONL at line {line_number}: {exc}"
            ) from exc
        except ValueError as exc:
            raise JournalCorruptionError(
                f"{path}: invalid JSONL at line {line_number}: {exc}"
            ) from exc
        try:
            records.append(validate(value))
        except ValueError as exc:
            raise JournalCorruptionError(
                f"{path}: invalid record at line {line_number}: {exc}"
            ) from exc
        complete_bytes += len(line) + 1

    truncation = TrailingTruncation(path, complete_bytes) if lines[-1] else None
    return JournalRead(records, truncation)


@overload
def read_jsonl(path: Path) -> JournalRead[dict[str, object]]: ...


@overload
def read_jsonl[T](path: Path, *, validate: Callable[[object], T]) -> JournalRead[T]: ...


def read_jsonl[T](
    path: Path, *, validate: Callable[[object], T] | None = None
) -> JournalRead[T] | JournalRead[dict[str, object]]:
    """Read a journal without locking or changing it. A missing journal is empty."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b""
    if validate is None:
        return _read_records(path, data, _json_object)
    return _read_records(path, data, validate)


def append_jsonl(
    path: Path,
    record: Mapping[str, object],
    *,
    on_repair: Callable[[TrailingTruncation], None],
    validate: Callable[[object], object] = _json_object,
) -> None:
    """Durably append under the caller's repository lock, repairing a torn tail first."""
    encoded = json.dumps(
        dict(record), ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    data = (encoded + "\n").encode("utf-8")
    validate(dict(record))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as file:
        file.seek(0)
        truncation = _read_records(path, file.read(), validate).trailing_truncation
        if truncation is not None:
            file.truncate(truncation.complete_bytes)
            _flush(file)
            on_repair(truncation)
            # The repair handler may have just appended a warning to this file.
            file.seek(0, os.SEEK_END)
        file.write(data)
        _flush(file)
