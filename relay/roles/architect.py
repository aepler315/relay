"""Run the Architect's metered planning and test-writing sessions."""

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from relay.config import RelayConfig
from relay.ledger import Ledger
from relay.prompts.architect import (
    ARCHITECT_PLAN_INSTRUCTIONS,
    render_plan_prompt,
    render_test_task,
)
from relay.prompts.architect import (
    build_test_prefix as build_test_prefix,
)
from relay.providers.base import Provider
from relay.roles.planning import run_planning_session
from relay.state.events import Event
from relay.state.models import Task
from relay.tools.planning import (
    ARCHITECT_PLAN_TOOLS,
    ARCHITECT_TEST_TOOLS,
    PlanningTools,
)


def run_architect_plan(
    config: RelayConfig,
    provider: Provider,
    *,
    cwd: Path,
    staging: Path,
    ledger: Ledger,
    brief: str,
    greenfield: bool,
    errors: Iterable[str] = (),
    emit: Callable[[Event], None],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Return whether write_tasks successfully ended the plan session."""
    tools = PlanningTools(
        config, cwd=cwd, staging=staging, phase="plan", greenfield=greenfield
    )
    return run_planning_session(
        config,
        provider,
        ledger=ledger,
        role_name="architect",
        tools=tools,
        definitions=ARCHITECT_PLAN_TOOLS,
        max_turns=config.planner.architect_max_turns,
        system=ARCHITECT_PLAN_INSTRUCTIONS,
        prompt=render_plan_prompt(
            config, staging=staging, brief=brief, greenfield=greenfield
        ),
        errors=errors,
        emit=emit,
        now=now,
        terminal_name="write_tasks",
    )


def run_architect_test(
    config: RelayConfig,
    provider: Provider,
    *,
    cwd: Path,
    staging: Path,
    ledger: Ledger,
    task: Task,
    tasks: Iterable[Task],
    prefix: str,
    errors: Iterable[str] = (),
    emit: Callable[[Event], None],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Return whether all requested acceptance files are staged for this task."""
    tools = PlanningTools(config, cwd=cwd, staging=staging, phase="test", task=task)
    return run_planning_session(
        config,
        provider,
        ledger=ledger,
        role_name="architect",
        tools=tools,
        definitions=ARCHITECT_TEST_TOOLS,
        max_turns=config.planner.test_writer_max_turns,
        system=prefix,
        prompt=render_test_task(task, tasks),
        errors=errors,
        emit=emit,
        now=now,
        task_id=task.id,
    )
