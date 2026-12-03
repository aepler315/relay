"""Create gated integration commits without advancing a checked-out branch."""

import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from relay.config import validate_branch_name
from relay.git_ops import (
    Worktree,
    commit_tree,
    git,
    git_checked,
    prepare_worktree_checkout,
    registered_worktrees,
    reset_worktree,
    stage_test_bytes,
    tracked_tree_paths,
)
from relay.state.models import Task, validate_task_id
from relay.tools.paths import compile_glob, is_test_argument_path, normalize_path

_RUN_ID = re.compile(r"[0-9a-f]{6}")
_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_TRAILER_KEYS = (
    "Relay-Run",
    "Relay-Task",
    "Relay-Attempt",
    "Relay-Amend",
    "Relay-Test",
)
_TRAILER_FORMAT = "%x00".join(
    [
        "%H",
        *(f"%(trailers:key={key},valueonly,separator=%x1f)" for key in _TRAILER_KEYS),
    ]
)

MergeFailure = Literal["merge_conflict", "empty_diff", "post_merge_gate"]


class MergeRejected(ValueError):
    """The attempt could not be landed on the integration branch."""

    def __init__(self, reason: MergeFailure, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


@dataclass(frozen=True, slots=True)
class IntegrationCommit:
    expected_old_tip: str
    commit_sha: str
    tree_sha: str


@dataclass(frozen=True, slots=True)
class TaskMerge:
    commit_sha: str
    run_id: str
    task_id: str
    attempt_seq: int
    test_paths: tuple[str, ...]


def _test_paths(paths: Iterable[str]) -> tuple[str, ...]:
    unique: dict[str, str] = {}
    for path in paths:
        normalized = normalize_path(path)
        if not is_test_argument_path(normalized):
            raise ValueError(f"Invalid Relay-Test path: {path!r}")
        unique.setdefault(normalized.casefold(), normalized)
    return tuple(unique.values())


def _merge_message(run_id: str, task: Task) -> str:
    if not _RUN_ID.fullmatch(run_id) or task.attempt_seq < 1:
        raise ValueError(
            "A merge requires a valid run ID and positive attempt sequence"
        )
    return _task_message(
        run_id,
        task,
        f"Relay-Attempt: {task.attempt_seq}",
        *(
            f"Relay-Test: {path}"
            for path in _test_paths([*task.acceptance.test_files, *task.audit_tests])
        ),
    )


def _task_message(run_id: str, task: Task, *extra_trailers: str) -> str:
    task_id = validate_task_id(task.id)
    title = " ".join("".join(c if c.isprintable() else " " for c in task.title).split())
    trailers = [f"Relay-Run: {run_id}", f"Relay-Task: {task_id}", *extra_trailers]
    return f"Relay: {task_id} {title}".rstrip() + "\n\n" + "\n".join(trailers) + "\n"


def _resolve(cwd: Path, revision: str, kind: str, keys: tuple[str, ...]) -> str:
    return (
        git_checked(
            cwd,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision}^{{{kind}}}",
            api_key_envs=keys,
        )
        .decode("ascii")
        .strip()
    )


def _require_inactive_branch(cwd: Path, ref: str, keys: tuple[str, ...]) -> None:
    fields = [
        branch
        for branch in registered_worktrees(cwd, api_key_envs=keys).values()
        if branch is not None
    ]
    branch = ref.removeprefix("refs/heads/")
    if os.name == "nt":
        fields = [field.casefold() for field in fields]
        branch = branch.casefold()
    if branch in fields:
        raise MergeRejected(
            "merge_conflict", f"Integration branch is checked out: {ref}"
        )


def _integration_tip(cwd: Path, ref: str, keys: tuple[str, ...]) -> str:
    refs = git_checked(
        cwd,
        "for-each-ref",
        "--format=%(refname)%00%(objectname)%00%(symref)",
        ref,
        api_key_envs=keys,
    )
    for record in refs.splitlines():
        name, commit, symbolic_target = record.split(b"\0")
        if os.fsdecode(name) == ref and not symbolic_target:
            return commit.decode("ascii")
    raise MergeRejected(
        "merge_conflict", f"Expected a literal integration branch: {ref}"
    )


def _verify_candidate(
    cwd: Path,
    candidate: IntegrationCommit,
    verify: Callable[[IntegrationCommit], bool],
    keys: tuple[str, ...],
) -> bool:
    if not verify(candidate):
        return False
    head = git(
        cwd, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", api_key_envs=keys
    )
    return (
        head.returncode == 0
        and head.stdout.strip() == candidate.commit_sha.encode("ascii")
        and git(cwd, "symbolic-ref", "--quiet", "HEAD", api_key_envs=keys).returncode
        == 1
    )


