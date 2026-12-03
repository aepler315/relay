import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from relay import proc
from relay.state.lock import repo_lock


def test_merged_output_preserves_raw_bytes_and_order(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "gate.log"
    result = proc.run_command(
        [
            sys.executable,
            "-c",
            "import os, sys; assert sys.stdin.buffer.read() == b''; "
            "os.write(1, b'one\\r\\n'); os.write(2, b'two\\xff\\r\\n'); "
            "os.write(1, b'three\\r\\n'); sys.exit(7)",
        ],
        cwd=tmp_path,
        log_path=log,
    )

    assert result.returncode == 7
    assert result.stderr is None
    assert result.stdout == "one\r\ntwo\ufffd\r\nthree\r\n"
    assert log.read_bytes() == b"one\r\ntwo\xff\r\nthree\r\n"


def test_split_binary_streams_are_drained_independently(tmp_path: Path) -> None:
    result = proc.capture_command(
        [
            sys.executable,
            "-c",
            "import os; os.write(2, b'warning: stderr\\n' * 12000); "
            "os.write(1, b'file\\xff\\0another file\\0')",
        ],
        cwd=tmp_path,
    )

    assert result.returncode == 0
    assert result.stdout == b"file\xff\0another file\0"
    assert result.stderr == b"warning: stderr\n" * 12000


def test_child_environment_strips_host_tools_and_provider_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = (
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "PYTHONPATH",
        "PYTEST_ADDOPTS",
        "RELAY_TEST_KEY",
    )
    for key in keys:
        monkeypatch.setenv(key, "host-only")
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")

    result = proc.run_command(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        cwd=tmp_path,
        api_key_envs=["RELAY_TEST_KEY"],
    )
    child_env = json.loads(result.stdout)

    assert not set(keys).intersection(child_env)
    assert child_env["PYTHONUTF8"] == "1"
    assert child_env["PYTHONIOENCODING"] == "utf-8"


def test_missing_executable_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        proc.run_command(["relay-process-test-not-an-executable"], cwd=tmp_path)


@pytest.mark.parametrize("argv", [[], [""], [sys.executable, "bad\0argument"]])
def test_invalid_argv_raises_value_error(tmp_path: Path, argv: list[str]) -> None:
    with pytest.raises(ValueError):
        proc.run_command(argv, cwd=tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process creation errors")
def test_windows_reports_native_spawn_error(tmp_path: Path) -> None:
    (tmp_path / "invalid.exe").write_bytes(b"not a Windows executable")

    with pytest.raises(OSError) as error:
        proc.run_command(["./invalid.exe"], cwd=tmp_path)

    # Windows can identify the malformed image as a bad format or machine type.
    assert getattr(error.value, "winerror", None) in {193, 216}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch resolution")
def test_cmd_shim_on_prepended_path_accepts_spaces(tmp_path: Path) -> None:
    tools = tmp_path / "tools with spaces"
    tools.mkdir()
    (tools / "shim name.cmd").write_bytes(b"@echo off\r\necho %~1\r\n")

    result = proc.run_command(
        ["shim name", "argument with spaces"], cwd=tmp_path, path_prepend=[tools.name]
    )

    assert result.returncode == 0
    assert result.stdout == "argument with spaces\r\n"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows implicit cwd search")
def test_cmd_search_uses_worktree_prepend_ahead_of_parent_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.chdir(host)
    (host / "shim.cmd").write_bytes(b"@echo off\r\necho host\r\n")
    worktree = tmp_path / "worktree"
    tools = worktree / "tools"
    tools.mkdir(parents=True)
    (tools / "shim.cmd").write_bytes(b"@echo off\r\necho worktree\r\n")

    assert (
        proc.run_command(["shim"], cwd=worktree, path_prepend=[tools.name]).stdout
        == "worktree\r\n"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch resolution")
@pytest.mark.parametrize("command", ["./gradlew", "./gradlew.bat", ".\\gradlew"])
def test_relative_gradle_wrapper_resolves_against_worktree(
    tmp_path: Path, command: str
) -> None:
    (tmp_path / "gradlew.bat").write_bytes(b"@echo off\r\necho wrapper\r\n")

    assert proc.run_command([command], cwd=tmp_path).stdout == "wrapper\r\n"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch validation")
@pytest.mark.parametrize(
    "invalid", ["&", "|", "<", ">", "^", "%", "!", '"', "\r", "\n"]
)
def test_cmd_shim_rejects_unsafe_argument(tmp_path: Path, invalid: str) -> None:
    (tmp_path / "shim.cmd").write_bytes(b"@echo off\r\necho invoked>sentinel.txt\r\n")

    with pytest.raises(ValueError):
        proc.run_command(["./shim.cmd", f"before{invalid}after"], cwd=tmp_path)

    assert not (tmp_path / "sentinel.txt").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows environment key handling")
def test_windows_env_deduplicates_case_and_keeps_last_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = dict(os.environ)
    environment.pop("PATH", None)
    environment.update(
        {"Path": "earlier", "PATH": "later", "Relay_Test_Key": "private"}
    )
    monkeypatch.setattr(os, "environ", environment)

    result = proc.run_command(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['PATH']); "
            "print('RELAY_TEST_KEY' in os.environ)",
        ],
        cwd=tmp_path,
        api_key_envs=["relay_test_key"],
    )

    assert result.stdout.splitlines() == ["later", "False"]


def test_unrelated_inheritable_lock_handle_is_not_inherited(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows handle inheritance")
    import msvcrt

    script = (
        "import ctypes, sys; "
        "buffer = ctypes.create_unicode_buffer(4096); "
        "ctypes.windll.kernel32.GetFinalPathNameByHandleW("
        "ctypes.c_void_p(int(sys.argv[1])), buffer, len(buffer), 0); "
        "print(buffer.value)"
    )
    with repo_lock(tmp_path) as lock:
        handle = msvcrt.get_osfhandle(lock.fileno())
        os.set_handle_inheritable(handle, True)
        # Exercise the immediate native child without the venv's Python launcher.
        native_python: str = getattr(sys, "_base_executable", sys.executable)
        result = proc.run_command(
            [native_python, "-c", script, str(handle)], cwd=tmp_path
        )

    assert result.returncode == 0
    assert "relay.lock" not in result.stdout


@pytest.mark.parametrize("timeout", [False, True])
def test_process_tree_releases_inherited_stdout(tmp_path: Path, timeout: bool) -> None:
    grandchild = (
        "from time import sleep; print('grandchild started', flush=True); sleep(10)"
    )
    child = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], close_fds=False); "
        "time.sleep(0.4); print('parent finished', flush=True)"
    )
    if timeout:
        child += "; time.sleep(10)"
    args = [sys.executable, "-c", child]
    log = tmp_path / "process.log"
    start = time.monotonic()

    if timeout:
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            proc.run_command(args, cwd=tmp_path, timeout_seconds=1.5, log_path=log)
        assert raised.value.output == log.read_bytes()
    else:
        result = proc.run_command(args, cwd=tmp_path, timeout_seconds=5, log_path=log)
        assert result.returncode == 0

    assert time.monotonic() - start < 5
    output = log.read_bytes()
    assert b"grandchild started" in output
    assert b"parent finished" in output


def test_command_line_length_uses_resolved_command_and_os_units(tmp_path: Path) -> None:
    argv = ["ignored", "a b", "😀"]
    if sys.platform == "win32":
        executable = r"C:\path with spaces\tool.exe"
        expected = (len(f'"{executable}" "a b" ') + 2, 24000)
    else:
        executable = "/path with spaces/tool"
        expected = (len(os.fsencode(executable)) + 1 + 4 + 5, 65536)

    assert (
        proc.command_line_length(argv, executable=executable, cwd=tmp_path) == expected
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch command length")
def test_cmd_length_includes_shell_and_wrapper_quoting(tmp_path: Path) -> None:
    shell = Path(os.environ["COMSPEC"]).resolve()
    executable = r"C:\path with spaces\tool.cmd"
    expected = f'"{shell}" /d /s /c ""{executable}" "one" "two words""'

    assert proc.command_line_length(
        ["ignored", "one", "two words"], executable=executable, cwd=tmp_path
    ) == (len(expected), 6000)
