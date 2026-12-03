"""Validate planned changes and calculate the immutable approval hashes."""

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from pathlib import Path

from relay.git_ops import tracked_head_paths
from relay.state.models import Approval, TaskList, TaskPlan, validate_task_id
from relay.tools.paths import (
    PathInspection,
    PathPolicy,
    is_test_argument_path,
    normalize_path,
)

_CLAUSE = re.compile(r"^(?:#{1,6}\s+|[-*]\s+)?(?:\*\*)?(S-\d+|I-\d+)\b")


class MissingAcceptanceTests(ValueError):
    """Missing test files grouped by their owning test-writing session."""

    def __init__(self, missing: dict[str, list[str]]) -> None:
        self.missing = missing
        summary = "; ".join(
            f"{task}: {', '.join(paths)}" for task, paths in missing.items()
        )
        super().__init__(f"Missing staged acceptance tests: {summary}")


def extract_clause_ids(text: str) -> set[str]:
    """Extract only clause definitions that start a line in a plan document."""
    return {match[1] for line in text.splitlines() if (match := _CLAUSE.match(line))}


def plan_hash(spec: bytes, invariants: bytes, tasks: Iterable[TaskPlan]) -> str:
    """Hash the exact document bytes and a canonical encoding of the ordered plan fields."""
    fields = set(TaskPlan.model_fields)
    task_data = json.dumps(
        [task.model_dump(mode="json", include=fields) for task in tasks],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = sha256()
    for content in (spec, invariants, task_data):
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _validate_graph(plan: TaskList) -> None:
    task_ids: set[str] = set()
    for task in plan.tasks:
        validate_task_id(task.id)
        if task.id.casefold() in task_ids:
            raise ValueError(f"Plan has a duplicate task ID: {task.id}")
        task_ids.add(task.id.casefold())

    graph = {task.id: task.depends_on for task in plan.tasks}
    for task_id, dependencies in graph.items():
        for dependency in dependencies:
            if dependency not in graph:
                raise ValueError(f"{task_id} has an unknown dependency: {dependency}")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError(f"Plan dependency cycle: {' -> '.join(exc.args[1])}") from exc

    scaffolds = [task for task in plan.tasks if task.kind == "scaffold"]
    if not plan.greenfield:
        if scaffolds:
            raise ValueError("An existing repository cannot have a scaffold task")
        return
    if len(scaffolds) != 1:
        raise ValueError("A greenfield plan needs exactly one scaffold task")
    scaffold = scaffolds[0]
    if scaffold.depends_on:
        raise ValueError(f"Scaffold task {scaffold.id} cannot have dependencies")
    # In the acyclic graph, each dependency chain ends at a task with no dependencies.
    for task_id, dependencies in graph.items():
        if task_id != scaffold.id and not dependencies:
            raise ValueError(f"{task_id} must depend on the scaffold task")


def _inspect_plan_path(
    policy: PathPolicy, task_id: str, field: str, path: str
) -> PathInspection:
    try:
        result = policy.inspect(path)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"{task_id}.{field} has an invalid path {path!r}: {exc}"
        ) from exc
    if result.hidden:
        raise ValueError(f"{task_id}.{field} uses a hidden path: {path}")
    return result


def _spellings(path: PathInspection) -> set[str]:
    return {path.lexical.casefold(), path.resolved.casefold()}


def _acceptance_file(policy: PathPolicy, task_id: str, path: str) -> Path:
    result = policy.inspect(f"{task_id}/{path}")
    if result.hidden or not result.resolved.casefold().startswith(
        f"{task_id.casefold()}/"
    ):
        raise ValueError(
            f"Acceptance file escapes its task directory: {task_id}/{path}"
        )
    return result.path


def _validate_acceptance_files(plan: TaskList, root: Path) -> None:
    policy = PathPolicy(root) if root.is_dir() else None
    missing = {}
    for task in plan.tasks:
        paths = [
            path
            for path in task.acceptance.test_files
            if policy is None or not _acceptance_file(policy, task.id, path).is_file()
        ]
        if paths:
            missing[task.id] = paths
    if missing:
        raise MissingAcceptanceTests(missing)


def validate_plan(
    plan: TaskList,
    spec: str,
    invariants: str,
    policy: PathPolicy,
    *,
    tracked_paths: Iterable[str] | None = None,
    acceptance_root: Path | None = None,
) -> None:
    """Check the graph and policy, then check test files if the test phase has run."""
    _validate_graph(plan)
    clauses = extract_clause_ids(spec) | extract_clause_ids(invariants)
    acceptance: set[str] = set()
    targets: list[tuple[str, PathInspection]] = []
    for task in plan.tasks:
        if not task.target_files:
            raise ValueError(f"{task.id}.target_files must name at least one file")
        if not task.acceptance.test_files:
            raise ValueError(
                f"{task.id}.acceptance.test_files must name at least one file"
            )
        for ref in task.spec_refs:
            if ref not in clauses:
                raise ValueError(f"{task.id} references an unknown clause: {ref}")
        for path in task.context_files:
            _inspect_plan_path(policy, task.id, "context_files", path)
        for path in task.target_files:
            target = _inspect_plan_path(policy, task.id, "target_files", path)
            if target.protected:
                raise ValueError(f"{task.id} targets a protected path: {path}")
            if target.runner_config and task.kind != "scaffold":
                raise ValueError(
                    f"{task.id} targets a runner config outside a scaffold task: {path}"
                )
            targets.append((task.id, target))
        for path in task.acceptance.test_files:
            test = _inspect_plan_path(policy, task.id, "acceptance.test_files", path)
            if not is_test_argument_path(test.lexical) or not is_test_argument_path(
                test.resolved
            ):
                raise ValueError(
                    f"{task.id} acceptance path is not safe for test arguments: {path}"
                )
            if not test.configured_protected:
                raise ValueError(f"{task.id} acceptance path must be protected: {path}")
            spellings = _spellings(test)
            if acceptance & spellings:
                raise ValueError(f"{task.id} has a duplicate acceptance path: {path}")
            acceptance.update(spellings)

    for task_id, target in targets:
        if acceptance & _spellings(target):
            raise ValueError(f"{task_id} targets an acceptance test: {target.lexical}")

    committed = (
        tracked_head_paths(policy.root) if tracked_paths is None else tracked_paths
    )
    tracked = {path.replace("\\", "/").casefold() for path in committed}
    if collision := sorted(acceptance & tracked):
        raise ValueError(f"Acceptance path already tracked in HEAD: {collision[0]}")
    if acceptance_root is not None:
        if not acceptance_root.resolve().is_relative_to(policy.root):
            raise ValueError(
                f"Acceptance staging directory is outside the repository: {acceptance_root}"
            )
        _validate_acceptance_files(plan, acceptance_root)


def make_approval(
    spec: bytes, invariants: bytes, tasks: Iterable[TaskPlan], acceptance_root: Path
) -> Approval:
    """Record one SHA-256 for each acceptance test's exact bytes after plan validation."""
    task_list = list(tasks)
    policy = PathPolicy(acceptance_root)
    test_hashes = {
        task.id: {
            normalize_path(path): sha256(
                _acceptance_file(policy, task.id, path).read_bytes()
            ).hexdigest()
            for path in task.acceptance.test_files
        }
        for task in task_list
    }
    return Approval(
        plan_hash=plan_hash(spec, invariants, task_list),
        test_hashes=test_hashes,
        approved_at=datetime.now(UTC),
    )
