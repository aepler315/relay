from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

from relay.state.events import append_event, parse_event, read_events
from relay.state.models import TaskList
from relay.state.replay import ReplayState, replay_events

TS = "2026-12-01T12:00:00Z"
GIT_SHA = "1" * 40
HASH = "2" * 64
CHANGED_HASH = "3" * 64
AUDIT_PATH = "tests/acceptance/test_audit.py"
ATTEMPT = {"task": "T-1", "attempt_seq": 1}
START = {
    "type": "RUN_STARTED",
    "run_id": "aa0123",
    "base_commit": GIT_SHA,
    "plan_hash": HASH,
    "initial_tier": "escalated",
}
GATED = {"type": "GATES_PASSED", **ATTEMPT, "commit_sha": GIT_SHA, "tree_sha": GIT_SHA}


def task_list(dependencies: Iterable[list[str]] = ([],)) -> TaskList:
    tasks = [
        {
            "id": f"T-{number}",
            "kind": "standard",
            "title": f"Task {number}",
            "spec_refs": ["S-1"],
            "description": "Test task",
            "target_files": [f"src/t{number}.py"],
            "context_files": [],
            "acceptance": {"test_files": [f"tests/acceptance/test_t{number}.py"]},
            "depends_on": depends_on,
        }
        for number, depends_on in enumerate(dependencies, 1)
    ]
    return TaskList.model_validate(
        {"schema_version": 1, "greenfield": False, "tasks": tasks}
    )


def replay(plan: TaskList, *events: Mapping[str, object]) -> ReplayState:
    return replay_events(plan, (parse_event({**event, "ts": TS}) for event in events))


def test_replay_rebuilds_attempt_state_after_crash_between_event_and_snapshot(
    tmp_path: Path,
) -> None:
    path = tmp_path / "events.jsonl"
    plan = task_list()
    stored = plan.tasks[0]
    stored.status = "merged"
    stored.tier = "standard"
    stored.attempt_seq = 19
    stored.park_reason = "task_cap"
    stored.added_usd = 10.0
    stored.audit_tests.append("tests/acceptance/test_stale.py")
    stored.lessons.append("stale")

    append_event(path, parse_event({**START, "ts": TS}))
    started = replay_events(plan, read_events(path).records)
    assert started.run_id == "aa0123"
    assert started.plan_hash == HASH
    assert started.base_commit == GIT_SHA
    assert started.run_state == "RUNNING"
    [task] = started.tasks.tasks
    assert task.status == "pending"
    assert task.attempt_seq == 0
    assert task.tier == "escalated"
    assert task.cycle_standard == task.cycle_escalated == task.audit_rejections == 0
    assert task.audit_tests == task.lessons == []
    assert task.park_reason is None
    assert task.added_usd == 0.0

    for payload, status in (
        ({"type": "ATTEMPT_STARTED", **ATTEMPT, "tier": "escalated"}, "running"),
        (GATED, "auditing"),
        (
            {
                "type": "AUDIT_DONE",
                **ATTEMPT,
                "outcome": "accept",
                "added_audit_tests": [],
                "standing_findings": [],
            },
            "auditing",
        ),
        ({"type": "MERGE_RECOVERED", **ATTEMPT, "merge_commit_sha": GIT_SHA}, "merged"),
    ):
        append_event(path, parse_event({**payload, "ts": TS}))
        rebuilt = replay_events(plan, read_events(path).records)
        assert rebuilt.tasks.tasks[0].status == status
        assert rebuilt.tasks.tasks[0].attempt_seq == 1
        assert rebuilt.tasks.tasks[0].tier == "escalated"
    assert stored.attempt_seq == 19


