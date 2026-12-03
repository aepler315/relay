import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from relay.config import load_config
from relay.setup import init_repo


def test_empty_repo_gets_commented_stack_examples(tmp_path: Path) -> None:
    created = init_repo(tmp_path)

    assert {path.relative_to(tmp_path).as_posix() for path in created} == {
        "relay.toml",
        ".relay/BRIEF.md",
        ".relay/.gitignore",
    }
    config = (tmp_path / "relay.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(config)
    for table in ("worktree", "gates", "tests"):
        assert table not in parsed
        assert f"# [{table}]" in config
    ignored = (tmp_path / ".relay/.gitignore").read_text().splitlines()
    assert ignored == ["runs/", "plan/", "current_run.json", "relay.lock"]


def test_init_preserves_existing_files_and_fills_missing_files(tmp_path: Path) -> None:
    brief = tmp_path / ".relay/BRIEF.md"
    brief.parent.mkdir()
    brief.write_text("My brief", encoding="utf-8")
    config = tmp_path / "relay.toml"
    config.write_text("# My configuration", encoding="utf-8")

    assert init_repo(tmp_path) == [tmp_path / ".relay/.gitignore"]
    assert init_repo(tmp_path) == []
    assert brief.read_text(encoding="utf-8") == "My brief"
    assert config.read_text(encoding="utf-8") == "# My configuration"


def test_init_refuses_an_escaping_relay_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (repo / ".relay").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks are unavailable: {exc}")

    with pytest.raises(ValueError, match=r"\.relay"):
        init_repo(repo)

    assert not list(outside.iterdir())


def test_python_starter_separates_acceptance_from_repo_gates(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").touch()
    init_repo(tmp_path)

    config = load_config(tmp_path)

    assert "--ignore=tests/acceptance" in config.gates.commands["test"]
    assert "--ignore=.relay" in config.gates.commands["test"]
    assert any(
        "tests[" in arg and r"\.relay" in arg for arg in config.gates.commands["types"]
    )
    assert config.tests.single == ["pytest", "{path}", "-q"]
    assert config.tests.batch == ["pytest", "{paths}", "-q"]
    assert config.tests.disqualify_exit_codes == [2, 3, 4, 5]
    assert any(
        re.search(pattern, "E   ModuleNotFoundError: no module")
        for pattern in config.tests.disqualify_patterns
    )
    assert config.worktree.bootstrap == [["python", "-m", "venv", ".venv"]]


def test_python_lint_gate_preserves_project_exclusions(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff]\nexclude = ["vendor_stubs"]\n', encoding="utf-8"
    )
    init_repo(tmp_path)
    for excluded in ("vendor_stubs", "tests/acceptance", ".relay"):
        directory = tmp_path / excluded
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "excluded.py").write_text("import unused\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("answer = 42\n", encoding="utf-8")
    lint = load_config(tmp_path).gates.commands["lint"]

    result = subprocess.run(
        [sys.executable, "-m", *lint],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("runner", ["vitest", "jest"])
def test_node_starter_uses_detected_test_runner(tmp_path: Path, runner: str) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {runner: "*"}}), encoding="utf-8"
    )
    (tmp_path / "package-lock.json").touch()
    init_repo(tmp_path)

    config = load_config(tmp_path)

    assert config.gates.commands["test"][0] == runner
    assert any(".relay" in arg for arg in config.gates.commands["test"])
    assert any("acceptance" in arg for arg in config.gates.commands["test"])
    assert config.tests.single[0] == runner
    assert config.tests.batch and "{paths}" in config.tests.batch
    assert config.worktree.sync == [["npm", "ci"]]
    assert "**/node_modules/**" in config.worktree.exclude
    assert any(
        re.search(pattern, "SyntaxError: Unexpected token")
        for pattern in config.tests.disqualify_patterns
    )


def test_gradle_starter_targets_separate_acceptance_task(tmp_path: Path) -> None:
    (tmp_path / "gradlew").touch()
    init_repo(tmp_path)

    config = load_config(tmp_path)

    assert config.gates.commands["test"] == ["./gradlew", "check"]
    assert config.tests.single == ["./gradlew", "acceptanceTest", "--tests", "*{stem}"]
    assert config.tests.batch is None
    assert not config.worktree.bootstrap
    assert config.worktree.sync == [["./gradlew", "classes", "testClasses"]]
    assert any(
        re.search(pattern, "error: cannot find symbol")
        for pattern in config.tests.disqualify_patterns
    )
