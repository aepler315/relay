from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from relay import git_ops
from relay.config import WorktreeConfig


def run_git(path: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.longpaths=true", *args], cwd=path, text=True
    ).strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "main checkout"
    path.mkdir()
    run_git(path, "init", "--initial-branch=main")
    run_git(path, "config", "user.email", "relay@example.invalid")
    run_git(path, "config", "user.name", "Relay Tests")
    run_git(path, "config", "core.autocrlf", "false")
    (path / "tracked.txt").write_bytes(b"base\r\n")
    (path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    run_git(path, "add", "--", ".")
    run_git(path, "commit", "-m", "base")
    return path


def make_worktree(
    repo: Path, config: WorktreeConfig | None = None, *, attempt: bool = False
) -> git_ops.Worktree:
    return git_ops.Worktree.create(
        repo,
        config or WorktreeConfig(),
        "abc123",
        "T-001-a1" if attempt else "integration",
        "HEAD",
        attempt=attempt,
    )


def test_stage_verified_tests_commits_ignored_bytes_and_reuses_clean_index(
    repo: Path,
) -> None:
    worktree = make_worktree(repo, attempt=True)
    before = run_git(worktree.path, "rev-parse", "HEAD")
    body = b"\xef\xbb\xbfcheck\r\n"
    committed = git_ops.stage_verified_tests(worktree, {"ignored.txt": body})

    assert committed != before
    assert (worktree.path / "ignored.txt").read_bytes() == body
    assert git_ops.git_checked(worktree.path, "show", "HEAD:ignored.txt") == body
    assert git_ops.stage_verified_tests(worktree, {"ignored.txt": body}) == committed
    assert run_git(repo, "rev-parse", "HEAD") == before


def test_stage_verified_tests_refuses_unrelated_staged_changes(repo: Path) -> None:
    worktree = make_worktree(repo, attempt=True)
    (worktree.path / "tracked.txt").write_bytes(b"bootstrap change")
    run_git(worktree.path, "add", "--", "tracked.txt")

    with pytest.raises(git_ops.GitError, match="clean index"):
        git_ops.stage_verified_tests(worktree, {"ignored.txt": b"approved"})
    assert not (worktree.path / "ignored.txt").exists()


def test_stage_verified_tests_never_commits_to_a_user_branch(repo: Path) -> None:
    worktree = make_worktree(repo, attempt=True)
    before = run_git(worktree.path, "rev-parse", "HEAD")
    run_git(worktree.path, "switch", "-c", "user-feature")

    with pytest.raises(git_ops.GitError, match="attempt branch"):
        git_ops.stage_verified_tests(worktree, {"ignored.txt": b"approved"})

    assert not (worktree.path / "ignored.txt").exists()
    assert run_git(repo, "rev-parse", "refs/heads/user-feature") == before


def test_staging_preserves_worktree_bytes_with_git_clean_conversion(repo: Path) -> None:
    (repo / ".gitattributes").write_text("ignored.txt text eol=lf\n", encoding="utf-8")
    run_git(repo, "add", "--", ".gitattributes")
    run_git(repo, "commit", "-m", "configure text normalization")
    worktree = make_worktree(repo, attempt=True)
    source = b"approved check\r\n"

    git_ops.stage_verified_tests(worktree, {"ignored.txt": source})

    assert (worktree.path / "ignored.txt").read_bytes() == source
    assert (
        git_ops.git_checked(worktree.path, "show", "HEAD:ignored.txt")
        == b"approved check\n"
    )
    assert git_ops.worktree_changes(worktree.path) == []


def test_worktree_changes_lists_tracked_exclusions_and_ignored_untracked(
    repo: Path,
) -> None:
    state = repo / ".relay"
    state.mkdir()
    (state / "staged.txt").write_bytes(b"old")
    (state / "unstaged.txt").write_bytes(b"old")
    (repo / ".gitignore").write_text("conftest.py\n", encoding="utf-8")
    run_git(repo, "add", "--", ".")
    run_git(repo, "commit", "-m", "tracked state")
    worktree = make_worktree(
        repo, WorktreeConfig(exclude=[".relay/**", "**/__pycache__/**"]), attempt=True
    )
    (worktree.path / ".relay" / "staged.txt").write_bytes(b"new")
    run_git(worktree.path, "add", "--", ".relay/staged.txt")
    (worktree.path / ".relay" / "unstaged.txt").write_bytes(b"new")
    (worktree.path / "conftest.py").touch()
    cache = worktree.path / "tests" / "acceptance" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "cache.pyc").touch()

    assert git_ops.worktree_changes(worktree.path, worktree.config.exclude) == [
        ".relay/staged.txt",
        ".relay/unstaged.txt",
        "conftest.py",
    ]


