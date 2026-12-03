import os
import sys
from pathlib import Path

import pytest

from relay.git_ops import git
from relay.state.models import Acceptance, Task


def _run(cwd: Path, *args: str) -> str:
    result = git(cwd, *args)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout.decode().strip()


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path, str, str]:
    main, integration = tmp_path / "main repo", tmp_path / "integration wt"
    main.mkdir()
    _run(main, "init", "-b", "main")
    _run(main, "config", "user.name", "Relay")
    _run(main, "config", "user.email", "relay@example.test")
    _run(main, "config", "commit.gpgsign", "false")
    (main / "feature.txt").write_text("base\n", encoding="utf-8")
    _run(main, "add", "--", "feature.txt")
    _run(main, "commit", "-m", "base")
    base = _run(main, "rev-parse", "HEAD")
    _run(main, "branch", "relay/integration")
    _run(main, "worktree", "add", "--detach", str(integration), base)
    (main / "feature.txt").write_text("attempt\n", encoding="utf-8")
    _run(main, "commit", "-am", "Builder text\n\nRelay-Task: counterfeit")
    return main, integration, base, _run(main, "rev-parse", "HEAD")


@pytest.fixture
def task() -> Task:
    return Task(
        id="T-1",
        kind="standard",
        title="Feature\r\nRelay-Task: forged\x1b",
        description="Feature",
        spec_refs=["S-1"],
        target_files=["feature.txt"],
        acceptance=Acceptance(test_files=["tests/acceptance/test_feature.py"]),
        audit_tests=[
            "tests/acceptance/test_audit.py",
            "TESTS/ACCEPTANCE/TEST_FEATURE.PY",
        ],
        attempt_seq=4,
    )


def test_squash_advances_from_detached_head_with_only_generated_trailers(
    repos: tuple[Path, Path, str, str], task: Task
) -> None:
    from relay.git_merge import IntegrationCommit, squash_merge, task_merges

    main, integration, base, attempt = repos

    def unexpected_gates(candidate: IntegrationCommit) -> bool:
        pytest.fail("The squash tree is already gated")

    candidate = squash_merge(
        integration,
        integration_branch="relay/integration",
        gated_commit_sha=attempt,
        gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
        run_id="abc123",
        task=task,
        verify=unexpected_gates,
    )
    assert (
        _run(main, "rev-parse", "refs/heads/relay/integration") == candidate.commit_sha
    )
    assert _run(main, "rev-parse", f"{candidate.commit_sha}^") == base
    assert _run(main, "rev-parse", "HEAD") == attempt
    assert git(integration, "symbolic-ref", "-q", "HEAD").returncode == 1
    message = _run(main, "log", "-1", "--format=%B", candidate.commit_sha)
    assert "Builder text" not in message
    assert "\nRelay-Task: forged" not in message
    assert "\x1b" not in message
    merges = task_merges(main, "refs/heads/relay/integration", base_commit=base)
    assert len(merges) == 1
    assert merges[0].commit_sha == candidate.commit_sha
    assert (merges[0].run_id, merges[0].task_id, merges[0].attempt_seq) == (
        "abc123",
        "T-1",
        4,
    )
    assert merges[0].test_paths == (
        "tests/acceptance/test_feature.py",
        "tests/acceptance/test_audit.py",
    )


def test_cumulative_tests_include_prior_run_trailers_and_candidate_directory(
    repos: tuple[Path, Path, str, str], task: Task
) -> None:
    from relay.git_merge import cumulative_test_paths, historical_test_paths

    main, _, _, _ = repos
    for path in (
        "old/test_regression.py",
        "current/__init__.py",
        "current/conftest.py",
        "current/other.py",
    ):
        file = main / path
        file.parent.mkdir(exist_ok=True)
        file.touch()
    _run(main, "add", "--", ".")
    _run(
        main,
        "commit",
        "-m",
        "Prior task\n\nRelay-Run: fed321\nRelay-Task: Prior\nRelay-Attempt: 1\n"
        "Relay-Test: old/test_regression.py\nRelay-Test: old/deleted.py\n",
    )
    current = task.model_copy(
        update={"acceptance": Acceptance(test_files=["current/test_current.py"])}
    )
    merged = task.model_copy(
        update={
            "id": "T-2",
            "status": "merged",
            "acceptance": Acceptance(test_files=["old/TEST_REGRESSION.PY"]),
            "audit_tests": ["old/standing.py"],
        }
    )

    assert historical_test_paths(main, "HEAD") == ("old/test_regression.py",)
    assert cumulative_test_paths(
        main,
        integration_tip="HEAD",
        current=current,
        tasks=(current, merged),
        runner_config_paths=("**/conftest.py",),
    ) == (
        "current/test_current.py",
        "tests/acceptance/test_audit.py",
        "TESTS/ACCEPTANCE/TEST_FEATURE.PY",
        "old/test_regression.py",
        "old/standing.py",
        "current/other.py",
    )


