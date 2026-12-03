"""Authorize human-edited tests and update merged tests through the gates."""

from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG

from relay._git_fs import first_link, is_link, walk_directories
from relay.config import RelayConfig
from relay.gates import run_gates
from relay.git_merge import commit_test_amendment, cumulative_test_paths
from relay.git_ops import Worktree, git_checked, tracked_tree_paths
from relay.lifecycle import (
    _head_for_run,
    _integration_tip,
    _mutating,
    _Plan,
    _read_approval,
    _verify_run_plan,
)
from relay.recovery import provider_key_names, restore_integration
from relay.run_state import RunJournal
from relay.state.events import TestAmended, TestAmendment
from relay.state.io import atomic_write_json
from relay.state.models import Approval, Task, TaskList
from relay.state.replay import ReplayState
from relay.tools.paths import PathPolicy, is_test_argument_path


def _staged_tests(root: Path, task: Task, *, unfinished: bool) -> dict[str, bytes]:
    root = root.resolve(strict=True)
    task_dir = root / ".relay" / "acceptance" / task.id
    paths = [*task.acceptance.test_files, *task.audit_tests]
    expected = {path.casefold(): path for path in paths}
    actual: dict[str, Path] = {}
    try:
        link = first_link(root, task_dir)
    except FileNotFoundError:
        pass
    else:
        if link != task_dir or is_link(task_dir) or not task_dir.is_dir():
            raise ValueError(f"Unsafe staged test directory for {task.id}: {task_dir}")
        policy = PathPolicy(task_dir)
        for directory, dirs, files in walk_directories(task_dir):
            if len({name.casefold() for name in [*dirs, *files]}) != len(dirs) + len(
                files
            ):
                raise ValueError(
                    f"Unsafe or case-colliding staged test entries in {directory}"
                )
            for name in dirs:
                if is_link(directory / name):
                    raise ValueError(
                        f"Staged test directory uses a link: {directory / name}"
                    )
            for name in files:
                file = directory / name
                path = file.relative_to(task_dir).as_posix()
                inspected = policy.inspect(path)
                key = inspected.lexical.casefold()
                if (
                    inspected.hidden
                    or key != inspected.resolved.casefold()
                    or not is_test_argument_path(inspected.lexical)
                    or not S_ISREG(file.lstat().st_mode)
                    or key in actual
                ):
                    raise ValueError(
                        f"Unsafe or case-colliding staged test path: {path}"
                    )
                actual[key] = inspected.path
    if len(expected) != len(paths) or actual.keys() != expected.keys():
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        details = [
            *(f"missing {expected[key]}" for key in missing),
            *(
                f"unexpected {actual[key].relative_to(task_dir).as_posix()}"
                for key in extra
            ),
        ]
        if len(expected) != len(paths):
            details.append("case-colliding planned test paths")
        recovery = (
            " Run `relay resume` to reconcile an interrupted audit or remove the orphan file."
            if unfinished and extra
            else ""
        )
        raise ValueError(
            f"Staged test file set differs for {task.id} ({', '.join(details)}).{recovery}"
        )
    return {name: actual[key].read_bytes() for key, name in expected.items()}


def _test_changes(
    task: Task,
    approval: Approval,
    hashes: Mapping[str, str],
    run: RunJournal | None,
    replay: ReplayState | None,
) -> list[TestAmendment]:
    old_hashes = dict(approval.test_hashes.get(task.id, {}))
    if replay is not None:
        old_hashes.update(replay.audit_test_hashes.get(task.id, {}))
    if run is not None and run.unfinished:
        # If the event survived a crash before replacing approval.json, its
        # hash already describes the previous amendment.
        for event in run.journal.records:
            if isinstance(event, TestAmended) and event.task == task.id:
                old_hashes.update(
                    (change.path, change.new_hash) for change in event.changes
                )
    changes = []
    for path, new_hash in hashes.items():
        old_hash = old_hashes.get(path)
        if old_hash is None:
            raise ValueError(
                f"No recorded hash for {task.id} test {path}. Run `relay approve` or `relay resume`."
            )
        if old_hash != new_hash:
            changes.append(
                TestAmendment(path=path, old_hash=old_hash, new_hash=new_hash)
            )
    return changes


