"""Generate, validate, and publish a plan under the repository writer lock."""

from collections.abc import Callable
from pathlib import Path
from stat import S_ISREG

from relay._git_fs import remove_tree
from relay.config import RelayConfig
from relay.git_ops import (
    checkout_has_source_files,
    git,
    tracked_checkout_changes,
    tracked_head_paths,
)
from relay.ledger import Ledger, RoleName
from relay.lifecycle import _mutating
from relay.machine import ProviderFactory
from relay.plan import MissingAcceptanceTests, validate_plan
from relay.promotion import prepare_plan_staging, promote_plan
from relay.prompts.architect import build_test_prefix
from relay.providers import registry
from relay.providers.base import Provider
from relay.recovery import provider_key_names
from relay.roles.architect import run_architect_plan, run_architect_test
from relay.roles.mapper import run_mapper
from relay.state.events import Event, WarningEvent, append_event
from relay.state.models import TaskList
from relay.tools.paths import PathPolicy

_MAX_RERUNS = 2


def create_provider(config: RelayConfig, role: RoleName) -> Provider:
    return registry.create_provider(
        config.providers[getattr(config.roles, role).provider]
    )


def _planning_checkout(
    root: Path, config: RelayConfig, warn: Callable[[str], None]
) -> bool:
    keys = provider_key_names(config)
    if (
        git(
            root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", api_key_envs=keys
        ).returncode
        == 0
    ):
        paths = tracked_checkout_changes(root, api_key_envs=keys)
        if any(
            path.casefold() != "relay.toml"
            and not path.casefold().startswith(".relay/")
            for path in paths
        ):
            warn(
                "Uncommitted tracked changes in the checkout. Relay runs branch from HEAD."
            )
    if checkout_has_source_files(root, "tracked", api_key_envs=keys):
        return False
    if checkout_has_source_files(root, "untracked", api_key_envs=keys):
        raise ValueError(
            "Untracked project files prevent greenfield planning. Stage or commit the files, or remove them, then run `relay plan` again."
        )
    return True


class _Planner:
    def __init__(
        self,
        root: Path,
        config: RelayConfig,
        staging: Path,
        ledger: Ledger,
        *,
        brief: str,
        greenfield: bool,
        tracked_paths: list[str],
        emit: Callable[[Event], None],
    ) -> None:
        self.root = root
        self.config = config
        self.staging = staging
        self.ledger = ledger
        self.brief = brief
        self.greenfield = greenfield
        self.tracked_paths = tracked_paths
        self.emit = emit
        self.reruns = 0
        self.policy = PathPolicy(
            root,
            protected_paths=config.policy.protected_paths,
            runner_config_paths=config.policy.runner_config_paths,
        )

    def _retry(self, error: str) -> tuple[str, ...]:
        if self.reruns == _MAX_RERUNS:
            raise ValueError(f"Planning failed after {_MAX_RERUNS} reruns. {error}")
        self.reruns += 1
        return (error,)

    def map_repository(self, provider: Provider) -> None:
        errors: tuple[str, ...] = ()
        while not run_mapper(
            self.config,
            provider,
            cwd=self.root,
            staging=self.staging,
            ledger=self.ledger,
            brief=self.brief,
            errors=errors,
            emit=self.emit,
        ):
            errors = self._retry(
                "Mapper did not submit a repository map with write_repo_map."
            )

    def _validate(self, plan: TaskList, *, with_tests: bool) -> None:
        validate_plan(
            plan,
            (self.staging / "SPEC.md").read_text(encoding="utf-8-sig"),
            (self.staging / "INVARIANTS.md").read_text(encoding="utf-8-sig"),
            self.policy,
            tracked_paths=self.tracked_paths,
            acceptance_root=self.staging / "acceptance" if with_tests else None,
        )

    def stage_plan(self, provider: Provider) -> TaskList:
        errors: tuple[str, ...] = ()
        while True:
            if errors:
                for name in ("SPEC.md", "INVARIANTS.md", "tasks.json", "acceptance"):
                    remove_tree(self.staging / name)
            if not run_architect_plan(
                self.config,
                provider,
                cwd=self.root,
                staging=self.staging,
                ledger=self.ledger,
                brief=self.brief,
                greenfield=self.greenfield,
                errors=errors,
                emit=self.emit,
            ):
                errors = self._retry(
                    "Architect did not submit a task plan with write_tasks."
                )
                continue
            plan = TaskList.model_validate_json(
                (self.staging / "tasks.json").read_bytes()
            )
            try:
                self._validate(plan, with_tests=False)
            except ValueError as exc:
                errors = self._retry(str(exc))
            else:
                return plan

    def stage_tests(self, provider: Provider, plan: TaskList) -> None:
        prefix = build_test_prefix(self.config, staging=self.staging, tasks=plan.tasks)
        by_id = {task.id: task for task in plan.tasks}
        errors: dict[str, tuple[str, ...]] = dict.fromkeys(by_id, ())
        while True:
            for task_id, task_errors in errors.items():
                run_architect_test(
                    self.config,
                    provider,
                    cwd=self.root,
                    staging=self.staging,
                    ledger=self.ledger,
                    task=by_id[task_id],
                    tasks=plan.tasks,
                    prefix=prefix,
                    errors=task_errors,
                    emit=self.emit,
                )
            try:
                self._validate(plan, with_tests=True)
            except MissingAcceptanceTests as exc:
                self._retry(str(exc))
                errors = {
                    task_id: (f"Missing acceptance test files: {', '.join(paths)}",)
                    for task_id, paths in exc.missing.items()
                }
            else:
                return


def _ignore_warning(_warning: str) -> None:
    pass


def generate_plan(
    root: Path,
    *,
    provider_factory: ProviderFactory | None = None,
    warn: Callable[[str], None] = _ignore_warning,
) -> TaskList:
    """Generate a plan in staging and promote it only after complete validation."""
    with _mutating(root) as (config, run):
        if run is not None and run.unfinished:
            raise ValueError(
                "An unfinished run exists. Complete it or run `relay reset` before planning again."
            )
        greenfield = _planning_checkout(root, config, warn)
        tracked_paths = tracked_head_paths(
            root, api_key_envs=provider_key_names(config)
        )
        brief_path = root / ".relay/BRIEF.md"
        try:
            brief = brief_path.read_text(encoding="utf-8-sig")
        except FileNotFoundError as exc:
            raise ValueError(
                "Missing .relay/BRIEF.md. Run `relay init` and write a brief."
            ) from exc
        staging = prepare_plan_staging(root)
        ledger_path = staging.parent / "ledger.jsonl"
        events_path = staging.parent / "events.jsonl"
        for journal in (ledger_path, events_path):
            if journal.exists(follow_symlinks=False) and not S_ISREG(
                journal.lstat().st_mode
            ):
                raise ValueError(f"Expected a regular planning journal: {journal}")

        def emit(event: Event) -> None:
            append_event(events_path, event)
            if isinstance(event, WarningEvent):
                warn(event.detail)

        planner = _Planner(
            root,
            config,
            staging,
            Ledger(ledger_path, config),
            brief=brief,
            greenfield=greenfield,
            tracked_paths=tracked_paths,
            emit=emit,
        )
        factory = create_provider if provider_factory is None else provider_factory
        if not greenfield:
            planner.map_repository(factory(config, "mapper"))
        architect = factory(config, "architect")
        plan = planner.stage_plan(architect)
        planner.stage_tests(architect, plan)
        promote_plan(root)
        return plan