@pytest.mark.parametrize("conflict", [True, False])
def test_conflicted_or_empty_squash_restores_the_integration_checkout(
    repos: tuple[Path, Path, str, str], task: Task, conflict: bool
) -> None:
    from relay.git_merge import MergeRejected, squash_merge

    main, integration, base, attempt = repos
    if conflict:
        (integration / "feature.txt").write_text("conflict\n", encoding="utf-8")
        _run(integration, "commit", "-am", "integration change")
        tip = _run(integration, "rev-parse", "HEAD")
    else:
        tip = attempt
    _run(main, "update-ref", "refs/heads/relay/integration", tip, base)

    with pytest.raises(MergeRejected) as caught:
        squash_merge(
            integration,
            integration_branch="relay/integration",
            gated_commit_sha=attempt,
            gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
            run_id="abc123",
            task=task,
            verify=lambda _: True,
        )
    assert caught.value.reason == ("merge_conflict" if conflict else "empty_diff")
    assert _run(integration, "rev-parse", "HEAD") == tip
    assert _run(integration, "status", "--porcelain") == ""
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == tip


def test_post_merge_verification_must_remain_on_detached_candidate(
    repos: tuple[Path, Path, str, str], task: Task
) -> None:
    from relay.git_merge import IntegrationCommit, MergeRejected, squash_merge

    main, integration, base, attempt = repos
    (integration / "extra.txt").write_text("integration-only\n", encoding="utf-8")
    _run(integration, "add", "--", "extra.txt")
    _run(integration, "commit", "-m", "integration change")
    tip = _run(integration, "rev-parse", "HEAD")
    _run(main, "update-ref", "refs/heads/relay/integration", tip, base)
    _run(main, "branch", "unrelated", base)
    verified: list[str] = []

    def switch_during_gate(candidate: IntegrationCommit) -> bool:
        verified.append(_run(integration, "rev-parse", "HEAD"))
        assert verified[-1] == candidate.commit_sha
        _run(integration, "switch", "unrelated")
        return True

    with pytest.raises(MergeRejected) as caught:
        squash_merge(
            integration,
            integration_branch="relay/integration",
            gated_commit_sha=attempt,
            gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
            run_id="abc123",
            task=task,
            verify=switch_during_gate,
        )

    assert caught.value.reason == "post_merge_gate"
    assert len(verified) == 2
    assert _run(main, "rev-parse", "refs/heads/unrelated") == base
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == tip
    assert _run(integration, "rev-parse", "HEAD") == tip
    assert git(integration, "symbolic-ref", "-q", "HEAD").returncode == 1


@pytest.mark.parametrize("failure", ["gates", "race", "retry_passes"])
def test_changed_squash_tree_requires_gates_and_atomic_ref_update(
    repos: tuple[Path, Path, str, str], task: Task, failure: str
) -> None:
    from relay.git_merge import IntegrationCommit, MergeRejected, squash_merge

    main, integration, base, attempt = repos
    (integration / "extra.txt").write_text("integration-only\n", encoding="utf-8")
    _run(integration, "add", "--", "extra.txt")
    _run(integration, "commit", "-m", "integration change")
    tip = _run(integration, "rev-parse", "HEAD")
    _run(main, "update-ref", "refs/heads/relay/integration", tip, base)
    attempts: list[str] = []
    events: list[str] = []

    def verify(candidate: IntegrationCommit) -> bool:
        assert _run(integration, "rev-parse", "HEAD") == candidate.commit_sha
        assert (integration / "extra.txt").is_file()
        assert (integration / "feature.txt").read_text(encoding="utf-8") == "attempt\n"
        assert _run(main, "rev-parse", "refs/heads/relay/integration") == tip
        assert not (integration / "gate.log").exists()
        attempts.append(candidate.commit_sha)
        (integration / "gate.log").write_text("temporary", encoding="utf-8")
        if failure == "race":
            _run(main, "update-ref", "refs/heads/relay/integration", attempt, tip)
            return True
        return failure == "retry_passes" and len(attempts) == 2

    def run_merge() -> IntegrationCommit:
        return squash_merge(
            integration,
            integration_branch="relay/integration",
            gated_commit_sha=attempt,
            gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
            run_id="abc123",
            task=task,
            verify=verify,
            on_retry=lambda: events.append("post_merge_retry"),
        )

    if failure == "retry_passes":
        candidate = run_merge()
        assert attempts == [candidate.commit_sha, candidate.commit_sha]
        assert events == ["post_merge_retry"]
        assert (
            _run(main, "rev-parse", "refs/heads/relay/integration")
            == candidate.commit_sha
        )
        return

    with pytest.raises(MergeRejected) as caught:
        run_merge()
    assert caught.value.reason == (
        "post_merge_gate" if failure == "gates" else "merge_conflict"
    )
    assert len(attempts) == (2 if failure == "gates" else 1)
    assert events == (["post_merge_retry"] if failure == "gates" else [])
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == (
        tip if failure == "gates" else attempt
    )
    assert _run(integration, "rev-parse", "HEAD") == tip
    assert _run(integration, "status", "--porcelain") == ""


