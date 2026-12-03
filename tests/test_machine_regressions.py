import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
import tomli_w
from test_machine import Checkout, _accept_audit, _builder
from test_machine import checkout as checkout

from relay import lifecycle
from relay.config import PriceConfig, RelayConfig
from relay.git_ops import git_checked
from relay.guillotine import FailureRecord
from relay.ledger import Ledger, RoleName
from relay.machine import ProviderFactory
from relay.prompts.builder import render_builder_prefix
from relay.providers.base import ChatResponse, ToolCall, Usage
from relay.providers.fake import FakeProvider
from relay.state.events import RunResumed, read_events
from relay.state.io import atomic_write_json
from relay.state.models import Acceptance, CurrentRun, Task, TaskList
from relay.state.replay import replay_events


def _change_main(value: str) -> list[ChatResponse]:
    return [
        ChatResponse(
            tool_calls=(
                ToolCall(
                    id="write",
                    name="write_file",
                    arguments={"path": "main.txt", "content": f"{value}\n"},
                ),
            ),
            usage=Usage(input=10, output=1),
        ),
        ChatResponse(
            tool_calls=(
                ToolCall(
                    id="finish", name="finish", arguments={"summary": "Edited main"}
                ),
            ),
            usage=Usage(input=12, output=1),
        ),
    ]


def _stage_second_task(
    checkout: Checkout, path: str, *, dependencies: list[str]
) -> Task:
    task = Task(
        id="T-2",
        kind="standard",
        title="Change main again",
        description="Update the value needed by the second test.",
        spec_refs=["S-1"],
        target_files=["main.txt"],
        acceptance=Acceptance(test_files=[path]),
        depends_on=dependencies,
    )
    body = b"from pathlib import Path\nassert Path('main.txt').read_text().strip() == 'breaking'\n"
    live = checkout.relay_dir / "acceptance" / task.id / path
    live.parent.mkdir(parents=True)
    live.write_bytes(body)
    checkout.approval.test_hashes[task.id] = {path: sha256(body).hexdigest()}
    return task


def _assert_second_task_rejected(checkout: Checkout) -> None:
    journal = read_events(checkout.events_path).records
    assert any(
        event.type == "ATTEMPT_FAILED"
        and event.task == "T-2"
        and event.reason == "gate_failed"
        for event in journal
    )
    assert not any(
        event.type in {"GATES_PASSED", "MERGED"} and event.task == "T-2"
        for event in journal
    )
    assert git_checked(checkout.root, "show", f"{checkout.tip}:main.txt") == b"after\n"


