import os
import sys
from pathlib import Path

import pytest

from relay import gates
from relay.config import RelayConfig, WorktreeConfig
from relay.gates import preflight_commands, run_acceptance, run_gates
from relay.git_ops import SetupError, Worktree, git_checked


def _python(source: str, *args: str) -> list[str]:
    return [sys.executable, "-c", source, *args]


def _config(
    *,
    gates: dict[str, list[str]] | None = None,
    single: list[str] | None = None,
    batch: list[str] | None = None,
    timeout: int = 300,
) -> RelayConfig:
    role = {"provider": "fake", "model": "fake", "max_output_tokens": 100}
    return RelayConfig.model_validate(
        {
            "gates": {"commands": gates or {"lint": _python("print('linted')")}},
            "tests": {
                "single": single or _python("import sys; print(sys.argv[1])", "{path}"),
                "batch": batch,
                "timeout_seconds": timeout,
            },
            "providers": {
                "fake": {"kind": "anthropic", "api_key_env": "RELAY_TEST_API_KEY"}
            },
            "roles": {
                name: role
                for name in (
                    "mapper",
                    "architect",
                    "builder",
                    "builder_escalated",
                    "auditor",
                )
            },
            "prices": {
                "fake": {
                    "input": 0.0,
                    "cached_input": 0.0,
                    "cache_write": 0.0,
                    "output": 0.0,
                }
            },
        }
    )


def _tests(root: Path, *paths: str) -> tuple[str, ...]:
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    return paths


def _log(entry_path: Path | None) -> bytes:
    assert entry_path is not None
    return entry_path.read_bytes()


def test_selected_gates_follow_config_order_and_skip_after_failure(
    tmp_path: Path,
) -> None:
    config = _config(
        gates={
            "types": _python("print('types first')"),
            "test": _python(
                "import sys; print('test failed', file=sys.stderr); sys.exit(7)"
            ),
            "lint": _python("from pathlib import Path; Path('lint-ran').touch()"),
            "ignored": _python("from pathlib import Path; Path('ignored-ran').touch()"),
        }
    )
    report = run_gates(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "acceptance/check.py"),
        selected=["acceptance", "lint", "test", "types"],
    )
    assert [(entry.name, entry.status) for entry in report.entries] == [
        ("types", "passed"),
        ("test", "failed"),
        ("lint", "skipped"),
        ("acceptance", "skipped"),
    ]
    assert report.first_failure is report.entries[1]
    assert report.entries[1].returncode == 7
    assert report.first_failure_output.strip() == "test failed"
    assert _log(report.entries[0].log_path).strip() == b"types first"
    assert _log(report.entries[1].log_path).strip() == b"test failed"
    assert not (tmp_path / "lint-ran").exists()
    assert not (tmp_path / "ignored-ran").exists()


@pytest.mark.parametrize("batch", [False, True])
def test_cumulative_gate_requires_test_in_candidate_even_if_gate_creates_it(
    tmp_path: Path, batch: bool
) -> None:
    config = _config(
        gates={"test": _python("from pathlib import Path; Path('missing.py').touch()")},
        batch=_python("import sys; print(sys.argv[1:])", "{paths}"),
    )
    _tests(tmp_path, "present.py")

    report = run_gates(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=("missing.py", "present.py"),
        batch=batch,
        tracked_test_paths=("present.py",),
    )

    assert (tmp_path / "missing.py").is_file()
    assert report.first_failure is not None
    assert report.first_failure.name == "acceptance:missing.py"
    assert report.first_failure.error == "missing_test"
    assert report.entries[-1].status == "passed"
    assert report.entries[-1].test_paths == ("present.py",)


def test_gate_report_exposes_scrubbed_first_failure_with_unmodified_log(
    tmp_path: Path,
) -> None:
    config = _config(
        gates={
            "test": _python(
                "import sys; print('\\x1b[31mFAILED test_demo.py::test_first\\x1b[0m'); "
                "print('\\x1b[31mFAILED test_demo.py::test_first\\x1b[0m'); sys.exit(1)"
            )
        }
    )
    report = run_gates(config, cwd=tmp_path, log_dir=tmp_path / "logs")

    failure = report.scrubbed_first_failure
    assert failure is not None
    assert failure.log_path == report.entries[0].log_path
    assert failure.failing_ids == ("test_demo.py::test_first",)
    assert failure.output == "FAILED test_demo.py::test_first"
    assert failure.log_path.read_bytes().count(b"\x1b[31m") == 2