def squash_merge(
    cwd: Path,
    *,
    integration_branch: str,
    gated_commit_sha: str,
    gated_tree_sha: str,
    run_id: str,
    task: Task,
    verify: Callable[[IntegrationCommit], bool],
    exclude: Iterable[str] = (),
    api_key_envs: Iterable[str] = (),
    on_retry: Callable[[], None] | None = None,
    before_publish: Callable[[], None] | None = None,
) -> IntegrationCommit:
    """Squash in the integration worktree and publish only a verified tree."""
    keys, exclusions = tuple(api_key_envs), tuple(exclude)
    message = _merge_message(run_id, task)
    ref = f"refs/heads/{validate_branch_name(integration_branch)}"
    git_dir, common_dir, prefix = git_checked(
        cwd,
        "rev-parse",
        "--path-format=absolute",
        "--git-dir",
        "--git-common-dir",
        "--show-prefix",
        api_key_envs=keys,
    ).splitlines()
    if git_dir == common_dir or prefix:
        raise ValueError(
            "A squash merge requires the root of a linked integration worktree"
        )
    if (
        not _OBJECT_ID.fullmatch(gated_commit_sha)
        or _resolve(cwd, gated_commit_sha, "commit", keys) != gated_commit_sha
        or _resolve(cwd, gated_commit_sha, "tree", keys) != gated_tree_sha
    ):
        raise ValueError("The gated commit and tree do not match")

    _require_inactive_branch(cwd, ref, keys)
    parent = _integration_tip(cwd, ref, keys)
    parent_tree = _resolve(cwd, parent, "tree", keys)
    reset_worktree(cwd, parent, exclusions, detach=True, api_key_envs=keys)

    try:
        prepare_worktree_checkout(cwd, gated_commit_sha, api_key_envs=keys)
        merge = git(
            cwd,
            "merge",
            "--squash",
            "--no-edit",
            "--no-autostash",
            gated_commit_sha,
            api_key_envs=keys,
        )
        if merge.returncode:
            raise MergeRejected(
                "merge_conflict",
                (merge.stderr or merge.stdout).decode(errors="replace").strip(),
            )
        tree = git_checked(cwd, "write-tree", api_key_envs=keys).decode("ascii").strip()
        if tree == parent_tree:
            raise MergeRejected("empty_diff")
        commit = commit_tree(cwd, parent, tree, message, api_key_envs=keys)
        git_checked(
            cwd, "update-ref", "--no-deref", "HEAD", commit, parent, api_key_envs=keys
        )
        candidate = IntegrationCommit(parent, commit, tree)
        if tree != gated_tree_sha and not _verify_candidate(
            cwd, candidate, verify, keys
        ):
            if on_retry is not None:
                on_retry()
            reset_worktree(cwd, commit, exclusions, detach=True, api_key_envs=keys)
            if not _verify_candidate(cwd, candidate, verify, keys):
                raise MergeRejected("post_merge_gate")
        _require_inactive_branch(cwd, ref, keys)
        if before_publish is not None:
            before_publish()
        updated = git(
            cwd, "update-ref", "--no-deref", ref, commit, parent, api_key_envs=keys
        )
        if updated.returncode:
            raise MergeRejected(
                "merge_conflict", updated.stderr.decode(errors="replace").strip()
            )
    except BaseException as exc:
        try:
            reset_worktree(cwd, parent, exclusions, detach=True, api_key_envs=keys)
        except Exception as cleanup:
            exc.add_note(f"Could not reset integration worktree: {cleanup}")
        raise
    return candidate


def commit_test_amendment(
    worktree: Worktree,
    *,
    integration_branch: str,
    run_id: str,
    task: Task,
    test_bytes: Mapping[str, bytes],
    verify: Callable[[str, str], None],
) -> bool:
    """Verify and publish the staged test tree with an atomic branch update."""
    if not _RUN_ID.fullmatch(run_id) or worktree.branch is not None:
        raise ValueError("A test amendment requires a detached Relay worktree")
    cwd, keys = worktree.path, worktree.api_key_envs
    ref = f"refs/heads/{validate_branch_name(integration_branch)}"
    _require_inactive_branch(cwd, ref, keys)
    parent = _integration_tip(cwd, ref, keys)

    def reset(tip: str) -> None:
        reset_worktree(
            cwd, tip, worktree.config.exclude, detach=True, api_key_envs=keys
        )

    reset(parent)
    try:
        wanted = {path.casefold() for path in test_bytes}
        existing: dict[str, str] = {}
        for path in tracked_tree_paths(cwd, parent, api_key_envs=keys):
            normalized = path.casefold()
            if normalized in wanted:
                if normalized in existing:
                    raise ValueError(
                        f"Integration tree has case-colliding test paths: {path}"
                    )
                existing[normalized] = path
        stage_test_bytes(
            worktree,
            {
                existing.get(path.casefold(), path): data
                for path, data in test_bytes.items()
            },
        )
        tree = git_checked(cwd, "write-tree", api_key_envs=keys).decode("ascii").strip()
        if tree == _resolve(cwd, parent, "tree", keys):
            return False
        verify(parent, tree)
        if (
            _resolve(cwd, "HEAD", "commit", keys) != parent
            or git(cwd, "symbolic-ref", "--quiet", "HEAD", api_key_envs=keys).returncode
            != 1
        ):
            raise ValueError(
                "Integration HEAD changed while verifying the test amendment"
            )
        commit = commit_tree(
            cwd,
            parent,
            tree,
            _task_message(run_id, task, "Relay-Amend: true"),
            api_key_envs=keys,
        )
        # Leave the detached checkout clean even when a gate created files.
        reset(commit)
        _require_inactive_branch(cwd, ref, keys)
        git_checked(
            cwd, "update-ref", "--no-deref", ref, commit, parent, api_key_envs=keys
        )
    except BaseException as exc:
        try:
            reset(parent)
        except Exception as cleanup:
            exc.add_note(f"Could not reset integration worktree: {cleanup}")
        raise
    return True


