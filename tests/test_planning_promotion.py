import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from relay import promotion
from relay._git_fs import clean_tree, remove_tree
from relay.state.io import atomic_write_bytes, atomic_write_json
from relay.state.models import Acceptance, Task, TaskList

_TEST = Path("T-1/tests/acceptance/test_new.py")


def _put(path: Path, contents: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)


def _seed_plan(root: Path, *, greenfield: bool = True) -> tuple[Path, Path]:
    relay = root / ".relay"
    stage = relay / "plan/staging"
    _put(relay / "REPO_MAP.md", b"prior map\n")
    _put(relay / "SPEC.md", b"prior specification\n")
    _put(relay / "acceptance/T-old/old.py", b"prior test\n")
    _put(relay / "tasks.json", b"prior tasks\n")
    _put(stage / "SPEC.md", b"S-1 New specification\n")
    _put(stage / "INVARIANTS.md", b"I-1 New invariant\n")
    if not greenfield:
        _put(stage / "REPO_MAP.md", b"new map\n")
    _put(stage / "acceptance" / _TEST, b"assert True\n")
    task = Task(
        id="T-1",
        kind="scaffold" if greenfield else "standard",
        title="New feature",
        spec_refs=["S-1"],
        description="Add a feature.",
        target_files=["feature.py"],
        acceptance=Acceptance(test_files=["tests/acceptance/test_new.py"]),
    )
    atomic_write_json(
        stage / "tasks.json", TaskList(greenfield=greenfield, tasks=[task])
    )
    return relay, stage


def _directory_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_preparing_staging_discards_old_outputs_and_keeps_the_journal(
    tmp_path: Path,
) -> None:
    relay, stage = _seed_plan(tmp_path)
    journal = stage.parent / "ledger.jsonl"
    journal.write_bytes(b"{")

    assert promotion.prepare_plan_staging(tmp_path) == stage

    assert list(stage.iterdir()) == []
    assert journal.read_bytes() == b"{"
    assert (relay / "SPEC.md").read_bytes() == b"prior specification\n"