def test_counted_failures_uncounted_discard_and_unpark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = task_list()
    # Current retry settings would choose escalated, but the journal recorded standard.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "relay.toml").write_text(
        "[retries]\nfresh_attempts = 0\n", encoding="utf-8"
    )
    events: list[Mapping[str, object]] = [
        {**START, "initial_tier": "standard"},
        {"type": "ATTEMPT_STARTED", **ATTEMPT, "tier": "standard"},
        GATED,
        {
            "type": "AUDIT_DONE",
            **ATTEMPT,
            "outcome": "reject",
            "added_audit_tests": [{"path": AUDIT_PATH, "sha256": HASH}],
            "standing_findings": [
                {"refs": ["S-1"], "claim": "invalid", "path": AUDIT_PATH}
            ],
        },
        {
            "type": "ATTEMPT_FAILED",
            **ATTEMPT,
            "tier": "standard",
            "next_tier": "escalated",
            "reason": "audit_rejected",
            "lesson": "first lesson",
        },
        {"type": "ATTEMPT_STARTED", **ATTEMPT, "attempt_seq": 2, "tier": "escalated"},
        {"type": "ATTEMPT_DISCARDED", **ATTEMPT, "attempt_seq": 2, "reason": "infra"},
        {"type": "ATTEMPT_STARTED", **ATTEMPT, "attempt_seq": 3, "tier": "escalated"},
        {
            "type": "ATTEMPT_FAILED",
            **ATTEMPT,
            "attempt_seq": 3,
            "tier": "escalated",
            "next_tier": None,
            "reason": "gate_failed",
            "lesson": "second lesson",
        },
    ]

    assert replay(plan, events[0]).tasks.tasks[0].tier == "standard"
    [before_failure] = replay(plan, *events[:4]).tasks.tasks
    assert before_failure.status == "auditing"
    assert before_failure.audit_rejections == 0

    [discarded] = replay(plan, *events[:7]).tasks.tasks
    assert discarded.status == "pending"
    assert discarded.attempt_seq == 2
    assert discarded.cycle_standard == 1
    assert discarded.cycle_escalated == 0
    assert discarded.audit_rejections == 1
    assert discarded.tier == "escalated"

    [failed] = replay(plan, *events).tasks.tasks
    assert failed.status == "pending"
    assert failed.park_reason is None
    assert failed.attempt_seq == 3
    assert failed.tier == "escalated"
    assert (
        failed.cycle_standard == failed.cycle_escalated == failed.audit_rejections == 1
    )
    assert failed.lessons == ["first lesson", "second lesson"]

    parked = {"type": "TASK_PARKED", "task": "T-1", "park_reason": "attempts_exhausted"}
    unparked = {
        "type": "TASK_UNPARKED",
        "task": "T-1",
        "lesson": "operator lesson",
        "added_usd": 3.5,
        "initial_tier": "standard",
    }
    [parked_task] = replay(plan, *events, parked).tasks.tasks
    assert parked_task.status == "parked"
    assert parked_task.park_reason == "attempts_exhausted"
    [unparked_task] = replay(plan, *events, parked, unparked).tasks.tasks
    assert unparked_task.status == "pending"
    assert unparked_task.park_reason is None
    assert unparked_task.tier == "standard"
    assert unparked_task.attempt_seq == 3
    assert unparked_task.cycle_standard == unparked_task.cycle_escalated == 0
    assert unparked_task.audit_rejections == 0
    assert unparked_task.lessons == ["first lesson", "second lesson", "operator lesson"]
    assert unparked_task.audit_tests == [AUDIT_PATH]
    assert unparked_task.added_usd == 3.5
    [unparked_again] = replay(
        plan, *events, parked, unparked, parked, unparked
    ).tasks.tasks
    assert unparked_again.added_usd == 7.0


def test_blocked_until_both_parked_dependencies_are_cleared() -> None:
    plan = task_list(([], [], ["T-1", "T-2"], ["T-3"]))
    park1 = {"type": "TASK_PARKED", "task": "T-1", "park_reason": "task_cap"}
    park2 = {"type": "TASK_PARKED", "task": "T-2", "park_reason": "task_cap"}
    unpark = {
        "type": "TASK_UNPARKED",
        "task": "T-1",
        "lesson": "",
        "added_usd": 0.0,
        "initial_tier": "standard",
    }
    initial = replay(plan, START, park1, park2)
    assert [task.status for task in initial.tasks.tasks] == [
        "parked",
        "parked",
        "blocked",
        "blocked",
    ]
    one = replay(plan, START, park1, park2, unpark)
    assert [task.status for task in one.tasks.tasks] == [
        "pending",
        "parked",
        "blocked",
        "blocked",
    ]
    two = replay(plan, START, park1, park2, unpark, {**unpark, "task": "T-2"})
    assert [task.status for task in two.tasks.tasks] == ["pending"] * 4


