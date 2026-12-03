import json
from pathlib import Path

import tomli_w

from relay.config import (
    AuditorConfig,
    CapsConfig,
    ContextConfig,
    GatesConfig,
    GuillotineConfig,
    PlannerConfig,
    PolicyConfig,
    ProjectConfig,
    RetriesConfig,
    TestsConfig,
    WorktreeConfig,
)

_BASE_CONFIG = """# Choose model IDs and replace the placeholder prices before running Relay.
# Confirm the gate, acceptance, and worktree commands for this repository.

[providers.anthropic]
kind = "anthropic"
api_key_env = "ANTHROPIC_API_KEY"
cache_ttl = "default"

[providers.openrouter]
kind = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"
cache_ttl = "default"

[roles]
mapper = { provider = "anthropic", model = "<mid-tier>", max_output_tokens = 8192 }
architect = { provider = "anthropic", model = "<top-tier>", max_output_tokens = 16384 }
builder = { provider = "anthropic", model = "<mid-tier>", max_output_tokens = 8192 }
builder_escalated = { provider = "anthropic", model = "<top-tier>", max_output_tokens = 16384 }
auditor = { provider = "openrouter", model = "<different-family>", max_output_tokens = 8192 }

[prices]
# USD per million tokens. Use a provider/model key or a model key matching a role above.
# Set cache_write to the rate for the provider's cache_ttl.
"<mid-tier>" = { input = 0.0, cached_input = 0.0, cache_write = 0.0, output = 0.0 }
"<top-tier>" = { input = 0.0, cached_input = 0.0, cache_write = 0.0, output = 0.0 }
"<different-family>" = { input = 0.0, cached_input = 0.0, cache_write = 0.0, output = 0.0 }
"""

_BRIEF = """# Brief

## Goal

Describe the change you want Relay to build and who will use it.

## Requirements

List the behavior, constraints, and acceptance criteria the implementation must meet.
"""

_GITIGNORE = "runs/\nplan/\ncurrent_run.json\nrelay.lock\n"


def _python_config() -> tuple[WorktreeConfig, GatesConfig, TestsConfig]:
    worktree = WorktreeConfig(
        bootstrap=[["python", "-m", "venv", ".venv"]],
        sync=[["python", "-m", "pip", "install", "-e", ".[dev]"]],
        resync_on=["pyproject.toml", "requirements*.txt"],
        path_prepend=[".venv/Scripts", ".venv/bin"],
        exclude=[
            "**/.venv/**",
            "**/*.egg-info/**",
            "**/__pycache__/**",
            "**/.pytest_cache/**",
            "**/.mypy_cache/**",
            "**/.ruff_cache/**",
            ".relay/**",
        ],
    )
    gates = GatesConfig(
        commands={
            "lint": [
                "ruff",
                "check",
                "--extend-exclude",
                ".relay,tests/acceptance",
                ".",
            ],
            "types": [
                "mypy",
                "--exclude",
                r"(^|[/\\])(\.relay|tests[/\\]acceptance)([/\\]|$)",
                ".",
            ],
            "test": ["pytest", "--ignore=.relay", "--ignore=tests/acceptance", "-q"],
        },
    )
    tests = TestsConfig(
        single=["pytest", "{path}", "-q"],
        batch=["pytest", "{paths}", "-q"],
        disqualify_exit_codes=[2, 3, 4, 5],
        disqualify_patterns=[
            r"^E\s+(ImportError|ModuleNotFoundError|SyntaxError|IndentationError|NameError)\b",
            r"fixture '.*' not found",
        ],
    )
    return worktree, gates, tests


def _node_config(root: Path) -> tuple[WorktreeConfig, GatesConfig, TestsConfig]:
    try:
        manifest = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError):
        manifest = {}
    dependencies: set[str] = set()
    if isinstance(manifest, dict):
        for section in ("dependencies", "devDependencies"):
            if isinstance(manifest.get(section), dict):
                dependencies.update(manifest[section])

    commands: dict[str, list[str]] = {}
    if "eslint" in dependencies:
        commands["lint"] = [
            "eslint",
            "--ignore-pattern",
            "**/.relay/**",
            "--ignore-pattern",
            "**/tests/acceptance/**",
            ".",
        ]
    if "jest" in dependencies or any(root.glob("jest.config.*")):
        commands["test"] = [
            "jest",
            "--ci",
            "--testPathIgnorePatterns",
            r"[/\\]node_modules[/\\]",
            r"[/\\]\.relay[/\\]",
            r"[/\\]tests[/\\]acceptance[/\\]",
        ]
        base = ["jest", "--ci", "--runTestsByPath"]
    else:
        base = ["vitest", "run"]
        commands["test"] = [
            *base,
            "--exclude",
            "**/.relay/**",
            "--exclude",
            "**/tests/acceptance/**",
        ]

    npm_lock = any(
        (root / filename).is_file()
        for filename in ("package-lock.json", "npm-shrinkwrap.json")
    )
    worktree = WorktreeConfig(
        sync=[["npm", "ci" if npm_lock else "install"]],
        resync_on=[
            "**/package.json",
            "package-lock.json",
            "npm-shrinkwrap.json",
            ".npmrc",
        ],
        path_prepend=["node_modules/.bin"],
        exclude=["**/node_modules/**", ".relay/**"],
    )
    gates = GatesConfig(commands=commands)
    tests = TestsConfig(
        single=[*base, "{path}"],
        batch=[*base, "{paths}"],
        disqualify_exit_codes=[2],
        disqualify_patterns=[
            r"\bSyntaxError:",
            r"\b(?:Cannot (?:find|resolve) (?:module|package)|Failed to resolve import)\b",
            r"\b(?:Failed to (?:parse|transform)|Transform failed)\b",
            r"\berror TS\d+:|\bTSError:",
        ],
    )
    return worktree, gates, tests


