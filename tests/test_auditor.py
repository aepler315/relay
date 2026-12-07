import sys
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import JsonValue

from relay.config import PriceConfig, RelayConfig
from relay.gates import GateEntry, GateRun
from relay.git_ops import git_checked
from relay.ledger import Ledger
from relay.prompts.auditor import audit_test_name, bounded_audit_diff
from relay.providers.base import Capabilities, ChatResponse, ToolCall
from relay.providers.fake import FakeProvider
from relay.roles.auditor import run_auditor
from relay.state.events import WarningEvent, read_events
from relay.state.models import Acceptance, Task


def _commit(repo: Path) -> str:
    git_checked(repo, "add", "-A")
    git_checked(
        repo,
        "-c",
        "user.name=Relay",
        "-c",
        "user.email=relay@example.invalid",
        "commit",
        "--quiet",
        "-m",
        "candidate",
    )
    return git_checked(repo, "rev-parse", "HEAD").decode().strip()


def _call(name: str, **arguments: JsonValue) -> ToolCall:
    return ToolCall(id=name, name=name, arguments=arguments)


def _turn(*calls: ToolCall) -> ChatResponse:
    return ChatResponse(tool_calls=calls, stop_reason="tool_calls")


@pytest.fixture
def config() -> RelayConfig:
    role = {"provider": "local", "model": "model", "max_output_tokens": 10}
    return RelayConfig.model_validate(
        {
            "providers": {"local": {"kind": "fake", "api_key_env": "RELAY_TEST_KEY"}},
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"),
                role,
            ),
            "prices": {
                "model": dict.fromkeys(
                    ("input", "cached_input", "cache_write", "output"), 0
                )
            },
            "gates": {"commands": {"lint": [sys.executable, "-c", "pass"]}},
            "tests": {
                "single": [
                    sys.executable,
                    "-c",
                    "import sys; exec(open(sys.argv[1], encoding='utf-8').read())",
                    "{path}",
                ]
            },
            "auditor": {"max_turns": 9},
            "context": {"max_tool_calls_per_turn": 2},
        }
    )


