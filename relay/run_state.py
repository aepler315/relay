"""Read approved test bytes and persist decisions from successful attempts."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from relay._git_fs import clean_tree, extended_path, first_link, is_link
from relay.state.decisions import format_decision
from relay.state.events import (
    AddedAuditTest,
    DecisionNoted,
    Event,
    RunReset,
    RunStopped,
    append_event,
    read_events,
)
from relay.state.io import JournalRead, atomic_write_bytes, atomic_write_json
from relay.state.models import Approval, CurrentRun, Task, TaskList
from relay.state.replay import ReplayState, replay_events
from relay.tools.paths import PathInspection, PathPolicy


class TestHashMismatch(ValueError):
    """A live acceptance or audit test differs from its authorized bytes."""

    def __init__(self, task: str, path: str) -> None:
        super().__init__(
            f"Test {path} for {task} does not match its recorded hash. "
            f"Run `relay amend-test {task}` to accept the change."
        )


def _acceptance_root(root: Path) -> Path:
    path = PathPolicy(root).inspect(".relay/acceptance")
    if path.lexical.casefold() != path.resolved.casefold():
        raise ValueError(
            "Relay acceptance directory must reside under .relay/acceptance"
        )
    return path.path


def staged_test_path(
    policy: PathPolicy, task_dir: str, path: str, *, new_file: bool = False
) -> PathInspection:
    """Resolve a staged test by portable case-folded names within its task."""
    directory = policy.inspect(task_dir)
    task_prefix = f"{task_dir.casefold()}/"
    if directory.hidden or directory.resolved.casefold() != task_dir.casefold():
        raise ValueError("Unsafe staged task directory")
    components = path.split("/")
    for index, component in enumerate(components, start=1):
        matches = [
            entry.name
            for entry in directory.path.iterdir()
            if entry.name.casefold() == component.casefold()
        ]
        if new_file and index == len(components):
            if matches:
                raise ValueError(f"Staged audit test already exists: {path!r}")
            name = component
        elif len(matches) == 1:
            name = matches[0]
        else:
            raise ValueError("Staged test path is missing or ambiguous")
        directory = policy.inspect(f"{directory.lexical}/{name}")
        if directory.hidden or not directory.resolved.casefold().startswith(
            task_prefix
        ):
            raise ValueError("Test escapes its task directory")
    return directory


def read_verified_tests(
    root: Path, task: Task, approval: Approval, audit_hashes: Mapping[str, str]
) -> dict[str, bytes]:
    """Return only the exact bytes that match the approval or latest audit hashes."""
    authorized = approval.test_hashes.get(task.id, {})
    expected = [(path, authorized.get(path)) for path in task.acceptance.test_files]
    expected.extend((path, audit_hashes.get(path)) for path in task.audit_tests)
    if not expected:
        return {}
    try:
        policy = PathPolicy(_acceptance_root(root))
    except (OSError, ValueError) as exc:
        raise TestHashMismatch(task.id, expected[0][0]) from exc
    verified: dict[str, bytes] = {}
    for path, digest in expected:
        try:
            test = staged_test_path(policy, task.id, path).path
            if not test.is_file():
                raise ValueError("Test must be a regular file")
            data = test.read_bytes()
        except (OSError, ValueError) as exc:
            raise TestHashMismatch(task.id, path) from exc
        if sha256(data).hexdigest() != digest:
            raise TestHashMismatch(task.id, path)
        verified[path] = data
    return verified


def write_audit_tests(
    root: Path, task: Task, test_bytes: Mapping[str, bytes]
) -> list[AddedAuditTest]:
    """Save the captured bytes of standing blockers before journaling rejection."""
    policy = PathPolicy(_acceptance_root(root))
    directory = extended_path(policy.root)
    added: list[AddedAuditTest] = []
    for path, data in test_bytes.items():
        inspected = staged_test_path(policy, task.id, path, new_file=True)
        target = directory / inspected.lexical
        if inspected.resolved.casefold() != inspected.lexical.casefold():
            raise ValueError(f"Unsafe staged audit test path: {path!r}")
        try:
            linked = first_link(directory, target)
        except FileNotFoundError:
            pass
        else:
            if linked != target or is_link(target):
                raise ValueError(f"Staged audit test path uses a link: {path!r}")
        atomic_write_bytes(target, data)
        added.append(AddedAuditTest(path=path, sha256=sha256(data).hexdigest()))
    return added


def clear_audit_test_files(
    root: Path, tasks: Iterable[Task], *, keep_recorded: bool = False
) -> None:
    """Remove extra staged files without following links, optionally retaining audit tests."""
    acceptance = _acceptance_root(root)
    if not acceptance.exists():
        return
    policy = PathPolicy(acceptance)
    keep: set[str] = set()
    for task in tasks:
        paths = (
            (*task.acceptance.test_files, *task.audit_tests)
            if keep_recorded
            else task.acceptance.test_files
        )
        for path in paths:
            lexical = f"{task.id}/{path}"
            keep.add(lexical.casefold())
            try:
                test = policy.inspect(lexical)
            except ValueError:
                continue
            resolved = test.resolved.casefold()
            if not test.hidden and resolved.startswith(f"{task.id.casefold()}/"):
                keep.add(resolved)
    included = keep | {
        parent.as_posix()
        for path in keep
        for parent in Path(path).parents
        if parent != Path(".")
    }

    def excluded(path: Path) -> bool:
        relative = path.relative_to(acceptance).as_posix().casefold()
        # Ordinary directories must be traversed to find leftover audit files.
        return relative in keep or (relative in included and is_link(path))

    clean_tree(acceptance, excluded, remove_contents=True, remove_junctions=True)


def record_decisions(
    root: Path, events: Iterable[Event], merged: set[tuple[str, int]]
) -> None:
    """Append each decision from a merged attempt once, preserving existing lines."""
    path = root / ".relay" / "DECISIONS.md"
    if not merged:
        return
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = b""
    existing = set(previous.decode("utf-8-sig").splitlines())
    missing = []
    for event in events:
        if (
            isinstance(event, DecisionNoted)
            and (event.task, event.attempt_seq) in merged
        ):
            line = format_decision(event)
            if line not in existing:
                existing.add(line)
                missing.append(line)
    if missing:
        separator = b"\n" if previous and not previous.endswith((b"\n", b"\r")) else b""
        atomic_write_bytes(
            path, previous + separator + ("\n".join(missing) + "\n").encode("utf-8")
        )


def read_tasks(root: Path) -> TaskList:
    try:
        return TaskList.model_validate_json((root / ".relay/tasks.json").read_bytes())
    except FileNotFoundError as exc:
        raise ValueError("No live plan was found. Run `relay plan` first.") from exc


@dataclass(frozen=True)
class RunJournal:
    current: CurrentRun
    directory: Path
    journal: JournalRead[Event]

    @property
    def events_path(self) -> Path:
        return self.directory / "events.jsonl"

    @property
    def reset(self) -> bool:
        return any(isinstance(event, RunReset) for event in self.journal.records)

    @property
    def done(self) -> RunStopped | None:
        return next(
            (
                event
                for event in self.journal.records
                if isinstance(event, RunStopped) and event.state == "DONE"
            ),
            None,
        )

    @property
    def unfinished(self) -> bool:
        return not self.reset and self.done is None

    def emit(self, event: Event) -> None:
        append_event(self.events_path, event)
        self.journal.records.append(event)

    def replay(self, tasks: TaskList) -> ReplayState:
        replay = replay_events(tasks, self.journal.records)
        if (
            replay.run_id != self.current.run_id
            or replay.base_commit != self.current.base_commit
            or replay.plan_hash != self.current.plan_hash
        ):
            raise ValueError(
                f"Run journal disagrees with current_run.json: {self.events_path}"
            )
        return replay


def read_run(root: Path) -> RunJournal | None:
    try:
        current = CurrentRun.model_validate_json(
            (root / ".relay/current_run.json").read_bytes()
        )
    except FileNotFoundError:
        return None
    directory = root / ".relay/runs" / current.run_id
    return RunJournal(current, directory, read_events(directory / "events.jsonl"))


def write_task_projection(root: Path, tasks: TaskList) -> None:
    atomic_write_json(root / ".relay/tasks.json", tasks)
