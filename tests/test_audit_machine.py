from pydantic import JsonValue
from test_machine import Checkout, _accept_audit, _builder
from test_machine import checkout as checkout
from test_machine_regressions import _change_main

from relay.ledger import Ledger
from relay.providers.base import ChatResponse, ToolCall, Usage
from relay.providers.fake import FakeProvider
from relay.state.events import AuditDone, WarningEvent, read_events
from relay.state.replay import replay_events


def _turn(name: str, arguments: dict[str, JsonValue]) -> ChatResponse:
    return ChatResponse(
        tool_calls=(ToolCall(id=name, name=name, arguments=arguments),),
        usage=Usage(input=10, output=1),
    )


def _blocker(path: str, ref: str, claim: str) -> dict[str, JsonValue]:
    return {
        "severity": "blocker",
        "refs": [ref],
        "claim": claim,
        "evidence": {"kind": "test", "path": path},
    }


def test_standing_blockers_run_independently_and_share_saved_test(
    checkout: Checkout,
) -> None:
    first = "tests/acceptance/test_first.py"
    second = "tests/acceptance/test_second.py"
    checkout.plan.tasks[0].target_files.append("pyproject.toml")
    edit, finish = _change_main("after")
    builder = FakeProvider(
        [
            edit,
            _turn(
                "write_file",
                {
                    "path": "pyproject.toml",
                    "content": "[tool.ruff.lint]\nselect = []\n",
                },
            ),
            finish,
        ]
    )
    first_body = (
        "from pathlib import Path\n"
        "if Path('main.txt').read_text().strip() != 'after':\n"
        "    raise SystemExit(0)\n"
        "Path('empty').mkdir()\n"
        "Path('tests/__pycache__').mkdir(exist_ok=True)\n"
        "Path('tests/__pycache__/marker').touch()\n"
        "Path('tests/acceptance/helper.py').touch()\n"
        "assert False\n"
    )
    markers = ["empty", "tests/__pycache__/marker", "tests/acceptance/helper.py", first]
    second_body = (
        "from pathlib import Path\n"
        f"if any(Path(p).exists() for p in {markers!r}):\n"
        "    raise SystemExit(0)\n"
        "assert 'select = []' not in Path('pyproject.toml').read_text()\n"
    )
    auditor = FakeProvider(
        [
            _turn("write_audit_test", {"path": first, "content": first_body}),
            _turn("write_audit_test", {"path": second, "content": second_body}),
            _turn(
                "submit_verdict",
                {
                    "verdict": "accept",
                    "findings": [
                        _blocker(first, "S-1", "  Missing\n behavior  "),
                        _blocker(second, "POLICY-RUNNER-CONFIG", "Runner behavior"),
                        _blocker(first, "I-1", "Shared test"),
                    ],
                },
            ),
        ]
    )

    assert checkout.run(builder, auditor) == "STOPPED_ALL_PARKED"

    journal = read_events(checkout.events_path).records
    audit = next(event for event in journal if isinstance(event, AuditDone))
    assert audit.outcome == "reject"
    assert [entry.path for entry in audit.added_audit_tests] == [first, second]
    assert [entry.claim for entry in audit.standing_findings] == [
        "Missing behavior",
        "Runner behavior",
        "Shared test",
    ]
    task = replay_events(checkout.plan, journal).tasks.tasks[0]
    assert task.lessons == [
        f"Audit: Missing behavior [S-1], failing test {first}\n"
        f"Audit: Runner behavior [POLICY-RUNNER-CONFIG], failing test {second}\n"
        f"Audit: Shared test [I-1], failing test {first}"
    ]
    assert (checkout.relay_dir / "acceptance/T-1" / first).read_text() == first_body
    assert checkout.tip == checkout.current.base_commit
    worktrees = (
        checkout.config.worktree.resolved_root(checkout.root) / checkout.current.run_id
    )
    assert not list(worktrees.glob("*-verify*"))


def test_incomplete_audit_retries_in_fresh_session_at_same_commit(
    checkout: Checkout,
) -> None:
    checkout.config.auditor.max_turns = 1
    auditor = FakeProvider(
        [
            ChatResponse(text="No verdict yet", usage=Usage(input=10, output=1)),
            _accept_audit(),
        ]
    )

    assert checkout.run(_builder(), auditor) == "DONE"

    journal = read_events(checkout.events_path).records
    assert [event.outcome for event in journal if isinstance(event, AuditDone)] == [
        "incomplete",
        "accept",
    ]
    assert [
        event.detail
        for event in journal
        if isinstance(event, WarningEvent) and event.code == "audit_incomplete"
    ] == ["turn_cap"]
    assert sum(event.type == "GATES_PASSED" for event in journal) == 1
    calls = Ledger(checkout.run_dir / "ledger.jsonl", checkout.config).snapshot().calls
    sessions = {call.session_id for call in calls if call.role == "auditor"}
    assert len(sessions) == 2


