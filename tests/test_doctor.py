import tomllib
from datetime import UTC, datetime
from pathlib import Path
from sys import executable
from typing import Any

import pytest
import tomli_w
from test_lifecycle import _cli, _git, _seed_run
from test_lifecycle import repo as repo

from relay.state.events import AttemptStarted, RunReset, append_event
from relay.state.io import atomic_write_json
from relay.state.lock import repo_lock
from relay.state.models import TaskList

_NOW = datetime(2026, 12, 2, tzinfo=UTC)


def _config(root: Path) -> dict[str, Any]:
    return tomllib.loads((root / "relay.toml").read_text(encoding="utf-8"))


def _write_config(root: Path, config: dict[str, Any]) -> None:
    (root / "relay.toml").write_text(tomli_w.dumps(config), encoding="utf-8")


def test_doctor_before_init_leaves_unborn_checkout_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")

    result = _cli("doctor")

    assert result.exit_code == 0, result.output
    assert "HEAD" in result.output and "initial commit" in result.output
    assert "relay init" in result.output
    assert "Scratch worktree checks skipped" in result.output
    assert not (tmp_path / ".relay").exists()
    assert not (tmp_path / "relay.toml").exists()


def test_doctor_reports_missing_git_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = _cli("doctor")

    assert result.exit_code == 1, result.output
    assert "Git checkout" in result.output
    assert not (tmp_path / ".relay").exists()


def test_doctor_reports_configuration_and_ignore_warnings(repo: Path) -> None:
    config = _config(repo)
    roles = config["roles"]
    roles["builder"]["model"] = "claude-sonnet-4-6"
    roles["auditor"]["model"] = "anthropic/claude-opus-4-6"
    config["prices"]["claude-sonnet-4-6"] = dict.fromkeys(
        ("input", "cached_input", "cache_write", "output"), 0.0
    )
    config["prices"]["anthropic/claude-opus-4-6"] = config["prices"]["offline"]
    config["worktree"] = {"exclude": [".relay", ".relay/logs/**"]}
    config["policy"] = {"protected_paths": ["relay.toml"]}
    config["caps"] = {"task_usd": 1.0}
    _write_config(repo, config)
    (repo / ".relay/.gitignore").write_text(
        "runs/\nplan/\ncurrent_run.json\n", encoding="utf-8"
    )

    result = _cli("doctor")

    assert result.exit_code == 0, result.output
    assert "share a model family" in result.output
    assert "claude-sonnet-4-6" in result.output and "all-zero prices" in result.output
    assert "worktree.bootstrap and worktree.sync are both empty" in result.output
    assert "tests.disqualify_patterns and tests.disqualify_exit_codes" in result.output
    assert (
        "policy.protected_paths" in result.output
        and "worktree.exclude" in result.output
    )
    assert ".relay/relay.lock is not git-ignored" in result.output
    for ignored in ("runs", "plan", "current_run.json"):
        assert f".relay/{ignored} is not git-ignored" not in result.output
    assert "caps.task_usd" in result.output and "$3.00" in result.output
    assert not (repo / ".relay/relay.lock").exists()


def test_doctor_validates_required_model_prices(repo: Path) -> None:
    config = _config(repo)
    del config["prices"]["offline"]
    _write_config(repo, config)

    result = _cli("doctor")

    assert result.exit_code == 1, result.output
    assert "has no price entry" in result.output
    assert "Scratch worktree checks skipped" in result.output


