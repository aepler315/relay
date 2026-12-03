import errno
import json
import os
import time
from pathlib import Path

import pytest

from relay.state import io
from relay.state.events import (
    RunResumed,
    WarningEvent,
    append_event,
    append_ledger_record,
    parse_event,
    read_events,
)

TS = "2026-12-01T12:00:00Z"


@pytest.mark.parametrize("torn", [b'{"type":', b'{"type":\n', b'{"record":1}'])
def test_read_only_skips_torn_tail_then_append_repairs_events(
    tmp_path: Path, torn: bytes
) -> None:
    path = tmp_path / "events.jsonl"
    first = parse_event({"type": "RUN_RESUMED", "ts": TS, "added_usd": 2.5})
    last = parse_event({"type": "RUN_RESUMED", "ts": TS, "added_usd": 1.25})
    append_event(path, first)
    complete = path.read_bytes()
    path.write_bytes(complete + torn)

    result = read_events(path)
    assert result.records == [first]
    assert result.trailing_truncation is not None
    assert result.trailing_truncation.complete_bytes == len(complete)
    assert path.read_bytes() == complete + torn

    append_event(path, last)
    repaired = read_events(path)
    assert repaired.trailing_truncation is None
    assert len(repaired.records) == 3
    first_read, warning, last_read = repaired.records
    assert first_read == first
    assert isinstance(warning, WarningEvent)
    assert warning.code == "jsonl_trailing_truncation"
    assert "events.jsonl" in warning.detail
    assert last_read == last


def test_ledger_tail_repair_records_warning_before_new_record(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    events = tmp_path / "events.jsonl"
    ledger.write_bytes(b'{"call_id":')

    append_ledger_record(ledger, {"call_id": "first", "status": "pending"}, events)
    append_ledger_record(ledger, {"call_id": "first", "status": "settled"}, events)

    result = io.read_jsonl(ledger)
    assert result.trailing_truncation is None
    assert result.records == [
        {"call_id": "first", "status": "pending"},
        {"call_id": "first", "status": "settled"},
    ]
    [warning] = read_events(events).records
    assert isinstance(warning, WarningEvent)
    assert warning.code == "jsonl_trailing_truncation"
    assert "ledger.jsonl" in warning.detail


def test_ledger_repair_is_durable_before_the_next_append(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    complete = b'{"call_id":"1","status":"pending"}\n'
    ledger.write_bytes(complete + b'{"call_id":')

    def record_repair(truncation: io.TrailingTruncation) -> None:
        assert truncation.complete_bytes == len(complete)
        assert ledger.read_bytes() == complete
        raise RuntimeError("stopped before appending")

    with pytest.raises(RuntimeError, match="stopped before appending"):
        io.append_jsonl(
            ledger, {"call_id": "2", "status": "pending"}, on_repair=record_repair
        )
    result = io.read_jsonl(ledger)
    assert result.trailing_truncation is None
    assert result.records == [{"call_id": "1", "status": "pending"}]


@pytest.mark.parametrize("bad", [b'{"type":\n', b'{"type":"REVERTED"}\n'])
def test_interior_event_corruption_is_rejected_without_writing(
    tmp_path: Path, bad: bytes
) -> None:
    path = tmp_path / "events.jsonl"
    event = parse_event({"type": "RUN_RESUMED", "ts": TS})
    original = bad + json.dumps({"type": "RUN_RESET", "ts": TS}).encode() + b"\n"
    path.write_bytes(original)

    with pytest.raises(io.JournalCorruptionError, match="line 1"):
        read_events(path)
    with pytest.raises(io.JournalCorruptionError, match="line 1"):
        append_event(path, event)
    assert path.read_bytes() == original


def test_schema_invalid_final_event_is_corruption(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_bytes(b'{"type":"RUN_RESUMED"}\n')
    with pytest.raises(io.JournalCorruptionError, match="line 1"):
        read_events(path)


def test_jsonl_fsync_failure_never_replaces_prior_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "events.jsonl"
    first = parse_event({"type": "RUN_RESUMED", "ts": TS})
    append_event(path, first)
    original = path.read_bytes()

    def fail_sync(fd: int) -> None:
        raise OSError(errno.EIO, "fsync failed", fd)

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="fsync failed"):
        append_event(path, parse_event({"type": "RUN_RESET", "ts": TS}))
    assert path.read_bytes().startswith(original)


def test_atomic_write_keeps_previous_value_if_replacement_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tasks.json"
    io.atomic_write_json(path, {"status": "pending"})

    def fail_replace(source: str, destination: Path) -> None:
        assert Path(source).parent == destination.parent
        assert json.loads(destination.read_bytes()) == {"status": "pending"}
        raise OSError(errno.EIO, "replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        io.atomic_write_json(path, {"status": "running"})
    assert json.loads(path.read_bytes()) == {"status": "pending"}
    assert list(tmp_path.iterdir()) == [path]


def test_windows_sharing_violation_retries_with_exponential_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tasks.json"
    sleeps: list[float] = []
    replace = os.replace
    monkeypatch.setattr(io, "_IS_WINDOWS", True)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    def transient_replace(source: str, destination: Path) -> None:
        if len(sleeps) < 5:
            error = PermissionError(errno.EACCES, "sharing violation", source)
            setattr(error, "winerror", 32)
            raise error
        replace(source, destination)

    monkeypatch.setattr(os, "replace", transient_replace)
    io.atomic_write_text(path, "changed\n")
    assert path.read_bytes() == b"changed\n"
    assert sleeps == [0.02, 0.04, 0.08, 0.16, 0.32]


def test_resume_defaults_are_persisted_on_write(tmp_path: Path) -> None:
    event = parse_event({"type": "RUN_RESUMED", "ts": TS})
    assert isinstance(event, RunResumed)
    assert event.added_usd == 0.0
    assert event.reset_audit_streak is False
    path = tmp_path / "events.jsonl"
    append_event(path, event)
    assert json.loads(path.read_bytes()) == {
        "type": "RUN_RESUMED",
        "ts": TS,
        "added_usd": 0.0,
        "reset_audit_streak": False,
    }