def test_active_and_merged_tasks_are_not_marked_blocked() -> None:
    plan = task_list(([], ["T-1"]))
    attempt = {"task": "T-2", "attempt_seq": 1}
    start = {"type": "ATTEMPT_STARTED", **attempt, "tier": "escalated"}
    park = {"type": "TASK_PARKED", "task": "T-1", "park_reason": "task_cap"}
    gated = {**GATED, **attempt}
    merged = {"type": "MERGED", **attempt, "merge_commit_sha": GIT_SHA}
    assert replay(plan, START, start, park).tasks.tasks[1].status == "running"
    assert replay(plan, START, start, park, gated).tasks.tasks[1].status == "auditing"
    assert (
        replay(plan, START, start, park, gated, merged).tasks.tasks[1].status
        == "merged"
    )


def test_audit_hashes_are_rebuilt_and_amended_case_insensitively() -> None:
    result = replay(
        task_list(),
        START,
        {"type": "ATTEMPT_STARTED", **ATTEMPT, "tier": "escalated"},
        GATED,
        {
            "type": "AUDIT_DONE",
            **ATTEMPT,
            "outcome": "reject",
            "added_audit_tests": [{"path": AUDIT_PATH, "sha256": HASH}],
            "standing_findings": [
                {"refs": ["S-1"], "claim": "invalid", "path": AUDIT_PATH}
            ],
        },
        {
            "type": "TEST_AMENDED",
            "task": "T-1",
            "changes": [
                {
                    "path": AUDIT_PATH.upper(),
                    "old_hash": HASH,
                    "new_hash": CHANGED_HASH,
                },
                {
                    "path": "tests/acceptance/test_t1.py",
                    "old_hash": HASH,
                    "new_hash": CHANGED_HASH,
                },
            ],
        },
    )
    assert result.tasks.tasks[0].audit_tests == [AUDIT_PATH]
    assert result.audit_test_hashes == {"T-1": {AUDIT_PATH: CHANGED_HASH}}


def test_replay_preserves_or_resets_audit_streak_and_run_budget() -> None:
    plan = task_list()
    incomplete = {
        "type": "AUDIT_DONE",
        **ATTEMPT,
        "outcome": "incomplete",
        "added_audit_tests": [],
        "standing_findings": [],
    }
    events: list[Mapping[str, object]] = [
        START,
        {"type": "ATTEMPT_STARTED", **ATTEMPT, "tier": "escalated"},
        GATED,
        incomplete,
    ]
    resumed = {"type": "RUN_RESUMED", "added_usd": 1.0, "reset_audit_streak": False}
    stopped = {
        "type": "RUN_STOPPED",
        "state": "STOPPED_INFRA",
        "reason": "audit_provider_broken",
    }
    preserve = replay(plan, *events, resumed, incomplete, stopped)
    assert preserve.run_state == "STOPPED_INFRA"
    assert preserve.last_stop_reason == "audit_provider_broken"
    assert preserve.run_added_usd == 1.0
    assert preserve.audit_incomplete_streak == 2
    reset = replay(
        plan,
        *events,
        resumed,
        incomplete,
        stopped,
        {**resumed, "added_usd": 2.5, "reset_audit_streak": True},
    )
    assert reset.run_state == "RUNNING"
    assert reset.run_added_usd == 3.5
    assert reset.audit_incomplete_streak == 0
    accepted = replay(plan, *events, {**incomplete, "outcome": "accept"})
    assert accepted.audit_incomplete_streak == 0
    rejected = replay(plan, *events, {**incomplete, "outcome": "reject"})
    assert rejected.audit_incomplete_streak == 0


def test_reset_marker_and_completed_state_end_the_active_run() -> None:
    plan = task_list()
    assert replay(plan).run_state == "AWAITING_APPROVAL"
    assert replay(plan, START).is_unfinished(current_run_exists=True)
    assert not replay(plan, START).is_unfinished(current_run_exists=False)
    interrupted = {
        "type": "RUN_STOPPED",
        "state": "STOPPED_INTERRUPTED",
        "reason": None,
    }
    assert replay(plan, START, interrupted).is_unfinished(current_run_exists=True)
    reset = replay(plan, START, interrupted, {"type": "RUN_RESET"})
    assert reset.run_reset
    assert not reset.is_unfinished(current_run_exists=True)
    done = replay(plan, START, {**interrupted, "state": "DONE"})
    assert done.run_state == "DONE"
    assert not done.is_unfinished(current_run_exists=True)