def _gradle_config() -> tuple[WorktreeConfig, GatesConfig, TestsConfig]:
    worktree = WorktreeConfig(
        sync=[["./gradlew", "classes", "testClasses"]],
        resync_on=[
            "**/*.gradle",
            "**/*.gradle.kts",
            "**/gradle.properties",
            "gradle/**",
        ],
        exclude=["**/.gradle/**", "**/build/**", ".relay/**"],
    )
    gates = GatesConfig(commands={"test": ["./gradlew", "check"]})
    tests = TestsConfig(
        single=["./gradlew", "acceptanceTest", "--tests", "*{stem}"],
        disqualify_patterns=[
            r"\bCompilation failed\b",
            r"\berror: (?:cannot find symbol|package .+ does not exist|';' expected|"
            r"illegal start of expression|class, interface, enum, or record expected)",
            r"\b(?:NoClassDefFoundError|ClassNotFoundException)\b",
        ],
    )
    return worktree, gates, tests


def _starter_config(root: Path) -> str:
    commented = False
    if (root / "pyproject.toml").is_file():
        stack = _python_config()
        note = "# Python example. Confirm the project's editable install and dev dependencies.\n"
    elif (root / "package.json").is_file():
        stack = _node_config(root)
        note = (
            "# Node example. Confirm the package manager and runner.\n"
            "# Exclude .relay and tests/acceptance from any additional lint or typecheck gates.\n"
        )
    elif any((root / name).is_file() for name in ("gradlew", "gradlew.bat")):
        stack = _gradle_config()
        note = (
            "# Gradle example. Configure acceptanceTest for the tests/acceptance source set.\n"
            "# Keep that source set and .relay out of the tasks reached by check.\n"
            "# Gradle uses the same failure exit code for test and compilation errors.\n"
        )
    else:
        stack = _python_config()
        note = (
            "# Stack examples. Uncomment and adapt these tables for your repository.\n"
        )
        commented = True

    worktree, gates, tests = stack
    stack_text = tomli_w.dumps(
        {
            "worktree": worktree.model_dump(),
            "gates": gates.model_dump(),
            "tests": tests.model_dump(exclude_none=True),
        }
    )
    if commented:
        stack_text = (
            "\n".join(f"# {line}" if line else "" for line in stack_text.splitlines())
            + "\n"
        )

    defaults = tomli_w.dumps(
        {
            "project": ProjectConfig().model_dump(),
            "context": ContextConfig().model_dump(),
            "caps": CapsConfig().model_dump(),
            "planner": PlannerConfig().model_dump(),
            "guillotine": GuillotineConfig().model_dump(),
            "auditor": AuditorConfig().model_dump(),
            "retries": RetriesConfig().model_dump(),
            "policy": PolicyConfig().model_dump(),
        }
    )
    return f"{_BASE_CONFIG}\n{note}{stack_text}\n{defaults}"


def init_repo(root: Path) -> list[Path]:
    """Create absent starter files and return their paths."""
    root = root.resolve()
    relay_dir = root / ".relay"
    relay_dir.mkdir(exist_ok=True)
    if relay_dir.is_symlink() or relay_dir.is_junction():
        raise ValueError(".relay must be a directory in the checkout")

    config = root / "relay.toml"
    files = (
        []
        if config.exists() or config.is_symlink()
        else [(config, _starter_config(root))]
    )
    files.extend(
        ((relay_dir / "BRIEF.md", _BRIEF), (relay_dir / ".gitignore", _GITIGNORE))
    )

    created: list[Path] = []
    for path, text in files:
        if path.exists() or path.is_symlink():
            continue
        try:
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
        except FileExistsError:
            continue
        created.append(path)
    return created
