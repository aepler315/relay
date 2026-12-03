"""Replace the live plan with a recoverable, staged snapshot."""

from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG

from relay._git_fs import clean_tree, is_link, remove_tree, walk_directories
from relay.state.io import atomic_write_bytes
from relay.state.models import TaskList
from relay.tools.paths import is_hidden_path, is_test_argument_path, normalize_path


@dataclass(frozen=True)
class _StagedPlan:
    documents: dict[str, bytes]
    directories: set[Path]
    tests: dict[Path, bytes]
    tasks: bytes


def _check_links(path: Path, directory: Path) -> None:
    if directory.exists(follow_symlinks=False) and is_link(directory):
        raise ValueError(f"Plan promotion path crosses a link: {directory}")
    component = directory
    for part in path.relative_to(directory).parts:
        component /= part
        if component.exists(follow_symlinks=False) and is_link(component):
            raise ValueError(f"Plan promotion path crosses a link: {component}")


def _read_file(path: Path, staging: Path) -> bytes:
    _check_links(path, staging)
    if not S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a staged plan file: {path}")
    return path.read_bytes()


def _acceptance_path(path: Path, acceptance: Path) -> Path:
    relative = path.relative_to(acceptance)
    name = relative.as_posix()
    if normalize_path(name) != name or is_hidden_path(name):
        raise ValueError(f"Unsafe staged acceptance path: {path}")
    return relative


def _read_staged_plan(staging: Path) -> _StagedPlan:
    try:
        task_bytes = _read_file(staging / "tasks.json", staging)
        tasks = TaskList.model_validate_json(task_bytes)
        names = ["SPEC.md", "INVARIANTS.md"]
        if not tasks.greenfield:
            names.append("REPO_MAP.md")
        documents = {name: _read_file(staging / name, staging) for name in names}
        acceptance = staging / "acceptance"
        _check_links(acceptance, staging)
        directories: set[Path] = set()
        tests: dict[Path, bytes] = {}
        if acceptance.exists():
            for directory, dirs, files in walk_directories(acceptance):
                for name in dirs:
                    child = directory / name
                    if is_link(child):
                        raise ValueError(f"Plan promotion path crosses a link: {child}")
                    directories.add(_acceptance_path(child, acceptance))
                for name in files:
                    child = directory / name
                    tests[_acceptance_path(child, acceptance)] = _read_file(
                        child, staging
                    )
        for task in tasks.tasks:
            for name in task.acceptance.test_files:
                if not is_test_argument_path(name) or is_hidden_path(name):
                    raise ValueError(f"Unsafe staged acceptance path: {name}")
                if Path(task.id, name) not in tests:
                    raise ValueError(
                        f"Cannot finish plan promotion. Missing staged file: "
                        f"{acceptance / task.id / name}"
                    )
    except FileNotFoundError as exc:
        raise ValueError(
            f"Cannot finish plan promotion. Missing staged file: {exc.filename}"
        ) from exc
    return _StagedPlan(documents, directories, tests, task_bytes)


def _check_destinations(relay: Path, plan: _StagedPlan) -> None:
    for name in ("SPEC.md", "INVARIANTS.md", "REPO_MAP.md", "tasks.json"):
        path = relay / name
        _check_links(path, relay)
        if path.exists() and not S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Expected a live plan file: {path}")
    acceptance = relay / "acceptance"
    _check_links(acceptance, relay)
    for path in (*plan.directories, *plan.tests):
        _check_links(acceptance / path, relay)


def _sync_acceptance(acceptance: Path, plan: _StagedPlan) -> None:
    # Resolve file/directory conflicts before copying their replacements.
    directories = sorted(plan.directories, key=lambda path: (len(path.parts), path))
    for path in (acceptance, *(acceptance / directory for directory in directories)):
        if path.exists() and not path.is_dir():
            remove_tree(path)
    for relative, contents in plan.tests.items():
        path = acceptance / relative
        if path.is_dir():
            remove_tree(path)
        atomic_write_bytes(path, contents)
    if acceptance.is_dir():
        clean_tree(
            acceptance,
            lambda path: path.relative_to(acceptance) in plan.tests,
            remove_contents=True,
        )
    acceptance.mkdir(exist_ok=True)
    for relative in directories:
        (acceptance / relative).mkdir(exist_ok=True)


def _apply_promotion(relay: Path, marker: Path, plan: _StagedPlan) -> None:
    for name, contents in plan.documents.items():
        atomic_write_bytes(relay / name, contents)
    if "REPO_MAP.md" not in plan.documents:
        (relay / "REPO_MAP.md").unlink(missing_ok=True)
    _sync_acceptance(relay / "acceptance", plan)
    atomic_write_bytes(relay / "tasks.json", plan.tasks)
    marker.unlink()
    remove_tree(marker.parent / "staging")


def _pending_marker(relay: Path) -> Path | None:
    marker = relay / "plan/promote.json"
    _check_links(marker, relay)
    if not marker.exists(follow_symlinks=False):
        return None
    if not S_ISREG(marker.lstat().st_mode):
        raise ValueError(f"Expected a plan promotion marker file: {marker}")
    return marker


def prepare_plan_staging(root: Path) -> Path:
    """Provide empty planning staging without discarding a pending promotion."""
    relay = root / ".relay"
    if _pending_marker(relay) is not None:
        raise ValueError("Finish the pending plan promotion before replacing staging")
    staging = relay / "plan/staging"
    _check_links(staging, relay)
    remove_tree(staging)
    staging.mkdir(parents=True)
    return staging


def promote_plan(root: Path) -> None:
    """Publish a validated staged plan under the caller's repository lock."""
    relay = root / ".relay"
    if _pending_marker(relay) is not None:
        raise ValueError("A plan promotion is already pending")
    marker = relay / "plan/promote.json"
    plan = _read_staged_plan(marker.parent / "staging")
    _check_destinations(relay, plan)
    atomic_write_bytes(marker, b"{}\n")
    _apply_promotion(relay, marker, plan)


def finish_plan_promotion(root: Path) -> bool:
    """Finish a pending promotion under the caller's repository lock."""
    relay = root / ".relay"
    marker = _pending_marker(relay)
    if marker is None:
        return False
    plan = _read_staged_plan(marker.parent / "staging")
    _check_destinations(relay, plan)
    _apply_promotion(relay, marker, plan)
    return True
