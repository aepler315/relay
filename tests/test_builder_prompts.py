from datetime import UTC, datetime
from pathlib import Path

import pytest

from relay.budget import estimate_approval_budget
from relay.config import (
    ContextConfig,
    GuillotineConfig,
    PriceConfig,
    RelayConfig,
    RoleConfig,
)
from relay.git_ops import git_checked
from relay.prompts.builder import (
    build_task_block,
    builder_repo_delta,
    load_builder_prefix,
)
from relay.state.events import Event, WarningEvent
from relay.state.models import Acceptance, Task


@pytest.fixture
def config() -> RelayConfig:
    role = RoleConfig(provider="local", model="test", max_output_tokens=10)
    return RelayConfig.model_validate(
        {
            "gates": {"commands": {"lint": ["ruff", "check", "."]}},
            "tests": {"single": ["pytest", "{path}"]},
            "providers": {"local": {"kind": "fake", "api_key_env": "TEST_KEY"}},
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"),
                role,
            ),
            "prices": {
                "test": {
                    "input": 0,
                    "output": 0,
                    "cache_write": 0,
                    "cached_input": 0,
                }
            },
        }
    )


@pytest.fixture
def relay_dir(tmp_path: Path) -> Path:
    directory = tmp_path / ".relay"
    directory.mkdir()
    (directory / "SPEC.md").write_text("S-1 Ship the parser", encoding="utf-8")
    (directory / "INVARIANTS.md").write_text("I-1 Ignore blank lines", encoding="utf-8")
    (directory / "REPO_MAP.md").write_text("Planning date 2026-12-01", encoding="utf-8")
    (directory / "DECISIONS.md").write_text(
        "# Decisions\n- [2026-12-01][T-01] Keep the parser small (parser.py)\n"
        "- [2026-02-30][T-01] Invalid date ()\n",
        encoding="utf-8",
    )
    return directory


@pytest.fixture
def task() -> Task:
    return Task(
        id="T-02",
        kind="standard",
        title="Update the parser",
        spec_refs=["S-1"],
        description="Match an empty value consistently.",
        target_files=["parser.py"],
        acceptance=Acceptance(test_files=["tests/acceptance/test_parser.py"]),
        audit_tests=["tests/acceptance/test_audit.py"],
        context_files=["context.py"],
        lessons=["Check the empty-value behavior early."],
    )


def _now() -> datetime:
    return datetime(2026, 12, 1, 8, tzinfo=UTC)


def test_prefix_is_reused_byte_for_byte_until_config_excerpt_changes(
    config: RelayConfig, relay_dir: Path
) -> None:
    run_dir = relay_dir / "runs" / "abc123"
    prefix = load_builder_prefix(relay_dir, run_dir, config)
    original_bytes = (run_dir / "prefix.json").read_bytes()
    assert prefix.decisions_count == 1
    fragments = (
        "tests/acceptance",
        '"name": "read_file"',
        "[gates",
        "[tests]",
        "[worktree]",
        "S-1 Ship the parser",
        "I-1 Ignore blank lines",
        "Planning date 2026-12-01",
        "# Decisions",
        "Keep the parser small",
    )
    positions = [prefix.prefix.index(fragment) for fragment in fragments]
    assert positions == sorted(positions)
    assert "TEST_KEY" not in prefix.prefix

    (relay_dir / "DECISIONS.md").write_text(
        "- [2026-12-01][T-02] Add a new entry ()\n", encoding="utf-8"
    )
    config.caps.run_usd = 80.0
    assert load_builder_prefix(relay_dir, run_dir, config) == prefix
    assert (run_dir / "prefix.json").read_bytes() == original_bytes

    config.gates.commands["lint"].append("--preview")
    updated = load_builder_prefix(relay_dir, run_dir, config)
    assert updated.config_hash != prefix.config_hash
    assert updated.decisions_count == 1
    assert "--preview" in updated.prefix
    assert "Add a new entry" in updated.prefix
    assert "Keep the parser small" not in updated.prefix


