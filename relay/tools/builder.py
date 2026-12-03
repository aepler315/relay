"""The builder's confined worktree and gate tools."""

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import islice
from pathlib import Path, PurePosixPath
from stat import S_IMODE
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationError,
)

from relay.config import RelayConfig
from relay.gates import GateRun, run_gates
from relay.ledger import estimate_tokens
from relay.providers.base import ToolCall, ToolDefinition
from relay.state.events import DecisionNoted, Event
from relay.state.io import atomic_write_bytes
from relay.state.models import Task
from relay.tools.paths import PathInspection, PathPolicy, compile_glob, normalize_path
from relay.tools.text import (
    TextFile,
    decode_text,
    normalize_newlines,
    numbered_outline,
    utf8_prefix,
)


def _utf8(text: str) -> str:
    text.encode("utf-8")
    return text


def _file_content(text: str) -> str:
    if "\0" in text:
        raise ValueError("File content must not contain a NUL byte")
    return text


def _decision_file(path: str) -> str:
    if path.splitlines() != [path]:
        raise ValueError("Decision paths must fit on one line")
    return normalize_path(path)


_String = Annotated[str, AfterValidator(_utf8)]
_Content = Annotated[_String, AfterValidator(_file_content)]
_DecisionFile = Annotated[
    _String, Field(max_length=200), AfterValidator(_decision_file)
]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _PathArgs(_Args):
    path: _String


class _ReadFile(_PathArgs):
    start: PositiveInt | None = None
    end: PositiveInt | None = None


class _Search(_Args):
    pattern: _String
    glob: _String | None = None


class _ListDir(_PathArgs):
    pass


class _EditFile(_PathArgs):
    old: Annotated[_Content, Field(min_length=1)]
    new: _Content


class _WriteFile(_PathArgs):
    content: _Content


class _RunGates(_Args):
    names: list[_String] | None = None


class _ReadLog(_PathArgs):
    start: PositiveInt
    end: PositiveInt


class _NoteDecision(_Args):
    text: _String
    files: Annotated[list[_DecisionFile], Field(max_length=20)]


class _Finish(_Args):
    summary: _String


_READ_TOOLS: dict[str, tuple[type[_Args], str]] = {
    "read_file": (_ReadFile, "Read numbered lines from a UTF-8 worktree file."),
    "search": (_Search, "Search worktree text with a regex and an optional path glob."),
    "list_dir": (_ListDir, "List one level of a worktree directory."),
}

_TOOLS: dict[str, tuple[type[_Args], str]] = {
    **_READ_TOOLS,
    "edit_file": (_EditFile, "Replace exactly one occurrence of nonempty text."),
    "write_file": (
        _WriteFile,
        "Write a UTF-8 worktree file, creating missing directories.",
    ),
    "run_gates": (_RunGates, "Run configured gates and current acceptance tests."),
    "read_log": (_ReadLog, "Read a numbered range from a log returned by run_gates."),
    "note_decision": (_NoteDecision, "Record a decision and its related paths."),
    "finish": (_Finish, "End the builder session. Call this tool alone."),
}

BUILDER_TOOLS = tuple(
    ToolDefinition(
        name=name, description=description, input_schema=schema.model_json_schema()
    )
    for name, (schema, description) in _TOOLS.items()
)

CHECKOUT_TOOLS = tuple(
    tool.model_copy(
        update={"description": tool.description.replace("worktree", "checkout")}
    )
    for tool in BUILDER_TOOLS
    if tool.name in _READ_TOOLS
)


@dataclass(frozen=True, slots=True)
class ToolResult:
    text: str
    edited: bool = False
    gates: GateRun | None = None
    full_suite: bool = False
    finish: str | None = None


def _bounded_lines(
    lines: Iterable[str], budget: int, *, notice: str = "", truncated: bool = False
) -> str:
    body = "\n".join(lines)
    suffix = f"{notice} (truncated)" if notice else "Output truncated."
    if not truncated:
        text = "\n".join(part for part in (body, notice) if part)
        if len(text.encode("utf-8")) <= budget:
            return text
    room = budget - len(suffix.encode("utf-8")) - 1
    if body and room > 0:
        return utf8_prefix(body, room) + "\n" + suffix
    return utf8_prefix(suffix, budget)


def _text_lines(text: str) -> list[str]:
    return text.removesuffix("\n").split("\n") if text else []