def test_preparing_staging_preserves_a_pending_snapshot(tmp_path: Path) -> None:
    _, stage = _seed_plan(tmp_path)
    (stage.parent / "promote.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="promotion"):
        promotion.prepare_plan_staging(tmp_path)

    assert (stage / "acceptance" / _TEST).read_bytes() == b"assert True\n"


@pytest.mark.parametrize("relative", [".relay", ".relay/plan", ".relay/plan/staging"])
def test_preparing_staging_refuses_linked_ancestors(
    tmp_path: Path, relative: str
) -> None:
    link = tmp_path / "repo" / relative
    link.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    _put(outside / "sentinel", b"unrelated\n")
    _directory_link(link, outside)

    with pytest.raises(ValueError, match="link"):
        promotion.prepare_plan_staging(tmp_path / "repo")

    assert [entry.name for entry in outside.iterdir()] == ["sentinel"]


def test_promotion_checks_staged_tests_before_the_marker(tmp_path: Path) -> None:
    relay, stage = _seed_plan(tmp_path)
    (stage / "acceptance" / _TEST).unlink()

    with pytest.raises(ValueError, match="Missing staged file"):
        promotion.promote_plan(tmp_path)

    assert not (stage.parent / "promote.json").exists()
    assert (relay / "SPEC.md").read_bytes() == b"prior specification\n"


@pytest.mark.parametrize("linked_path", ["plan/staging/acceptance", "acceptance"])
def test_promotion_refuses_linked_acceptance(tmp_path: Path, linked_path: str) -> None:
    relay, stage = _seed_plan(tmp_path / "repo")
    outside = tmp_path / "outside"
    (relay / linked_path).rename(outside)
    _directory_link(relay / linked_path, outside)

    with pytest.raises(ValueError, match="link"):
        promotion.promote_plan(tmp_path / "repo")

    assert not (stage.parent / "promote.json").exists()
    assert (relay / "SPEC.md").read_bytes() == b"prior specification\n"


def test_promotion_matches_staged_acceptance_tree(tmp_path: Path) -> None:
    relay, stage = _seed_plan(tmp_path)
    extra = Path("T-1/tests/acceptance/support.py")
    empty = Path("T-1/tests/acceptance/empty")
    _put(stage / "acceptance" / extra, b"helper\n")
    (stage / "acceptance" / empty).mkdir()
    _put(relay / "acceptance" / empty / "stale.py", b"stale\n")
    (relay / "acceptance/empty_old").mkdir()

    promotion.promote_plan(tmp_path)

    assert (relay / "acceptance" / _TEST).read_bytes() == b"assert True\n"
    assert (relay / "acceptance" / extra).read_bytes() == b"helper\n"
    assert list((relay / "acceptance" / empty).iterdir()) == []
    assert not (relay / "acceptance/T-old").exists()
    assert not (relay / "acceptance/empty_old").exists()
    assert not (relay / "REPO_MAP.md").exists()


class _Interrupted(RuntimeError):
    pass


@pytest.mark.parametrize(
    ("operation", "greenfield"),
    [
        ("promote.json", False),
        ("SPEC.md", False),
        ("INVARIANTS.md", False),
        ("REPO_MAP.md", False),
        ("REPO_MAP.md", True),
        ("test_new.py", False),
        ("stale cleanup", False),
        ("tasks.json", False),
        ("marker deletion", False),
        ("staging deletion", False),
    ],
)
def test_restart_recovers_from_each_promotion_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, greenfield: bool
) -> None:
    relay, stage = _seed_plan(tmp_path, greenfield=greenfield)
    marker = stage.parent / "promote.json"
    staged_tasks = (stage / "tasks.json").read_bytes()

    def interrupt(step: str) -> None:
        if step == operation:
            raise _Interrupted(step)

    unlink = Path.unlink

    def write_then_interrupt(path: Path, data: bytes) -> None:
        atomic_write_bytes(path, data)
        interrupt(path.name)

    def clean_then_interrupt(
        root: Path, excluded: Callable[[Path], bool], *, remove_contents: bool
    ) -> None:
        clean_tree(root, excluded, remove_contents=remove_contents)
        interrupt("stale cleanup")

    def remove_then_interrupt(path: Path) -> None:
        remove_tree(path)
        if path == stage:
            interrupt("staging deletion")

    def unlink_then_interrupt(path: Path, missing_ok: bool = False) -> None:
        unlink(path, missing_ok=missing_ok)
        if path == marker:
            interrupt("marker deletion")
        if path == relay / "REPO_MAP.md":
            interrupt("REPO_MAP.md")

    with monkeypatch.context() as fault:
        fault.setattr(promotion, "atomic_write_bytes", write_then_interrupt)
        fault.setattr(promotion, "clean_tree", clean_then_interrupt)
        fault.setattr(promotion, "remove_tree", remove_then_interrupt)
        fault.setattr(Path, "unlink", unlink_then_interrupt)
        with pytest.raises(_Interrupted, match=operation):
            promotion.promote_plan(tmp_path)

    if operation in {"marker deletion", "staging deletion"}:
        assert not promotion.finish_plan_promotion(tmp_path)
    else:
        assert marker.is_file()
        assert (stage / "acceptance" / _TEST).read_bytes() == b"assert True\n"
        if operation == "promote.json":
            assert (relay / "SPEC.md").read_bytes() == b"prior specification\n"
            assert (relay / "acceptance/T-old/old.py").read_bytes() == b"prior test\n"
        if operation != "tasks.json":
            assert (relay / "tasks.json").read_bytes() == b"prior tasks\n"
        assert promotion.finish_plan_promotion(tmp_path)

    assert (relay / "SPEC.md").read_bytes() == b"S-1 New specification\n"
    assert (relay / "INVARIANTS.md").read_bytes() == b"I-1 New invariant\n"
    assert (relay / "tasks.json").read_bytes() == staged_tasks
    assert (relay / "acceptance" / _TEST).read_bytes() == b"assert True\n"
    assert not (relay / "acceptance/T-old").exists()
    if greenfield:
        assert not (relay / "REPO_MAP.md").exists()
    else:
        assert (relay / "REPO_MAP.md").read_bytes() == b"new map\n"
    assert not marker.exists()
    if operation == "marker deletion":
        assert not list(promotion.prepare_plan_staging(tmp_path).iterdir())
    else:
        assert not stage.exists()
    assert not promotion.finish_plan_promotion(tmp_path)