def test_task_block_preserves_section_order_and_adds_only_new_decisions(
    config: RelayConfig, relay_dir: Path, task: Task, tmp_path: Path
) -> None:
    prefix = load_builder_prefix(relay_dir, relay_dir / "runs" / "abc123", config)
    with (relay_dir / "DECISIONS.md").open("a", encoding="utf-8") as stream:
        stream.write("Some prose\n- [2026-12-02][T-03] Use strict values (strict.py)\n")
    cwd = tmp_path / "worktree"
    (cwd / "tests" / "acceptance").mkdir(parents=True)
    (cwd / "parser.py").write_text("target data", encoding="utf-8")
    (cwd / "tests/acceptance/test_parser.py").write_text(
        "acceptance data", encoding="utf-8"
    )
    (cwd / "tests/acceptance/test_audit.py").write_text("audit data", encoding="utf-8")
    (cwd / "context.py").write_text("context data", encoding="utf-8")
    config.context.repo_delta_max_lines = 1
    warnings: list[Event] = []

    body = build_task_block(
        config,
        prefix=prefix,
        task=task,
        relay_dir=relay_dir,
        cwd=cwd,
        repo_delta="M\tchanged.py\nA\tother.py\n",
        emit=warnings.append,
        now=_now,
    )

    fragments = (
        "Match an empty value consistently.",
        "Check the empty-value behavior early.",
        "Use strict values",
        "M\tchanged.py",
        "target data",
        "acceptance data",
        "audit data",
        "context data",
    )
    positions = [body.index(fragment) for fragment in fragments]
    assert positions == sorted(positions)
    assert "Keep the parser small" not in body
    assert "Some prose" not in body
    assert "other.py" not in body
    assert "truncated" in body
    assert warnings == []


def test_preload_downgrades_largest_context_before_target_and_protected_tests(
    config: RelayConfig, relay_dir: Path, task: Task, tmp_path: Path
) -> None:
    config.context = ContextConfig(file_max_tokens=10_000, preload_share=0.5)
    config.guillotine = GuillotineConfig(tail_tokens=1100)
    task.context_files = ["small.py", "large.py"]
    prefix = load_builder_prefix(relay_dir, relay_dir / "runs" / "abc123", config)
    (tmp_path / "tests" / "acceptance").mkdir(parents=True)
    declarations = "\n".join(f"def f{i}(): ..." for i in range(5))
    (tmp_path / "large.py").write_text(
        f"{declarations}\nlarge context body {'.' * 1200}", encoding="utf-8"
    )
    (tmp_path / "small.py").write_text(
        f"{declarations}\nsmall context body {'.' * 300}", encoding="utf-8"
    )
    (tmp_path / "parser.py").write_text(
        f"{declarations}\ntarget body {'.' * 700}", encoding="utf-8"
    )
    (tmp_path / "tests/acceptance/test_parser.py").write_text(
        "acceptance body", encoding="utf-8"
    )
    (tmp_path / "tests/acceptance/test_audit.py").write_text(
        "audit body", encoding="utf-8"
    )
    warnings: list[Event] = []

    body = build_task_block(
        config,
        prefix=prefix,
        task=task,
        relay_dir=relay_dir,
        cwd=tmp_path,
        repo_delta="",
        emit=warnings.append,
        now=_now,
    )

    assert "large context body" not in body
    assert "5: def f4(): ..." in body
    assert "small context body" in body
    assert "target body" in body
    assert "acceptance body" in body
    assert "audit body" in body
    assert warnings == []


def test_oversize_file_fallback_and_warning_when_all_outlines_exceed_budget(
    config: RelayConfig, relay_dir: Path, task: Task, tmp_path: Path
) -> None:
    config.context = ContextConfig(file_max_tokens=10, preload_share=0.5)
    config.guillotine = GuillotineConfig(tail_tokens=100)
    prefix = load_builder_prefix(relay_dir, relay_dir / "runs" / "abc123", config)
    rows = [f"sample row {i}" for i in range(1, 121)]
    rows[58] += "\u2028inline separator"
    (tmp_path / "parser.py").write_text("\n".join(rows), encoding="utf-8")
    (tmp_path / "context.py").write_bytes(b"\xef\xbb\xbfinvalid\x00binary")
    warnings: list[Event] = []

    body = build_task_block(
        config,
        prefix=prefix,
        task=task,
        relay_dir=relay_dir,
        cwd=tmp_path,
        repo_delta="",
        emit=warnings.append,
        now=_now,
    )

    assert "1: sample row 1\n" in body
    assert "59: sample row 59\u2028inline separator\n" in body
    assert "60: sample row 60\n" in body
    assert "sample row 61\n" not in body
    assert "sample row 90\n" not in body
    assert "91: sample row 91\n" in body
    assert "120: sample row 120" in body
    assert "invalid" not in body
    assert "binary" in body
    assert len(warnings) == 1
    assert isinstance(warnings[0], WarningEvent)
    assert warnings[0].code == "preload_over_budget"


