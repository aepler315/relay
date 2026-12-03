"""Win32 process creation with a stdio handle list and a kill-on-close job."""

import ctypes
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import IO

# Keep Windows-only ctypes declarations out of POSIX type checking.
assert sys.platform == "win32", "Win32 process support requires Windows"

import msvcrt  # noqa: E402
from ctypes import WinDLL, WinError  # noqa: E402

_CREATE_SUSPENDED = 0x00000004
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESTDHANDLES = 0x00000100
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_INFINITE = 0xFFFFFFFF
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_DWORD_ERROR = 0xFFFFFFFF
_BATCH_META = frozenset('&|<>^%!"\r\n\0')


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicJobLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_kernel32 = WinDLL("kernel32", use_last_error=True)
_kernel32.InitializeProcThreadAttributeList.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_size_t),
]
_kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
_kernel32.UpdateProcThreadAttribute.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
_kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
_kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
_kernel32.DeleteProcThreadAttributeList.restype = None
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
_kernel32.SetInformationJobObject.restype = wintypes.BOOL
_kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPWSTR,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.BOOL,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.LPCWSTR,
    ctypes.POINTER(_StartupInfoEx),
    ctypes.POINTER(_ProcessInformation),
]
_kernel32.CreateProcessW.restype = wintypes.BOOL
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.TerminateProcess.restype = wintypes.BOOL
_kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
_kernel32.ResumeThread.restype = wintypes.DWORD
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.GetExitCodeProcess.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.DWORD),
]
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


def _last_win_error() -> OSError:
    return WinError(ctypes.get_last_error())


def windows_command_line(
    argv: list[str], *, cwd: Path, env: dict[str, str]
) -> tuple[str | None, str]:
    if Path(argv[0]).suffix.casefold() not in {".bat", ".cmd"}:
        return None, subprocess.list2cmdline(argv)

    if any(not _BATCH_META.isdisjoint(arg) for arg in argv):
        raise ValueError(
            "Batch paths and arguments cannot contain cmd metacharacters or newlines"
        )

    configured = env.get("COMSPEC")
    if configured and not os.path.dirname(configured):
        shell = shutil.which(configured, path=env.get("PATH", os.defpath))
    elif configured:
        shell = str((cwd / configured).resolve())
    else:
        root = env.get("SYSTEMROOT") or os.environ.get("SystemRoot")
        shell = str(Path(root) / "System32" / "cmd.exe") if root else None
    if shell is None or not Path(shell).is_file():
        raise FileNotFoundError("Windows command interpreter not found through COMSPEC")
    shell = os.path.abspath(shell)

    # cmd.exe /s strips the outer quote pair before interpreting the command.
    tokens = " ".join(f'"{arg}"' for arg in argv)
    return shell, f'"{shell}" /d /s /c "{tokens}"'


def _new_job(job_handles: ExitStack) -> int:
    job: int | None = _kernel32.CreateJobObjectW(None, None)
    if job is None:
        raise _last_win_error()
    job_handles.callback(_kernel32.CloseHandle, job)
    limits = _ExtendedJobLimits()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    ):
        raise _last_win_error()
    return job


def _output_pipe(parent: ExitStack, child: ExitStack) -> tuple[IO[bytes], int]:
    read_fd, write_fd = os.pipe()
    child.callback(os.close, write_fd)
    with ExitStack() as read_setup:
        read_setup.callback(os.close, read_fd)
        reader = os.fdopen(read_fd, "rb")
        read_setup.pop_all()
    parent.enter_context(reader)
    os.set_handle_inheritable(msvcrt.get_osfhandle(read_fd), False)
    write_handle = msvcrt.get_osfhandle(write_fd)
    os.set_handle_inheritable(write_handle, True)
    return reader, write_handle