def task_merges(
    cwd: Path,
    revision: str,
    *,
    base_commit: str | None = None,
    run_id: str | None = None,
    api_key_envs: Iterable[str] = (),
) -> list[TaskMerge]:
    """Read task merges and their test paths from Git's parsed commit trailers."""
    keys = tuple(api_key_envs)
    tip = _resolve(cwd, revision, "commit", keys)
    if base_commit is not None:
        base = _resolve(cwd, base_commit, "commit", keys)
        tip = f"{base}..{tip}"
    output = git_checked(
        cwd,
        "-c",
        "trailer.separators=:",
        "log",
        "-z",
        "--no-show-signature",
        "--no-notes",
        "--encoding=UTF-8",
        f"--format={_TRAILER_FORMAT}",
        tip,
        "--",
        api_key_envs=keys,
    )
    if not output:
        return []
    fields = (
        output.removesuffix(b"\0").decode("utf-8", errors="surrogateescape").split("\0")
    )
    merges = []
    fields_per_record = 1 + len(_TRAILER_KEYS)
    for offset in range(0, len(fields), fields_per_record):
        sha, run, task_id, seq, amend, tests = fields[
            offset : offset + fields_per_record
        ]
        if (
            not _OBJECT_ID.fullmatch(sha)
            or not _RUN_ID.fullmatch(run)
            or (run_id is not None and run_id != run)
            or not re.fullmatch(r"[1-9][0-9]*", seq)
            or "true" in amend.split("\x1f")
        ):
            continue
        try:
            merges.append(
                TaskMerge(
                    sha,
                    run,
                    validate_task_id(task_id),
                    int(seq),
                    _test_paths(tests.split("\x1f")) if tests else (),
                )
            )
        except ValueError:
            continue
    return merges


def _by_case(paths: Iterable[str]) -> dict[str, str]:
    distinct: dict[str, str] = {}
    for path in paths:
        distinct.setdefault(path.casefold(), path)
    return distinct


def historical_test_paths(
    cwd: Path, integration_tip: str, *, api_key_envs: Iterable[str] = ()
) -> tuple[str, ...]:
    """Keep prior Relay-Test trailer paths that still exist at the integration tip."""
    keys = tuple(api_key_envs)
    tip = _resolve(cwd, integration_tip, "commit", keys)
    tracked = _by_case(tracked_tree_paths(cwd, tip, api_key_envs=keys))
    paths = (
        tracked[path.casefold()]
        for merge in task_merges(cwd, tip, api_key_envs=keys)
        for path in merge.test_paths
        if path.casefold() in tracked
    )
    return tuple(_by_case(paths).values())


def cumulative_test_paths(
    cwd: Path,
    *,
    integration_tip: str,
    candidate: str = "HEAD",
    current: Task,
    tasks: Iterable[Task],
    runner_config_paths: Iterable[str] = (),
    api_key_envs: Iterable[str] = (),
    include_directory_tests: bool = True,
) -> tuple[str, ...]:
    """Select current, merged, prior-run, and other committed acceptance tests."""
    keys, plan = tuple(api_key_envs), tuple(tasks)
    required = [*current.acceptance.test_files, *current.audit_tests]
    for task in plan:
        if task.status == "merged":
            required.extend((*task.acceptance.test_files, *task.audit_tests))
    required.extend(historical_test_paths(cwd, integration_tip, api_key_envs=keys))

    tracked = _by_case(tracked_tree_paths(cwd, candidate, api_key_envs=keys))
    if include_directory_tests:
        directories = {
            PurePosixPath(path.casefold()).parent
            for task in plan
            for path in task.acceptance.test_files
        }
        runner_configs = tuple(map(compile_glob, runner_config_paths))
        for name, path in tracked.items():
            tree_path = PurePosixPath(name)
            if (
                tree_path.name != "__init__.py"
                and not directories.isdisjoint(tree_path.parents)
                and not any(config.fullmatch(name) for config in runner_configs)
            ):
                required.append(path)
    return tuple(
        _by_case(tracked.get(path.casefold(), path) for path in required).values()
    )
