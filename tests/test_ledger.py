import json
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from relay.config import CapsConfig, PriceConfig, RelayConfig, RoleConfig, RolesConfig
from relay.ledger import CallSession, CapExceeded, Ledger, RoleName, estimate_tokens
from relay.proc import run_command
from relay.providers.base import (
    Capabilities,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    DefinitivelyUnbilledError,
    ToolDefinition,
    Usage,
)
from relay.providers.fake import FakeProvider
from relay.state.events import WarningEvent, read_events
from relay.state.io import JournalCorruptionError, read_jsonl


@pytest.fixture
def config() -> RelayConfig:
    role = RoleConfig(provider="local", model="model", max_output_tokens=10)
    return RelayConfig.model_validate(
        {
            "gates": {"commands": {"lint": ["ruff", "check", "."]}},
            "tests": {"single": ["pytest", "{path}"]},
            "providers": {"local": {"kind": "fake", "api_key_env": "RELAY_TEST_KEY"}},
            "roles": RolesConfig(
                mapper=role,
                architect=role,
                builder=role,
                builder_escalated=role,
                auditor=role,
            ),
            "prices": {
                "model": {
                    "input": 1000,
                    "cached_input": 0,
                    "cache_write": 0,
                    "output": 0,
                }
            },
            "caps": CapsConfig(plan_usd=5, run_usd=5, task_usd=5),
        }
    )


@pytest.fixture
def request_for() -> ChatRequest:
    return ChatRequest(
        model="model",
        max_output_tokens=10,
        messages=(ChatMessage(role="user", text="test"),),
    )


def _reply(input_tokens: int = 10) -> ChatResponse:
    return ChatResponse(text="ok", usage=Usage(input=input_tokens, output=0))


def _session(
    role: RoleName = "builder", *, task: str = "T-001", attempt: int = 1
) -> CallSession:
    if role in {"mapper", "architect"}:
        return CallSession(role=role)
    return CallSession(role=role, task=task, attempt=attempt)


@pytest.mark.parametrize(
    ("cap", "role"),
    [
        ("plan_usd", "mapper"),
        ("run_usd", "builder"),
        ("task_usd", "builder"),
        ("attempt_usd", "builder"),
        ("escalated_attempt_usd", "builder_escalated"),
        ("audit_usd", "auditor"),
    ],
)
def test_each_cap_allows_exact_limit_and_blocks_next_dispatch(
    config: RelayConfig,
    request_for: ChatRequest,
    tmp_path: Path,
    cap: str,
    role: RoleName,
) -> None:
    config.caps = CapsConfig.model_validate({**config.caps.model_dump(), cap: 0.03})
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([_reply()] * 4)
    session = _session(role)
    for _ in range(3):
        ledger.complete(
            provider,
            request_for,
            session,
            local_input_estimate=10,
            delta_local_estimate=0,
        )

    with pytest.raises(CapExceeded) as caught:
        ledger.complete(
            provider,
            request_for,
            session,
            local_input_estimate=10,
            delta_local_estimate=0,
        )

    assert caught.value.cap == cap
    assert len(provider.requests) == 3
    assert ledger.snapshot().spend() == Decimal("0.03")
    assert len(read_jsonl(ledger.path).records) == 6


