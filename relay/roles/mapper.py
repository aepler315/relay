"""Run one metered Mapper session against the main checkout."""

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from relay.config import RelayConfig
from relay.ledger import Ledger
from relay.prompts.mapper import MAPPER_INSTRUCTIONS, render_mapper_prompt
from relay.providers.base import Provider
from relay.roles.planning import run_planning_session
from relay.state.events import Event
from relay.tools.planning import MAPPER_TOOLS, PlanningTools


def run_mapper(
    config: RelayConfig,
    provider: Provider,
    *,
    cwd: Path,
    staging: Path,
    ledger: Ledger,
    brief: str,
    errors: Iterable[str] = (),
    emit: Callable[[Event], None],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Return whether write_repo_map successfully ended the session."""
    tools = PlanningTools(config, cwd=cwd, staging=staging, phase="mapper")
    return run_planning_session(
        config,
        provider,
        ledger=ledger,
        role_name="mapper",
        tools=tools,
        definitions=MAPPER_TOOLS,
        max_turns=config.planner.mapper_max_turns,
        system=MAPPER_INSTRUCTIONS,
        prompt=render_mapper_prompt(brief, tools.top_level_listing()),
        errors=errors,
        emit=emit,
        now=now,
        terminal_name="write_repo_map",
    )
