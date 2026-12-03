"""Run configured gates and selected acceptance tests in a worktree."""

import re
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from typing import Literal

from relay.config import RelayConfig
from relay.git_ops import SetupError
from relay.proc import command_line_length, resolve_executable, run_command
from relay.scrub import ScrubbedLog, scrub_output
from relay.tools.paths import PathPolicy, is_test_argument_path

_SINGLE_FIELD = re.compile(r"\{(path|dir|stem)\}")

GateStatus = Literal["passed", "failed", "skipped"]
GateError = Literal[
    "command_not_found",
    "execution_error",
    "invalid_command",
    "invalid_test_path",
    "missing_test",
    "nonzero_exit",
    "setup_failed",
    "timeout",
]


@dataclass(frozen=True, slots=True)
class GateEntry:
    name: str
    status: GateStatus
    log_path: Path | None = None
    returncode: int | None = None
    error: GateError | None = None
    test_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GateRun:
    """Ordered results with decoded output from the first failed invocation."""

    entries: tuple[GateEntry, ...]
    first_failure_output: str = ""

    @property
    def first_failure(self) -> GateEntry | None:
        return next((entry for entry in self.entries if entry.status == "failed"), None)

    @property
    def passed(self) -> bool:
        return self.first_failure is None

    @property
    def scrubbed_first_failure(self) -> ScrubbedLog | None:
        failure = self.first_failure
        if failure is None or failure.log_path is None:
            return None
        return scrub_output(self.first_failure_output, failure.log_path)


