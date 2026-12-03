"""Relay event schemas and typed access to the run journal."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator

from relay.state.io import JournalRead, TrailingTruncation, append_jsonl, read_jsonl
from relay.state.models import (
    InfraStopReason,
    NonnegativeMoney,
    ParkReason,
    RepoPath,
    RunId,
    Sha256,
    StateModel,
    TaskId,
    Tier,
    UtcTimestamp,
)

AttemptFailureReason = Literal[
    "tail_tokens",
    "max_turns",
    "same_failure",
    "oscillation",
    "no_edit_spin",
    "no_tool_call",
    "wall_clock",
    "attempt_cap",
    "empty_diff",
    "gate_failed",
    "tamper",
    "audit_rejected",
    "merge_conflict",
    "post_merge_gate",
]
AttemptDiscardReason = Literal["interrupted", "infra", "cap"]
FindingDisqualificationReason = Literal[
    "no_test",
    "unresolved_ref",
    "invalid_test_path",
    "test_passed",
    "test_timeout",
    "disqualify_exit_code",
    "disqualify_pattern",
]
WarningCode = Literal[
    "preload_over_budget",
    "output_truncated",
    "post_merge_retry",
    "audit_incomplete",
    "audit_diff_truncated",
    "worktree_leak",
    "jsonl_trailing_truncation",
]
RunStopState = Literal[
    "DONE", "STOPPED_CAP", "STOPPED_ALL_PARKED", "STOPPED_INFRA", "STOPPED_INTERRUPTED"
]
AuditOutcome = Literal["accept", "reject", "incomplete"]


class EventRecord(StateModel):
    ts: UtcTimestamp

    @field_validator("ts", mode="before")
    @classmethod
    def parse_timestamp(cls, value: object) -> object:
        return datetime.fromisoformat(value) if isinstance(value, str) else value


class RunStarted(EventRecord):
    type: Literal["RUN_STARTED"] = "RUN_STARTED"
    run_id: RunId
    base_commit: str
    plan_hash: Sha256
    initial_tier: Tier


class RunResumed(EventRecord):
    type: Literal["RUN_RESUMED"] = "RUN_RESUMED"
    added_usd: NonnegativeMoney = 0.0
    reset_audit_streak: bool = False


class RunStopped(EventRecord):
    type: Literal["RUN_STOPPED"] = "RUN_STOPPED"
    state: RunStopState
    reason: InfraStopReason | None


class RunReset(EventRecord):
    type: Literal["RUN_RESET"] = "RUN_RESET"


class TaskEvent(EventRecord):
    task: TaskId


class AttemptEvent(TaskEvent):
    attempt_seq: Annotated[int, Field(gt=0)]


class AttemptStarted(AttemptEvent):
    type: Literal["ATTEMPT_STARTED"] = "ATTEMPT_STARTED"
    tier: Tier


class AttemptFailed(AttemptEvent):
    type: Literal["ATTEMPT_FAILED"] = "ATTEMPT_FAILED"
    tier: Tier
    next_tier: Tier | None
    reason: AttemptFailureReason
    lesson: str


class AttemptDiscarded(AttemptEvent):
    type: Literal["ATTEMPT_DISCARDED"] = "ATTEMPT_DISCARDED"
    reason: AttemptDiscardReason


class GatesPassed(AttemptEvent):
    type: Literal["GATES_PASSED"] = "GATES_PASSED"
    commit_sha: str
    tree_sha: str


class AddedAuditTest(StateModel):
    path: RepoPath
    sha256: Sha256


class StandingFinding(StateModel):
    refs: list[str]
    claim: str
    path: RepoPath


class AuditDone(AttemptEvent):
    type: Literal["AUDIT_DONE"] = "AUDIT_DONE"
    outcome: AuditOutcome
    added_audit_tests: list[AddedAuditTest]
    standing_findings: list[StandingFinding]


class Merged(AttemptEvent):
    type: Literal["MERGED"] = "MERGED"
    merge_commit_sha: str


class MergeRecovered(AttemptEvent):
    type: Literal["MERGE_RECOVERED"] = "MERGE_RECOVERED"
    merge_commit_sha: str


class TaskParked(TaskEvent):
    type: Literal["TASK_PARKED"] = "TASK_PARKED"
    park_reason: ParkReason


class TaskUnparked(TaskEvent):
    type: Literal["TASK_UNPARKED"] = "TASK_UNPARKED"
    lesson: str
    added_usd: NonnegativeMoney
    initial_tier: Tier


class TestAmendment(StateModel):
    path: RepoPath
    old_hash: Sha256
    new_hash: Sha256


class TestAmended(TaskEvent):
    type: Literal["TEST_AMENDED"] = "TEST_AMENDED"
    changes: list[TestAmendment]


class DecisionNoted(AttemptEvent):
    type: Literal["DECISION_NOTED"] = "DECISION_NOTED"
    text: str
    files: list[RepoPath]


class WarningEvent(EventRecord):
    type: Literal["WARNING"] = "WARNING"
    code: WarningCode
    detail: str


Event = Annotated[
    RunStarted
    | RunResumed
    | RunStopped
    | RunReset
    | AttemptStarted
    | AttemptFailed
    | AttemptDiscarded
    | GatesPassed
    | AuditDone
    | Merged
    | MergeRecovered
    | TaskParked
    | TaskUnparked
    | TestAmended
    | DecisionNoted
    | WarningEvent,
    Field(discriminator="type"),
]

_EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)


def parse_event(value: object) -> Event:
    """Validate an event decoded from JSON."""
    return _EVENT_ADAPTER.validate_python(value)


def read_events(path: Path) -> JournalRead[Event]:
    return read_jsonl(path, validate=parse_event)


def _record_truncation(events_path: Path, truncation: TrailingTruncation) -> None:
    append_event(
        events_path,
        WarningEvent(
            ts=datetime.now(UTC),
            code="jsonl_trailing_truncation",
            detail=truncation.detail,
        ),
    )


def append_event(path: Path, event: Event) -> None:
    """Append a typed event while the caller holds the repo lock."""
    append_jsonl(
        path,
        event.model_dump(mode="json"),
        validate=parse_event,
        on_repair=lambda truncation: _record_truncation(path, truncation),
    )


def append_ledger_record(
    path: Path,
    record: Mapping[str, object],
    events_path: Path,
    *,
    validate: Callable[[object], object] | None = None,
) -> None:
    """Append a ledger record under the repo lock, logging any repair in events."""

    def warn(truncation: TrailingTruncation) -> None:
        _record_truncation(events_path, truncation)

    if validate is None:
        append_jsonl(path, record, on_repair=warn)
    else:
        append_jsonl(path, record, on_repair=warn, validate=validate)
