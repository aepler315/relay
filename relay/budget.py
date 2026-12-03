"""Quote builder call one and show the approval-time cost estimates."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from relay.config import RelayConfig, RoleConfig
from relay.git_ops import read_commit_blob
from relay.ledger import RoleName, journal_usd, reservation_cost
from relay.prompts.builder import (
    BuilderStart,
    builder_repo_delta,
    render_builder_prefix,
    render_task_block,
)
from relay.providers.base import Capabilities, ChatMessage, ChatRequest
from relay.providers.registry import adapter_capabilities
from relay.roles.builder import builder_request
from relay.run_state import staged_test_path
from relay.state.models import FrozenPrefix, Task, TaskPlan, Tier
from relay.tools.paths import PathPolicy, is_hidden_path


def _read_live_test(policy: PathPolicy, task_id: str, path: str) -> bytes:
    test = staged_test_path(policy, f"acceptance/{task_id}", path).path
    if not test.is_file():
        raise FileNotFoundError(path)
    return test.read_bytes()


def prepare_builder_start(
    config: RelayConfig,
    *,
    repo: Path,
    integration_tip: str | None,
    base_commit: str | None,
    relay_dir: Path,
    prefix: FrozenPrefix,
    task: Task,
    verified_tests: Mapping[str, bytes] | None = None,
) -> BuilderStart:
    """Freeze BUILD's initial prompt from Git and the live acceptance directory."""
    keys = tuple(item.api_key_env for item in config.providers.values())
    test_paths = {*task.acceptance.test_files, *task.audit_tests}
    acceptance_policy = PathPolicy(relay_dir)
    test_hashes: dict[str, str] = {}
    preloaded: dict[str, bytes] = {}

    def read_file(path: str) -> bytes:
        if is_hidden_path(path):
            raise ValueError("Hidden worktree path")
        if path not in preloaded:
            if path in test_paths:
                if verified_tests is None:
                    content = _read_live_test(acceptance_policy, task.id, path)
                elif path in verified_tests:
                    content = verified_tests[path]
                else:
                    raise FileNotFoundError(path)
                test_hashes[path] = sha256(content).hexdigest()
            elif integration_tip is None:
                raise FileNotFoundError(path)
            else:
                content = read_commit_blob(
                    repo, integration_tip, path, api_key_envs=keys
                )
            preloaded[path] = content
        return preloaded[path]

    delta = ""
    if (
        base_commit is not None
        and integration_tip is not None
        and base_commit != integration_tip
    ):
        delta = builder_repo_delta(
            repo, base_commit, tip=integration_tip, api_key_envs=keys
        )
    block, excess = render_task_block(
        config,
        prefix=prefix,
        task=task,
        relay_dir=relay_dir,
        repo_delta=delta,
        read_file=read_file,
    )
    return BuilderStart(prefix, block, excess, test_hashes)


def default_capabilities(config: RelayConfig, role: RoleName) -> Capabilities:
    """Return configured adapter defaults before applying role overrides."""
    role_config: RoleConfig = getattr(config.roles, role)
    return adapter_capabilities(config.providers[role_config.provider])


def _builder_first_request(role: RoleConfig, start: BuilderStart) -> ChatRequest:
    return builder_request(
        role, start.prefix.prefix, (ChatMessage(role="user", text=start.task_block),)
    )


def builder_first_call_reservation(
    config: RelayConfig, tier: Tier, start: BuilderStart, capabilities: Capabilities
) -> Decimal:
    """Quote the amount the ledger will charge before dispatching builder call one."""
    role = (
        config.roles.builder if tier == "standard" else config.roles.builder_escalated
    )
    return _first_call_reservation(
        config,
        role,
        _builder_first_request(role, start),
        capabilities,
        start.local_input_estimate,
    )


def _first_call_reservation(
    config: RelayConfig,
    role: RoleConfig,
    request: ChatRequest,
    capabilities: Capabilities,
    local_input: int,
) -> Decimal:
    effective = capabilities.with_overrides(role)
    request = request.for_capabilities(
        effective, cache_ttl=config.providers[role.provider].cache_ttl
    )
    amount = reservation_cost(
        config.price_for(role),
        request,
        effective,
        local_input_estimate=local_input,
    )
    return Decimal(str(journal_usd(amount)))


@dataclass(frozen=True, slots=True)
class ApprovalBudget:
    uncached_min_usd: Decimal
    uncached_max_usd: Decimal
    warnings: tuple[str, ...]