def test_gates_run_sync_before_any_selected_gate(tmp_path: Path) -> None:
    checkout = tmp_path / "main checkout"
    checkout.mkdir()
    git_checked(checkout, "init", "--initial-branch=main")
    git_checked(
        checkout,
        "-c",
        "user.name=Relay Tests",
        "-c",
        "user.email=relay@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    config = _config(
        gates={
            "lint": _python("from pathlib import Path; assert Path('synced').is_file()")
        }
    )
    config.worktree = WorktreeConfig(
        sync=[
            _python(
                "from pathlib import Path; Path('synced').touch(); print('sync ran')"
            )
        ]
    )
    worktree = Worktree.create(
        checkout, config.worktree, "abc123", "integration", "HEAD"
    )
    try:
        paths = _tests(worktree.path, "acceptance/check.py")
        first = run_gates(
            config,
            cwd=worktree.path,
            log_dir=tmp_path / "logs",
            test_paths=paths,
            sync=worktree.sync,
        )
        assert [(entry.name, entry.status) for entry in first.entries] == [
            ("setup", "passed"),
            ("lint", "passed"),
            ("acceptance:acceptance/check.py", "passed"),
        ]
        assert _log(first.entries[0].log_path).strip() == b"sync ran"
        second = run_gates(
            config,
            cwd=worktree.path,
            log_dir=tmp_path / "logs",
            test_paths=paths,
            sync=worktree.sync,
        )
        assert [entry.name for entry in second.entries] == [
            "lint",
            "acceptance:acceptance/check.py",
        ]
        assert second.passed
        assert len({entry.log_path for entry in (*first.entries, *second.entries)}) == 5
    finally:
        worktree.teardown()


def test_failed_sync_is_reported_as_setup_and_skips_gates(tmp_path: Path) -> None:
    def sync(log_path: Path) -> bool:
        raise SetupError(
            stage="sync",
            reason="command_not_found",
            argv=("./missing",),
            output="sync executable missing",
            returncode=None,
        )

    report = run_gates(
        _config(),
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        sync=sync,
        selected=["acceptance", "lint"],
    )
    assert [(entry.name, entry.status) for entry in report.entries] == [
        ("setup", "failed"),
        ("lint", "skipped"),
        ("acceptance", "skipped"),
    ]
    assert report.entries[0].error == "command_not_found"
    assert report.first_failure_output == "sync executable missing"
    assert _log(report.entries[0].log_path) == b"sync executable missing"


def test_single_acceptance_expands_placeholders_and_continues_after_failures(
    tmp_path: Path,
) -> None:
    config = _config(
        single=_python(
            "import sys; print('|'.join(sys.argv[1:])); sys.exit(int(sys.argv[2].endswith('bad')))",
            "{path}",
            "named:{stem}",
            "{dir}",
            "{unknown}",
        )
    )
    paths = _tests(tmp_path, "bad.py", "checks/good.py", "checks/also_bad.py")
    report = run_acceptance(
        config, cwd=tmp_path, log_dir=tmp_path / "logs", test_paths=paths
    )
    assert [(entry.name, entry.status) for entry in report.entries] == [
        ("acceptance:bad.py", "failed"),
        ("acceptance:checks/good.py", "passed"),
        ("acceptance:checks/also_bad.py", "failed"),
    ]
    assert report.first_failure_output.strip() == "bad.py|named:bad|.|{unknown}"
    assert (
        _log(report.entries[1].log_path).strip()
        == b"checks/good.py|named:good|checks|{unknown}"
    )