class _TestPathError(ValueError):
    def __init__(self, reason: GateError, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _validated_test(
    policy: PathPolicy, path: str, tracked: frozenset[str] | None
) -> str:
    try:
        inspection = policy.inspect(path)
        if (
            inspection.hidden
            or not is_test_argument_path(inspection.lexical)
            or not is_test_argument_path(inspection.resolved)
        ):
            raise ValueError(f"Unsafe acceptance path: {path!r}")
        is_file = inspection.path.is_file()
    except (ValueError, OSError) as exc:
        raise _TestPathError("invalid_test_path", str(exc)) from exc
    if tracked is not None and not {
        inspection.lexical.casefold(),
        inspection.resolved.casefold(),
    }.issubset(tracked):
        raise _TestPathError(
            "missing_test",
            f"Acceptance test is missing from the candidate tree: {path!r}",
        )
    if not is_file:
        raise _TestPathError(
            "missing_test", f"Acceptance test is missing or is not a file: {path!r}"
        )
    return inspection.lexical


def _file_arg(path: str) -> str:
    # Keep worktree-relative filenames from being interpreted as options.
    return f"./{path}" if path.startswith("-") else path


def _single_argv(template: Sequence[str], path: str) -> list[str]:
    test = PurePosixPath(path)
    values = {
        "path": _file_arg(path),
        "dir": _file_arg(test.parent.as_posix()),
        "stem": test.stem,
    }
    args = []
    for arg in template:
        expanded = _SINGLE_FIELD.sub(lambda match: values[match[1]], arg)
        if expanded.startswith("-") and not arg.startswith("-"):
            raise _TestPathError(
                "invalid_test_path",
                f"Acceptance test would substitute an option for a test target: {path!r}",
            )
        args.append(expanded)
    return args


def _batch_argv(template: Sequence[str], paths: Sequence[str]) -> list[str]:
    return [
        part
        for arg in template
        for part in (list(map(_file_arg, paths)) if arg == "{paths}" else (arg,))
    ]


def _test_executable(template: Sequence[str], *, batch: bool) -> str:
    command = template[0]
    expands = command == "{paths}" if batch else _SINGLE_FIELD.search(command)
    if expands:
        raise ValueError("An acceptance test placeholder cannot be the executable")
    return command


def _command_error(exc: OSError | ValueError) -> GateError:
    if isinstance(exc, FileNotFoundError):
        return "command_not_found"
    if isinstance(exc, ValueError):
        return "invalid_command"
    return "execution_error"


class _Execution:
    def __init__(
        self,
        config: RelayConfig,
        cwd: Path,
        log_dir: Path,
        tracked_test_paths: Iterable[str] | None = None,
    ) -> None:
        self.config = config
        self.cwd = cwd
        self.log_dir = log_dir
        self.entries: list[GateEntry] = []
        self.first_failure_output: str | None = None
        self._invocation_dir: Path | None = None
        self._log_index = 0
        self._api_key_envs = tuple(
            provider.api_key_env for provider in config.providers.values()
        )
        self._tracked = (
            None
            if tracked_test_paths is None
            else frozenset(map(str.casefold, tracked_test_paths))
        )

    def _next_log(self) -> Path:
        if self._invocation_dir is None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._invocation_dir = Path(
                tempfile.mkdtemp(prefix="gates-", dir=self.log_dir)
            )
        self._log_index += 1
        return self._invocation_dir / f"{self._log_index:04d}.log"

    def _fail(
        self,
        name: str,
        error: GateError,
        output: str,
        *,
        paths: tuple[str, ...] = (),
        log_path: Path | None = None,
        returncode: int | None = None,
    ) -> None:
        if self.first_failure_output is None:
            self.first_failure_output = output
        if log_path is None:
            log_path = self._next_log()
        if not log_path.exists():
            log_path.write_text(output, encoding="utf-8", errors="replace")
        self.entries.append(
            GateEntry(name, "failed", log_path, returncode, error, paths)
        )

    def _run(
        self,
        name: str,
        argv: Sequence[str],
        timeout_seconds: int,
        paths: tuple[str, ...] = (),
    ) -> bool:
        log_path = self._next_log()
        try:
            result = run_command(
                argv,
                cwd=self.cwd,
                timeout_seconds=timeout_seconds,
                path_prepend=self.config.worktree.path_prepend,
                api_key_envs=self._api_key_envs,
                log_path=log_path,
            )
        except TimeoutExpired as exc:
            output = exc.output
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            self._fail(
                name,
                "timeout",
                output or f"Command timed out after {timeout_seconds} seconds.",
                paths=paths,
                log_path=log_path,
            )
            return False
        except (OSError, ValueError) as exc:
            self._fail(
                name, _command_error(exc), str(exc), paths=paths, log_path=log_path
            )
            return False
        if result.returncode:
            self._fail(
                name,
                "nonzero_exit",
                result.stdout,
                paths=paths,
                log_path=log_path,
                returncode=result.returncode,
            )
            return False
        self.entries.append(GateEntry(name, "passed", log_path, 0, test_paths=paths))
        return True

    def run_gates(
        self, names: Sequence[str], sync: Callable[[Path], bool] | None
    ) -> bool:
        passed = True
        if sync is not None:
            log_path = self._next_log()
            try:
                if sync(log_path) and log_path.is_file():
                    self.entries.append(GateEntry("setup", "passed", log_path, 0))
            except SetupError as exc:
                self._fail(
                    "setup",
                    exc.reason,
                    exc.output,
                    log_path=log_path,
                    returncode=exc.returncode,
                )
                passed = False
        for name in names:
            if passed:
                passed = self._run(
                    name,
                    self.config.gates.commands[name],
                    self.config.gates.timeout_seconds,
                )
            else:
                self.entries.append(GateEntry(name, "skipped"))
        return passed

    def _run_single(self, policy: PathPolicy, path: str) -> bool:
        name = f"acceptance:{path}"
        try:
            _test_executable(self.config.tests.single, batch=False)
            path = _validated_test(policy, path, self._tracked)
            argv = _single_argv(self.config.tests.single, path)
        except _TestPathError as exc:
            self._fail(name, exc.reason, str(exc), paths=(path,))
            return False
        except ValueError as exc:
            self._fail(name, "invalid_command", str(exc), paths=(path,))
            return False
        return self._run(
            f"acceptance:{path}", argv, self.config.tests.timeout_seconds, (path,)
        )

    def _measure_batch(
        self, template: Sequence[str]
    ) -> tuple[int, int, Callable[[str], int]]:
        command = _test_executable(template, batch=True)
        executable = resolve_executable(
            command, cwd=self.cwd, path_prepend=self.config.worktree.path_prepend
        )
        measure = partial(command_line_length, executable=executable, cwd=self.cwd)
        base, limit = measure(_batch_argv(template, ()))
        prefix, _ = measure([command])
        copies = template.count("{paths}")

        def measure_path(path: str) -> int:
            # The platform serializers quote each argument independently.
            size, _ = measure([command, _file_arg(path)])
            return (size - prefix) * copies

        return base, limit, measure_path

    def _run_batch(
        self, policy: PathPolicy, template: Sequence[str], paths: Iterable[str]
    ) -> None:
        name = "acceptance:batch"
        timeout = self.config.tests.timeout_seconds
        pending: list[str] = []
        length = limit = 0
        measure_path: Callable[[str], int] | None = None
        for raw_path in paths:
            while True:
                try:
                    path = _validated_test(policy, raw_path, self._tracked)
                    if measure_path is None:
                        length, limit, measure_path = self._measure_batch(template)
                    candidate_length = length + measure_path(path)
                except _TestPathError as exc:
                    if not pending:
                        self._fail(
                            f"acceptance:{raw_path}",
                            exc.reason,
                            str(exc),
                            paths=(raw_path,),
                        )
                        break
                except (OSError, ValueError) as exc:
                    if not pending:
                        self._fail(name, _command_error(exc), str(exc), paths=(path,))
                        break
                else:
                    if candidate_length <= limit:
                        pending.append(path)
                        length = candidate_length
                        break
                    if not pending:
                        self._run_single(policy, path)
                        measure_path = None
                        break
                self._run(name, _batch_argv(template, pending), timeout, tuple(pending))
                pending.clear()
                measure_path = None
                # Recheck the next target after the previous runner has exited.
        if pending:
            self._run(name, _batch_argv(template, pending), timeout, tuple(pending))

    def run_acceptance(
        self, paths: Iterable[str], *, batch: bool, stop_on_failure: bool
    ) -> None:
        policy = PathPolicy(self.cwd)
        if batch and self.config.tests.batch is not None and not stop_on_failure:
            self._run_batch(policy, self.config.tests.batch, paths)
            return
        stopped = False
        for path in paths:
            if stopped:
                self.entries.append(
                    GateEntry(f"acceptance:{path}", "skipped", test_paths=(path,))
                )
            else:
                passed = self._run_single(policy, path)
                stopped = stop_on_failure and not passed

    def report(self) -> GateRun:
        return GateRun(tuple(self.entries), self.first_failure_output or "")


def run_gates(
    config: RelayConfig,
    *,
    cwd: Path,
    log_dir: Path,
    test_paths: Iterable[str] = (),
    selected: Iterable[str] | None = None,
    batch: bool = False,
    sync: Callable[[Path], bool] | None = None,
    tracked_test_paths: Iterable[str] | None = None,
) -> GateRun:
    """Run selected gates in config order, followed by selected acceptance tests.

    Pass a worktree's sync method to run due setup before gate and test commands.
    Pass the candidate's tracked paths for post-commit verification.
    """
    requested = (
        {*config.gates.commands, "acceptance"} if selected is None else set(selected)
    )
    if unknown := requested - config.gates.commands.keys() - {"acceptance"}:
        raise ValueError(f"Unknown gates: {', '.join(sorted(unknown))}")
    names = [name for name in config.gates.commands if name in requested]
    execution = _Execution(config, cwd, log_dir, tracked_test_paths)
    gates_passed = execution.run_gates(names, sync)
    if "acceptance" in requested:
        if gates_passed:
            execution.run_acceptance(test_paths, batch=batch, stop_on_failure=False)
        else:
            execution.entries.append(GateEntry("acceptance", "skipped"))
    return execution.report()


def run_acceptance(
    config: RelayConfig,
    *,
    cwd: Path,
    log_dir: Path,
    test_paths: Iterable[str],
    batch: bool = False,
    stop_on_failure: bool = False,
) -> GateRun:
    """Run acceptance targets. PRECHECK uses stop_on_failure to force single mode."""
    execution = _Execution(config, cwd, log_dir)
    execution.run_acceptance(test_paths, batch=batch, stop_on_failure=stop_on_failure)
    return execution.report()


def preflight_commands(config: RelayConfig, *, cwd: Path) -> None:
    """Resolve configured executables, including the batch runner when configured."""
    executables = [argv[0] for argv in config.gates.commands.values()]
    executables.append(_test_executable(config.tests.single, batch=False))
    if config.tests.batch is not None:
        executables.append(_test_executable(config.tests.batch, batch=True))
    for executable in dict.fromkeys(executables):
        resolve_executable(
            executable, cwd=cwd, path_prepend=config.worktree.path_prepend
        )
