import pytest
from test_machine import Checkout, _accept_audit, _builder
from test_machine import checkout as checkout
from test_machine_regressions import _live_run, _write_live_config_and_plan

from relay import lifecycle
from relay.config import RelayConfig
from relay.ledger import Ledger, RoleName
from relay.machine import ProviderFactory
from relay.providers.base import ChatRequest, ChatResponse, Usage
from relay.providers.fake import FakeProvider
from relay.state.events import AuditDone, RunResumed, read_events
from relay.state.replay import replay_events


class _SimulatedCrash(BaseException):
    pass


class _CrashAfterFirstAudit(FakeProvider):
    def complete(self, req: ChatRequest) -> ChatResponse:
        if self.requests:
            raise _SimulatedCrash
        return super().complete(req)


def _provider(auditor: FakeProvider) -> ProviderFactory:
    builder = _builder()

    def factory(config: RelayConfig, role: RoleName) -> FakeProvider:
        return auditor if role == "auditor" else builder

    return factory


def test_missing_verdict_streak_survives_mid_attempt_crash_and_resets_at_provider_stop(
    checkout: Checkout,
) -> None:
    checkout.config.auditor.max_turns = 1
    checkout.config.auditor.max_consecutive_incomplete = 2
    _write_live_config_and_plan(checkout)
    lifecycle.approve(checkout.root)
    no_verdict = ChatResponse(text="Review in progress", usage=Usage(input=5, output=1))
    original_tip = checkout.tip

    with pytest.raises(_SimulatedCrash):
        lifecycle.run(
            checkout.root,
            provider_factory=_provider(_CrashAfterFirstAudit([no_verdict])),
        )

    live = _live_run(checkout)
    records = read_events(live.events_path).records
    assert [event.outcome for event in records if isinstance(event, AuditDone)] == [
        "incomplete"
    ]
    audit_calls = [
        call
        for call in Ledger(live.run_dir / "ledger.jsonl", checkout.config)
        .snapshot()
        .calls
        if call.role == "auditor"
    ]
    assert [call.status for call in audit_calls] == ["settled", "pending"]
    assert len({call.session_id for call in audit_calls}) == 2
    assert live.tip == original_tip

    auditor = FakeProvider([no_verdict])
    stopped = lifecycle.resume(checkout.root, provider_factory=_provider(auditor))

    assert (stopped.state, stopped.reason) == ("STOPPED_INFRA", "audit_provider_broken")
    assert len(auditor.requests) == 1
    records = read_events(live.events_path).records
    assert [
        event.reset_audit_streak for event in records if isinstance(event, RunResumed)
    ] == [False]
    assert replay_events(checkout.plan, records).audit_incomplete_streak == 2
    assert live.tip == original_tip

    auditor = FakeProvider([no_verdict, _accept_audit()])
    done = lifecycle.resume(checkout.root, provider_factory=_provider(auditor))

    assert done.state == "DONE"
    assert len(auditor.requests) == 2
    records = read_events(live.events_path).records
    assert [
        event.reset_audit_streak for event in records if isinstance(event, RunResumed)
    ] == [False, True]
    state = replay_events(checkout.plan, records)
    assert state.audit_incomplete_streak == 0
    task = state.tasks.tasks[0]
    assert (task.status, task.attempt_seq, task.cycle_standard) == ("merged", 3, 0)
