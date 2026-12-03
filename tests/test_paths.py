import ctypes
import sys
from pathlib import Path

import pytest

from relay.tools.paths import PathPolicy, compile_glob, normalize_glob, normalize_path


@pytest.mark.parametrize(
    ("pattern", "candidate", "matches"),
    [
        ("**/conftest.py", "conftest.py", True),
        ("**/conftest.py", "a/b/CONFTEST.PY", True),
        ("**/conftest.py", "a/b/my_conftest.py", False),
        ("**/.venv/**", ".venv/Scripts/python.exe", True),
        ("**/.venv/**", "pkg/.venv/lib/x.py", True),
        ("**/.venv/**", "pkg/.venv", True),
        ("**/.venv/**", "pkg/.venv2/lib/x.py", False),
        ("a/**/b.py", "a/b.py", True),
        ("a/**/b.py", "a/sub/dir/b.py", True),
        ("a/**/**/b.py", "a/b.py", True),
        ("a/**/**/b.py", "a/sub/dir/b.py", True),
        ("**", "pkg/.venv/lib/x.py", True),
        ("Tests\\Acceptance\\", "tests/acceptance", True),
        ("Tests\\Acceptance\\", "tests/acceptance/nested/a.py", True),
        ("Tests\\Acceptance\\", "tests/acceptance2/a.py", False),
        ("foo/*.py", "foo/bar/baz.py", False),
        ("foo/?.py", "foo/a.py", True),
        ("foo/?.py", "foo/ab.py", False),
        ("foo/a?b.py", "foo/a/b.py", False),
        ("[ab].py", "a.py", True),
        ("[ab].py", "ba.py", False),
        ("[!ab].py", "C.py", True),
        ("[!ab].py", "A.py", False),
        ("a[!b]c.py", "a/c.py", False),
        ("[a-c].py", "B.py", True),
        ("[]x].py", "].py", True),
        ("[[]x.py", "[x.py", True),
        ("a+b.(py)", "a+b.(py)", True),
        ("a+b.(py)", "aab.xpy", False),
        ("STRASSE.py", "Straße.py", True),
    ],
)
def test_compile_glob_matches_normalized_folded_candidates(
    pattern: str, candidate: str, matches: bool
) -> None:
    assert (
        compile_glob(pattern).fullmatch(candidate.casefold()) is not None
    ) == matches


@pytest.mark.parametrize("pattern", ["foo**bar", "**.py", "***", "[a", "a/[!b"])
def test_compile_glob_rejects_malformed_patterns(pattern: str) -> None:
    with pytest.raises(ValueError):
        compile_glob(pattern)


def test_normalize_glob_for_git_pathspec() -> None:
    assert normalize_glob("Tests\\Acceptance\\") == "Tests/Acceptance/**"


def test_normalize_path_preserves_spelling() -> None:
    assert normalize_path(".\\Pkg\\Source.py") == "Pkg/Source.py"


@pytest.mark.parametrize(
    "path",
    [
        "",
        ".",
        "./",
        "././foo.py",
        "../foo.py",
        "pkg/../foo.py",
        "pkg/./foo.py",
        "pkg//foo.py",
        "pkg/",
        "/foo.py",
        "\\\\host\\share\\foo.py",
        "C:foo.py",
        "foo.py:ads",
        "foo\x00.py",
        "foo\n.py",
        "foo\x1f.py",
        "foo\x7f.py",
        "pkg./foo.py",
        "pkg /foo.py",
        "foo.",
        "foo ",
        "nul.py",
        "pkg/CON.txt",
        "PrN",
        "aux.doc",
        "COM1.tar.gz",
        "pkg/LPT9.txt",
    ],
)
def test_normalize_path_rejects_unsafe_spelling(path: str) -> None:
    with pytest.raises(ValueError):
        normalize_path(path)


def test_policy_compares_all_flags_case_insensitively(tmp_path: Path) -> None:
    policy = PathPolicy(
        tmp_path,
        protected_paths=["tests/acceptance/"],
        runner_config_paths=["**/conftest.py"],
        exclude=["**/.venv/**"],
        historical_tests=["old/Acceptance/Test.py", "old/Acceptance/[test].py"],
    )
    assert policy.inspect(".GIT").hidden
    assert policy.inspect(".ReLaY/run.json").hidden
    assert policy.inspect("nested/.git/config").hidden
    config = policy.inspect("Tests/Acceptance/Conftest.py")
    assert config.protected
    assert config.runner_config
    assert not config.hidden
    assert policy.inspect("old/acceptance/test.PY").protected
    assert policy.inspect("old/acceptance/[TEST].py").protected
    assert not policy.inspect("old/acceptance/t.py").protected
    assert not policy.inspect("old/acceptance/other.py").protected
    excluded = policy.inspect("Pkg/.VENV/Lib/x.py")
    assert excluded.excluded
    assert not excluded.hidden
    assert not excluded.protected


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if sys.platform == "win32" and exc.winerror == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevation")
        raise