def test_read_commit_blob_ignores_uncommitted_bytes_and_directories(repo: Path) -> None:
    (repo / "tracked.txt").write_bytes(b"new worktree bytes")
    (repo / "directory").mkdir()
    (repo / "directory" / "file").touch()
    run_git(repo, "add", "--", "directory")
    run_git(repo, "commit", "-m", "directory")

    assert git_ops.read_commit_blob(repo, "HEAD", "tracked.txt") == b"base\r\n"
    with pytest.raises(FileNotFoundError):
        git_ops.read_commit_blob(repo, "HEAD", "directory")


def test_registered_worktrees_distinguishes_branch_and_detached(repo: Path) -> None:
    attempt = make_worktree(repo, attempt=True)
    integration = make_worktree(repo)

    assert git_ops.registered_worktrees(repo) == {
        repo: "main",
        attempt.path: "relay/abc123/T-001-a1",
        integration.path: None,
    }


def test_attempt_bootstraps_on_host_path_once_and_keeps_main_checkout_clean(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "host environment")
    monkeypatch.setenv("RELAY_TEST_KEY", "provider secret")
    config = WorktreeConfig(
        bootstrap=[
            [
                sys.executable,
                "-c",
                "import os; from pathlib import Path; "
                "assert 'VIRTUAL_ENV' not in os.environ; "
                "assert 'RELAY_TEST_KEY' not in os.environ; "
                "Path('tool').mkdir(); "
                "Path('bootstrap ran').open('a').write('once\\n')",
            ]
        ],
        path_prepend=["tool"],
    )
    worktree = git_ops.Worktree.create(
        repo,
        config,
        "abc123",
        "T-001-a1",
        "HEAD",
        attempt=True,
        api_key_envs=["RELAY_TEST_KEY"],
    )
    assert worktree.path == config.resolved_root(repo) / "abc123" / "T-001-a1"
    assert run_git(worktree.path, "branch", "--show-current") == "relay/abc123/T-001-a1"
    assert (worktree.path / "bootstrap ran").read_text() == "once\n"
    assert run_git(repo, "branch", "--show-current") == "main"
    assert not (repo / "bootstrap ran").exists()


def test_sync_retries_failed_commands_and_rehashes_matching_files(repo: Path) -> None:
    config = WorktreeConfig(
        sync=[
            [
                sys.executable,
                "-c",
                "from pathlib import Path; "
                "Path('sync history').open('a').write('run\\n'); "
                "raise SystemExit(9 if not Path('ready').exists() else 0)",
            ]
        ],
        resync_on=["**/Lock*.txt"],
    )
    worktree = make_worktree(repo, config)
    watched = worktree.path / "config" / "LOCKFILE.txt"
    watched.parent.mkdir()
    watched.write_bytes(b"original contents\r\n")
    with pytest.raises(git_ops.SetupError) as error:
        worktree.sync()
    assert error.value.stage == "sync"
    assert error.value.reason == "setup_failed"
    assert error.value.returncode == 9
    (worktree.path / "ready").touch()
    assert worktree.sync()
    assert not worktree.sync()
    watched.write_bytes(b"changed contents\r\n")
    assert worktree.sync()
    assert (worktree.path / "sync history").read_text() == "run\nrun\nrun\n"