def _spawn_suspended(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin: int,
    stdout: int,
    stderr: int,
) -> _ProcessInformation:
    application, command_line = windows_command_line(argv, cwd=cwd, env=env)
    environment = "".join(f"{key}={env[key]}\0" for key in sorted(env, key=str.upper))
    # create_unicode_buffer appends the second NUL after the last entry.
    env_buffer = ctypes.create_unicode_buffer(environment)
    command_buffer = ctypes.create_unicode_buffer(command_line)

    handles = tuple(dict.fromkeys((stdin, stdout, stderr)))
    handle_list = (wintypes.HANDLE * len(handles))(*handles)
    size = ctypes.c_size_t()
    _kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    storage = ctypes.create_string_buffer(size.value)
    attributes = ctypes.cast(storage, ctypes.c_void_p)
    if not _kernel32.InitializeProcThreadAttributeList(
        attributes, 1, 0, ctypes.byref(size)
    ):
        raise _last_win_error()
    try:
        if not _kernel32.UpdateProcThreadAttribute(
            attributes,
            0,
            _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            handle_list,
            ctypes.sizeof(handle_list),
            None,
            None,
        ):
            raise _last_win_error()

        startup = _StartupInfoEx()
        startup.StartupInfo.cb = ctypes.sizeof(startup)
        startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = stdin
        startup.StartupInfo.hStdOutput = stdout
        startup.StartupInfo.hStdError = stderr
        startup.lpAttributeList = attributes
        process = _ProcessInformation()
        flags = (
            _CREATE_SUSPENDED
            # Relay handles console Ctrl+C and lets the tool finish.
            | _CREATE_NEW_PROCESS_GROUP
            | _CREATE_UNICODE_ENVIRONMENT
            | _EXTENDED_STARTUPINFO_PRESENT
        )
        if not _kernel32.CreateProcessW(
            application,
            command_buffer,
            None,
            None,
            True,
            flags,
            env_buffer,
            str(cwd),
            ctypes.byref(startup),
            ctypes.byref(process),
        ):
            raise _last_win_error()
        return process
    finally:
        _kernel32.DeleteProcThreadAttributeList(attributes)


@contextmanager
def start_process(
    argv: list[str], *, cwd: Path, env: dict[str, str], merge_stderr: bool
) -> Iterator[
    tuple[IO[bytes], IO[bytes] | None, Callable[[float], int], Callable[[], None]]
]:
    with ExitStack() as parent, ExitStack() as job_handles, ExitStack() as child:
        job = _new_job(job_handles)
        null = child.enter_context(open(os.devnull, "rb"))
        stdin = msvcrt.get_osfhandle(null.fileno())
        os.set_handle_inheritable(stdin, True)
        stdout, stdout_handle = _output_pipe(parent, child)
        stderr, stderr_handle = (
            (None, stdout_handle) if merge_stderr else _output_pipe(parent, child)
        )

        process = _spawn_suspended(
            argv,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout_handle,
            stderr=stderr_handle,
        )
        parent.callback(_kernel32.CloseHandle, process.hProcess)
        with ExitStack() as thread:
            thread.callback(_kernel32.CloseHandle, process.hThread)
            if not _kernel32.AssignProcessToJobObject(job, process.hProcess):
                error = _last_win_error()
                if _kernel32.TerminateProcess(process.hProcess, 1):
                    _kernel32.WaitForSingleObject(process.hProcess, _INFINITE)
                raise error
            child.close()
            if _kernel32.ResumeThread(process.hThread) == _DWORD_ERROR:
                raise _last_win_error()

        def wait(timeout: float) -> int:
            deadline = time.monotonic() + timeout
            remaining = timeout
            while True:
                milliseconds = math.ceil(min(remaining * 1000, _INFINITE - 1))
                status = _kernel32.WaitForSingleObject(process.hProcess, milliseconds)
                if status == _WAIT_OBJECT_0:
                    exit_code = wintypes.DWORD()
                    if not _kernel32.GetExitCodeProcess(
                        process.hProcess, ctypes.byref(exit_code)
                    ):
                        raise _last_win_error()
                    return exit_code.value
                if status != _WAIT_TIMEOUT:
                    raise _last_win_error()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)

        yield stdout, stderr, wait, job_handles.close
