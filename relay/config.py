import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from relay.tools.paths import compile_glob, normalize_path


def validate_branch_name(name: str) -> str:
    """Validate a literal branch name using Git's branch ref rules."""
    if (
        not name
        or name == "HEAD"
        or name.startswith("-")
        or name.endswith(".")
        or ".." in name
        or "@{" in name
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name)
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in name.split("/")
        )
    ):
        raise ValueError(f"Invalid Git branch name {name!r}")
    return name


def _validate_argv(argv: list[str]) -> list[str]:
    if not argv[0]:
        raise ValueError("argv must begin with an executable name")
    return argv


def _validate_glob(pattern: str) -> str:
    compile_glob(pattern)
    return pattern


def _validate_regex(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regular expression: {exc}") from exc
    return pattern


Argv = Annotated[list[str], Field(min_length=1), AfterValidator(_validate_argv)]
Glob = Annotated[str, AfterValidator(_validate_glob)]
Regex = Annotated[str, AfterValidator(_validate_regex)]
RepoPath = Annotated[str, AfterValidator(normalize_path)]
NonemptyStr = Annotated[str, Field(min_length=1)]
PositiveMoney = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonnegativeMoney = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


class ProjectConfig(ConfigModel):
    integration_branch: str = "relay/integration"

    @field_validator("integration_branch")
    @classmethod
    def validate_integration_branch(cls, name: str) -> str:
        if name == "relay" or re.match(r"relay/[0-9a-f]{6}/", name):
            raise ValueError(
                "Integration branch conflicts with Relay's attempt branch namespace"
            )
        return validate_branch_name(name)


class WorktreeConfig(ConfigModel):
    root: str = ""
    bootstrap: list[Argv] = Field(default_factory=list)
    sync: list[Argv] = Field(default_factory=list)
    setup_timeout_seconds: PositiveInt = 1800
    resync_on: list[Glob] = Field(default_factory=list)
    path_prepend: list[RepoPath] = Field(default_factory=list)
    exclude: list[Glob] = Field(default_factory=lambda: [".relay/**"])

    def resolved_root(self, repo_root: Path) -> Path:
        repo = repo_root.resolve()
        if not self.root:
            return repo.with_name(f"{repo.name}.relay-wt").resolve()
        return (repo / self.root).resolve()

    @model_validator(mode="after")
    def validate_root(self, info: ValidationInfo) -> Self:
        context = info.context
        repo = context.get("repo_root") if isinstance(context, dict) else None
        if self.root and isinstance(repo, Path):
            try:
                root = self.resolved_root(repo)
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Cannot resolve worktree.root: {exc}") from exc
            if root.is_relative_to(repo) or repo.is_relative_to(root):
                raise ValueError(
                    "worktree.root must resolve outside the repository and its ancestors"
                )
        return self


class GatesConfig(ConfigModel):
    timeout_seconds: PositiveInt = 900
    commands: Annotated[dict[str, Argv], Field(min_length=1)]

    @field_validator("commands")
    @classmethod
    def validate_names(cls, commands: dict[str, Argv]) -> dict[str, Argv]:
        for name in commands:
            if name in {"acceptance", "setup"}:
                raise ValueError(f"Gate name {name!r} is reserved")
        return commands


class TestsConfig(ConfigModel):
    single: Argv
    batch: Argv | None = None
    timeout_seconds: PositiveInt = 300
    disqualify_exit_codes: list[int] = Field(default_factory=list)
    disqualify_patterns: list[Regex] = Field(default_factory=list)

    @field_validator("single")
    @classmethod
    def validate_single(cls, argv: Argv) -> Argv:
        if not any(re.search(r"\{(?:path|dir|stem)\}", arg) for arg in argv):
            raise ValueError("tests.single must contain {path}, {dir}, or {stem}")
        return argv

    @field_validator("batch")
    @classmethod
    def validate_batch(cls, argv: Argv | None) -> Argv | None:
        if argv is not None and "{paths}" not in argv:
            raise ValueError(
                "tests.batch must contain {paths} as a standalone argument"
            )
        return argv


class ContextConfig(ConfigModel):
    file_max_tokens: PositiveInt = 6000
    preload_share: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)] = 0.5
    repo_delta_max_lines: PositiveInt = 200
    read_max_lines: PositiveInt = 400
    line_max_chars: PositiveInt = 500
    search_max_results: PositiveInt = 50
    list_max_entries: PositiveInt = 200
    tool_output_max_bytes: PositiveInt = 24576
    max_tool_calls_per_turn: PositiveInt = 8
    turn_output_max_bytes: PositiveInt = 49152
    audit_diff_max_tokens: PositiveInt = 12000
    outline_pattern: Regex = (
        r"^\s*(async\s+def|def|class|function|func|fn|interface|struct|enum|impl|trait|"
        r"type|export|public|private|protected)\b"
    )


