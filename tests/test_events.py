from pathlib import Path

import pytest
from pydantic import ValidationError

from relay.state.events import append_event, parse_event, read_events

TS = "2026-12-01T12:00:00Z"
SHA = "1" * 40
SHA256 = "2" * 64
ATTEMPT = {"task": "T-1", "attempt_seq": 1}


@pytest.mark.parametrize(
    "event",
    [
        {
            "type": "RUN_STARTED",
            "run_id": "ac102e",
            "base_commit": SHA,
            "plan_hash": SHA256,
            "initial_tier": "escalated",
        },
        {"type": "RUN_RESUMED", "added_usd": 3.0, "reset_audit_streak": True},
        {"type": "RUN_STOPPED", "state": "STOPPED_INTERRUPTED", "reason": None},
        {"type": "RUN_RESET"},
        {"type": "ATTEMPT_STARTED", **ATTEMPT, "tier": "standard"},
        {
            "type": "ATTEMPT_FAILED",
            **ATTEMPT,
            "tier": "standard",
            "next_tier": None,
            "reason": "gate_failed",
            "lesson": "fix the gate",
        },
        {"type": "ATTEMPT_DISCARDED", **ATTEMPT, "reason": "interrupted"},
        {"type": "GATES_PASSED", **ATTEMPT, "commit_sha": SHA, "tree_sha": SHA},
        {
            "type": "AUDIT_DONE",
            **ATTEMPT,
            "outcome": "reject",
            "added_audit_tests": [{"path": "tests/test_audit.py", "sha256": SHA256}],
            "standing_findings": [
                {
                    "refs": ["S-1"],
                    "claim": "violated S-1",
                    "path": "tests/test_audit.py",
                }
            ],
        },
        {"type": "MERGED", **ATTEMPT, "merge_commit_sha": SHA},
        {"type": "MERGE_RECOVERED", **ATTEMPT, "merge_commit_sha": SHA},
        {"type": "TASK_PARKED", "task": "T-1", "park_reason": "attempts_exhausted"},
        {
            "type": "TASK_UNPARKED",
            "task": "T-1",
            "lesson": "",
            "added_usd": 2.0,
            "initial_tier": "standard",
        },
        {
            "type": "TEST_AMENDED",
            "task": "T-1",
            "changes": [{"path": "test.py", "old_hash": SHA256, "new_hash": "3" * 64}],
        },
        {
            "type": "DECISION_NOTED",
            **ATTEMPT,
            "text": "fixed",
            "files": ["src/main.py"],
        },
        {"type": "WARNING", "code": "worktree_leak", "detail": "example"},
    ],
)
def test_documented_event_shapes_round_trip(
    tmp_path: Path, event: dict[str, object]
) -> None:
    path = tmp_path / "events.jsonl"
    original = {**event, "ts": TS}
    parsed = parse_event(original)
    append_event(path, parsed)
    [loaded] = read_events(path).records
    assert loaded == parsed
    assert loaded.model_dump(mode="json") == original


@pytest.mark.parametrize(
    "event",
    [
        {"type": "REVERTED", "ts": TS},
        {"type": "RUN_RESET"},
        {"type": "RUN_RESET", "ts": "2026-12-01T12:00:00"},
        {"type": "RUN_RESET", "ts": "2026-12-01T12:00:00-08:00"},
        {"type": "RUN_RESET", "ts": 1_800_000_000},
        {"type": "RUN_RESET", "ts": "1800000000"},
        {"type": "RUN_RESET", "ts": TS, "unexpected": True},
        {"type": "RUN_RESUMED", "ts": TS, "added_usd": float("inf")},
        {"type": "RUN_RESUMED", "ts": TS, "added_usd": -1},
        {"type": "RUN_RESUMED", "ts": TS, "added_usd": True},
        {"type": "RUN_RESUMED", "ts": TS, "reset_audit_streak": "false"},
        {"type": "RUN_STOPPED", "ts": TS, "state": "RUNNING", "reason": None},
        {
            "type": "RUN_STOPPED",
            "ts": TS,
            "state": "STOPPED_INFRA",
            "reason": "unknown",
        },
        {"type": "ATTEMPT_DISCARDED", **ATTEMPT, "ts": TS, "reason": "gate_failed"},
        {"type": "GATES_PASSED", **ATTEMPT, "ts": TS, "commit_sha": SHA},
        {
            "type": "ATTEMPT_FAILED",
            **ATTEMPT,
            "ts": TS,
            "tier": "standard",
            "reason": "gate_failed",
            "lesson": "fix the gate",
        },
    ],
)
def test_invalid_or_obsolete_events_are_rejected(event: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        parse_event(event)