def _amend_merged(
    root: Path,
    config: RelayConfig,
    run: RunJournal,
    task: Task,
    tasks: TaskList,
    test_bytes: Mapping[str, bytes],
    *,
    force: bool,
) -> list[str]:
    _head_for_run(root, config)
    tip = _integration_tip(root, config)
    if tip is None:
        raise ValueError(
            f"Integration branch is missing: {run.current.integration_branch}"
        )
    keys = provider_key_names(config)
    log_dir = run.directory / "logs"
    integration = restore_integration(root, config, run) or Worktree.create(
        root,
        config.worktree,
        run.current.run_id,
        "integration",
        tip,
        api_key_envs=keys,
        log_path=log_dir / "amendment-bootstrap.log",
    )
    messages = []

    def verify(parent: str, tree: str) -> None:
        paths = cumulative_test_paths(
            integration.path,
            integration_tip=parent,
            candidate=tree,
            current=task,
            tasks=tasks.tasks,
            api_key_envs=keys,
            include_directory_tests=False,
        )
        result = run_gates(
            config,
            cwd=integration.path,
            log_dir=log_dir,
            test_paths=paths,
            batch=True,
            sync=integration.sync,
            tracked_test_paths=tracked_tree_paths(
                integration.path, tree, api_key_envs=keys
            ),
        )
        failure = result.first_failure
        if failure is None:
            tracked_edits = git_checked(
                integration.path,
                "diff",
                "--ignore-submodules=none",
                "--no-ext-diff",
                "--name-only",
                tree,
                "--",
                api_key_envs=keys,
            )
            if not tracked_edits:
                return
            notice = f"Tracked files changed during verification for {task.id}."
        else:
            notice = (
                f"Test amendment for {task.id} failed {failure.name} ({failure.error})."
            )
            scrubbed = result.scrubbed_first_failure
            if scrubbed is not None and scrubbed.output:
                notice += f"\n{scrubbed.output}"
        if not force:
            raise ValueError(notice)
        messages.append(f"Proceeding with `--force`. {notice}")

    try:
        commit_test_amendment(
            integration,
            integration_branch=run.current.integration_branch,
            run_id=run.current.run_id,
            task=task,
            test_bytes=test_bytes,
            verify=verify,
        )
    finally:
        if not run.unfinished:
            messages.extend(warning.detail for warning in integration.teardown())
    return messages


def amend_test(root: Path, task_id: str, *, force: bool = False) -> list[str]:
    """Amend known test files under the lock without changing the approved plan."""
    with _mutating(root) as (config, run):
        plan = _Plan.read(root)
        digest = plan.digest
        approval = _read_approval(root, digest)
        if run is not None and run.unfinished:
            _verify_run_plan(config, plan, run)
        current = run if run is not None and run.current.plan_hash == digest else None
        replay = current.replay(plan.tasks) if current is not None else None
        tasks = replay.tasks if replay is not None else plan.tasks
        task = next((task for task in tasks.tasks if task.id == task_id), None)
        if task is None:
            raise ValueError(f"Unknown task {task_id!r}")
        unfinished = current is not None and current.unfinished
        if task.status in {"running", "auditing"} or (
            unfinished
            and any(other.status in {"running", "auditing"} for other in tasks.tasks)
        ):
            raise ValueError(
                "An attempt is still active or interrupted. Run `relay resume` before amending tests."
            )
        if task.status == "merged":
            if current is None:
                raise ValueError(
                    f"Amending merged task {task_id} requires its current_run.json."
                )
            _verify_run_plan(config, plan, current)

        test_bytes = _staged_tests(root, task, unfinished=unfinished)
        hashes = {path: sha256(data).hexdigest() for path, data in test_bytes.items()}
        changes = _test_changes(task, approval, hashes, current, replay)
        messages = []
        if task.status == "merged":
            assert current is not None
            messages = _amend_merged(
                root, config, current, task, tasks, test_bytes, force=force
            )
        if current is not None and unfinished and changes:
            current.emit(
                TestAmended(ts=datetime.now(UTC), task=task.id, changes=changes)
            )
        approval.test_hashes[task.id] = {
            path: hashes[path] for path in task.acceptance.test_files
        }
        atomic_write_json(root / ".relay" / "approval.json", approval)
        messages.append(f"Amended tests for {task.id}.")
        return messages