class ProviderConfig(ConfigModel):
    kind: Literal["anthropic", "openai_compat", "fake"]
    api_key_env: NonemptyStr
    base_url: NonemptyStr | None = None
    cache_ttl: Literal["default", "extended"] = "default"


class RoleConfig(ConfigModel):
    provider: NonemptyStr
    model: NonemptyStr
    max_output_tokens: PositiveInt
    caching: bool | None = None
    extended_cache_ttl: bool | None = None
    prefill: bool | None = None
    strict_tools: bool | None = None
    forced_tool_choice: bool | None = None


class RolesConfig(ConfigModel):
    mapper: RoleConfig
    architect: RoleConfig
    builder: RoleConfig
    builder_escalated: RoleConfig
    auditor: RoleConfig


class PriceConfig(ConfigModel):
    input: NonnegativeMoney
    cached_input: NonnegativeMoney
    cache_write: NonnegativeMoney
    output: NonnegativeMoney


class CapsConfig(ConfigModel):
    plan_usd: PositiveMoney = 5.0
    run_usd: PositiveMoney = 35.0
    task_usd: PositiveMoney = 12.0
    attempt_usd: PositiveMoney = 1.5
    escalated_attempt_usd: PositiveMoney = 4.0
    audit_usd: PositiveMoney = 1.5


class PlannerConfig(ConfigModel):
    mapper_max_turns: PositiveInt = 12
    architect_max_turns: PositiveInt = 20
    test_writer_max_turns: PositiveInt = 8


class GuillotineConfig(ConfigModel):
    tail_tokens: PositiveInt = 40000
    max_turns: PositiveInt = 30
    same_failure_repeats: PositiveInt = 3
    oscillation_cycles: PositiveInt = 2
    no_edit_turns: PositiveInt = 8
    wall_clock_minutes: PositiveInt = 20


class AuditorConfig(ConfigModel):
    max_turns: PositiveInt = 6
    max_consecutive_incomplete: PositiveInt = 2


class RetriesConfig(ConfigModel):
    fresh_attempts: Annotated[int, Field(ge=0)] = 2
    escalated_attempts: Annotated[int, Field(ge=0)] = 1
    audit_rounds: PositiveInt = 2

    @model_validator(mode="after")
    def validate_attempts(self) -> Self:
        if not (self.fresh_attempts or self.escalated_attempts):
            raise ValueError("fresh_attempts + escalated_attempts must be at least 1")
        return self


class PolicyConfig(ConfigModel):
    protected_paths: list[Glob] = Field(
        default_factory=lambda: [".relay/", "relay.toml", "tests/acceptance/"]
    )
    runner_config_paths: list[Glob] = Field(
        default_factory=lambda: [
            "**/conftest.py",
            "pytest.ini",
            "tox.ini",
            "ruff.toml",
            ".ruff.toml",
            "mypy.ini",
            "jest.config.*",
            "vitest.config.*",
            "setupTests.*",
            "jest.setup.*",
            "vitest.setup.*",
        ]
    )


class RelayConfig(ConfigModel):
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    worktree: WorktreeConfig = Field(default_factory=WorktreeConfig)
    gates: GatesConfig
    tests: TestsConfig
    context: ContextConfig = Field(default_factory=ContextConfig)
    providers: dict[str, ProviderConfig]
    roles: RolesConfig
    prices: dict[str, PriceConfig]
    caps: CapsConfig = Field(default_factory=CapsConfig)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    guillotine: GuillotineConfig = Field(default_factory=GuillotineConfig)
    auditor: AuditorConfig = Field(default_factory=AuditorConfig)
    retries: RetriesConfig = Field(default_factory=RetriesConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)

    def price_for(self, role: RoleConfig) -> PriceConfig:
        specific = self.prices.get(f"{role.provider}/{role.model}")
        if specific is not None:
            return specific
        return self.prices[role.model]

    @model_validator(mode="after")
    def validate_roles(self) -> Self:
        for name, role in self.roles:
            if role.provider not in self.providers:
                raise ValueError(
                    f"roles.{name} references unknown provider {role.provider!r}"
                )
            try:
                self.price_for(role)
            except KeyError:
                raise ValueError(
                    f"roles.{name} model {role.model!r} has no price entry"
                ) from None
        return self


def load_config(repo_root: Path) -> RelayConfig:
    """Read relay.toml and check paths relative to the supplied checkout."""
    repo_root = repo_root.resolve()
    with (repo_root / "relay.toml").open("rb") as stream:
        return RelayConfig.model_validate(
            tomllib.load(stream), context={"repo_root": repo_root}
        )
