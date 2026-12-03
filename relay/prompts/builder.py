"""Frozen prefix and per-task context for builder sessions."""

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

import tomli_w

from relay.config import RelayConfig
from relay.git_ops import git_checked
from relay.ledger import estimate_tokens
from relay.state.events import Event, WarningEvent
from relay.state.io import atomic_write_json
from relay.state.models import FrozenPrefix, Task, TaskPlan, validate_task_id
from relay.tools.builder import BUILDER_TOOLS
from relay.tools.paths import PathPolicy
from relay.tools.text import decode_text, normalize_newlines, numbered_outline

_INSTRUCTIONS = """Implement the task in the worktree using the supplied tools.
Relay owns .relay/. Keep acceptance and audit tests intact. Configure any
linter, typechecker, or test runner you create to exclude .relay and
tests/acceptance from ordinary gate runs. Use run_gates to verify your
changes and call finish by itself when ready for Relay's independent checks."""
_DECISION_LINE = re.compile(r"- \[([0-9]{4}-[0-9]{2}-[0-9]{2})\]\[([^ ]+)\] .* \(.*\)")


def _section(label: str, content: str) -> str:
    return f"## {label}\n{content}"


def _json(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True)


def _optional_document(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        return None


def _decision_lines(content: str) -> list[str]:
    entries: list[str] = []
    for line in normalize_newlines(content).split("\n"):
        match = _DECISION_LINE.fullmatch(line)
        if match is None:
            continue
        try:
            date.fromisoformat(match[1])
            validate_task_id(match[2])
        except ValueError:
            continue
        entries.append(line)
    return entries


def _prefix_config(config: RelayConfig) -> tuple[str, str]:
    tables = {
        "gates": config.gates,
        "tests": config.tests,
        "worktree": config.worktree,
    }
    config_excerpt = tomli_w.dumps(
        {
            name: table.model_dump(mode="json", exclude_none=True)
            for name, table in tables.items()
        }
    )
    return config_excerpt, sha256(config_excerpt.encode("utf-8")).hexdigest()


def _render_prefix(
    relay_dir: Path, config_excerpt: str, config_hash: str
) -> FrozenPrefix:
    decisions = _optional_document(relay_dir / "DECISIONS.md") or ""
    tools = _json([tool.model_dump(mode="json") for tool in BUILDER_TOOLS])
    sections = [
        _section("Builder instructions", _INSTRUCTIONS),
        _section("Tool definitions", tools),
        _section("relay.toml", config_excerpt),
        _section("SPEC.md", (relay_dir / "SPEC.md").read_bytes().decode("utf-8-sig")),
        _section(
            "INVARIANTS.md",
            (relay_dir / "INVARIANTS.md").read_bytes().decode("utf-8-sig"),
        ),
    ]
    repo_map = _optional_document(relay_dir / "REPO_MAP.md")
    if repo_map is not None:
        sections.append(_section("REPO_MAP.md", repo_map))
    sections.append(_section("DECISIONS.md", decisions))
    return FrozenPrefix(
        prefix="\n\n".join(sections),
        config_hash=config_hash,
        decisions_count=len(_decision_lines(decisions)),
    )


def render_builder_prefix(relay_dir: Path, config: RelayConfig) -> FrozenPrefix:
    """Preview a fresh run prefix without creating or updating run state."""
    return _render_prefix(relay_dir, *_prefix_config(config))


def load_builder_prefix(
    relay_dir: Path, run_dir: Path, config: RelayConfig
) -> FrozenPrefix:
    """Reuse the frozen prefix unless its rendered config excerpt changes."""
    config_excerpt, config_hash = _prefix_config(config)
    prefix_path = run_dir / "prefix.json"
    try:
        previous = FrozenPrefix.model_validate_json(prefix_path.read_bytes())
    except FileNotFoundError:
        pass
    else:
        if previous.config_hash == config_hash:
            return previous

    prefix = _render_prefix(relay_dir, config_excerpt, config_hash)
    atomic_write_json(prefix_path, prefix)
    return prefix


def builder_repo_delta(
    cwd: Path, base_commit: str, *, tip: str = "HEAD", api_key_envs: Iterable[str] = ()
) -> str:
    """Read name-status changes between two committed revisions."""
    return git_checked(
        cwd,
        "diff",
        "--no-ext-diff",
        "--name-status",
        "--end-of-options",
        f"{base_commit}..{tip}",
        "--",
        api_key_envs=api_key_envs,
    ).decode("utf-8", errors="replace")


@dataclass(slots=True)
class _PreloadedFile:
    path: str
    body: str
    mode: Literal["full", "outline", "notice"] = "full"

    def downgrade(self, pattern: re.Pattern[str]) -> None:
        self.body = numbered_outline(self.body, pattern)
        self.mode = "outline"

    def render(self) -> str:
        label = f"{self.path} (outline)" if self.mode == "outline" else self.path
        return f"### {label}\n{self.body}"


def _preload(path: str, read_file: Callable[[str], bytes]) -> _PreloadedFile:
    try:
        data = read_file(path)
    except FileNotFoundError:
        return _PreloadedFile(path, "[File does not exist.]", "notice")
    except (OSError, ValueError):
        return _PreloadedFile(path, "[File unavailable.]", "notice")
    try:
        return _PreloadedFile(path, decode_text(data).text)
    except ValueError:
        return _PreloadedFile(path, "[Omitted binary or non-UTF-8 file.]", "notice")


def _preloaded_sections(
    config: RelayConfig, task: Task, read_file: Callable[[str], bytes]
) -> tuple[list[str], int]:
    targets = [_preload(path, read_file) for path in task.target_files]
    tests = [
        _preload(path, read_file)
        for path in (*task.acceptance.test_files, *task.audit_tests)
    ]
    context = [_preload(path, read_file) for path in task.context_files]
    downgrade_order = (context, targets, tests)
    pattern = re.compile(config.context.outline_pattern)
    for group in downgrade_order:
        for file in group:
            if (
                file.mode == "full"
                and estimate_tokens(file.body) > config.context.file_max_tokens
            ):
                file.downgrade(pattern)

    total = sum(
        estimate_tokens(file.render()) for group in downgrade_order for file in group
    )
    budget = int(config.context.preload_share * config.guillotine.tail_tokens)
    for group in downgrade_order:
        candidates = sorted(
            (file for file in group if file.mode == "full"),
            key=lambda file: estimate_tokens(file.body),
            reverse=True,
        )
        for file in candidates:
            if total <= budget:
                break
            previous = estimate_tokens(file.render())
            file.downgrade(pattern)
            total += estimate_tokens(file.render()) - previous

    sections = [
        _section(label, "\n\n".join(file.render() for file in files))
        for label, files in (
            ("Target files", targets),
            ("Acceptance and audit tests", tests),
            ("Context files", context),
        )
    ]
    return sections, max(0, total - budget)


@dataclass(frozen=True, slots=True)
class BuilderStart:
    prefix: FrozenPrefix
    task_block: str
    preload_excess: int
    test_hashes: Mapping[str, str]

    @property
    def local_input_estimate(self) -> int:
        return estimate_tokens(self.prefix.prefix + self.task_block)


def warn_preload(
    task: Task,
    excess: int,
    *,
    emit: Callable[[Event], None],
    now: Callable[[], datetime],
) -> None:
    if excess:
        emit(
            WarningEvent(
                ts=now(),
                code="preload_over_budget",
                detail=f"{task.id} file outlines exceed the preload budget by {excess} tokens",
            )
        )


def render_task_block(
    config: RelayConfig,
    *,
    prefix: FrozenPrefix,
    task: Task,
    relay_dir: Path,
    repo_delta: str,
    read_file: Callable[[str], bytes],
) -> tuple[str, int]:
    file_sections, excess = _preloaded_sections(config, task, read_file)
    entries = _decision_lines(_optional_document(relay_dir / "DECISIONS.md") or "")
    new_decisions = entries[min(prefix.decisions_count, len(entries)) :]
    delta_lines = repo_delta.removesuffix("\n").split("\n") if repo_delta else []
    delta_cap = config.context.repo_delta_max_lines
    delta = delta_lines[:delta_cap]
    if len(delta_lines) > delta_cap:
        delta.append(
            f"[Repo delta truncated, {len(delta_lines) - delta_cap} lines omitted.]"
        )
    body = "\n\n".join(
        [
            _section(
                "Task",
                _json(task.model_dump(mode="json", include=set(TaskPlan.model_fields))),
            ),
            _section(
                "Prior lessons", "\n".join(f"- {lesson}" for lesson in task.lessons)
            ),
            _section("New decisions", "\n".join(new_decisions)),
            _section("Repo delta", "\n".join(delta)),
            *file_sections,
        ]
    )
    return body, excess


def build_task_block(
    config: RelayConfig,
    *,
    prefix: FrozenPrefix,
    task: Task,
    relay_dir: Path,
    cwd: Path,
    repo_delta: str,
    emit: Callable[[Event], None],
    now: Callable[[], datetime],
) -> str:
    """Render the immutable starting task content from a staged worktree."""
    policy = PathPolicy(cwd)

    def read_file(path: str) -> bytes:
        inspected = policy.inspect(path)
        if inspected.hidden:
            raise ValueError("Hidden worktree path")
        if not inspected.path.is_file():
            raise FileNotFoundError(path)
        return inspected.path.read_bytes()

    body, excess = render_task_block(
        config,
        prefix=prefix,
        task=task,
        relay_dir=relay_dir,
        repo_delta=repo_delta,
        read_file=read_file,
    )
    warn_preload(task, excess, emit=emit, now=now)
    return body
