import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner


def test_help_describes_relay() -> None:
    from relay.cli import app

    result = CliRunner().invoke(app, ["--help"], color=False)

    assert result.exit_code == 0, result.output
    assert "Relay" in result.output
    assert "--help" in result.output


def test_init_creates_starter_files_and_preserves_user_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay.cli import app

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    result = runner.invoke(app, ["init"], color=False)
    assert result.exit_code == 0, result.output
    assert Path("relay.toml").is_file()
    assert "relay.lock" in Path(".relay/.gitignore").read_text().splitlines()
    brief = Path(".relay/BRIEF.md")
    brief.write_text("My brief\n", encoding="utf-8")
    assert runner.invoke(app, ["init"], color=False).exit_code == 0
    assert brief.read_text(encoding="utf-8") == "My brief\n"


def test_init_from_a_linked_worktree_writes_only_to_the_main_checkout(
    tmp_path: Path, git_identity: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay.cli import app

    main = tmp_path / "project with spaces"
    linked = tmp_path / "linked checkout"
    main.mkdir()
    for args in (
        ["init", "--quiet"],
        ["commit", "--allow-empty", "--quiet", "-m", "Initial"],
        ["worktree", "add", "--quiet", "--detach", str(linked)],
    ):
        subprocess.run(
            [*git_identity, *args],
            cwd=main,
            check=True,
            capture_output=True,
        )
    subdir = linked / "nested"
    subdir.mkdir()
    monkeypatch.chdir(subdir)

    result = CliRunner().invoke(app, ["init"], color=False)
    assert result.exit_code == 0, result.output
    assert (main / "relay.toml").is_file()
    assert not (linked / ".relay").exists()
    assert not (linked / "relay.toml").exists()
    assert not (subdir / "relay.toml").exists()


def test_init_refuses_a_worktree_with_no_main_checkout(
    tmp_path: Path, git_identity: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay.cli import app

    project = tmp_path / "project"
    bare = tmp_path / "bare.git"
    linked = tmp_path / "checkout"
    project.mkdir()
    for args in (
        ["init", "--quiet"],
        ["commit", "--allow-empty", "--quiet", "-m", "Initial"],
        ["clone", "--quiet", "--bare", ".", str(bare)],
    ):
        subprocess.run(
            [*git_identity, *args], cwd=project, check=True, capture_output=True
        )
    subprocess.run(
        ["git", "worktree", "add", "--quiet", "--detach", str(linked)],
        cwd=bare,
        check=True,
        capture_output=True,
    )
    monkeypatch.chdir(linked)

    result = CliRunner().invoke(app, ["init"], color=False)
    assert result.exit_code == 1, result.output
    assert "no main checkout" in result.output
    assert not (bare / ".relay").exists()
    assert not (linked / ".relay").exists()


@pytest.fixture
def git_identity() -> list[str]:
    return ["git", "-c", "user.name=Relay", "-c", "user.email=relay@example.test"]