def test_audit_prompt_turns_and_confined_test_writes(
    tmp_path: Path, config: RelayConfig
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_checked(repo, "init", "--quiet", "--initial-branch=main")
    acceptance = repo / "tests" / "acceptance"
    acceptance.mkdir(parents=True)
    (acceptance / "test_original.py").write_text("# approved test\n", encoding="utf-8")
    (acceptance / "test_Existing.py").touch()
    product = repo / "product.py"
    product.write_text("a = 1\n", encoding="utf-8")
    stage = _commit(repo)
    product.write_text("a = 2\n", encoding="utf-8")
    candidate = _commit(repo)
    relay_dir = tmp_path / ".relay"
    relay_dir.mkdir()
    (relay_dir / "SPEC.md").write_text(
        "# S-1 Public behavior\nRequired result.\n# S-2 Unrelated\n", encoding="utf-8"
    )
    (relay_dir / "INVARIANTS.md").write_text("# I-1 Safety\n", encoding="utf-8")
    run_dir = relay_dir / "runs" / "abc123"
    log = run_dir / "logs" / "gates" / "lint.log"
    log.parent.mkdir(parents=True)
    log.write_text("Preseeded gate output\n", encoding="utf-8")
    task = Task(
        id="T-001",
        kind="standard",
        title="Change product",
        description="Update public behavior",
        spec_refs=["S-1", "I-1"],
        target_files=["product.py"],
        acceptance=Acceptance(test_files=["tests/acceptance/test_original.py"]),
        attempt_seq=1,
    )
    approved_path = "tests/acceptance/test_audit.py"
    verdict = _call(
        "submit_verdict",
        verdict="reject",
        findings=[
            {
                "severity": "blocker",
                "refs": ["I-1"],
                "claim": "the result differs",
                "evidence": {"kind": "test", "path": approved_path},
            }
        ],
    )
    provider = FakeProvider(
        [
            ChatResponse(text="I should read the logs."),
            _turn(
                _call("read_log", path="gates/lint.log", start=1, end=1),
                verdict,
                _call("search", pattern="approved"),
            ),
            _turn(
                _call(
                    "write_audit_test",
                    path="tests/acceptance/test_existing.py",
                    content="overwrite",
                ),
                _call("run_test", path=approved_path),
            ),
            _turn(
                _call(
                    "write_audit_test", path="tests/acceptance/CONFTEST.PY", content=""
                ),
            ),
            _turn(
                _call(
                    "write_audit_test",
                    path="tests/acceptance/nested/test_audit.py",
                    content="",
                ),
            ),
            _turn(
                _call(
                    "write_audit_test",
                    path="TESTS/ACCEPTANCE/test_audit.py",
                    content="assert True\n",
                )
            ),
            _turn(_call("run_test", path=approved_path)),
            _turn(
                _call("write_audit_test", path=approved_path, content="assert False\n")
            ),
            _turn(verdict),
        ],
        capabilities=Capabilities(forced_tool_choice=True),
    )

    result = run_auditor(
        config,
        provider,
        task=task,
        tasks=[task],
        cwd=repo,
        relay_dir=relay_dir,
        run_dir=run_dir,
        stage_commit=stage,
        gated_commit=candidate,
        gates=GateRun((GateEntry("lint", "passed", log, 0),)),
    )

    assert result.verdict is not None and result.verdict.verdict == "reject"
    assert result.test_bytes == {approved_path: b"assert False\n"}
    first, second, third, fourth, blocked_nested, wrote, ran, fixed, last = (
        provider.requests
    )
    initial = first.messages[0].text
    assert "S-1 Public behavior" in initial and "I-1 Safety" in initial
    assert "S-2 Unrelated" not in initial
    assert "# approved test" in initial and "+a = 2" in initial
    assert "gates/lint.log" in initial
    assert "## Audit test location" in initial
    assert "directly inside tests/acceptance/" in initial
    assert "tests/acceptance/test_original_audit.py" in initial
    assert second.messages[-1].role == "user"
    assert "call" in second.messages[-1].text.lower()
    assert "Preseeded gate output" in third.messages[-3].text
    assert "must be called alone" in third.messages[-2].text
    assert "turn tool-call or byte limit exceeded" in third.messages[-1].text
    assert "Error:" in fourth.messages[-2].text
    assert "Error:" in fourth.messages[-1].text
    assert "runner configuration" in blocked_nested.messages[-1].text
    assert "directly inside tests/acceptance/" in wrote.messages[-1].text
    assert approved_path in ran.messages[-1].text
    assert "exit code: 0" in fixed.messages[-1].text
    assert "[log:" in fixed.messages[-1].text
    assert last.forced_tool == "submit_verdict"


@pytest.mark.parametrize(
    ("acceptance", "expected"),
    [
        ("test_add.py", "test_add_audit.py"),
        ("widget.test.ts", "widget_audit.test.ts"),
        ("widget.spec.tsx", "widget_audit.spec.tsx"),
        ("add_test.go", "add_audit_test.go"),
        ("WidgetTest.java", "WidgetAuditTest.java"),
        ("WidgetTests.kt", "WidgetAuditTests.kt"),
        ("widget_spec.rb", "widget_audit_spec.rb"),
    ],
)
def test_audit_test_name_keeps_discovery_suffix(acceptance: str, expected: str) -> None:
    assert audit_test_name(acceptance) == expected


def test_bounded_diff_collapses_lockfile_binary_and_large_hunks(tmp_path: Path) -> None:
    git_checked(tmp_path, "init", "--quiet", "--initial-branch=main")
    (tmp_path / "demo.txt").write_text("before\n", encoding="utf-8")
    base = _commit(tmp_path)
    (tmp_path / "uv.lock").write_text("lockfile details\n" * 5000, encoding="utf-8")
    (tmp_path / "binary").write_bytes(b"\0binary secret\n" * 20)
    (tmp_path / "demo.txt").write_text("after\n", encoding="utf-8")
    candidate = _commit(tmp_path)

    summary = bounded_audit_diff(tmp_path, base, candidate, 500)
    assert not summary.truncated
    assert "uv.lock" in summary.text and "binary" in summary.text
    assert (
        "lockfile details" not in summary.text and "binary secret" not in summary.text
    )
    assert "+after" in summary.text

    (tmp_path / "demo.txt").write_text("after\n" * 5000, encoding="utf-8")
    oversized = _commit(tmp_path)
    bounded = bounded_audit_diff(tmp_path, base, oversized, 260)
    assert bounded.truncated
    assert len(bounded.text.encode("utf-8")) <= 260 * 3
    assert "read_file" in bounded.text and "demo.txt" in bounded.text


@pytest.mark.parametrize("name", ["uv.lock", "ordinary.txt"])
def test_audit_compacts_large_diff_before_reserving_its_first_call(
    tmp_path: Path, config: RelayConfig, name: str
) -> None:
    git_checked(tmp_path, "init", "--quiet", "--initial-branch=main")
    (tmp_path / "SPEC.md").write_text("# S-1 Behavior\n", encoding="utf-8")
    (tmp_path / "INVARIANTS.md").write_text("# I-1 Safety\n", encoding="utf-8")
    staged = _commit(tmp_path)
    detail = "repeated details in a large change"
    (tmp_path / name).write_text((detail + "\n") * 5000, encoding="utf-8")
    candidate = _commit(tmp_path)
    task = Task(
        id="T-001",
        kind="standard",
        title="Update file",
        description="Update project data",
        spec_refs=["S-1"],
        target_files=[name],
        acceptance=Acceptance(test_files=[]),
        attempt_seq=1,
    )
    config.context.audit_diff_max_tokens = 1500
    config.caps.audit_usd = 1.2
    config.prices["model"] = PriceConfig(
        input=1000, cached_input=1000, cache_write=1000, output=1000
    )
    provider = FakeProvider(
        [_turn(_call("submit_verdict", verdict="accept", findings=[]))]
    )
    run_dir = tmp_path / ".relay" / "run"

    result = run_auditor(
        config,
        provider,
        task=task,
        tasks=[task],
        cwd=tmp_path,
        relay_dir=tmp_path,
        run_dir=run_dir,
        stage_commit=staged,
        gated_commit=candidate,
        gates=GateRun(()),
    )

    assert result.verdict is not None and result.verdict.verdict == "accept"
    assert result.incomplete is None
    ledger = Ledger(run_dir / "ledger.jsonl", config).snapshot()
    assert 0 < ledger.spend(scope="audit") < Decimal("1.2")
    (request,) = provider.requests
    prompt = request.messages[0].text
    diff = prompt.split("## Gated diff\n", 1)[1].split("\n\n## Gate results", 1)[0]
    assert name in diff and len(diff.encode("utf-8")) <= 4500
    warnings = [
        event.code
        for event in read_events(run_dir / "events.jsonl").records
        if isinstance(event, WarningEvent)
    ]
    if name == "uv.lock":
        assert detail not in diff
        assert warnings == []
    else:
        assert "read_file" in diff
        assert warnings == ["audit_diff_truncated"]


def test_auditor_discards_truncated_tool_calls(
    tmp_path: Path, config: RelayConfig
) -> None:
    git_checked(tmp_path, "init", "--quiet", "--initial-branch=main")
    (tmp_path / "SPEC.md").write_text("# S-1 Behavior\n", encoding="utf-8")
    (tmp_path / "INVARIANTS.md").write_text("# I-1 Safety\n", encoding="utf-8")
    base = _commit(tmp_path)
    task = Task(
        id="T-001",
        kind="standard",
        title="Change product",
        description="Update public behavior",
        spec_refs=["S-1"],
        target_files=["SPEC.md"],
        acceptance=Acceptance(test_files=[]),
        attempt_seq=1,
    )
    verdict = _call("submit_verdict", verdict="accept", findings=[])
    provider = FakeProvider(
        [
            ChatResponse(tool_calls=(verdict,), stop_reason="output_limit"),
            _turn(verdict),
        ]
    )
    run_dir = tmp_path / ".relay" / "run"

    result = run_auditor(
        config,
        provider,
        task=task,
        tasks=[task],
        cwd=tmp_path,
        relay_dir=tmp_path,
        run_dir=run_dir,
        stage_commit=base,
        gated_commit=base,
        gates=GateRun(()),
    )

    assert result.verdict is not None
    messages = provider.requests[1].messages
    assert messages[-2].role == "assistant" and not messages[-2].tool_calls
    assert messages[-1].role == "user" and "cut off" in messages[-1].text
    assert any(
        isinstance(event, WarningEvent) and event.code == "output_truncated"
        for event in read_events(run_dir / "events.jsonl").records
    )
