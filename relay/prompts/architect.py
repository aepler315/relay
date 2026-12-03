"""Build the Architect's plan prompt and per-task test context."""

import json
from collections.abc import Iterable
from pathlib import Path

import tomli_w

from relay.config import RelayConfig
from relay.state.models import Task
from relay.tools.planning import ARCHITECT_TEST_TOOLS

ARCHITECT_PLAN_INSTRUCTIONS = r"""Design tasks that implement the brief in dependency order.
Write SPEC.md with observable requirements and INVARIANTS.md with conditions that
must hold across changes. Start each clause definition at the beginning of a line
with an ID such as S-1 in SPEC.md or I-1 in INVARIANTS.md. The definition grammar is
`^(?:#{1,6}\s+|[-*]\s+)?(?:\*\*)?(S-\d+|I-\d+)\b`. Use exact, case-sensitive clause
IDs in each task's spec_refs. Prefer independently verifiable changes and keep each
task description within 40 lines.

Give each task a portable ID, at least one target file and at least one acceptance
test file. Use repository-relative paths. Acceptance files must match protected
paths and must be unique across tasks and absent from HEAD. Use only letters,
digits, underscore, period, slash and hyphen in acceptance paths. Targets may not
be protected, and only a scaffold task may target runner configuration.

For a greenfield repository, use exactly one scaffold task with no dependencies.
Every other task must depend on it directly or transitively. In an existing
repository, use standard tasks only. Use the configured test commands and policy
to choose test paths. Call write_spec first, then write_invariants, then call
write_tasks by itself. Supply only the plan fields accepted by write_tasks."""

ARCHITECT_TEST_INSTRUCTIONS = """Write the assigned task's acceptance tests using
write_acceptance_test. Write every path in its acceptance.test_files. Use the
configured test commands, repository conventions, and public interfaces named in
the specification or task. Each file must run on its own with the configured
runner and make an observable assertion. A missing implementation should fail a
test assertion rather than fail test collection. Direct dependencies may already
be implemented when the tests run. Use read-only tools to inspect existing code
and tests. When all assigned files have been written, end with a brief text reply
and no tool calls."""

_INDEX_FIELDS = {"id", "kind", "title", "target_files", "depends_on"}


def _read_document(staging: Path, name: str) -> str:
    return (staging / name).read_bytes().decode("utf-8-sig")


def _repo_map(staging: Path) -> list[str]:
    try:
        content = _read_document(staging, "REPO_MAP.md")
    except FileNotFoundError:
        return []
    return [f"## REPO_MAP.md\n{content}"]


def _config_excerpt(config: RelayConfig, *tables: str) -> str:
    data = config.model_dump(mode="json", include=set(tables), exclude_none=True)
    return f"## relay.toml\n{tomli_w.dumps({name: data[name] for name in tables})}"


def render_plan_prompt(
    config: RelayConfig,
    *,
    staging: Path,
    brief: str,
    greenfield: bool,
) -> str:
    repo_type = "Greenfield" if greenfield else "Existing repository"
    return "\n\n".join(
        (
            f"## Repository type\n{repo_type}",
            f"## BRIEF.md\n{brief}",
            *_repo_map(staging),
            _config_excerpt(config, "gates", "tests", "worktree", "policy"),
        )
    )


def build_test_prefix(
    config: RelayConfig, *, staging: Path, tasks: Iterable[Task]
) -> str:
    """Render the byte-identical system block reused in every test session."""
    index = [task.model_dump(mode="json", include=_INDEX_FIELDS) for task in tasks]
    definitions = [tool.model_dump(mode="json") for tool in ARCHITECT_TEST_TOOLS]
    return "\n\n".join(
        (
            ARCHITECT_TEST_INSTRUCTIONS,
            "## Tool definitions\n"
            + json.dumps(definitions, ensure_ascii=False, separators=(",", ":")),
            f"## SPEC.md\n{_read_document(staging, 'SPEC.md')}",
            f"## INVARIANTS.md\n{_read_document(staging, 'INVARIANTS.md')}",
            *_repo_map(staging),
            _config_excerpt(config, "tests", "policy"),
            "## Task index\n"
            + json.dumps(index, ensure_ascii=False, separators=(",", ":")),
        )
    )


def render_test_task(task: Task, tasks: Iterable[Task]) -> str:
    descriptions = {item.id: item.description for item in tasks}
    sections = [f"## Assigned task\n{task.model_dump_json(indent=2)}"]
    if task.depends_on:
        dependencies = "\n\n".join(
            f"### {task_id}\n{descriptions[task_id]}" for task_id in task.depends_on
        )
        sections.append(f"## Direct dependencies\n{dependencies}")
    return "\n\n".join(sections)