def _write_live_config_and_plan(checkout: Checkout) -> None:
    (checkout.root / "relay.toml").write_text(
        tomli_w.dumps(checkout.config.model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    atomic_write_json(checkout.relay_dir / "tasks.json", checkout.plan)


def _live_run(checkout: Checkout) -> Checkout:
    return replace(
        checkout,
        current=CurrentRun.model_validate_json(
            (checkout.relay_dir / "current_run.json").read_bytes()
        ),
    )


def _factory(provider: FakeProvider) -> ProviderFactory:
    def factory(config: RelayConfig, role: RoleName) -> FakeProvider:
        if role == "auditor":
            return FakeProvider([_accept_audit()])
        return provider

    return factory


def test_cumulative_batch_gates_catch_regression_of_merged_task(
    checkout: Checkout,
) -> None:
    task = _stage_second_task(checkout, "tests/acceptance/t2.py", dependencies=["T-1"])
    checkout.plan.tasks.append(task)
    checkout.config.tests.batch = [
        sys.executable,
        "-c",
        "import runpy, sys; print('batch:', *sys.argv[1:]); "
        "[runpy.run_path(path) for path in sys.argv[1:]]",
        "{paths}",
    ]
    provider = FakeProvider([*_change_main("after"), *_change_main("breaking")])

    assert checkout.run(provider) == "STOPPED_ALL_PARKED"

    _assert_second_task_rejected(checkout)
    record = FailureRecord.model_validate_json(
        (checkout.run_dir / "attempts/T-2/1/failure_record.json").read_bytes()
    )
    assert record.raw_log_path is not None
    log = Path(record.raw_log_path).read_text(encoding="utf-8")
    assert "batch:" in log and "tests/acceptance/t1.py" in log


def test_run_with_new_test_directory_keeps_prior_run_trailer_tests(
    checkout: Checkout,
) -> None:
    _write_live_config_and_plan(checkout)
    lifecycle.approve(checkout.root)
    assert (
        lifecycle.run(checkout.root, provider_factory=_factory(_builder())).state
        == "DONE"
    )
    old_merge = checkout.tip
    old_run = _live_run(checkout)
    checkout.config.policy.protected_paths.append("verification/")
    task = _stage_second_task(checkout, "verification/t2.py", dependencies=[])
    checkout.plan = TaskList(greenfield=False, tasks=[task])
    _write_live_config_and_plan(checkout)
    lifecycle.approve(checkout.root)

    result = lifecycle.run(
        checkout.root,
        allow_diverged_integration=True,
        provider_factory=_factory(FakeProvider(_change_main("breaking"))),
    )

    assert result.state == "STOPPED_ALL_PARKED"
    next_run = _live_run(checkout)
    assert next_run.current.run_id != old_run.current.run_id
    assert next_run.tip == old_merge
    _assert_second_task_rejected(next_run)


def test_exact_call_one_budget_uses_integration_blob_before_worktree(
    checkout: Checkout,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = checkout.root
    branch = checkout.current.integration_branch
    git_checked(root, "switch", branch)
    (root / "main.txt").write_bytes(b"before\n" + b"x" * 12_000)
    git_checked(root, "add", "--", "main.txt")
    git_checked(root, "commit", "-qm", "Changes on integration branch")
    git_checked(root, "switch", "main")
    assert (root / "main.txt").read_text(encoding="utf-8") == "before\n"
    config = checkout.config
    config.roles.auditor.model = "fake-auditor"
    config.prices["fake-auditor"] = config.prices["fake"]
    config.prices["fake"] = PriceConfig(
        input=1000, output=0, cached_input=0, cache_write=0
    )
    prefix = render_builder_prefix(checkout.relay_dir, config)
    # Allow 1000 task-context tokens beyond the prefix, less than the 4000-token
    # integration-only blob and more than the task block from the main checkout.
    config.caps.run_usd = ((len(prefix.prefix.encode("utf-8")) + 2) // 3) / 1000 + 1
    config.caps.attempt_usd = 20
    config.caps.task_usd = 30
    provider = FakeProvider([])
    _write_live_config_and_plan(checkout)
    lifecycle.approve(root)

    result = lifecycle.run(
        root, allow_diverged_integration=True, provider_factory=_factory(provider)
    )

    assert result.state == "STOPPED_CAP"
    checkout = _live_run(checkout)
    records = read_events(checkout.events_path).records
    assert [event.type for event in records] == ["RUN_STARTED", "RUN_STOPPED"]
    assert not (checkout.run_dir / "ledger.jsonl").exists()
    assert not (checkout.run_dir / "logs").exists()
    assert not provider.requests
    assert b"T-1-a1" not in git_checked(root, "worktree", "list", "--porcelain")

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("process lost before scheduling")

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "run_task_loop", crash)
        with pytest.raises(RuntimeError, match="process lost"):
            lifecycle.resume(root, add_usd=15, provider_factory=_factory(provider))
    topup = read_events(checkout.events_path).records[-1]
    assert isinstance(topup, RunResumed) and topup.added_usd == 15

    lost = FakeProvider([httpx.ReadError("stream lost")])
    assert (
        lifecycle.resume(root, provider_factory=_factory(lost)).state == "STOPPED_INFRA"
    )
    charged = Ledger(checkout.run_dir / "ledger.jsonl", config).snapshot()
    assert len(charged.calls) == 1 and charged.calls[0].status == "pending"

    assert (
        lifecycle.resume(
            root, provider_factory=_factory(FakeProvider(_change_main("after")))
        ).state
        == "DONE"
    )
    state = replay_events(checkout.plan, read_events(checkout.events_path).records)
    assert state.run_added_usd == 15
    assert state.tasks.tasks[0].attempt_seq == 2
