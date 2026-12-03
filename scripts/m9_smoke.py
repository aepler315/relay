"""Seed a disposable Git checkout for the opt-in M9 smoke test."""

import sys
from importlib.util import find_spec
from pathlib import Path
from tempfile import mkdtemp

import tomli_w

from relay.git_ops import git_checked
from relay.setup import init_repo

_BRIEF = """# Integer arithmetic smoke test

Keep the existing VERSION constant and unit test unchanged. Use only the Python
standard library for implementation. Plan exactly three standard tasks in this
order. Each task targets only arithmetic.py, and each depends on its predecessor
when there is one.

1. Implement add(left: int, right: int) -> int as the sum, including negative
   integers and zero. Use tests/acceptance/test_add.py.
2. Implement subtract(left: int, right: int) -> int as left minus right, including
   negative integers and zero. Use tests/acceptance/test_subtract.py.
3. Implement multiply(left: int, right: int) -> int as the product, including
   negative integers and zero. Use tests/acceptance/test_multiply.py.

For each task, import arithmetic and access the function inside the test body so
a missing implementation fails during the test. No bootstrap or scaffolding tasks.
"""

_PROVIDERS = """# Verify model access and rates before opting in to provider calls.
# https://developers.openai.com/api/docs/models/gpt-5.4-mini
# https://platform.claude.com/docs/en/models/haiku-4-5/overview

[providers.openai]
kind = "openai_compat"
api_key_env = "OPENAI_API_KEY"

[providers.anthropic]
kind = "anthropic"
api_key_env = "ANTHROPIC_API_KEY"

[roles]
mapper = { provider = "openai", model = "gpt-5.4-mini", max_output_tokens = 4096 }
architect = { provider = "openai", model = "gpt-5.4-mini", max_output_tokens = 6144 }
builder = { provider = "openai", model = "gpt-5.4-mini", max_output_tokens = 2048 }
builder_escalated = { provider = "openai", model = "gpt-5.4-mini", max_output_tokens = 2048 }
auditor = { provider = "anthropic", model = "claude-haiku-4-5-20251001", max_output_tokens = 2048 }

[prices]
"openai/gpt-5.4-mini" = { input = 0.75, cached_input = 0.075, cache_write = 0.75, output = 4.50 }
"anthropic/claude-haiku-4-5-20251001" = { input = 1.00, cached_input = 0.10, cache_write = 1.25, output = 5.00 }

[caps]
plan_usd = 0.75
run_usd = 1.25
task_usd = 0.48
attempt_usd = 0.12
escalated_attempt_usd = 0.12
audit_usd = 0.12

[retries]
fresh_attempts = 2
escalated_attempts = 0
"""

_EXISTING_TEST = """import unittest

import arithmetic


class ExistingTests(unittest.TestCase):
    def test_version(self):
        self.assertEqual(arithmetic.VERSION, 1)
"""


def main() -> None:
    if find_spec("pytest") is None:
        raise SystemExit(
            "Run this script with Relay's development virtual environment."
        )
    python = Path(sys.executable).as_posix()
    config = tomli_w.dumps(
        {
            "gates": {
                "commands": {
                    "test": [
                        python,
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        "tests/unit",
                        "-v",
                    ]
                }
            },
            "tests": {
                "single": [python, "-m", "pytest", "-q", "{path}"],
                "batch": [python, "-m", "pytest", "-q", "{paths}"],
                "disqualify_exit_codes": [2, 3, 4, 5],
            },
            "worktree": {
                "exclude": [".relay/**", "**/__pycache__/**", "**/.pytest_cache/**"]
            },
        }
    )
    root = Path(mkdtemp(prefix="relay-m9-"))
    git_checked(root, "init", "-b", "main")
    git_checked(root, "config", "user.name", "Relay M9 Smoke")
    git_checked(root, "config", "user.email", "smoke@example.invalid")
    init_repo(root)
    (root / "tests/unit").mkdir(parents=True)
    for name, content in {
        "arithmetic.py": '"""Integer arithmetic helpers."""\n\n\nVERSION = 1\n',
        "tests/unit/test_existing.py": _EXISTING_TEST,
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        ".relay/BRIEF.md": _BRIEF,
        "relay.toml": f"{config}\n{_PROVIDERS}",
    }.items():
        (root / name).write_text(content, encoding="utf-8", newline="\n")
    git_checked(root, "add", "--", "arithmetic.py", "tests", ".gitignore", "relay.toml")
    git_checked(root, "commit", "-m", "Seed Relay M9 smoke fixture")
    print(root)


if __name__ == "__main__":
    main()