def test_precheck_uses_single_runner_and_stops_at_first_failure(tmp_path: Path) -> None:
    config = _config(
        single=_python("import sys; print(sys.argv[1]); sys.exit(1)", "{path}"),
        batch=_python("raise RuntimeError('wrong runner')", "{paths}"),
    )
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "first.py", "second.py"),
        stop_on_failure=True,
    )
    assert [(entry.name, entry.status) for entry in report.entries] == [
        ("acceptance:first.py", "failed"),
        ("acceptance:second.py", "skipped"),
    ]
    assert report.first_failure_output.strip() == "first.py"


@pytest.mark.parametrize(
    "path", ["../outside.py", ".git/config", "unsafe&name.py", "absent.py", "folder"]
)
@pytest.mark.parametrize("batch", [False, True])
def test_missing_or_invalid_test_is_reported_without_invoking_runner(
    tmp_path: Path, path: str, batch: bool
) -> None:
    (tmp_path / "folder").mkdir()
    runner = "from pathlib import Path; Path('runner-ran').touch()"
    config = _config(single=_python(runner, "{path}"), batch=_python(runner, "{paths}"))
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=[path],
        batch=batch,
    )
    assert len(report.entries) == 1
    assert report.entries[0].status == "failed"
    assert report.entries[0].error == (
        "missing_test" if path in {"absent.py", "folder"} else "invalid_test_path"
    )
    assert _log(report.entries[0].log_path)
    assert not (tmp_path / "runner-ran").exists()


def test_acceptance_rejects_links_outside_worktree(tmp_path: Path) -> None:
    worktree = tmp_path / "tree"
    worktree.mkdir()
    outside = tmp_path / "outside.py"
    outside.touch()
    try:
        (worktree / "redirect.py").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Creating a symlink is unavailable: {exc}")
    report = run_acceptance(
        _config(),
        cwd=worktree,
        log_dir=tmp_path / "logs",
        test_paths=["redirect.py"],
    )
    assert report.entries[0].error == "invalid_test_path"


def test_gate_missing_executable_has_log_and_structured_error(tmp_path: Path) -> None:
    report = run_gates(
        _config(gates={"lint": ["./does-not-exist"]}),
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
    )
    assert report.entries[0].status == "failed"
    assert report.entries[0].error == "command_not_found"
    assert b"does-not-exist" in _log(report.entries[0].log_path)


def test_acceptance_timeout_preserves_partial_log(tmp_path: Path) -> None:
    config = _config(
        single=_python(
            "import time; print('partial', flush=True); time.sleep(30)", "{path}"
        ),
        timeout=1,
    )
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "one.py"),
    )
    assert report.entries[0].status == "failed"
    assert report.entries[0].error == "timeout"
    assert "partial" in report.first_failure_output
    assert b"partial" in _log(report.entries[0].log_path)


def test_gate_raw_logs_preserve_original_bytes(tmp_path: Path) -> None:
    config = _config(
        gates={
            "../lint": _python(
                "import sys; sys.stdout.buffer.write(bytes((255, 13, 10))); sys.exit(1)"
            )
        }
    )
    report = run_gates(config, cwd=tmp_path, log_dir=tmp_path / "logs")
    path = report.entries[0].log_path
    assert path is not None
    assert path.is_relative_to(tmp_path / "logs")
    assert _log(path) == b"\xff\r\n"
    assert "\ufffd" in report.first_failure_output


def test_batch_chunks_preserve_order_and_fall_back_for_oversize_singleton(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def measure(argv: list[str], *, executable: str, cwd: Path) -> tuple[int, int]:
        base = sum(len(arg) + 1 for arg in config.tests.batch or () if arg != "{paths}")
        return sum(len(arg) + 1 for arg in argv), base + 15

    monkeypatch.setattr(gates, "command_line_length", measure)
    config = _config(
        batch=_python(
            "import sys; print('|'.join(sys.argv[1:])); sys.exit(int('one.py' in sys.argv))",
            "before",
            "{paths}",
            "after",
        )
    )
    paths = _tests(tmp_path, "one.py", "two.py", "oversize_singleton.py", "last.py")
    report = gates.run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=paths,
        batch=True,
    )
    assert [
        (entry.name, entry.status, entry.test_paths) for entry in report.entries
    ] == [
        ("acceptance:batch", "failed", ("one.py", "two.py")),
        ("acceptance:oversize_singleton.py", "passed", ("oversize_singleton.py",)),
        ("acceptance:batch", "passed", ("last.py",)),
    ]
    assert [_log(entry.log_path).strip() for entry in report.entries] == [
        b"before|one.py|two.py|after",
        b"oversize_singleton.py",
        b"before|last.py|after",
    ]
    assert len({entry.log_path for entry in report.entries}) == 3


