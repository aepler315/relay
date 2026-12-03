"""Resolve and run worktree commands with isolated stdin and captured output."""

import math
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Literal, overload

if sys.platform == "win32":
    from relay._winproc import start_process as _start_process
    from relay._winproc import windows_command_line
else:

    @contextmanager
    def _start_process(
        argv: list[str], *, cwd: Path, env: dict[str, str], merge_stderr: bool
    ) -> Iterator[
        tuple[IO[bytes], IO[bytes] | None, Callable[[float], int], Callable[[], None]]
    ]:
        with subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            start_new_session=True,
        ) as process:

            def kill_tree() -> None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)

            assert process.stdout is not None
            yield process.stdout, process.stderr, process.wait, kill_tree


_HOST_ENV_VARS = {"VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH", "PYTEST_ADDOPTS"}


def _env_key(key: str) -> str:
    return key.upper() if sys.platform == "win32" else key


def _host_env() -> dict[str, str]:
    return {_env_key(key): value for key, value in os.environ.items()}


def _search_path(cwd: Path, path_prepend: Sequence[str], inherited: str) -> str:
    directories = [
        str(cwd / prefix) for prefix in path_prepend if (cwd / prefix).is_dir()
    ]
    if inherited:
        directories.append(inherited)
    return os.pathsep.join(directories)


def _resolve(command: str, *, cwd: Path, search_path: str) -> str:
    if not command or "\0" in command:
        raise ValueError("Expected a nonempty executable name without NUL characters")

    if os.path.dirname(command):
        # An absolute input keeps shutil.which's PATHEXT lookup in the target
        # directory, even when Windows would otherwise prefer Relay's cwd.
        executable = shutil.which(os.path.abspath(cwd / command))
    else:
        directories = (
            [str(cwd / path) for path in search_path.split(os.pathsep)]
            if search_path
            else []
        )
        executable = shutil.which(command, path=os.pathsep.join(directories))
        if (
            sys.platform == "win32"
            and executable
            and not Path(executable).is_absolute()
        ):
            # shutil.which can implicitly prepend Relay's cwd on Windows.
            executable = None
            for directory in directories:
                executable = shutil.which(str(Path(directory) / command))
                if executable is not None:
                    break

    if executable is None:
        raise FileNotFoundError(f"Command not found: {command}")
    return os.path.abspath(executable)


def resolve_executable(
    command: str, *, cwd: Path, path_prepend: Sequence[str] = ()
) -> str:
    """Resolve a command using the worktree's executable search path."""
    cwd = cwd.absolute()
    search_path = _search_path(cwd, path_prepend, _host_env().get("PATH", os.defpath))
    return _resolve(command, cwd=cwd, search_path=search_path)


def command_line_length(
    argv: Sequence[str], *, executable: str, cwd: Path
) -> tuple[int, int]:
    """Return the serialized command length and the platform's batching ceiling."""
    args = [executable, *argv[1:]]
    if sys.platform == "win32":
        application, command_line = windows_command_line(args, cwd=cwd, env=_host_env())
        length = len(command_line.encode("utf-16-le", errors="surrogatepass")) // 2
        return length, 6000 if application is not None else 24000
    return sum(len(os.fsencode(arg)) + 1 for arg in args), 65536


@overload
def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float = 30,
    path_prepend: Sequence[str] = (),
    api_key_envs: Iterable[str] = (),
    merge_stderr: bool = True,
    binary: Literal[False] = False,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float = 30,
    path_prepend: Sequence[str] = (),
    api_key_envs: Iterable[str] = (),
    merge_stderr: bool = True,
    binary: Literal[True],
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[bytes]: ...


@overload
def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float = 30,
    path_prepend: Sequence[str] = (),
    api_key_envs: Iterable[str] = (),
    merge_stderr: bool = True,
    binary: bool,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]: ...


def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float = 30,
    path_prepend: Sequence[str] = (),
    api_key_envs: Iterable[str] = (),
    merge_stderr: bool = True,
    binary: bool = False,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run an argv command, capture its output, and terminate lingering descendants."""
    if isinstance(argv, str) or not argv or any("\0" in arg for arg in argv):
        raise ValueError("Expected a nonempty argv sequence without NUL characters")
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("Timeout must be finite and nonnegative")

    cwd = cwd.absolute()
    env = _host_env()
    env["PATH"] = _search_path(cwd, path_prepend, env.get("PATH", os.defpath))
    args = [_resolve(argv[0], cwd=cwd, search_path=env["PATH"]), *argv[1:]]
    for key in (*_HOST_ENV_VARS, *api_key_envs):
        env.pop(_env_key(key), None)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")

    expired = None
    returncode = 0
    with (
        ThreadPoolExecutor(max_workers=2 if not merge_stderr else 1) as readers,
        _start_process(args, cwd=cwd, env=env, merge_stderr=merge_stderr) as (
            stdout,
            stderr,
            wait,
            kill_tree,
        ),
    ):
        try:
            stdout_read = readers.submit(stdout.read)
            stderr_read = readers.submit(stderr.read) if stderr is not None else None
            returncode = wait(timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            expired = exc
        finally:
            # Children may still hold write ends after the main process exits.
            kill_tree()
        out = stdout_read.result()
        err = stderr_read.result() if stderr_read is not None else None

    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("wb") as log:
            log.write(out)
            if err is not None:
                log.write(err)
    if expired is not None:
        expired.output = out
        expired.stderr = err
        raise expired
    if binary:
        return subprocess.CompletedProcess(args, returncode, out, err)
    return subprocess.CompletedProcess(
        args,
        returncode,
        out.decode("utf-8", errors="replace"),
        err.decode("utf-8", errors="replace") if err is not None else None,
    )


def capture_command(
    argv: list[str], *, cwd: Path
) -> subprocess.CompletedProcess[bytes]:
    """Run a host command with separated binary output and closed input."""
    return run_command(argv, cwd=cwd, merge_stderr=False, binary=True)