def _uncached_session(
    config: RelayConfig,
    role: RoleConfig,
    request: ChatRequest,
    first_input: int,
    max_input: int,
    turns: int,
) -> Decimal:
    return reservation_cost(
        config.price_for(role),
        request,
        Capabilities(),
        local_input_estimate=first_input,
    ) + (turns - 1) * reservation_cost(
        config.price_for(role), request, Capabilities(), local_input_estimate=max_input
    )


def _audit_estimate_context(config: RelayConfig, relay_dir: Path) -> str:
    docs = [
        (relay_dir / name).read_bytes().decode("utf-8-sig")
        for name in ("SPEC.md", "INVARIANTS.md")
    ]
    return "\n".join(
        [
            *docs,
            config.tests.model_dump_json(),
            config.policy.model_dump_json(),
            *config.gates.commands,
        ]
    )


def _warn_if_over(
    warnings: list[str],
    task_id: str,
    role: RoleName,
    cost: Decimal,
    cap: str,
    limit: float,
) -> None:
    if cost > Decimal(str(limit)):
        warnings.append(
            f"{task_id}: first {role} call estimated at ${cost}, above caps.{cap} (${limit})."
        )


def estimate_approval_budget(
    config: RelayConfig,
    *,
    repo: Path,
    relay_dir: Path,
    head: str | None,
    tasks: Iterable[Task],
) -> ApprovalBudget:
    """Estimate uncached full sessions for one cycle and for all configured retries.

    The auditor estimate assumes the full diff allowance, complete test bodies,
    project documents, and a cache breakpoint for a worst-case cold reservation.
    """
    prefix = render_builder_prefix(relay_dir, config)
    acceptance_policy = PathPolicy(relay_dir)
    audit_context = _audit_estimate_context(config, relay_dir)
    audit_role = config.roles.auditor
    audit_request = ChatRequest(
        model=audit_role.model,
        max_output_tokens=audit_role.max_output_tokens,
        messages=(ChatMessage(role="user", text="Audit the proposed changes."),),
        system=audit_context,
        system_cache_breakpoint=True,
    )
    lower = Decimal(0)
    upper = Decimal(0)
    warnings: list[str] = []
    for task in tasks:
        clean_task = task.model_copy(update={"lessons": [], "audit_tests": []})
        bodies = {
            path: _read_live_test(acceptance_policy, task.id, path)
            for path in task.acceptance.test_files
        }
        start = prepare_builder_start(
            config,
            repo=repo,
            integration_tip=head,
            base_commit=head,
            relay_dir=relay_dir,
            prefix=prefix,
            task=clean_task,
            verified_tests=bodies,
        )
        task_json = task.model_dump_json(include=set(TaskPlan.model_fields))
        audit_bytes = len((audit_context + task_json).encode("utf-8")) + sum(
            len(path.encode("utf-8")) + len(body) for path, body in bodies.items()
        )
        audit_input = (audit_bytes + 2) // 3 + config.context.audit_diff_max_tokens
        audit_first = _first_call_reservation(
            config,
            audit_role,
            audit_request,
            default_capabilities(config, "auditor"),
            audit_input,
        )
        _warn_if_over(
            warnings,
            task.id,
            "auditor",
            audit_first,
            "audit_usd",
            config.caps.audit_usd,
        )
        audit_max_input = audit_input + (config.auditor.max_turns - 1) * (
            (config.context.turn_output_max_bytes + 2) // 3
            + audit_role.max_output_tokens
        )
        audit_session = _uncached_session(
            config,
            audit_role,
            audit_request,
            audit_input,
            audit_max_input,
            config.auditor.max_turns,
        )
        first_builder = True
        tiers: tuple[tuple[RoleName, Tier, str, float, int], ...] = (
            (
                "builder",
                "standard",
                "attempt_usd",
                config.caps.attempt_usd,
                config.retries.fresh_attempts,
            ),
            (
                "builder_escalated",
                "escalated",
                "escalated_attempt_usd",
                config.caps.escalated_attempt_usd,
                config.retries.escalated_attempts,
            ),
        )
        for role_name, tier, attempt_cap, cap, attempts in tiers:
            role: RoleConfig = getattr(config.roles, role_name)
            builder_first = builder_first_call_reservation(
                config, tier, start, default_capabilities(config, role_name)
            )
            _warn_if_over(warnings, task.id, role_name, builder_first, attempt_cap, cap)
            if attempts:
                session = (
                    _uncached_session(
                        config,
                        role,
                        _builder_first_request(role, start),
                        start.local_input_estimate,
                        start.local_input_estimate + config.guillotine.tail_tokens,
                        config.guillotine.max_turns,
                    )
                    + audit_session
                )
                if first_builder:
                    lower += session
                    first_builder = False
                upper += session * attempts
    return ApprovalBudget(lower, upper, tuple(warnings))