def test_sync_resolves_executables_relative_to_worktree_path_prepend(
    repo: Path,
) -> None:
    tool = "relay-test-sync"
    worktree = make_worktree(repo, WorktreeConfig(sync=[[tool]], path_prepend=["bin"]))
    with pytest.raises(git_ops.SetupError) as error:
        worktree.sync()
    assert error.value.reason == "command_not_found"
    bin_dir = worktree.path / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        (bin_dir / f"{tool}.cmd").write_text("@echo ran>sync-ran\n", encoding="ascii")
    else:
        executable = bin_dir / tool
        executable.write_text("#!/bin/sh\necho ran >sync-ran\n", encoding="ascii")
        executable.chmod(0o755)
    assert worktree.sync()
    assert (worktree.path / "sync-ran").read_text().strip() == "ran"


def test_failed_sync_that_restores_old_input_still_retries(repo: Path) -> None:
    config = WorktreeConfig(
        sync=[
            [
                sys.executable,
                "-c",
                "from pathlib import Path; lock = Path('lock'); "
                "old = lock.read_bytes(); lock.write_bytes(b'A'); "
                "raise SystemExit(3 if old == b'B' else 0)",
            ]
        ],
        resync_on=["lock"],
    )
    worktree = make_worktree(repo, config)
    lock = worktree.path / "lock"
    lock.write_bytes(b"A")
    assert worktree.sync()
    lock.write_bytes(b"B")
    with pytest.raises(git_ops.SetupError):
        worktree.sync()
    assert lock.read_bytes() == b"A"
    assert worktree.sync()
    assert not worktree.sync()


def test_creation_cleans_up_when_bootstrap_log_cannot_open(repo: Path) -> None:
    log = repo.parent / "directory named log"
    log.mkdir()
    config = WorktreeConfig(bootstrap=[[sys.executable, "-c", "print('bootstrap')"]])
    with pytest.raises(git_ops.SetupError) as error:
        git_ops.Worktree.create(
            repo, config, "abc123", "T-001-a1", "HEAD", attempt=True, log_path=log
        )
    assert error.value.stage == "bootstrap"
    assert not (config.resolved_root(repo) / "abc123" / "T-001-a1").exists()
    assert run_git(repo, "branch", "--format=%(refname:short)") == "main"


def test_staging_preserves_gitignore_and_excludes_nested_caches(repo: Path) -> None:
    worktree = make_worktree(
        repo, WorktreeConfig(exclude=[".relay/", "**/__pycache__/**"])
    )
    for name in (
        ".Relay/state",
        "tests/acceptance/__pycache__/x.pyc",
        "ignored.txt",
        "add.txt",
    ):
        path = worktree.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("added", encoding="utf-8")
    assert worktree.stage() == ["add.txt"]
    assert run_git(worktree.path, "diff", "--cached", "--name-only") == "add.txt"
    run_git(worktree.path, "add", "-f", "--", ".Relay/state")
    with pytest.raises(git_ops.GitError, match=".Relay/state"):
        worktree.stage()


def test_reset_removes_ignored_files_nested_repos_and_empty_dirs(repo: Path) -> None:
    worktree = make_worktree(
        repo, WorktreeConfig(exclude=[".relay/**", ".venv/", "nested/fixture/cache/**"])
    )
    keep = worktree.path / ".venv" / "Scripts" / "python.exe"
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"preserved executable")
    nested = worktree.path / "nested" / "fixture"
    cache = nested / "cache"
    cache.mkdir(parents=True)
    (cache / "saved").touch()
    run_git(nested, "init")
    (nested / "delete").touch()
    (worktree.path / "empty" / "deep").mkdir(parents=True)
    (worktree.path / "ignored.txt").touch()
    (worktree.path / "tracked.txt").write_bytes(b"changed\r\n")
    worktree.reset("HEAD")
    assert keep.read_bytes() == b"preserved executable"
    assert {path.name for path in nested.iterdir()} == {"cache"}
    assert (cache / "saved").is_file()
    assert not (worktree.path / "empty").exists()
    assert not (worktree.path / "ignored.txt").exists()
    assert (worktree.path / "tracked.txt").read_bytes() == b"base\r\n"


