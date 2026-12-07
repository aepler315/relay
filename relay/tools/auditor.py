"""Expose read-only worktree tools and session-owned test files to the auditor."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import ValidationError

from relay.config import RelayConfig
from relay.gates import GateRun, run_acceptance
from relay.providers.base import ProviderModel, ToolCall, ToolDefinition
from relay.scrub import scrub_log
from relay.state.events import Event
from relay.state.io import atomic_write_bytes
from relay.state.models import Task
from relay.tools.builder import BUILDER_TOOLS, BuilderTools
from relay.tools.paths import (
    PathInspection,
    PathPolicy,
    is_test_argument_path,
    normalize_path,
)
from relay.tools.text import TextFile, decode_text, utf8_prefix


class AuditEvidence(ProviderModel):
    kind: Literal["test"]
    path: str


class AuditFinding(ProviderModel):
    severity: Literal["blocker", "advisory"]
    refs: list[str]
    claim: str
    evidence: AuditEvidence


class AuditVerdict(ProviderModel):
    verdict: Literal["accept", "reject"]
    findings: list[AuditFinding]


class _TestPath(ProviderModel):
    path: str


class _WriteAuditTest(_TestPath):
    content: str


_READ_TOOLS = {"read_file", "search", "read_log"}
_AUDIT_TOOLS: dict[str, tuple[type[ProviderModel], str]] = {
    "write_audit_test": (_WriteAuditTest, "Create or rewrite a session audit test."),
    "run_test": (_TestPath, "Run one audit test created in this session."),
    "submit_verdict": (AuditVerdict, "End the audit with findings. Call alone."),
}
AUDITOR_TOOLS = (
    *(
        tool.model_copy(
            update={"description": "Read numbered lines from a supplied log."}
        )
        if tool.name == "read_log"
        else tool
        for tool in BUILDER_TOOLS
        if tool.name in _READ_TOOLS
    ),
    *(
        ToolDefinition(
            name=name, description=description, input_schema=schema.model_json_schema()
        )
        for name, (schema, description) in _AUDIT_TOOLS.items()
    ),
)


@dataclass(frozen=True, slots=True)
class AuditToolResult:
    text: str
    verdict: AuditVerdict | None = None


def _parents(task: Task) -> frozenset[PurePosixPath]:
    return frozenset(
        PurePosixPath(normalize_path(path)).parent
        for path in task.acceptance.test_files
    )


def audit_test_path(
    policy: PathPolicy, task: Task, tasks: Iterable[Task], path: str
) -> PathInspection:
    """Validate a test target before writing or independently verifying it."""
    inspected = policy.inspect(path)
    parents = _parents(task)
    parent_names = {parent.as_posix().casefold() for parent in parents}
    known = {
        normalize_path(known_path).casefold()
        for item in (*tasks, task)
        for known_path in (*item.acceptance.test_files, *item.audit_tests)
    }
    test = PurePosixPath(inspected.lexical)
    canonical = inspected
    if test.parent not in parents:
        for parent in sorted(parents, key=PurePosixPath.as_posix):
            if test.parent.as_posix().casefold() == parent.as_posix().casefold():
                # Reuse the approved parent spelling on case-sensitive filesystems.
                canonical = policy.inspect((parent / test.name).as_posix())
                break
    for candidate in (inspected, canonical):
        if candidate.hidden or candidate.excluded or candidate.runner_config:
            raise ValueError(
                f"Audit test path is hidden, excluded, or runner configuration: {path!r}"
            )
        for spelling in (candidate.lexical, candidate.resolved):
            folded = PurePosixPath(spelling.casefold())
            if folded.parent.as_posix() not in parent_names:
                allowed = ", ".join(sorted(f"{p.as_posix()}/" for p in parents))
                raise ValueError(
                    f"Audit test path must be directly inside {allowed or 'an acceptance test directory'}: {path!r}"
                )
            if (
                not is_test_argument_path(spelling)
                or not policy.is_configured_protected(spelling)
                or folded.name == "__init__.py"
                or folded.as_posix() in known
            ):
                raise ValueError(
                    f"Invalid or reserved audit test path: {path!r}. "
                    "Use a new test file name that no acceptance or audit test uses."
                )
    return canonical


def _prior_paths(policy: PathPolicy, task: Task) -> set[str]:
    """Snapshot names under all case spellings of the allowed test parents."""
    paths: set[str] = set()
    for parent in _parents(task):
        directories = [policy.root]
        for part in parent.parts:
            next_dirs = []
            for directory in directories:
                for entry in directory.iterdir():
                    if entry.name.casefold() != part.casefold():
                        continue
                    try:
                        inspected = policy.inspect(
                            entry.relative_to(policy.root).as_posix()
                        )
                    except ValueError:
                        continue
                    if not inspected.hidden and inspected.path.is_dir():
                        next_dirs.append(entry)
            directories = next_dirs
        paths.update(
            entry.relative_to(policy.root).as_posix().casefold()
            for directory in directories
            for entry in directory.iterdir()
        )
    return paths


class AuditorTools:
    def __init__(
        self,
        config: RelayConfig,
        *,
        cwd: Path,
        log_dir: Path,
        task: Task,
        tasks: Iterable[Task],
        emit: Callable[[Event], None],
        now: Callable[[], datetime],
    ) -> None:
        self._config = config
        self._log_dir = log_dir
        self._task = task
        self._tasks = tuple(tasks)
        self._read = BuilderTools(
            config, cwd=cwd, log_dir=log_dir, task=task, emit=emit, now=now
        )
        self._policy = PathPolicy(
            cwd,
            protected_paths=config.policy.protected_paths,
            runner_config_paths=config.policy.runner_config_paths,
            exclude=config.worktree.exclude,
        )
        self._prior = _prior_paths(self._policy, task)
        self._written: dict[str, PathInspection] = {}

    def seed_gate_logs(self, gates: GateRun) -> dict[Path, str]:
        return {
            entry.log_path: self._read.allow_log(entry.log_path)
            for entry in gates.entries
            if entry.log_path is not None
        }

    def execute(self, call: ToolCall, *, max_output_bytes: int) -> AuditToolResult:
        if call.name in _READ_TOOLS:
            return AuditToolResult(
                self._read.execute(call, max_output_bytes=max_output_bytes).text
            )
        budget = min(max_output_bytes, self._config.context.tool_output_max_bytes)
        definition = _AUDIT_TOOLS.get(call.name)
        if definition is None:
            return AuditToolResult(
                utf8_prefix(f"Error: Unknown tool {call.name!r}", budget)
            )
        try:
            args = definition[0].model_validate(call.arguments)
            if isinstance(args, AuditVerdict):
                return AuditToolResult(utf8_prefix("Verdict submitted.", budget), args)
            if isinstance(args, _WriteAuditTest):
                return AuditToolResult(utf8_prefix(self._write(args), budget))
            assert isinstance(args, _TestPath)
            return AuditToolResult(self._run_test(args.path, budget))
        except (OSError, ValueError) as exc:
            error = (
                str(exc.errors(include_input=False, include_url=False)[0]["msg"])
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            error = error.encode("utf-8", errors="backslashreplace").decode("utf-8")
            return AuditToolResult(utf8_prefix(f"Error: {error}", budget))

    def _inspect(self, path: str) -> PathInspection:
        return audit_test_path(self._policy, self._task, self._tasks, path)

    def _existing(self, inspected: PathInspection) -> PathInspection:
        original = self._written.get(inspected.lexical.casefold())
        lexical_path = self._policy.root / inspected.lexical
        siblings = inspected.path.parent.iterdir()
        if (
            original is None
            or original.path != inspected.path
            or lexical_path.is_symlink()
            or not inspected.path.is_file()
            or sum(
                sibling.name.casefold() == inspected.path.name.casefold()
                for sibling in siblings
            )
            != 1
        ):
            raise ValueError(
                f"Audit test is not a session-created file: {inspected.lexical!r}"
            )
        return original

    def _write(self, args: _WriteAuditTest) -> str:
        if "\0" in args.content:
            raise ValueError("File content must not contain a NUL byte")
        inspected = self._inspect(args.path)
        name = inspected.lexical.casefold()
        if name in self._written:
            original = self._written[name]
            if inspected.lexical != original.lexical:
                raise ValueError(f"Audit test path collides by case: {args.path!r}")
            self._existing(inspected)
            file = decode_text(inspected.path.read_bytes())
        else:
            parent = inspected.path.parent
            resolved = inspected.resolved.casefold()
            if (
                name in self._prior
                or resolved in self._prior
                or any(
                    item.resolved.casefold() == resolved
                    for item in self._written.values()
                )
                or (
                    parent.is_dir()
                    and any(
                        entry.name.casefold() == inspected.path.name.casefold()
                        for entry in parent.iterdir()
                    )
                )
            ):
                raise ValueError(f"Audit test path already exists: {args.path!r}")
            file = TextFile("")
        atomic_write_bytes(inspected.path, file.encode(args.content))
        self._written[name] = inspected
        return f"Wrote {inspected.lexical}."

    def _run_test(self, path: str, budget: int) -> str:
        original = self._existing(self._inspect(path))
        report = run_acceptance(
            self._config,
            cwd=self._policy.root,
            log_dir=self._log_dir,
            test_paths=(original.lexical,),
        )
        entry = report.entries[0]
        status = f"exit code: {entry.returncode}, status: {entry.status}"
        if entry.error is not None:
            status += f" ({entry.error})"
        log = entry.log_path
        if log is None:
            return utf8_prefix(status, budget)
        handle = self._read.log_handle(log)
        header = f"{status} [log: {handle}]"
        text = utf8_prefix(f"{header}\n{scrub_log(log).output}", budget)
        if text.startswith(header):
            self._read.allow_log(log)
        return text

    def capture_tests(self) -> tuple[dict[str, bytes], frozenset[str]]:
        """Capture only the session's current, still-valid evidence files."""
        files: dict[str, bytes] = {}
        invalid: set[str] = set()
        for name, written in self._written.items():
            try:
                inspected = self._inspect(written.lexical)
                self._existing(inspected)
                files[written.lexical] = inspected.path.read_bytes()
            except (OSError, ValueError):
                invalid.add(name)
        return files, frozenset(invalid)