def test_doctor_reports_missing_api_key_without_live_requests(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(repo)
    config["providers"]["fake"] = {
        "kind": "anthropic",
        "api_key_env": "RELAY_DOCTOR_TEST_API_KEY",
    }
    monkeypatch.delenv("RELAY_DOCTOR_TEST_API_KEY", raising=False)
    _write_config(repo, config)

    result = _cli("doctor")

    assert result.exit_code == 1, result.output
    assert "RELAY_DOCTOR_TEST_API_KEY" in result.output
    assert "Model reachability skipped" in result.output and "--live" in result.output


def test_doctor_live_checks_each_provider_model_pair_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay.config import ProviderConfig
    from relay.providers import registry

    config = _config(repo)
    config["providers"]["fake"] = {
        "kind": "anthropic",
        "api_key_env": "RELAY_DOCTOR_TEST_API_KEY",
    }
    config["roles"]["auditor"]["model"] = "second"
    config["prices"]["second"] = config["prices"]["offline"]
    monkeypatch.setenv("RELAY_DOCTOR_TEST_API_KEY", "secret-test-value")
    _write_config(repo, config)
    checks: list[str] = []

    def check_model(provider: ProviderConfig, model: str) -> None:
        checks.append(model)
        if model == "second":
            raise RuntimeError("model unavailable")

    monkeypatch.setattr(registry, "check_model", check_model)

    assert _cli("doctor").exit_code == 0
    assert checks == []

    result = _cli("doctor", "--live")

    assert result.exit_code == 1, result.output
    assert checks == ["offline", "second"]
    assert "fake/offline is reachable" in result.output
    assert "fake/second" in result.output and "model unavailable" in result.output
    assert "secret-test-value" not in result.output


def test_doctor_greenfield_warns_about_relative_bootstrap_executable(
    repo: Path,
) -> None:
    _git(repo, "rm", "feature.py")
    _git(repo, "commit", "-qm", "Only project metadata")
    config = _config(repo)
    config["worktree"] = {
        "bootstrap": [
            [executable, "-c", "raise SystemExit(77)"],
            ["./scripts/bootstrap"],
        ]
    }
    _write_config(repo, config)

    result = _cli("doctor")

    assert result.exit_code == 0, result.output
    assert "greenfield" in result.output
    assert "./scripts/bootstrap" in result.output and "worktree.sync" in result.output
    bootstrap_warning = next(
        line for line in result.output.splitlines() if "./scripts/bootstrap" in line
    )
    assert executable not in bootstrap_warning
    assert "failed" not in result.output


def test_doctor_greenfield_still_checks_host_bootstrap_executables(repo: Path) -> None:
    _git(repo, "rm", "feature.py")
    _git(repo, "commit", "-qm", "Only project metadata")
    config = _config(repo)
    config["worktree"] = {"bootstrap": [["unavailable-relay-doctor-bootstrap"]]}
    _write_config(repo, config)

    result = _cli("doctor")

    assert result.exit_code == 1, result.output
    assert "unavailable-relay-doctor-bootstrap" in result.output
    assert "Scratch worktree checks skipped for a greenfield checkout" in result.output


def test_doctor_reports_checked_out_integration_branch(repo: Path) -> None:
    _git(repo, "checkout", "-qb", "relay/integration")

    result = _cli("doctor")

    assert result.exit_code == 1, result.output
    assert "Integration branch relay/integration is checked out" in result.output


def test_doctor_scratch_runs_bootstrap_sync_and_gates_in_an_isolated_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(repo, "tag", "v1.0")
    _git(repo, "commit", "--allow-empty", "-qm", "Second commit")
    config = _config(repo)
    config["worktree"] = {
        "bootstrap": [
            [executable, "-c", "from pathlib import Path; Path('boot').touch()"]
        ],
        "sync": [
            [
                executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "assert Path('boot').exists(); Path('synced').touch()"
                ),
            ]
        ],
    }
    config["gates"]["commands"]["check"] = [
        executable,
        "-c",
        (
            "from pathlib import Path; import os, subprocess; "
            "assert 'FAKE_KEY' not in os.environ; "
            "assert Path('synced').exists(); "
            "assert Path('feature.py').read_text() == 'value = 1\\n'; "
            "assert subprocess.check_output(['git', 'describe', '--tags', 'HEAD^'], text=True).strip() == 'v1.0'; "
            "common = subprocess.check_output(['git', 'rev-parse', '--git-common-dir'], text=True); "
            f"assert Path(common.strip()).resolve() != Path({str(repo / '.git')!r}).resolve()"
        ),
    ]
    _write_config(repo, config)
    (repo / "feature.py").write_text("local edits\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_KEY", "secret-test-value")
    worktrees = _git(repo, "worktree", "list", "--porcelain")

    with repo_lock(repo):
        result = _cli("doctor")

    assert result.exit_code == 0, result.output
    assert "Scratch worktree bootstrap, sync, and gates passed" in result.output
    assert (repo / "feature.py").read_text(encoding="utf-8") == "local edits\n"
    assert not (repo / "boot").exists() and not (repo / "synced").exists()
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees


def test_doctor_reports_missing_runner_and_failed_gate(repo: Path) -> None:
    config = _config(repo)
    config["gates"]["commands"]["check"] = [
        executable,
        "-c",
        "print('gate failure detail'); raise SystemExit(12)",
    ]
    config["tests"]["batch"] = ["unavailable-relay-doctor-runner", "{paths}"]
    _write_config(repo, config)

    result = _cli("doctor")

    assert result.exit_code == 1, result.output
    assert "unavailable-relay-doctor-runner" in result.output
    assert "check" in result.output and "gate failure detail" in result.output