def test_staging_accepts_replacing_a_tracked_directory_with_a_file(repo: Path) -> None:
    directory = repo / "replaceable"
    directory.mkdir()
    (directory / "child").touch()
    run_git(repo, "add", "replaceable")
    run_git(repo, "commit", "-m", "add directory")
    worktree = make_worktree(repo)
    staged = worktree.path / "replaceable"
    (staged / "child").unlink()
    staged.rmdir()
    staged.touch()
    assert worktree.stage() == ["replaceable", "replaceable/child"]


@pytest.mark.skipif(
    os.name != "nt", reason="Git for Windows follows junctions during add"
)
def test_staging_does_not_read_files_through_junctions(repo: Path) -> None:
    worktree = make_worktree(repo)
    target = repo.parent / "outside target"
    target.mkdir()
    file = target / "must stay outside.txt"
    file.write_bytes(b"unique contents outside the checkout")
    outside_hash = run_git(repo, "hash-object", str(file))
    junction = worktree.path / "junction"
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)], check=True
    )
    with pytest.raises(git_ops.GitError):
        worktree.stage()
    assert git_ops.git(repo, "cat-file", "-e", outside_hash).returncode != 0


def test_reset_removes_directory_links_without_touching_targets(repo: Path) -> None:
    worktree = make_worktree(repo)
    target = repo.parent / "outside target"
    target.mkdir()
    sentinel = target / "preserve.txt"
    sentinel.write_bytes(b"outside")
    (target / "empty").mkdir()
    link = worktree.path / "nested" / "link"
    link.parent.mkdir()
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True
        )
        assert link.is_junction()
    else:
        link.symlink_to(target, target_is_directory=True)
    worktree.reset("HEAD")
    assert not (worktree.path / "nested").exists()
    assert sentinel.read_bytes() == b"outside"
    assert (target / "empty").is_dir()


@pytest.mark.skipif(
    os.name != "nt", reason="Git for Windows treats junctions as directories"
)
def test_reset_removes_junctions_before_restoring_tracked_directory(repo: Path) -> None:
    (repo / "tracked-dir").mkdir()
    (repo / "tracked-dir" / "file.txt").write_bytes(b"tracked")
    run_git(repo, "add", "tracked-dir")
    run_git(repo, "commit", "-m", "nested directory")
    worktree = make_worktree(repo, attempt=True)
    target = repo.parent / "outside target"
    target.mkdir()
    sentinel = target / "file.txt"
    sentinel.write_bytes(b"outside")
    tracked_dir = worktree.path / "tracked-dir"
    (tracked_dir / sentinel.name).unlink()
    tracked_dir.rmdir()
    empty_target = repo.parent / "outside empty"
    empty_target.mkdir()
    empty_junction = worktree.path / "empty-junction"
    for link, external in ((tracked_dir, target), (empty_junction, empty_target)):
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(external)],
            check=True,
        )
    git_ops.reset_worktree(worktree.path, "HEAD", detach=True)
    assert not run_git(worktree.path, "branch", "--show-current")
    assert sentinel.read_bytes() == b"outside"
    assert not tracked_dir.is_junction()
    assert (tracked_dir / sentinel.name).read_bytes() == b"tracked"
    assert empty_target.is_dir()
    assert not empty_junction.exists()


def test_reset_refuses_main_checkout(repo: Path) -> None:
    file = repo / "tracked.txt"
    file.write_bytes(b"uncommitted user edits")
    with pytest.raises(git_ops.GitError, match="linked worktree"):
        git_ops.reset_worktree(repo, "HEAD")
    assert file.read_bytes() == b"uncommitted user edits"


