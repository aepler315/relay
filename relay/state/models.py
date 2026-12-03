"""Versioned Relay documents and the immutable fields in a task plan."""

from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from relay.tools.paths import normalize_path

# Assignment-based aliases keep the schemas compatible with Pydantic 2.7.
Tier = Literal["standard", "escalated"]
TaskStatus = Literal["pending", "running", "auditing", "merged", "parked", "blocked"]
ParkReason = Literal["attempts_exhausted", "acceptance_already_passes", "task_cap"]
RunState = Literal[
    "AWAITING_APPROVAL",
    "RUNNING",
    "DONE",
    "STOPPED_CAP",
    "STOPPED_ALL_PARKED",
    "STOPPED_INFRA",
    "STOPPED_INTERRUPTED",
]
InfraStopReason = Literal["setup_failed", "command_not_found", "audit_provider_broken"]

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
RunId = Annotated[str, Field(pattern=r"^[0-9a-f]{6}$")]
Count = Annotated[int, Field(ge=0)]
NonnegativeMoney = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def validate_task_id(task_id: str) -> str:
    """Require a portable component that can name an attempt directory and ref."""
    from relay.config import validate_branch_name

    try:
        if normalize_path(task_id) != task_id or any(
            char in task_id for char in '/<>"|'
        ):
            raise ValueError("expected a single portable filename component")
        validate_branch_name(f"relay/000000/{task_id}-a1")
    except ValueError as exc:
        raise ValueError(f"Invalid task ID {task_id!r}: {exc}") from exc
    return task_id


def require_utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("Timestamp must be in UTC")
    return value


UtcTimestamp = Annotated[datetime, AfterValidator(require_utc)]
TaskId = Annotated[str, AfterValidator(validate_task_id)]
RepoPath = Annotated[str, AfterValidator(normalize_path)]


class StateModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_assignment=True)


class VersionedState(StateModel):
    schema_version: Literal[1] = 1


class Acceptance(StateModel):
    test_files: list[RepoPath]


class TaskPlan(StateModel):
    id: TaskId
    kind: Literal["standard", "scaffold"]
    title: str
    spec_refs: list[str]
    description: str
    target_files: list[RepoPath]
    context_files: list[RepoPath] = Field(default_factory=list)
    acceptance: Acceptance
    depends_on: list[TaskId] = Field(default_factory=list)

    @field_validator("description")
    @classmethod
    def limit_description(cls, description: str) -> str:
        if len(description.splitlines()) > 40:
            raise ValueError("Task description must be at most 40 lines")
        return description


class Task(TaskPlan):
    audit_tests: list[RepoPath] = Field(default_factory=list)
    status: TaskStatus = "pending"
    park_reason: ParkReason | None = None
    attempt_seq: Count = 0
    cycle_standard: Count = 0
    cycle_escalated: Count = 0
    audit_rejections: Count = 0
    added_usd: NonnegativeMoney = 0.0
    tier: Tier = "standard"
    lessons: list[str] = Field(default_factory=list)


class TaskList(VersionedState):
    greenfield: bool
    tasks: list[Task]


class Approval(VersionedState):
    plan_hash: Sha256
    test_hashes: dict[TaskId, dict[RepoPath, Sha256]]
    approved_at: UtcTimestamp


class CurrentRun(VersionedState):
    run_id: RunId
    base_commit: str
    integration_branch: str
    plan_hash: Sha256


class FrozenPrefix(VersionedState):
    prefix: str
    config_hash: Sha256
    decisions_count: Count
