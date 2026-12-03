from pathlib import Path
from typing import Any

import pytest
import tomli_w
from pydantic import ValidationError

from relay.config import load_config, validate_branch_name


@pytest.fixture
def config_data() -> dict[str, Any]:
    roles = ("mapper", "architect", "builder", "builder_escalated", "auditor")
    fallback = {"input": 1, "cached_input": 0, "cache_write": 0, "output": 2}
    return {
        "gates": {
            "commands": {"types": ["mypy", "src"], "lint": ["ruff", "check", "."]}
        },
        "tests": {"single": ["pytest", "{path}"], "batch": ["pytest", "{paths}"]},
        "providers": {"local": {"kind": "fake", "api_key_env": "RELAY_FAKE_KEY"}},
        "roles": {
            name: {"provider": "local", "model": "test/model", "max_output_tokens": 8}
            for name in roles
        },
        "prices": {"test/model": fallback},
    }


def write_config(root: Path, config_data: dict[str, Any]) -> None:
    (root / "relay.toml").write_text(tomli_w.dumps(config_data), encoding="utf-8")


def test_load_preserves_gate_order_and_prefers_provider_specific_price(
    tmp_path: Path, config_data: dict[str, Any]
) -> None:
    config_data["prices"]["local/test/model"] = {
        "input": 3,
        "cached_input": 0,
        "cache_write": 0,
        "output": 4,
    }
    config_data["roles"]["builder"].update(caching=True, prefill=False)
    write_config(tmp_path, config_data)

    config = load_config(tmp_path)

    assert list(config.gates.commands) == ["types", "lint"]
    assert config.price_for(config.roles.builder).input == 3
    assert config.roles.builder.caching is True
    assert config.roles.builder.prefill is False
    assert config.roles.builder.strict_tools is None
    assert config.context.max_tool_calls_per_turn == 8
    assert config.context.turn_output_max_bytes == 49152
    assert config.worktree.resolved_root(tmp_path) == tmp_path.with_name(
        f"{tmp_path.name}.relay-wt"
    )


@pytest.mark.parametrize(
    ("keys", "value"),
    [
        (("gates", "commands", "lint"), "ruff check ."),
        (("gates", "commands"), {}),
        (("gates", "commands", "types"), []),
        (("gates", "commands", "setup"), ["setup"]),
        (("gates", "commands", "acceptance"), ["pytest"]),
        (("worktree", "bootstrap"), ["python -m venv .venv"]),
        (("worktree", "sync"), [[]]),
        (("worktree", "sync"), [[""]]),
        (("worktree", "path_prepend"), ["../bin"]),
        (("worktree", "exclude"), ["foo**bar"]),
        (("worktree", "resync_on"), ["[abc"]),
        (("project", "integration_branch"), "relay"),
        (("project", "integration_branch"), "relay/012abc/custom"),
        (("project", "integration_branch"), "refs with spaces"),
        (("tests", "single"), ["pytest", "some-test.py"]),
        (("tests", "batch"), ["pytest", "--tests={paths}"]),
        (("tests", "disqualify_patterns"), ["["]),
        (("context", "outline_pattern"), "("),
        (("policy", "protected_paths"), ["foo**bar"]),
        (("policy", "runner_config_paths"), ["[abc"]),
        (("roles", "builder", "provider"), "unknown"),
        (("roles", "builder", "model"), "unpriced"),
        (("roles", "builder", "max_output_tokens"), 0),
        (("roles", "builder", "caching"), "true"),
        (("roles", "builder", "unknown_override"), True),
        (("caps", "audit_usd"), float("inf")),
        (("caps", "plan_usd"), 0.0),
        (("prices", "test/model", "output"), -1.0),
        (("prices", "test/model", "cached_input"), float("nan")),
        (("worktree", "setup_timeout_seconds"), 0),
        (("gates", "timeout_seconds"), -1),
        (("tests", "timeout_seconds"), False),
        (("context", "file_max_tokens"), 0),
        (("context", "max_tool_calls_per_turn"), 0),
        (("context", "turn_output_max_bytes"), 0),
        (("context", "preload_share"), 1.01),
        (("context", "preload_share"), 0),
        (("planner", "mapper_max_turns"), 0),
        (("guillotine", "max_turns"), 0),
        (("auditor", "max_consecutive_incomplete"), 0),
        (("retries", "fresh_attempts"), -1),
        (("retries", "escalated_attempts"), -1),
        (("retries", "audit_rounds"), 0),
    ],
)
def test_rejects_invalid_configuration(
    tmp_path: Path, config_data: dict[str, Any], keys: tuple[str, ...], value: object
) -> None:
    section = config_data
    for key in keys[:-1]:
        section = section.setdefault(key, {})
    section[keys[-1]] = value
    write_config(tmp_path, config_data)

    with pytest.raises(ValidationError):
        load_config(tmp_path)


def test_single_template_required(tmp_path: Path, config_data: dict[str, Any]) -> None:
    del config_data["tests"]["single"]
    write_config(tmp_path, config_data)

    with pytest.raises(ValidationError, match="tests.single"):
        load_config(tmp_path)


def test_at_least_one_attempt_per_retry_cycle(
    tmp_path: Path, config_data: dict[str, Any]
) -> None:
    config_data["retries"] = {"fresh_attempts": 0, "escalated_attempts": 0}
    write_config(tmp_path, config_data)

    with pytest.raises(ValidationError, match="fresh_attempts"):
        load_config(tmp_path)


@pytest.mark.parametrize("configured_root", [".", "../", "nested/missing"])
def test_rejects_worktree_root_overlap(
    tmp_path: Path, config_data: dict[str, Any], configured_root: str
) -> None:
    config_data["worktree"] = {"root": configured_root}
    write_config(tmp_path, config_data)

    with pytest.raises(ValidationError, match=r"worktree\.root"):
        load_config(tmp_path)


def test_resolves_worktree_root_relative_to_repository(
    tmp_path: Path, config_data: dict[str, Any]
) -> None:
    config_data["worktree"] = {"root": "../worktrees"}
    write_config(tmp_path, config_data)

    config = load_config(tmp_path)

    assert config.worktree.resolved_root(tmp_path) == tmp_path.parent / "worktrees"
    assert config.price_for(config.roles.builder).input == 1


@pytest.mark.parametrize(
    "branch",
    [
        "",
        "-topic",
        "HEAD",
        "@{-1}",
        "x@{y",
        "a..b",
        "x//y",
        "a.lock/y",
        "/a",
        "a/",
        ".x/y",
        "a.",
        "a\\b",
        "x\x7f",
        "space here",
        "a~b",
        "a^b",
        "a:b",
        "a?b",
        "a*b",
        "a[b",
    ],
)
def test_rejects_invalid_git_branch_names(branch: str) -> None:
    with pytest.raises(ValueError, match="Git branch name"):
        validate_branch_name(branch)


@pytest.mark.parametrize(
    "branch", ["@", "main", "relay/012abc/T-001-a1", "tópico/a./-b"]
)
def test_preserves_valid_git_branch_names(branch: str) -> None:
    assert validate_branch_name(branch) == branch