def test_policy_applies_to_symlink_targets_inside_root(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").touch()
    protected_dir = tmp_path / "tests" / "acceptance"
    protected_dir.mkdir(parents=True)
    (protected_dir / "existing.py").touch()
    (tmp_path / "conftest.py").touch()
    excluded_dir = tmp_path / ".venv"
    excluded_dir.mkdir()
    _symlink(tmp_path / "readme.txt", tmp_path / ".git" / "config")
    _symlink(tmp_path / "specs", protected_dir, directory=True)
    _symlink(tmp_path / "runner.py", tmp_path / "conftest.py")
    _symlink(tmp_path / "dep", excluded_dir, directory=True)

    policy = PathPolicy(
        tmp_path,
        protected_paths=["tests/acceptance/"],
        runner_config_paths=["**/conftest.py"],
        exclude=["**/.venv/**"],
    )
    assert policy.inspect("readme.txt").hidden
    assert policy.inspect("runner.py").runner_config
    assert policy.inspect("dep").excluded
    assert policy.inspect("specs/existing.py").protected
    new_file = policy.inspect("specs/new/deep.py")
    assert new_file.protected
    assert new_file.lexical == "specs/new/deep.py"
    assert new_file.resolved == "tests/acceptance/new/deep.py"
    assert new_file.path == protected_dir.resolve() / "new" / "deep.py"


def test_policy_applies_to_lexical_symlink_names(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").touch()
    _symlink(tmp_path / "conftest.py", tmp_path / "notes.txt")
    inspected = PathPolicy(tmp_path, runner_config_paths=["conftest.py"]).inspect(
        "conftest.py"
    )
    assert inspected.resolved == "notes.txt"
    assert inspected.runner_config


def test_policy_rejects_existing_and_missing_paths_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "existing.py").touch()
    _symlink(root / "escape", outside, directory=True)
    _symlink(root / "missing-target", tmp_path / "missing", directory=True)
    policy = PathPolicy(root)
    for path in [
        "escape/existing.py",
        "escape/create/new.txt",
        "missing-target/new.txt",
    ]:
        with pytest.raises(ValueError):
            policy.inspect(path)


def test_policy_rejects_dangling_links_inside_root(tmp_path: Path) -> None:
    _symlink(tmp_path / "alias", tmp_path / "future", directory=True)
    policy = PathPolicy(tmp_path)
    with pytest.raises(ValueError):
        policy.inspect("alias/new.txt")


def test_policy_rejects_non_directory_ancestor(tmp_path: Path) -> None:
    (tmp_path / "file.txt").touch()
    with pytest.raises(ValueError):
        PathPolicy(tmp_path).inspect("file.txt/child.py")


def test_policy_resolves_root_symlink(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    actual.mkdir()
    (actual / "file.txt").touch()
    link = tmp_path / "worktree"
    _symlink(link, actual, directory=True)
    assert PathPolicy(link).inspect("file.txt").path == actual.resolve() / "file.txt"


def test_policy_resolves_windows_junctions(tmp_path: Path) -> None:
    if sys.platform == "win32":
        from _winapi import CreateJunction

        root = tmp_path / "repo"
        protected = root / "tests"
        protected.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        CreateJunction(str(protected), str(root / "alias"))
        CreateJunction(str(outside), str(root / "outside"))

        policy = PathPolicy(root, protected_paths=["tests/"])
        assert policy.inspect("alias/new.py").protected
        with pytest.raises(ValueError):
            policy.inspect("outside/new.py")
    else:
        pytest.skip("Windows directory junctions")


@pytest.mark.skipif(
    sys.platform != "win32", reason="Windows case-insensitive path resolution"
)
def test_policy_resolves_mixed_case_spelling(tmp_path: Path) -> None:
    tests = tmp_path / "Tests" / "Acceptance"
    tests.mkdir(parents=True)
    (tests / "Test_New.py").touch()
    inspected = PathPolicy(tmp_path, protected_paths=["tests/acceptance/"]).inspect(
        "tESTS/aCCEPTANCE/tEST_nEW.PY"
    )
    assert inspected.protected
    assert inspected.lexical == "tESTS/aCCEPTANCE/tEST_nEW.PY"
    assert inspected.resolved == "Tests/Acceptance/Test_New.py"


def test_policy_resolves_short_root_and_short_protected_target(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 8.3 aliases")
    root = tmp_path / "Relay Repository With Long Name"
    protected_dir = root / "Protected Directory With Long Name"
    protected_dir.mkdir(parents=True)
    (protected_dir / "test.py").touch()
    get_short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    get_short_path.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
    get_short_path.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(32768)
    size = get_short_path(str(protected_dir), buffer, len(buffer))
    assert 0 < size < len(buffer)
    short_target = Path(buffer.value)
    if short_target.name == protected_dir.name or short_target.parent.name == root.name:
        pytest.skip("The test volume did not assign 8.3 aliases")

    inspected = PathPolicy(
        short_target.parent, protected_paths=["Protected Directory With Long Name/"]
    ).inspect(f"{short_target.name}/test.py")
    assert inspected.protected
    assert inspected.resolved == "Protected Directory With Long Name/test.py"
    assert inspected.path == protected_dir.resolve() / "test.py"