@pytest.mark.skipif(os.name == "nt", reason="POSIX filenames can contain a colon")
def test_staging_refuses_nonportable_paths(repo: Path) -> None:
    worktree = make_worktree(repo)
    (worktree.path / "bad:name").touch()
    with pytest.raises(git_ops.GitError, match="bad:name"):
        worktree.stage()


def test_sweep_removes_strictly_matching_unowned_attempt_branches(repo: Path) -> None:
    for name in (
        "relay/integration",
        "relay/abc123/T-001-a1",
        "relay/abc123/T-002-a2",
        "relay/abc123/old-integration-a1",
        "relay/DEF456/T-003-a1",
        "relay/abc123/T-003-a1-suffix",
    ):
        run_git(repo, "branch", name)
    root = WorktreeConfig().resolved_root(repo)
    assert not git_ops.sweep_worktrees(
        repo,
        root,
        owned_branches=["relay/abc123/T-002-a2"],
        current_integration_branch="relay/abc123/old-integration-a1",
    )
    assert set(run_git(repo, "branch", "--format=%(refname:short)").splitlines()) == {
        "main",
        "relay/integration",
        "relay/abc123/T-002-a2",
        "relay/abc123/old-integration-a1",
        "relay/DEF456/T-003-a1",
        "relay/abc123/T-003-a1-suffix",
    }


def test_teardown_removes_read_only_long_paths_and_attempt_branch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = make_worktree(repo, attempt=True)
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    run_git(repo, "worktree", "lock", str(worktree.path))
    file = worktree.path.joinpath(*(["long-directory name-" * 3] * 4), "read only.txt")
    if os.name == "nt":
        file = Path("\\\\?\\" + str(file))
    file.parent.mkdir(parents=True)
    file.write_bytes(b"untracked")
    file.chmod(stat.S_IREAD)
    assert not worktree.teardown()
    assert not worktree.path.exists()
    assert run_git(repo, "branch", "--format=%(refname:short)") == "main"


def test_teardown_preserves_an_unregistered_directory_at_an_attempt_path(
    repo: Path,
) -> None:
    root = WorktreeConfig().resolved_root(repo)
    path = root / "abc123" / "T-001-a1"
    path.mkdir(parents=True)
    file = path / "keep.txt"
    file.write_bytes(b"user data")
    [warning] = git_ops.teardown_worktree(
        repo, root, path, branch="relay/abc123/T-001-a1"
    )
    assert warning.code == "worktree_leak"
    assert file.read_bytes() == b"user data"


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing modes")
def test_locked_directory_teardown_returns_warning_and_can_be_retried(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    from ctypes import wintypes

    worktree = make_worktree(repo, attempt=True)
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    if sys.platform != "win32":
        pytest.skip("Windows directory sharing modes")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    directory = create_file(
        str(worktree.path), 0x80000000, 3, None, 3, 0x02000000, None
    )
    assert directory != ctypes.c_void_p(-1).value
    try:
        [warning] = worktree.teardown()
        assert warning.code == "worktree_leak"
        assert worktree.path.is_dir()
    finally:
        close_handle(directory)
    assert not worktree.teardown()
    assert run_git(repo, "branch", "--format=%(refname:short)") == "main"


def test_worktree_git_ignores_inherited_repo_selectors(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(repo.parent / "absent.git"))
    assert git_ops.git_checked(repo, "branch", "--show-current") == b"main\n"


def test_git_stderr_warning_cannot_corrupt_nul_delimited_paths(repo: Path) -> None:
    run_git(repo, "config", "core.warnAmbiguousRefs", "true")
    run_git(repo, "branch", "ambiguous")
    run_git(repo, "tag", "ambiguous")
    result = git_ops.git(repo, "ls-files", "-z", "--with-tree=ambiguous")
    assert result.returncode == 0
    assert result.stdout == b".gitignore\0tracked.txt\0"
    assert b"ambiguous" in result.stderr
