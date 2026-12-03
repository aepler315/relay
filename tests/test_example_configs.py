import re
from pathlib import Path

import pytest

from relay.config import load_config
from relay.tools.paths import PathPolicy

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.parametrize(
    ("stack", "test_path", "generated_file"),
    [
        ("python", "tests/acceptance/test_widget.py", ".venv/Scripts/python.exe"),
        ("node", "tests/acceptance/widget.test.ts", "pkg/node_modules/lib/index.js"),
        ("gradle", "tests/acceptance/example/WidgetTest.java", "app/.gradle/cache"),
        ("gradle", "tests/acceptance/example/WidgetTest.java", "app/build/classes"),
    ],
)
def test_example_config_loads_and_protects_acceptance_tests(
    stack: str, test_path: str, generated_file: str
) -> None:
    root = _EXAMPLES / stack
    config = load_config(root)
    policy = PathPolicy(
        root,
        protected_paths=config.policy.protected_paths,
        runner_config_paths=config.policy.runner_config_paths,
        exclude=config.worktree.exclude,
    )

    assert policy.inspect(test_path).configured_protected
    assert policy.inspect(generated_file).excluded
    assert policy.inspect(".relay/runs/run.json").excluded


@pytest.mark.parametrize(
    ("stack", "output"),
    [
        ("python", "E   ModuleNotFoundError: No module named 'widget'"),
        ("node", "SyntaxError: Unexpected token '}'"),
        ("node", "Cannot find module '../widget' from 'widget.test.js'"),
        ("node", 'Error: Failed to resolve import "../widget"'),
        ("node", "widget.test.ts:3:7 - error TS2322: Type mismatch"),
        (
            "node",
            "\x1b[96mwidget.test.ts\x1b[0m:3:7 - "
            "\x1b[91merror\x1b[0m\x1b[90m TS2322: \x1b[0mType mismatch",
        ),
        ("gradle", "WidgetTest.java:9: error: cannot find symbol"),
        ("gradle", "Compilation failed; see the compiler output below."),
    ],
)
def test_example_disqualifies_runner_errors(stack: str, output: str) -> None:
    config = load_config(_EXAMPLES / stack)

    assert any(
        re.search(pattern, output) for pattern in config.tests.disqualify_patterns
    )


def test_gradle_example_uses_the_wrapper_and_selects_one_class() -> None:
    config = load_config(_EXAMPLES / "gradle")

    assert any(argv[0] == "./gradlew" for argv in config.worktree.sync)
    assert config.tests.single[0] == "./gradlew"
    assert "acceptanceTest" in config.tests.single
    assert config.tests.single[-2:] == ["--tests", "*{stem}"]
    assert config.tests.batch is None