class CheckoutTools:
    """Read confined checkout files with the worker tool limits."""

    def __init__(
        self,
        config: RelayConfig,
        *,
        cwd: Path,
        protected: Iterable[str] = (),
        outline_reads: bool = False,
    ) -> None:
        self._context = config.context
        self._policy = PathPolicy(
            cwd,
            protected_paths=config.policy.protected_paths,
            runner_config_paths=config.policy.runner_config_paths,
            exclude=config.worktree.exclude,
            historical_tests=protected,
        )
        self._outline_pattern = (
            re.compile(config.context.outline_pattern) if outline_reads else None
        )

    def execute_read(self, call: ToolCall, budget: int) -> str:
        """Validate and execute a read call, leaving error replies to the worker."""
        schema, _ = _READ_TOOLS[call.name]
        return self._dispatch_read(schema.model_validate(call.arguments), budget)

    def top_level_listing(self) -> str:
        return self._list_entries(
            self._policy.root, "", self._context.tool_output_max_bytes
        )

    def _dispatch_read(self, args: _Args, budget: int) -> str:
        match args:
            case _ReadFile():
                path = self._readable(args.path).path
                return self._read_file(path, args.start, args.end, budget)
            case _Search():
                return self._search(args, budget)
            case _ListDir():
                return self._list_dir(args.path, budget)
            case _:
                raise AssertionError(f"No checkout read tool for {type(args).__name__}")

    def _read_file(
        self, path: Path, start: int | None, end: int | None, budget: int
    ) -> str:
        text = self._read_text(path).text
        if (
            self._outline_pattern is not None
            and start is None
            and end is None
            and estimate_tokens(text) > self._context.file_max_tokens
        ):
            outline = numbered_outline(
                text, self._outline_pattern, max_chars=self._context.line_max_chars
            ).split("\n")
            limit = self._context.read_max_lines
            return _bounded_lines(
                outline[:limit],
                budget,
                notice="File outline. Specify start and end to read a line range.",
                truncated=len(outline) > limit,
            )
        return self._read_lines(text, start, end, budget)

    def _readable(self, path: str) -> PathInspection:
        inspected = self._policy.inspect(path)
        if inspected.hidden:
            raise ValueError(f"Hidden Relay or Git path: {path!r}")
        return inspected

    @staticmethod
    def _read_bytes(path: Path) -> bytes:
        if not path.is_file():
            raise ValueError(f"Expected a file: {path.name!r}")
        return path.read_bytes()

    def _read_text(self, path: Path) -> TextFile:
        return decode_text(self._read_bytes(path))

    def _read_lines(
        self, text: str, start: int | None, end: int | None, budget: int
    ) -> str:
        start = 1 if start is None else start
        if end is not None and end < start:
            raise ValueError("end must be greater than or equal to start")
        lines = _text_lines(text)
        last_requested = len(lines) if end is None else min(end, len(lines))
        last = min(last_requested, start + self._context.read_max_lines - 1)
        selected = lines[start - 1 : last]
        width = self._context.line_max_chars
        return _bounded_lines(
            (
                f"{number}: {line[:width]}"
                for number, line in enumerate(selected, start)
            ),
            budget,
            notice=f"{len(lines)} total lines",
            truncated=last < last_requested
            or any(len(line) > width for line in selected),
        )

    def _visible_children(
        self, directory: Path, prefix: str
    ) -> Iterator[PathInspection]:
        for entry in sorted(
            directory.iterdir(), key=lambda path: (path.name.casefold(), path.name)
        ):
            # A POSIX filename containing a backslash is not a worker path.
            if "\\" in entry.name:
                continue
            try:
                _utf8(entry.name)
                yield self._readable(prefix + entry.name)
            except ValueError:
                continue

    def _list_dir(self, path: str, budget: int) -> str:
        directory = self._readable(path)
        if not directory.path.is_dir():
            raise ValueError(f"Expected a directory: {path!r}")
        return self._list_entries(directory.path, directory.lexical + "/", budget)

    def _list_entries(self, directory: Path, prefix: str, budget: int) -> str:
        entries: list[str] = []
        limit = self._context.list_max_entries
        count = 0
        for child in self._visible_children(directory, prefix):
            if count < limit:
                name = PurePosixPath(child.lexical).name
                entries.append(name + "/" if child.path.is_dir() else name)
            count += 1
        return _bounded_lines(
            entries, budget, notice=f"{count} total entries", truncated=count > limit
        )

    def _search_files(self) -> Iterator[PathInspection]:
        stack: list[tuple[Path, Iterator[PathInspection]]] = [
            (self._policy.root, self._visible_children(self._policy.root, ""))
        ]
        ancestors = {self._policy.root}
        while stack:
            directory, children = stack[-1]
            try:
                child = next(children)
            except (StopIteration, OSError):
                stack.pop()
                ancestors.remove(directory)
                continue
            if child.excluded:
                continue
            if child.path.is_dir():
                if child.path not in ancestors:
                    ancestors.add(child.path)
                    stack.append(
                        (
                            child.path,
                            self._visible_children(child.path, child.lexical + "/"),
                        )
                    )
            elif child.path.is_file():
                yield child

    def _search(self, args: _Search, budget: int) -> str:
        pattern = re.compile(args.pattern)
        glob = None if args.glob is None else compile_glob(args.glob)
        width = self._context.line_max_chars

        def hits() -> Iterator[str]:
            for file in self._search_files():
                if glob is not None and glob.fullmatch(file.lexical.casefold()) is None:
                    continue
                try:
                    text = self._read_text(file.path).text
                except (OSError, ValueError):
                    continue
                for number, line in enumerate(_text_lines(text), 1):
                    if pattern.search(line):
                        yield f"{file.lexical}:{number}: {line[:width]}"

        limit = self._context.search_max_results
        found = list(islice(hits(), limit + 1))
        if not found:
            return "No matches."
        return _bounded_lines(found[:limit], budget, truncated=len(found) > limit)


