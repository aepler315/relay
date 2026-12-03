from hashlib import sha256
from pathlib import Path

import pytest
from test_lifecycle import _NOW as NOW
from test_lifecycle import _cli, _git, _seed_run, _tasks
from test_lifecycle import repo as repo

from relay.state.events import (
    AddedAuditTest,
    AttemptDiscarded,
    AttemptStarted,
    AuditDone,
    Event,
    StandingFinding,
    read_events,
)


def test_resume_recovers_final_rejection_and_removes_only_orphan_tests(
    repo: Path,
) -> None:
    path = "tests/acceptance/test_standing.py"
    body = b"assert False\n"
    events = _seed_run(
        repo,
        AttemptStarted(ts=NOW, task="T-1", attempt_seq=1, tier="standard"),
        AuditDone(
            ts=NOW,
            task="T-1",
            attempt_seq=1,
            outcome="reject",
            added_audit_tests=[
                AddedAuditTest(path=path, sha256=sha256(body).hexdigest())
            ],
            standing_findings=[
                StandingFinding(refs=["S-1"], claim="Feature gap", path=path)
            ],
        ),
    )
    directory = repo / ".relay/acceptance/T-1"
    standing = directory / path
    standing.write_bytes(body)
    orphan = standing.with_name("test_unrecorded.py")
    orphan.write_bytes(body)
    verification = repo.with_name("project.relay-wt") / "123abc" / "T-1-a1-verify-1"
    _git(repo, "worktree", "add", "--detach", str(verification), "relay/integration")

    _cli("resume")

    journal = read_events(events).records
    failed, parked = journal[3:5]
    assert failed.type == "ATTEMPT_FAILED" and failed.next_tier is None
    assert failed.reason == "audit_rejected"
    assert failed.lesson == f"Audit: Feature gap [S-1], failing test {path}"
    assert parked.type == "TASK_PARKED" and parked.park_reason == "attempts_exhausted"
    assert not any(event.type == "ATTEMPT_DISCARDED" for event in journal)
    task = _tasks(repo).tasks[0]
    assert (task.status, task.cycle_standard, task.audit_rejections) == ("parked", 1, 1)
    assert standing.read_bytes() == body
    assert not orphan.exists()
    assert not verification.exists()


@pytest.mark.parametrize("discarded", [False, True])
def test_resume_finishes_provider_stop_once_before_resetting_streak(
    repo: Path, discarded: bool
) -> None:
    attempt = AttemptStarted(ts=NOW, task="T-1", attempt_seq=1, tier="standard")
    incomplete = AuditDone(
        ts=NOW,
        task="T-1",
        attempt_seq=1,
        outcome="incomplete",
        added_audit_tests=[],
        standing_findings=[],
    )
    records: list[Event] = [attempt, incomplete, incomplete]
    if discarded:
        records.append(
            AttemptDiscarded(ts=NOW, task="T-1", attempt_seq=1, reason="infra")
        )
    events = _seed_run(repo, *records)

    resumed = _cli("resume")

    assert "STOPPED_INFRA (audit_provider_broken)" in resumed.output
    recovered = read_events(events).records
    assert sum(event.type == "ATTEMPT_DISCARDED" for event in recovered) == 1
    assert recovered[-2].type == "ATTEMPT_DISCARDED" and recovered[-2].reason == "infra"
    assert (
        recovered[-1].type == "RUN_STOPPED"
        and recovered[-1].reason == "audit_provider_broken"
    )
    assert all(event.type != "RUN_RESUMED" for event in recovered)

    _cli("resume")

    resumed_event = read_events(events).records[len(recovered)]
    assert resumed_event.type == "RUN_RESUMED" and resumed_event.reset_audit_streak