def test_planning_cap_spans_mapper_and_architect_but_excludes_run(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(plan_usd=0.02)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([_reply()] * 3)
    roles: tuple[RoleName, ...] = ("mapper", "builder", "architect")
    for role in roles:
        ledger.complete(provider, request_for, _session(role), local_input_estimate=10)

    with pytest.raises(CapExceeded, match="plan_usd"):
        ledger.complete(
            provider, request_for, _session("architect"), local_input_estimate=1
        )
    assert ledger.snapshot().spend(scope="plan") == Decimal("0.02")


def test_oversized_turn_in_admitted_attempt_reports_attempt_cap(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(task_usd=0.03, attempt_usd=0.02, audit_usd=0.01)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([_reply()])

    with pytest.raises(CapExceeded, match="caps.attempt_usd"):
        ledger.complete(provider, request_for, _session(), local_input_estimate=40)
    assert not provider.requests


def test_rounded_pending_cost_cannot_reopen_budget_after_reload(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(run_usd=0.003836361134419899)
    config.prices["model"] = PriceConfig(
        input=0.23131511211455527, cached_input=0, cache_write=0, output=0
    )
    path = tmp_path / "ledger.jsonl"
    session = _session()
    provider = FakeProvider([ChatResponse(text="ok"), _reply()])
    Ledger(path, config).complete(
        provider, request_for, session, local_input_estimate=9975
    )

    with pytest.raises(CapExceeded, match="run_usd"):
        Ledger(path, config).complete(
            provider, request_for, session, local_input_estimate=6610
        )
    assert len(provider.requests) == 1


def test_task_and_run_spend_follow_scope_and_added_budgets(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(task_usd=0.01, run_usd=0.02)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([_reply()] * 3)
    ledger.complete(provider, request_for, _session(), local_input_estimate=10)
    ledger.complete(
        provider, request_for, _session(task="T-002"), local_input_estimate=10
    )
    next_attempt = _session(attempt=2)

    with pytest.raises(CapExceeded, match="run_usd"):
        ledger.complete(provider, request_for, next_attempt, local_input_estimate=10)
    with pytest.raises(CapExceeded, match="task_usd"):
        ledger.complete(
            provider,
            request_for,
            next_attempt,
            local_input_estimate=10,
            run_added_usd=0.01,
        )

    ledger.complete(
        provider,
        request_for,
        next_attempt,
        local_input_estimate=10,
        run_added_usd=0.01,
        task_added_usd=0.01,
    )
    assert ledger.snapshot().spend(task="T-001") == Decimal("0.02")
    assert ledger.snapshot().spend() == Decimal("0.03")


def test_audits_on_same_attempt_have_separate_caps_and_only_retry_checks_task(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(task_usd=0.019, audit_usd=0.01)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([_reply()] * 3)
    builder = _session()
    first = _session("auditor")
    retry = _session("auditor")
    assert first.session_id != retry.session_id
    ledger.complete(provider, request_for, builder, local_input_estimate=10)
    ledger.complete(provider, request_for, first, local_input_estimate=10)

    with pytest.raises(CapExceeded, match="task_usd"):
        ledger.complete(provider, request_for, retry, local_input_estimate=10)

    ledger.complete(
        provider, request_for, retry, local_input_estimate=10, task_added_usd=0.011
    )
    assert ledger.snapshot().spend(session_id=first.session_id) == Decimal("0.01")
    assert ledger.snapshot().spend(session_id=retry.session_id) == Decimal("0.01")
    assert ledger.snapshot().spend(scope="audit") == Decimal("0.02")


def test_explicit_audit_retry_checks_task_when_no_first_audit_reached_dispatch(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(task_usd=0.009, audit_usd=0.011)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    retry = CallSession(role="auditor", task="T-001", attempt=1, audit_retry=True)
    provider = FakeProvider([_reply()])

    with pytest.raises(CapExceeded, match="task_usd"):
        ledger.complete(provider, request_for, retry, local_input_estimate=10)
    assert not provider.requests


def test_warm_prefix_delta_breakpoint_and_disjoint_actual_pricing(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.prices["local/model"] = PriceConfig(
        input=1000, cached_input=250, cache_write=2500, output=2000
    )
    request = request_for.model_copy(
        update={
            "messages": (
                ChatMessage(role="user", text="cached", cache_breakpoint=True),
            )
        }
    )
    usage = Usage.from_prompt_tokens(
        prompt_tokens=20, cached_input=12, cache_write=3, output=2
    )
    provider = FakeProvider(
        [ChatResponse(text="ok", usage=usage), _reply(0)],
        capabilities=Capabilities(caching=True),
    )
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    session = _session()

    ledger.complete(provider, request, session, local_input_estimate=24)
    ledger.complete(
        provider, request, session, local_input_estimate=28, delta_local_estimate=4
    )

    pending, settled, warm, _ = read_jsonl(ledger.path).records
    assert pending["reserved_usd"] == 0.08  # 24 * 2500 + 10 * 2000
    assert [settled[k] for k in ("input", "cached_input", "cache_write", "output")] == [
        5,
        12,
        3,
        2,
    ]
    assert settled["cost_usd"] == 0.0195
    assert warm["reserved_usd"] == 0.05  # 20 * 1000 + 4 * 2500 + 10 * 2000


def test_cache_pricing_respects_overrides_and_the_higher_cached_read_rate(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.prices["model"] = PriceConfig(
        input=1000, cached_input=1500, cache_write=2500, output=0
    )
    config.roles.builder_escalated = config.roles.builder.model_copy(
        update={"caching": False}
    )
    request = request_for.model_copy(
        update={
            "messages": (
                ChatMessage(role="user", text="cached", cache_breakpoint=True),
            )
        }
    )
    provider = FakeProvider([_reply()] * 3, capabilities=Capabilities(caching=True))
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    standard = _session()
    ledger.complete(provider, request_for, standard, local_input_estimate=10)
    ledger.complete(
        provider, request, standard, local_input_estimate=11, delta_local_estimate=1
    )
    ledger.complete(
        provider, request, _session("builder_escalated"), local_input_estimate=10
    )

    pending = [
        entry
        for entry in read_jsonl(ledger.path).records
        if entry["status"] == "pending"
    ]
    assert [entry["reserved_usd"] for entry in pending] == [0.01, 0.0175, 0.01]
    assert provider.requests[1].has_cache_breakpoint
    assert not provider.requests[2].has_cache_breakpoint


@pytest.mark.parametrize("supported", [False, True])
def test_dispatch_applies_role_capabilities_to_optional_request_features(
    config: RelayConfig, tmp_path: Path, supported: bool
) -> None:
    config.roles.builder = config.roles.builder.model_copy(
        update={"strict_tools": True}
    )
    config.providers["local"].cache_ttl = "extended"
    request = ChatRequest(
        model="model",
        max_output_tokens=10,
        system="Instructions",
        system_cache_breakpoint=True,
        messages=(ChatMessage(role="user", text="test", cache_breakpoint=True),),
        tools=(ToolDefinition(name="finish", description="Finish", input_schema={}),),
        forced_tool="finish",
        prefill="{",
    )
    provider = FakeProvider(
        [_reply()],
        capabilities=Capabilities(
            caching=True,
            extended_cache_ttl=supported,
            forced_tool_choice=supported,
            prefill=supported,
        ),
    )
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    ledger.complete(provider, request, _session(), local_input_estimate=10)

    (sent,) = provider.requests
    assert sent.has_cache_breakpoint
    assert sent.cache_ttl == ("extended" if supported else "default")
    assert sent.forced_tool == ("finish" if supported else None)
    assert sent.prefill == ("{" if supported else None)
    assert sent.strict_tools is True


def test_missing_usage_keeps_reservation_and_next_call_uses_full_input(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    missing_usage = ChatResponse(text="usable answer")
    provider = FakeProvider([_reply(), missing_usage, _reply(0)])
    session = _session()
    ledger.complete(provider, request_for, session, local_input_estimate=10)
    assert (
        ledger.complete(
            provider,
            request_for,
            session,
            local_input_estimate=17,
            delta_local_estimate=5,
        )
        == missing_usage
    )
    assert Ledger(ledger.path, config).snapshot().spend() == Decimal("0.025")

    Ledger(ledger.path, config).complete(
        provider, request_for, session, local_input_estimate=20, delta_local_estimate=3
    )
    pending = [
        entry
        for entry in read_jsonl(ledger.path).records
        if entry["status"] == "pending"
    ]
    assert [entry["reserved_usd"] for entry in pending] == [0.01, 0.015, 0.02]


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout("stream timed out"), ConnectionError("mid-stream drop")]
)
def test_unknown_billing_error_never_retries_and_blocks_next_call_after_reload(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path, error: Exception
) -> None:
    config.caps = CapsConfig(run_usd=0.015)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([error, _reply()])

    with pytest.raises(type(error)):
        ledger.complete(provider, request_for, _session(), local_input_estimate=10)

    reloaded = Ledger(ledger.path, config)
    assert reloaded.snapshot().spend() == Decimal("0.01")
    with pytest.raises(CapExceeded, match="run_usd"):
        reloaded.complete(
            provider, request_for, _session(attempt=2), local_input_estimate=10
        )
    assert len(provider.requests) == 1
    assert len(read_jsonl(ledger.path).records) == 1


def test_unbilled_error_releases_reservation_without_retry(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(run_usd=0.01)
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([DefinitivelyUnbilledError("error before send"), _reply()])
    session = _session()
    with pytest.raises(DefinitivelyUnbilledError):
        ledger.complete(provider, request_for, session, local_input_estimate=10)

    assert len(provider.requests) == 1
    pending, settled = read_jsonl(ledger.path).records
    assert pending["call_id"] == settled["call_id"]
    assert settled["status"] == "settled" and settled["cost_usd"] == 0
    assert ledger.snapshot().spend() == 0
    ledger.complete(
        provider, request_for, session, local_input_estimate=10, delta_local_estimate=0
    )
    assert ledger.snapshot().spend() == Decimal("0.01")


def test_process_exit_during_dispatch_preserves_reservation_and_run_cap(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    config.caps = CapsConfig(run_usd=0.015)
    source = """\
import os
import sys
from pathlib import Path
from relay.config import RelayConfig
from relay.ledger import CallSession, Ledger
from relay.providers.base import Capabilities, ChatRequest, ChatResponse
from relay.state.io import read_jsonl

class Crash:
    def capabilities(self):
        return Capabilities()

    def complete(self, request: ChatRequest) -> ChatResponse:
        records = read_jsonl(path).records
        os._exit(17 if records[0]['status'] == 'pending' else 18)

path = Path(sys.argv[1])
config = RelayConfig.model_validate_json(sys.argv[2])
request = ChatRequest.model_validate_json(sys.argv[3])
Ledger(path, config).complete(Crash(), request, CallSession(role='builder', task='T-001', attempt=1), local_input_estimate=10)
"""
    path = tmp_path / "ledger.jsonl"
    result = run_command(
        [
            sys.executable,
            "-c",
            source,
            str(path),
            config.model_dump_json(),
            request_for.model_dump_json(),
        ],
        cwd=Path(__file__).resolve().parents[1],
        timeout_seconds=30,
    )
    assert result.returncode == 17, result.stdout
    ledger = Ledger(path, config)
    assert ledger.snapshot().spend() == Decimal("0.01")
    provider = FakeProvider([_reply()])
    with pytest.raises(CapExceeded, match="run_usd"):
        ledger.complete(
            provider, request_for, _session(attempt=2), local_input_estimate=10
        )
    assert not provider.requests


def test_torn_settlement_stays_charged_until_repair_and_append(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path
) -> None:
    path = tmp_path / "ledger.jsonl"
    events = tmp_path / "events.jsonl"
    ledger = Ledger(path, config, events_path=events)
    provider = FakeProvider([ChatResponse(text="ok"), _reply()])
    ledger.complete(provider, request_for, _session(), local_input_estimate=12)
    with path.open("ab") as file:
        file.write(b'{"status":"settled"')
    original = path.read_bytes()

    snapshot = ledger.snapshot()
    assert snapshot.trailing_truncation is not None
    assert snapshot.spend() == Decimal("0.012")
    assert path.read_bytes() == original
    assert not events.exists()

    ledger.complete(provider, request_for, _session(attempt=2), local_input_estimate=10)
    assert ledger.snapshot().spend() == Decimal("0.022")
    assert ledger.snapshot().trailing_truncation is None
    (warning,) = read_events(events).records
    assert (
        isinstance(warning, WarningEvent)
        and warning.code == "jsonl_trailing_truncation"
    )


@pytest.mark.parametrize("mutation", ["orphan", "mismatched", "duplicate"])
def test_invalid_call_transitions_cannot_reduce_charges(
    config: RelayConfig, request_for: ChatRequest, tmp_path: Path, mutation: str
) -> None:
    ledger = Ledger(tmp_path / "ledger.jsonl", config)
    provider = FakeProvider([_reply()])
    ledger.complete(provider, request_for, _session(), local_input_estimate=10)
    pending, settled = read_jsonl(ledger.path).records
    if mutation == "orphan":
        records = [settled]
    elif mutation == "mismatched":
        records = [pending, {**settled, "session_id": "different"}]
    else:
        records = [pending, settled, settled]
    ledger.path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in records), encoding="utf-8"
    )
    with pytest.raises(JournalCorruptionError):
        ledger.snapshot()


def test_local_estimate_rounds_up_utf8_bytes() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcé🙂") == 3
    assert estimate_tokens("🙂") == 2