class BuilderTools(CheckoutTools):
    def __init__(
        self,
        config: RelayConfig,
        *,
        cwd: Path,
        log_dir: Path,
        task: Task,
        emit: Callable[[Event], None],
        now: Callable[[], datetime],
        sync: Callable[[Path], bool] | None = None,
        protected: Iterable[str] = (),
        test_paths: Iterable[str] | None = None,
    ) -> None:
        self._config = config
        self._task = task
        self._log_dir = log_dir.resolve()
        self._emit = emit
        self._now = now
        self._sync = sync
        self._test_paths = tuple(
            (*task.acceptance.test_files, *task.audit_tests)
            if test_paths is None
            else test_paths
        )
        super().__init__(config, cwd=cwd, protected=(*protected, *self._test_paths))
        self._touched: dict[str, str] = {}
        self._logs: dict[str, Path] = {}

    def log_handle(self, path: Path) -> str:
        """Return a confined, worktree-independent handle for an invocation log."""
        candidate = path.resolve(strict=True)
        handle = candidate.relative_to(self._log_dir).as_posix()
        inspected = PathPolicy(self._log_dir).inspect(handle)
        if inspected.hidden or not candidate.is_file():
            raise ValueError("Log path is no longer available")
        return handle

    def allow_log(self, path: Path) -> str:
        """Allow a log that the orchestrator is showing to the worker."""
        handle = self.log_handle(path)
        self._logs[handle] = self._log_dir / handle
        return handle

    @property
    def touched_files(self) -> tuple[str, ...]:
        """Actual tool-written paths, deduplicated in first-touch order."""
        return tuple(self._touched.values())

    def execute(
        self, call: ToolCall, *, max_output_bytes: int | None = None
    ) -> ToolResult:
        budget = self._context.tool_output_max_bytes
        if max_output_bytes is not None:
            budget = min(budget, max_output_bytes)

        definition = _TOOLS.get(call.name)
        if definition is None:
            return ToolResult(utf8_prefix(f"Error: Unknown tool {call.name!r}", budget))
        try:
            args = definition[0].model_validate(call.arguments)
        except ValidationError as exc:
            error = exc.errors(include_input=False, include_url=False)[0]["msg"]
            return ToolResult(utf8_prefix(f"Error: {error}", budget))

        try:
            result = self._dispatch(args, budget)
        except (OSError, ValueError, re.error) as exc:
            # OS messages can include a file spelling that is not valid UTF-8.
            error = str(exc).encode("utf-8", errors="backslashreplace").decode("utf-8")
            result = ToolResult(f"Error: {error}")
        if isinstance(result, DecisionNoted):
            # Durable journal failures must reach the orchestrator.
            self._emit(result)
            result = ToolResult("Decision recorded.")
        return replace(result, text=utf8_prefix(result.text, budget))

    def _dispatch(self, args: _Args, budget: int) -> ToolResult | DecisionNoted:
        match args:
            case _ReadFile() | _Search() | _ListDir():
                return ToolResult(self._dispatch_read(args, budget))
            case _EditFile():
                return self._edit_file(args)
            case _WriteFile():
                return self._write_file(args)
            case _RunGates():
                return self._run_gates(args.names, budget)
            case _ReadLog():
                return ToolResult(self._read_log(args, budget))
            case _NoteDecision():
                return DecisionNoted(
                    task=self._task.id,
                    attempt_seq=self._task.attempt_seq,
                    ts=self._now(),
                    text=" ".join(args.text.split())[:300],
                    files=args.files,
                )
            case _Finish():
                return ToolResult("Builder finished.", finish=args.summary)
            case _:
                raise AssertionError(f"No builder tool for {type(args).__name__}")

    def _writable(self, path: str) -> PathInspection:
        inspected = self._readable(path)
        if inspected.protected or inspected.excluded:
            raise ValueError(f"Protected or excluded path: {path!r}")
        if inspected.runner_config and self._task.kind == "standard":
            raise ValueError(
                f"Runner configuration is protected for a standard task: {path!r}"
            )
        return inspected

    def _save(
        self, inspected: PathInspection, before: bytes | None, after: bytes
    ) -> ToolResult:
        if before == after:
            return ToolResult(f"No change to {inspected.lexical}.")
        mode = S_IMODE(inspected.path.stat().st_mode) if before is not None else None
        atomic_write_bytes(inspected.path, after, mode=mode)
        self._touched.setdefault(inspected.resolved.casefold(), inspected.resolved)
        return ToolResult(f"Updated {inspected.lexical}.", edited=True)

    def _edit_file(self, args: _EditFile) -> ToolResult:
        inspected = self._writable(args.path)
        before = self._read_bytes(inspected.path)
        original = decode_text(before)
        old = normalize_newlines(args.old)
        index = original.text.find(old)
        if index < 0 or original.text.find(old, index + 1) >= 0:
            raise ValueError("old must match exactly once")
        updated = (
            original.text[:index]
            + normalize_newlines(args.new)
            + original.text[index + len(old) :]
        )
        return self._save(inspected, before, original.encode(updated))

    def _write_file(self, args: _WriteFile) -> ToolResult:
        inspected = self._writable(args.path)
        before = self._read_bytes(inspected.path) if inspected.path.exists() else None
        original = decode_text(before) if before is not None else TextFile("")
        if before is None:
            for parent in PurePosixPath(inspected.lexical).parents:
                if parent != PurePosixPath("."):
                    candidate = self._readable(parent.as_posix())
                    if not candidate.path.exists():
                        self._writable(parent.as_posix())
        return self._save(inspected, before, original.encode(args.content))

    def _run_gates(self, names: list[str] | None, budget: int) -> ToolResult:
        all_names = {*self._config.gates.commands, "acceptance"}
        report = run_gates(
            self._config,
            cwd=self._policy.root,
            log_dir=self._log_dir,
            selected=names,
            test_paths=self._test_paths,
            sync=self._sync,
        )
        lines: list[str] = []
        handles: dict[str, tuple[str, Path]] = {}
        for entry in report.entries:
            line = f"{entry.name}: {entry.status}"
            if entry.error is not None:
                line += f" ({entry.error})"
            if entry.log_path is not None:
                handle = entry.log_path.relative_to(self._log_dir).as_posix()
                line += f" [log: {handle}]"
                handles[line] = (handle, entry.log_path.resolve(strict=True))
            lines.append(line)
        failure = report.scrubbed_first_failure
        if failure is not None and failure.output:
            lines.append(failure.output)
        if not lines:
            lines.append("No gates selected.")
        text = _bounded_lines(lines, budget)
        for line in text.split("\n"):
            if line in handles:
                handle, path = handles[line]
                self._logs[handle] = path
        return ToolResult(
            text, gates=report, full_suite=names is None or set(names) == all_names
        )

    def _read_log(self, args: _ReadLog, budget: int) -> str:
        handle = normalize_path(args.path)
        path = self._logs.get(handle)
        if path is None:
            raise ValueError("Log path was not supplied in this session")
        inspected = PathPolicy(self._log_dir).inspect(handle)
        if inspected.path != path or inspected.hidden:
            raise ValueError("Log path is no longer available")
        text = self._read_bytes(path).decode("utf-8-sig", errors="replace")
        return self._read_lines(normalize_newlines(text), args.start, args.end, budget)