def test_preload_hides_relay_metadata_even_via_case_variant(
    config: RelayConfig, relay_dir: Path, task: Task, tmp_path: Path
) -> None:
    task.context_files = [".RELAY/private.txt"]
    cwd = tmp_path / "worktree"
    (cwd / ".RELAY").mkdir(parents=True)
    (cwd / ".RELAY/private.txt").write_text("private worktree data", encoding="utf-8")
    prefix = load_builder_prefix(relay_dir, relay_dir / "runs" / "abc123", config)

    body = build_task_block(
        config,
        prefix=prefix,
        task=task,
        relay_dir=relay_dir,
        cwd=cwd,
        repo_delta="",
        emit=lambda _: None,
        now=_now,
    )

    assert "private worktree data" not in body


def test_repo_delta_uses_committed_name_status_without_worktree_changes(
    tmp_path: Path,
) -> None:
    git_checked(tmp_path, "init", "--initial-branch=main")
    git_checked(tmp_path, "config", "user.email", "relay@example.invalid")
    git_checked(tmp_path, "config", "user.name", "Relay Tests")
    (tmp_path / "original.txt").write_text("base", encoding="utf-8")
    git_checked(tmp_path, "add", "--", "original.txt")
    git_checked(tmp_path, "commit", "-m", "base")
    base = git_checked(tmp_path, "rev-parse", "HEAD").decode("ascii").strip()
    (tmp_path / "original.txt").write_text("update", encoding="utf-8")
    (tmp_path / "new.txt").write_text("new file", encoding="utf-8")
    git_checked(tmp_path, "add", "--", ".")
    git_checked(tmp_path, "commit", "-m", "update")
    (tmp_path / "untracked.txt").write_text("uncommitted", encoding="utf-8")

    assert builder_repo_delta(tmp_path, base).splitlines() == [
        "A\tnew.txt",
        "M\toriginal.txt",
    ]


def test_approval_estimate_uses_auditor_diff_budget_without_writing_run_state(
    config: RelayConfig, relay_dir: Path, task: Task, tmp_path: Path
) -> None:
    config.prices["test"] = PriceConfig(
        input=250, cached_input=0, cache_write=0, output=0
    )
    config.caps.attempt_usd = 0.01
    config.caps.escalated_attempt_usd = 0.01
    config.caps.audit_usd = 2.5
    for path in task.acceptance.test_files:
        file = relay_dir / "acceptance" / task.id / path
        file.parent.mkdir(parents=True)
        file.write_bytes(b"def test_fixture(): pass\n")

    estimate = estimate_approval_budget(
        config, repo=tmp_path, relay_dir=relay_dir, head=None, tasks=[task]
    )

    for cap in ("caps.attempt_usd", "caps.escalated_attempt_usd", "caps.audit_usd"):
        assert any(
            task.id in warning and cap in warning for warning in estimate.warnings
        )
    assert estimate.uncached_max_usd > estimate.uncached_min_usd > 0
    assert not (relay_dir / "runs").exists()


def test_approval_estimate_warns_when_auditor_cache_write_exceeds_cap(
    config: RelayConfig, relay_dir: Path, task: Task, tmp_path: Path
) -> None:
    config.prices["test"] = PriceConfig(
        input=0, cached_input=0, cache_write=250, output=0
    )
    config.roles.auditor = config.roles.auditor.model_copy(update={"caching": True})
    config.caps.audit_usd = 2.5
    path = relay_dir / "acceptance" / task.id / task.acceptance.test_files[0]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"def test_fixture(): pass\n")

    estimate = estimate_approval_budget(
        config, repo=tmp_path, relay_dir=relay_dir, head=None, tasks=[task]
    )

    assert any("caps.audit_usd" in warning for warning in estimate.warnings)
    assert estimate.uncached_max_usd == 0
