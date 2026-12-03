"""Confined checkout reads and staged writes for planning workers."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from relay._git_fs import first_link, is_link
from relay.config import RelayConfig
from relay.providers.base import ProviderModel, ToolCall, ToolDefinition
from relay.state.io import atomic_write_json, atomic_write_text
from relay.state.models import Task, TaskList, TaskPlan
from relay.tools.builder import CHECKOUT_TOOLS, CheckoutTools
from relay.tools.paths import is_test_argument_path, normalize_path
from relay.tools.text import utf8_prefix

PlanningPhase = Literal["mapper", "plan", "test"]


class _WriteDocument(ProviderModel):
    content: str


class _WriteTasks(ProviderModel):
    tasks: list[TaskPlan]


class _WriteAcceptanceTest(_WriteDocument):
    path: str


_READ_NAMES = frozenset(tool.name for tool in CHECKOUT_TOOLS)
_DOCUMENTS = {
    "write_repo_map": "REPO_MAP.md",
    "write_spec": "SPEC.md",
    "write_invariants": "INVARIANTS.md",
}
_WRITES: dict[str, tuple[type[ProviderModel], str]] = {
    "write_repo_map": (_WriteDocument, "Save the repository map. Call alone."),
    "write_spec": (_WriteDocument, "Save or revise the specification."),
    "write_invariants": (
        _WriteDocument,
        "Save or revise the invariants after the spec.",
    ),
    "write_tasks": (_WriteTasks, "Save plan fields after the invariants. Call alone."),
    "write_acceptance_test": (
        _WriteAcceptanceTest,
        "Save a test at a path declared in the current task's acceptance.test_files.",
    ),
}
_PHASE_WRITES: dict[PlanningPhase, tuple[str, ...]] = {
    "mapper": ("write_repo_map",),
    "plan": ("write_spec", "write_invariants", "write_tasks"),
    "test": ("write_acceptance_test",),
}
_WRITE_DEFINITIONS = {
    name: ToolDefinition(
        name=name, description=description, input_schema=args.model_json_schema()
    )
    for name, (args, description) in _WRITES.items()
}


def _definitions(phase: PlanningPhase) -> tuple[ToolDefinition, ...]:
    return (
        *CHECKOUT_TOOLS,
        *(_WRITE_DEFINITIONS[name] for name in _PHASE_WRITES[phase]),
    )


MAPPER_TOOLS = _definitions("mapper")
ARCHITECT_PLAN_TOOLS = _definitions("plan")
ARCHITECT_TEST_TOOLS = _definitions("test")


@dataclass(frozen=True, slots=True)
class PlanningToolResult:
    text: str
    terminal: bool = False


class PlanningTools(CheckoutTools):
    def __init__(
        self,
        config: RelayConfig,
        *,
        cwd: Path,
        staging: Path,
        phase: PlanningPhase,
        task: Task | None = None,
        greenfield: bool = False,
    ) -> None:
        super().__init__(config, cwd=cwd, outline_reads=True)
        relative = staging.absolute().relative_to(cwd.absolute()).as_posix()
        if relative.casefold() != ".relay/plan/staging":
            raise ValueError("Planning writes require .relay/plan/staging")
        if phase == "test" and task is None:
            raise ValueError("A test-writing session requires a task")
        self._staging = relative
        self._phase_writes = _PHASE_WRITES[phase]
        self._greenfield = greenfield
        self._task = task
        self._paths = (
            {path.casefold(): path for path in task.acceptance.test_files}
            if task is not None
            else {}
        )
        self._last_document: str | None = None
        self._finished = False

    @property
    def ready_for_tasks(self) -> bool:
        return self._last_document == "write_invariants" and not self._finished

    @property
    def missing_tests(self) -> tuple[str, ...]:
        missing: list[str] = []
        for path in self._paths.values():
            try:
                exists = self._test_target(path).is_file()
            except (OSError, ValueError):
                exists = False
            if not exists:
                missing.append(path)
        return tuple(missing)

    def _staged_file(self, path: str) -> Path:
        inspected = self._policy.inspect(f"{self._staging}/{path}")
        if inspected.resolved.casefold() != inspected.lexical.casefold():
            raise ValueError(f"Unsafe staging path: {path!r}")
        root = self._policy.root
        target = root / inspected.lexical
        try:
            link = first_link(root, target)
        except FileNotFoundError:
            return target
        if link != target or is_link(target) or not target.is_file():
            raise ValueError(f"Unsafe staging file: {path!r}")
        return target

    def _test_target(self, path: str) -> Path:
        assert self._task is not None
        path = normalize_path(path)
        declared = self._paths.get(path.casefold())
        if declared is None:
            raise ValueError(
                f"Path is absent from {self._task.id}.acceptance.test_files: {path!r}"
            )
        inspected = self._policy.inspect(declared)
        if (
            inspected.hidden
            or not inspected.configured_protected
            or not is_test_argument_path(inspected.lexical)
            or not is_test_argument_path(inspected.resolved)
        ):
            raise ValueError(
                f"Invalid or unprotected acceptance test path: {declared!r}"
            )
        return self._staged_file(f"acceptance/{self._task.id}/{declared}")

    def _write_document(self, name: str, content: str) -> PlanningToolResult:
        if name == "write_spec" and self._last_document == "write_invariants":
            raise ValueError("SPEC.md is already finalized by write_invariants")
        if name == "write_invariants" and self._last_document is None:
            raise ValueError("Complete write_spec before write_invariants")
        filename = _DOCUMENTS[name]
        atomic_write_text(self._staged_file(filename), content)
        self._last_document = name
        self._finished = name == "write_repo_map"
        return PlanningToolResult(f"Wrote {filename}.", terminal=self._finished)

    def _write(self, name: str, arguments: object) -> PlanningToolResult:
        schema, _ = _WRITES[name]
        args = schema.model_validate(arguments)
        if isinstance(args, _WriteTasks):
            if not self.ready_for_tasks:
                raise ValueError(
                    "Complete write_spec and write_invariants before write_tasks"
                )
            tasks = TaskList(
                greenfield=self._greenfield,
                tasks=[Task.model_validate(task.model_dump()) for task in args.tasks],
            )
            atomic_write_json(self._staged_file("tasks.json"), tasks)
            self._finished = True
            return PlanningToolResult("Wrote tasks.json.", terminal=True)
        assert isinstance(args, _WriteDocument)
        if "\0" in args.content:
            raise ValueError("File content must not contain a NUL byte")
        if isinstance(args, _WriteAcceptanceTest):
            target = self._test_target(args.path)
            atomic_write_text(target, args.content)
            return PlanningToolResult("Acceptance test written.")
        return self._write_document(name, args.content)

    def execute(
        self, call: ToolCall, *, max_output_bytes: int | None = None
    ) -> PlanningToolResult:
        budget = self._context.tool_output_max_bytes
        if max_output_bytes is not None:
            budget = min(budget, max_output_bytes)
        try:
            if self._finished:
                raise ValueError("Planning phase has ended")
            if call.name in _READ_NAMES:
                result = PlanningToolResult(self.execute_read(call, budget))
            elif call.name in self._phase_writes:
                result = self._write(call.name, call.arguments)
            else:
                raise ValueError(f"Unknown tool {call.name!r}")
        except (OSError, ValueError, re.error) as exc:
            error = (
                exc.errors(include_input=False, include_url=False)[0]["msg"]
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            error = error.encode("utf-8", errors="backslashreplace").decode("utf-8")
            result = PlanningToolResult(f"Error: {error}")
        return PlanningToolResult(utf8_prefix(result.text, budget), result.terminal)