def test_doctor_fix_rolls_forward_reset_and_partial_promotion_and_sweeps_trash(
    repo: Path,
) -> None:
    events = _seed_run(repo, RunReset(ts=_NOW))
    with events.open("ab") as stream:
        stream.write(b'{"type":')
    relay = repo / ".relay"
    staging = relay / "plan/staging"
    staging.mkdir(parents=True)
    (relay / "plan/promote.json").write_text("{}", encoding="utf-8")
    (staging / "SPEC.md").write_bytes(b"S-1 Promoted specification\n")
    (relay / "SPEC.md").write_bytes((staging / "SPEC.md").read_bytes())
    (staging / "INVARIANTS.md").write_bytes(b"I-1 Promoted invariant\n")
    (staging / "REPO_MAP.md").write_bytes(b"Promoted map\n")
    (staging / "tasks.json").write_bytes((relay / "tasks.json").read_bytes())
    accepted = Path("T-1/tests/acceptance/test_feature.py")
    (staging / "acceptance" / accepted).parent.mkdir(parents=True)
    (staging / "acceptance" / accepted).write_bytes(b"assert 42 == 42\n")
    stale = relay / "acceptance/stale/old.py"
    stale.parent.mkdir()
    stale.write_bytes(b"# stale")
    trash = repo.with_name(f"{repo.name}.relay-wt") / "_trash/leaked"
    trash.mkdir(parents=True)
    _git(repo, "branch", "relay/123abc/T-1-a9")

    with repo_lock(repo):
        result = _cli("doctor")
        assert result.exit_code == 0, result.output
        assert "Plan promotion is pending" in result.output
        assert "RUN_RESET is pending" in result.output
        assert "incomplete JSONL record" in result.output
        assert "T-1-a9" in result.output and str(trash.parent) in result.output
        locked = _cli("doctor", "--fix")
        assert locked.exit_code == 1 and "relay.lock" in locked.output
        assert trash.exists() and staging.exists() and stale.exists()

    fixed = _cli("doctor", "--fix")

    assert fixed.exit_code == 0, fixed.output
    assert not (relay / "current_run.json").exists()
    assert not (relay / "plan/promote.json").exists()
    assert not staging.exists() and not stale.parent.exists()
    assert (relay / "acceptance" / accepted).read_bytes() == b"assert 42 == 42\n"
    assert (relay / "INVARIANTS.md").read_bytes() == b"I-1 Promoted invariant\n"
    assert (relay / "REPO_MAP.md").read_bytes() == b"Promoted map\n"
    assert not trash.exists()
    assert "T-1-a9" not in _git(repo, "branch", "--list")
    assert "relay/integration" in _git(repo, "branch", "--list")
    assert _cli("doctor", "--fix").exit_code == 0


def test_doctor_fix_preserves_owned_attempt_branch_without_registered_worktree(
    repo: Path,
) -> None:
    events = _seed_run(repo)
    append_event(
        events, AttemptStarted(ts=_NOW, task="T-1", attempt_seq=1, tier="standard")
    )
    _git(repo, "branch", "relay/123abc/T-1-a1")
    _git(repo, "branch", "relay/123abc/T-1-a2")

    result = _cli("doctor", "--fix")

    assert result.exit_code == 0, result.output
    branches = _git(repo, "branch", "--list")
    assert "relay/123abc/T-1-a1" in branches
    assert "relay/123abc/T-1-a2" not in branches


def test_doctor_fix_promotes_acceptance_paths_that_change_between_files_and_directories(
    repo: Path,
) -> None:
    relay = repo / ".relay"
    live = relay / "acceptance/T-1"
    staged = relay / "plan/staging"
    directory_becomes_file = "tests/acceptance/group.py"
    file_becomes_directory = "tests/acceptance/runner.py"
    old_nested = live / directory_becomes_file / "test_old.py"
    old_nested.parent.mkdir(parents=True)
    old_nested.write_bytes(b"old nested test\n")
    (live / file_becomes_directory).write_bytes(b"old standalone test\n")
    new_nested = f"{file_becomes_directory}/test_nested.py"
    tasks = TaskList.model_validate_json((relay / "tasks.json").read_bytes())
    tasks.tasks[0].acceptance.test_files = [directory_becomes_file, new_nested]
    atomic_write_json(staged / "tasks.json", tasks)
    for name in ("SPEC.md", "INVARIANTS.md", "REPO_MAP.md"):
        (staged / name).write_bytes(b"plan document\n")
    for name in (directory_becomes_file, new_nested):
        target = staged / "acceptance/T-1" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"new test\n")
    atomic_write_json(relay / "plan/promote.json", {})

    result = _cli("doctor", "--fix")

    assert result.exit_code == 0, result.output
    assert (live / directory_becomes_file).read_bytes() == b"new test\n"
    assert (live / new_nested).read_bytes() == b"new test\n"
    assert not (relay / "plan/promote.json").exists()


def test_doctor_reads_plan_ledger_tail_and_leaks_before_config_exists(
    repo: Path,
) -> None:
    (repo / "relay.toml").unlink()
    ledger = repo / ".relay/plan/ledger.jsonl"
    ledger.parent.mkdir()
    ledger.write_bytes(b'{"call_id":')
    trash = repo.with_name(f"{repo.name}.relay-wt") / "_trash/leaked"
    trash.mkdir(parents=True)
    _git(repo, "branch", "relay/123abc/T-1-a1")

    result = _cli("doctor")

    assert result.exit_code == 0, result.output
    assert (
        "incomplete JSONL record" in result.output and "ledger.jsonl" in result.output
    )
    assert "relay/123abc/T-1-a1" in result.output and str(trash.parent) in result.output
    assert not (repo / ".relay/relay.lock").exists()
    assert ledger.read_bytes() == b'{"call_id":'