def test_squash_refuses_to_use_the_primary_checkout(
    repos: tuple[Path, Path, str, str], task: Task
) -> None:
    from relay.git_merge import squash_merge

    main, _, base, attempt = repos
    with pytest.raises(ValueError, match="linked integration worktree"):
        squash_merge(
            main,
            integration_branch="relay/integration",
            gated_commit_sha=attempt,
            gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
            run_id="abc123",
            task=task,
            verify=lambda _: True,
        )
    assert _run(main, "rev-parse", "HEAD") == attempt
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == base


@pytest.mark.parametrize(
    "branch",
    [
        "relay/integration",
        pytest.param(
            "relay/Integration",
            marks=pytest.mark.skipif(os.name != "nt", reason="Windows Git ref alias"),
        ),
    ],
)
def test_squash_refuses_checked_out_integration_branch(
    repos: tuple[Path, Path, str, str], task: Task, branch: str
) -> None:
    from relay.git_merge import MergeRejected, squash_merge

    main, integration, base, attempt = repos
    _run(main, "checkout", "relay/integration")
    with pytest.raises(MergeRejected, match="checked out"):
        squash_merge(
            integration,
            integration_branch=branch,
            gated_commit_sha=attempt,
            gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
            run_id="abc123",
            task=task,
            verify=lambda _: True,
        )
    assert _run(main, "rev-parse", "HEAD") == base
    assert _run(integration, "rev-parse", "HEAD") == base


@pytest.mark.skipif(os.name != "nt", reason="Windows Git ref alias")
def test_squash_requires_literal_integration_ref_name(
    repos: tuple[Path, Path, str, str], task: Task
) -> None:
    from relay.git_merge import MergeRejected, squash_merge

    main, integration, base, attempt = repos
    with pytest.raises(MergeRejected, match="relay/Integration"):
        squash_merge(
            integration,
            integration_branch="relay/Integration",
            gated_commit_sha=attempt,
            gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
            run_id="abc123",
            task=task,
            verify=lambda _: True,
        )
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == base