@pytest.mark.skipif(os.name != "nt", reason="Windows cmd shim limit")
def test_batch_chunks_under_real_windows_cmd_limit(tmp_path: Path) -> None:
    shim = tmp_path / "runner.cmd"
    shim.write_text("@echo off\necho %*\n", encoding="utf-8")
    paths = _tests(tmp_path, *(f"checks/{i:03d}_{'a' * 120}.py" for i in range(55)))
    report = run_acceptance(
        _config(batch=["./runner", "{paths}"]),
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=paths,
        batch=True,
    )
    assert report.passed
    assert len(report.entries) == 2
    assert [path for entry in report.entries for path in entry.test_paths] == list(
        paths
    )
    assert all(
        path.encode() in _log(entry.log_path)
        for entry in report.entries
        for path in entry.test_paths
    )


def test_preflight_identifies_unused_batch_executable_even_when_singles_resolve(
    tmp_path: Path,
) -> None:
    config = _config(batch=["./missing-batch", "{paths}"])
    with pytest.raises(FileNotFoundError, match="missing-batch"):
        preflight_commands(config, cwd=tmp_path)


def test_preflight_rejects_dynamic_batch_executable(
    tmp_path: Path,
) -> None:
    config = _config(batch=["{paths}"])
    with pytest.raises(ValueError, match="executable"):
        preflight_commands(config, cwd=tmp_path)


@pytest.mark.parametrize("batch", [False, True])
def test_acceptance_does_not_treat_test_path_as_executable(
    tmp_path: Path, batch: bool
) -> None:
    config = _config(single=["./{path}"], batch=["{paths}"])
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "check.py"),
        batch=batch,
    )
    assert report.entries[0].error == "invalid_command"


@pytest.mark.parametrize("batch", [False, True])
def test_leading_dash_filename_is_passed_as_path_data(
    tmp_path: Path, batch: bool
) -> None:
    runner = "from pathlib import Path; import sys; assert not sys.argv[1].startswith('-'); assert Path(sys.argv[1]).is_file()"
    config = _config(single=_python(runner, "{path}"), batch=_python(runner, "{paths}"))
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "-q.py"),
        batch=batch,
    )
    assert report.passed


def test_option_shaped_stem_is_rejected_before_starting_runner(tmp_path: Path) -> None:
    config = _config(
        single=_python("from pathlib import Path; Path('runner-ran').touch()", "{stem}")
    )
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "tests/-q.py"),
    )
    assert report.entries[0].error == "invalid_test_path"
    assert not (tmp_path / "runner-ran").exists()


def test_acceptance_batch_revalidates_targets_after_a_prior_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gates, "command_line_length", lambda argv, **_: (len(argv), 4))
    config = _config(
        batch=_python(
            "from pathlib import Path; import sys; print(sys.argv[1]);"
            "Path('two.py').unlink(missing_ok=True)",
            "{paths}",
        )
    )
    report = gates.run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        batch=True,
        test_paths=_tests(tmp_path, "one.py", "two.py", "three.py"),
    )
    assert [(entry.test_paths, entry.status) for entry in report.entries] == [
        (("one.py",), "passed"),
        (("two.py",), "failed"),
        (("three.py",), "passed"),
    ]
    assert report.entries[1].error == "missing_test"


def test_acceptance_passes_provider_environment_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_TEST_API_KEY", "dummy-test-key")
    config = _config(
        single=_python(
            "import os; assert 'RELAY_TEST_API_KEY' not in os.environ", "{path}"
        )
    )
    report = run_acceptance(
        config,
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        test_paths=_tests(tmp_path, "check.py"),
    )
    assert report.passed
