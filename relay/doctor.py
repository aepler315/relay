"""Diagnose local setup and recover unfinished Relay maintenance."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from subprocess import SubprocessError
from tempfile import gettempdir, mkdtemp

from relay._git_fs import is_link, remove_tree
from relay.config import ProjectConfig, RelayConfig, load_config
from relay.gates import preflight_commands, run_gates
from relay.git_ops import (
    SetupError,
    Worktree,
    checkout_has_source_files,
    git,
    git_checked,
    tracked_head_paths,
)
from relay.lifecycle import require_available_integration_branch, roll_forward_reset
from relay.proc import resolve_executable
from relay.promotion import finish_plan_promotion
from relay.recovery import provider_key_names, sweep
from relay.run_state import read_run, read_tasks
from relay.scrub import scrub_output
from relay.state.lock import repo_lock
from relay.status import read_status
from relay.tools.paths import compile_glob, normalize_glob


@dataclass(slots=True)
class DoctorResult:
    messages: list[str] = field(default_factory=list)
    ok: bool = True

    def warning(self, message: str) -> None:
        self.messages.append(f"Warning: {message}")

    def error(self, message: str) -> None:
        self.messages.append(f"Error: {message}")
        self.ok = False


def _configuration(root: Path, result: DoctorResult) -> RelayConfig | None:
    try:
        return load_config(root)
    except FileNotFoundError:
        result.messages.append(
            "relay.toml is missing. Run `relay init` to get started."
        )
    except ValueError as exc:
        result.error(f"Invalid relay.toml: {exc}")
    return None


def _repair(root: Path, result: DoctorResult) -> RelayConfig | None:
    relay = root / ".relay"
    if relay.exists(follow_symlinks=False) and is_link(relay):
        raise ValueError(".relay must be a directory in the checkout")
    with repo_lock(root):
        if finish_plan_promotion(root):
            result.messages.append("Finished the pending plan promotion.")
        config = _configuration(root, result)
        run = read_run(root)
        if roll_forward_reset(root, config, run):
            result.messages.append("Finished the pending RUN_RESET.")
            run = None
        if config is not None or not (root / "relay.toml").exists():
            owned: set[str] = set()
            if run is not None and run.unfinished:
                for task in run.replay(read_tasks(root)).tasks.tasks:
                    if task.status in {"running", "auditing"}:
                        owned.add(
                            f"relay/{run.current.run_id}/{task.id}-a{task.attempt_seq}"
                        )
            warnings = sweep(root, config, run, owned_branches=owned)
            for warning in warnings:
                result.warning(warning.detail)
            if not warnings:
                result.messages.append(
                    "Swept Relay worktree trash and unowned attempt branches."
                )
    return config


def _model_family(model: str) -> str:
    name = model.casefold().rsplit("/", 1)[-1].removeprefix("ft:")
    name = re.split(r"[-_.:]", name, maxsplit=1)[0]
    return "o-series" if re.fullmatch(r"o\d+", name) else name


def _covers_relay(pattern: str) -> bool:
    prefix, separator, suffix = normalize_glob(pattern).rpartition("/")
    return suffix == "**" and (
        not separator or compile_glob(prefix).fullmatch(".relay") is not None
    )


def _relative_executable(executable: str) -> bool:
    return ("/" in executable or "\\" in executable) and not (
        Path(executable).is_absolute() or PureWindowsPath(executable).is_absolute()
    )


def _config_warnings(config: RelayConfig, result: DoctorResult) -> None:
    auditor = _model_family(config.roles.auditor.model)
    for role_name in ("builder", "builder_escalated"):
        role = (
            config.roles.builder
            if role_name == "builder"
            else config.roles.builder_escalated
        )
        if _model_family(role.model) == auditor:
            result.warning(f"Auditor and {role_name} share a model family ({auditor}).")
    role_models = {(role.provider, role.model): role for _, role in config.roles}
    for (provider, model), role in role_models.items():
        price = config.price_for(role)
        if not (price.input or price.cached_input or price.cache_write or price.output):
            result.warning(
                f"{provider}/{model} has all-zero prices. Budget caps cannot meter its usage."
            )
    if not (config.worktree.bootstrap or config.worktree.sync):
        result.warning("worktree.bootstrap and worktree.sync are both empty.")
    if not (config.tests.disqualify_patterns or config.tests.disqualify_exit_codes):
        result.warning(
            "tests.disqualify_patterns and tests.disqualify_exit_codes are both empty."
        )
    for name, patterns in (
        ("policy.protected_paths", config.policy.protected_paths),
        ("worktree.exclude", config.worktree.exclude),
    ):
        if not any(map(_covers_relay, patterns)):
            result.warning(f"{name} does not cover .relay/.")
    for executable in dict.fromkeys(
        command[0] for command in config.worktree.bootstrap
    ):
        if _relative_executable(executable):
            result.warning(
                f"worktree.bootstrap uses relative path {executable}. Put repository scripts in worktree.sync."
            )
    retries, caps = config.retries, config.caps
    retry_cost = retries.fresh_attempts * (caps.attempt_usd + caps.audit_usd)
    retry_cost += retries.escalated_attempts * (
        caps.escalated_attempt_usd + caps.audit_usd
    )
    if caps.task_usd < retry_cost:
        result.warning(
            f"caps.task_usd (${caps.task_usd:.2f}) is below a full retry cycle (${retry_cost:.2f})."
        )


def _check_keys_and_models(
    config: RelayConfig, live: bool, result: DoctorResult
) -> None:
    configured_keys: dict[str, bool] = {}
    for name, provider in config.providers.items():
        if provider.kind == "fake":
            continue
        configured_keys[name] = bool(os.environ.get(provider.api_key_env, "").strip())
        if configured_keys[name]:
            result.messages.append(f"Provider {name} has {provider.api_key_env} set.")
        else:
            result.error(
                f"Provider {name} requires the {provider.api_key_env} environment variable."
            )
    result.messages.append("Prices are configured for all role models.")
    if not live:
        result.messages.append(
            "Model reachability skipped. Use `relay doctor --live` to check it."
        )
        return

    from relay.providers.registry import check_model

    for name, model in dict.fromkeys(
        (role.provider, role.model) for _, role in config.roles
    ):
        if not configured_keys.get(name):
            continue
        try:
            check_model(config.providers[name], model)
        except (OSError, RuntimeError, ValueError) as exc:
            result.error(f"Model {name}/{model} could not be reached: {exc}")
        else:
            result.messages.append(f"Model {name}/{model} is reachable.")


def _check_ignores(root: Path, keys: tuple[str, ...], result: DoctorResult) -> None:
    if not (root / ".relay/.gitignore").is_file():
        result.warning(".relay/.gitignore is missing. Run `relay init` to create it.")
    for path in (
        ".relay/runs/",
        ".relay/plan/",
        ".relay/current_run.json",
        ".relay/relay.lock",
    ):
        checked = git(root, "check-ignore", "--quiet", "--", path, api_key_envs=keys)
        if checked.returncode == 1:
            result.warning(f"{path.rstrip('/')} is not git-ignored.")
        elif checked.returncode:
            detail = checked.stderr.decode(errors="replace").strip()
            result.error(f"Git could not check the ignore rule for {path}: {detail}")


def _check_head(root: Path, keys: tuple[str, ...], result: DoctorResult) -> str | None:
    head = git(
        root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", api_key_envs=keys
    )
    if head.returncode:
        try:
            tracked_head_paths(root, api_key_envs=keys)
        except ValueError as exc:
            result.error(str(exc))
        else:
            result.warning(
                "HEAD has no initial commit. Create one before running Relay."
            )
        return None
    commit = head.stdout.decode("ascii").strip()
    result.messages.append(f"HEAD resolves to commit {commit}.")
    return commit


def _check_scratch(
    root: Path,
    head: str,
    config: RelayConfig,
    keys: tuple[str, ...],
    result: DoctorResult,
) -> None:
    object_format = git_checked(
        root, "rev-parse", "--show-object-format", api_key_envs=keys
    )
    temp_root = Path(gettempdir()).resolve()
    if temp_root.is_relative_to(root.resolve()):
        temp_root = root.resolve().parent
    scratch = Path(mkdtemp(prefix="relay-doctor-", dir=temp_root))
    try:
        isolated_repo = scratch / "repo"
        logs = scratch / "logs"
        worktree_config = config.worktree.model_copy(
            update={"root": str(scratch / "worktrees")}
        )
        # Fetch independent Git data so linked-worktree
        # registration and project commands never modify the original Git directory.
        git_checked(
            scratch,
            "init",
            "--quiet",
            f"--object-format={object_format.decode('ascii').strip()}",
            "repo",
            api_key_envs=keys,
        )
        git_checked(
            isolated_repo,
            "fetch",
            "--quiet",
            "--tags",
            "--",
            str(root),
            head,
            api_key_envs=keys,
        )
        try:
            worktree = Worktree.create(
                isolated_repo,
                worktree_config,
                "000000",
                "doctor",
                head,
                api_key_envs=keys,
                log_path=logs / "bootstrap.log",
            )
            worktree.sync(logs / "sync.log")
        except SetupError as exc:
            excerpt = scrub_output(exc.output, logs / f"{exc.stage}.log").output
            result.error(f"{exc}\n{excerpt}".rstrip())
            return
        try:
            preflight_commands(config, cwd=worktree.path)
        except (OSError, ValueError) as exc:
            result.error(f"Executable resolution failed: {exc}")
        else:
            result.messages.append("Configured gate and test executables resolve.")
        gates = run_gates(
            config, cwd=worktree.path, log_dir=logs, selected=config.gates.commands
        )
        failure = gates.first_failure
        if failure is None:
            result.messages.append(
                "Scratch worktree bootstrap, sync, and gates passed."
            )
        else:
            scrubbed = gates.scrubbed_first_failure
            output = scrubbed.output if scrubbed else gates.first_failure_output
            detail = (
                f"exit {failure.returncode}"
                if failure.returncode is not None
                else failure.error
            )
            result.error(
                f"Scratch worktree gate {failure.name} failed ({detail}).\n{output}".rstrip()
            )
    finally:
        remove_tree(scratch)


def _check_host_bootstrap(
    root: Path, config: RelayConfig, result: DoctorResult
) -> None:
    for executable in dict.fromkeys(
        command[0] for command in config.worktree.bootstrap
    ):
        if _relative_executable(executable):
            continue
        try:
            resolve_executable(executable, cwd=root)
        except (OSError, ValueError) as exc:
            result.error(f"Bootstrap executable resolution failed: {exc}")


def doctor(root: Path, *, fix: bool = False, live: bool = False) -> DoctorResult:
    """Check repository readiness without locking or writing state unless asked to fix it."""
    result = DoctorResult()
    try:
        git_path = resolve_executable("git", cwd=root)
        checked = git(root, "rev-parse", "--is-inside-work-tree")
    except OSError as exc:
        result.error(f"Git is unavailable: {exc}")
        return result
    if checked.returncode or checked.stdout.strip() != b"true":
        result.error(
            "No Git checkout found. Run `git init` or open an existing checkout."
        )
        return result
    result.messages.append(f"Git is available at {git_path}.")
    config = _repair(root, result) if fix else _configuration(root, result)
    keys = () if config is None else provider_key_names(config)
    branch = (ProjectConfig() if config is None else config.project).integration_branch
    head = _check_head(root, keys, result)
    try:
        require_available_integration_branch(root, branch, keys)
    except ValueError as exc:
        result.error(str(exc))
    else:
        result.messages.append(f"Integration branch {branch} is available.")
    _check_ignores(root, keys, result)
    try:
        snapshot = read_status(root)
        for notice in snapshot.notices + snapshot.leak_notices:
            result.warning(notice)
    except (OSError, ValueError) as exc:
        result.error(f"Could not inspect Relay state: {exc}")

    if config is None:
        result.messages.append(
            "Scratch worktree checks skipped until relay.toml is configured."
        )
        return result
    _config_warnings(config, result)
    _check_keys_and_models(config, live, result)
    if not checkout_has_source_files(root, "all", api_key_envs=keys):
        _check_host_bootstrap(root, config, result)
        result.messages.append(
            "Scratch worktree checks skipped for a greenfield checkout."
        )
    elif head is None:
        _check_host_bootstrap(root, config, result)
        result.messages.append(
            "Scratch worktree checks skipped until HEAD resolves to a commit."
        )
    else:
        try:
            _check_scratch(root, head, config, keys, result)
        except (OSError, SubprocessError, ValueError) as exc:
            result.error(f"Could not check the scratch worktree: {exc}")
    return result