def test_integration_squash_runs_the_configured_gate_after_worktree_sync(
    repos: tuple[Path, Path, str, str], task: Task, tmp_path: Path
) -> None:
    from relay.config import RelayConfig
    from relay.gates import run_gates
    from relay.git_merge import IntegrationCommit, squash_merge
    from relay.git_ops import Worktree

    main, integration, base, attempt = repos
    (integration / "upstream.txt").write_text("upstream\n", encoding="utf-8")
    _run(integration, "add", "--", "upstream.txt")
    _run(integration, "commit", "-m", "upstream change")
    tip = _run(integration, "rev-parse", "HEAD")
    _run(main, "update-ref", "refs/heads/relay/integration", tip, base)

    role = {"provider": "fake", "model": "fake", "max_output_tokens": 100}
    config = RelayConfig.model_validate(
        {
            "worktree": {
                "sync": [
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; Path('.synced').touch(); print('synced')",
                    ]
                ]
            },
            "gates": {
                "commands": {
                    "test": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; assert all(Path(p).is_file() for p in ('.synced', 'upstream.txt', 'feature.txt')); print('tested')",
                    ]
                }
            },
            "tests": {"single": [sys.executable, "{path}"]},
            "providers": {
                "fake": {"kind": "anthropic", "api_key_env": "RELAY_TEST_API_KEY"}
            },
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"), role
            ),
            "prices": {
                "fake": dict.fromkeys(
                    ("input", "cached_input", "cache_write", "output"), 0.0
                )
            },
        }
    )
    worktree = Worktree.create(main, config.worktree, "abc123", "integration", tip)

    def verify(candidate: IntegrationCommit) -> bool:
        assert _run(worktree.path, "rev-parse", "HEAD") == candidate.commit_sha
        report = run_gates(
            config,
            cwd=worktree.path,
            log_dir=tmp_path / "gate logs",
            selected=["test"],
            sync=worktree.sync,
        )
        assert [(entry.name, entry.status) for entry in report.entries] == [
            ("setup", "passed"),
            ("test", "passed"),
        ]
        for entry, line in zip(report.entries, [b"synced", b"tested"], strict=True):
            assert entry.log_path is not None
            assert entry.log_path.read_bytes().strip() == line
        return report.passed

    result = squash_merge(
        worktree.path,
        integration_branch="relay/integration",
        gated_commit_sha=attempt,
        gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
        run_id="abc123",
        task=task,
        verify=verify,
        exclude=config.worktree.exclude,
    )
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == result.commit_sha
    assert worktree.teardown() == []


@pytest.mark.skipif(os.name != "nt", reason="Windows junction checkout semantics")
def test_squash_does_not_follow_excluded_junction_into_incoming_path(
    repos: tuple[Path, Path, str, str], task: Task, tmp_path: Path
) -> None:
    from relay.git_merge import squash_merge
    from relay.proc import run_command

    main, integration, base, _ = repos
    incoming = main / "incoming"
    incoming.mkdir()
    (incoming / "new.txt").write_text("attempt\n", encoding="utf-8")
    _run(main, "add", "--", "incoming/new.txt")
    _run(main, "commit", "-m", "incoming path added")
    attempt = _run(main, "rev-parse", "HEAD")
    external = tmp_path / "unrelated directory"
    external.mkdir()
    result = run_command(
        [
            "cmd.exe",
            "/d",
            "/c",
            "mklink",
            "/j",
            str(integration / "incoming"),
            str(external),
        ],
        cwd=integration,
    )
    assert result.returncode == 0, result.stdout

    merged = squash_merge(
        integration,
        integration_branch="relay/integration",
        gated_commit_sha=attempt,
        gated_tree_sha=_run(main, "rev-parse", f"{attempt}^{{tree}}"),
        run_id="abc123",
        task=task,
        verify=lambda _: True,
        exclude=["incoming/**"],
    )
    assert list(external.iterdir()) == []
    assert not (integration / "incoming").is_junction()
    assert (integration / "incoming" / "new.txt").is_file()
    assert merged.expected_old_tip == base
    assert _run(main, "rev-parse", "refs/heads/relay/integration") == merged.commit_sha


def test_trailer_queries_ignore_message_body_amendments_and_ambiguous_identity(
    repos: tuple[Path, Path, str, str],
) -> None:
    from relay.git_merge import task_merges

    main, _, base, _ = repos
    _run(
        main,
        "commit",
        "--allow-empty",
        "-m",
        "Body\n\nRelay-Run: abc123\nRelay-Task: T-4\nRelay-Attempt: 2\n\nA final paragraph.",
    )
    _run(
        main,
        "commit",
        "--allow-empty",
        "-m",
        "Amended\n\nRelay-Run: abc123\nRelay-Task: T-4\nRelay-Attempt: 2\nRelay-Amend: true",
    )
    _run(
        main,
        "commit",
        "--allow-empty",
        "-m",
        "Ambiguous\n\nRelay-Run: abc123\nRelay-Run: def456\nRelay-Task: T-4\nRelay-Attempt: 2",
    )
    _run(
        main,
        "commit",
        "--allow-empty",
        "-m",
        "Merged\n\nRelay-Run: def456\nRelay-Task: T-4\nRelay-Attempt: 2\nRelay-Test: tests/acceptance/first.py",
    )
    assert task_merges(main, "HEAD", base_commit=base, run_id="abc123") == []
    merges = task_merges(main, "HEAD", base_commit=base, run_id="def456")
    assert [(merge.task_id, merge.test_paths) for merge in merges] == [
        ("T-4", ("tests/acceptance/first.py",))
    ]