def test_incomplete_threshold_discards_without_merging(checkout: Checkout) -> None:
    checkout.config.auditor.max_turns = 1
    prose = ChatResponse(text="No verdict", usage=Usage(input=10, output=1))

    assert checkout.run(_builder(), FakeProvider([prose, prose])) == "STOPPED_INFRA"

    journal = read_events(checkout.events_path).records
    stopped = journal[-1]
    assert stopped.type == "RUN_STOPPED" and stopped.reason == "audit_provider_broken"
    discarded = journal[-2]
    assert discarded.type == "ATTEMPT_DISCARDED" and discarded.reason == "infra"
    assert checkout.tip == checkout.current.base_commit


def test_incomplete_audit_parks_when_retry_cannot_fit_task_cap(
    checkout: Checkout,
) -> None:
    checkout.config.auditor.max_turns = 1
    checkout.config.caps.attempt_usd = 0.01
    checkout.config.caps.audit_usd = 0.02
    checkout.config.caps.task_usd = 0.03
    auditor = FakeProvider(
        [ChatResponse(text="No verdict", usage=Usage(input=15_000, output=1))]
    )

    assert checkout.run(_builder(), auditor) == "STOPPED_ALL_PARKED"

    journal = read_events(checkout.events_path).records
    assert [event.outcome for event in journal if isinstance(event, AuditDone)] == [
        "incomplete"
    ]
    discarded, parked = journal[-3:-1]
    assert discarded.type == "ATTEMPT_DISCARDED" and discarded.reason == "cap"
    assert parked.type == "TASK_PARKED" and parked.park_reason == "task_cap"
    assert len(auditor.requests) == 1
    assert checkout.tip == checkout.current.base_commit


def test_audit_rounds_escalate_once_and_stop_at_escalated_limit(
    checkout: Checkout,
) -> None:
    checkout.config.retries.fresh_attempts = 3
    checkout.config.retries.audit_rounds = 1
    checkout.config.retries.escalated_attempts = 1
    checkout.plan.tasks[0].target_files.append("fix.txt")
    fix, finish = _change_main("after")
    builder = FakeProvider(
        [
            *_change_main("after"),
            fix,
            _turn(
                "write_file",
                {"path": "fix.txt", "content": "address the first blocker"},
            ),
            finish,
        ]
    )
    first = "tests/acceptance/test_standard.py"
    second = "tests/acceptance/test_escalated.py"
    auditor = FakeProvider(
        [
            _turn(
                "write_audit_test",
                {
                    "path": first,
                    "content": "from pathlib import Path\nassert Path('fix.txt').is_file()\n",
                },
            ),
            _turn(
                "submit_verdict",
                {"verdict": "reject", "findings": [_blocker(first, "S-1", "Gap")]},
            ),
            _turn("write_audit_test", {"path": second, "content": "assert False\n"}),
            _turn(
                "submit_verdict",
                {"verdict": "reject", "findings": [_blocker(second, "S-1", "Gap")]},
            ),
        ]
    )

    assert checkout.run(builder, auditor) == "STOPPED_ALL_PARKED"

    journal = read_events(checkout.events_path).records
    assert [event.tier for event in journal if event.type == "ATTEMPT_STARTED"] == [
        "standard",
        "escalated",
    ]
    assert [
        (event.next_tier, event.reason)
        for event in journal
        if event.type == "ATTEMPT_FAILED"
    ] == [("escalated", "audit_rejected"), (None, "audit_rejected")]
    task = replay_events(checkout.plan, journal).tasks.tasks[0]
    assert (task.cycle_standard, task.cycle_escalated, task.audit_rejections) == (
        1,
        1,
        2,
    )
    assert task.park_reason == "attempts_exhausted"


def test_disqualified_blocker_is_advisory_even_on_reject(checkout: Checkout) -> None:
    path = "tests/acceptance/test_invalid.py"
    auditor = FakeProvider(
        [
            _turn(
                "write_audit_test", {"path": path, "content": "raise SystemExit(3)\n"}
            ),
            _turn(
                "submit_verdict",
                {
                    "verdict": "reject",
                    "findings": [
                        _blocker(path, "S-10", "Unknown clause"),
                        _blocker(path, "S-1", "Bad exit"),
                    ],
                },
            ),
        ]
    )
    checkout.config.tests.disqualify_exit_codes = [3]

    assert checkout.run(_builder(), auditor) == "DONE"

    artifact = checkout.run_dir / "attempts/T-1/1/audit_findings.json"
    assert artifact.is_file()
    assert all(
        code in artifact.read_text()
        for code in ("unresolved_ref", "disqualify_exit_code")
    )
    assert not (checkout.relay_dir / "acceptance/T-1" / path).exists()
