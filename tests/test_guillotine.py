from pathlib import Path

from relay.config import GuillotineConfig
from relay.gates import GateEntry, GateRun
from relay.guillotine import Guillotine, build_failure_record


def _fail(name: str, output: str, *test_paths: str) -> GateRun:
    return GateRun(
        (
            GateEntry(
                name, "failed", Path("logs/first.log"), 1, "nonzero_exit", test_paths
            ),
        ),
        output,
    )


def _record_gate(guard: Guillotine, run: GateRun, *, full_suite: bool = False) -> None:
    guard.record_tool(edited=False, gates=run, full_suite=full_suite)


def test_tail_uses_provider_usage_then_adds_unsubmitted_tokens() -> None:
    guard = Guillotine(GuillotineConfig(tail_tokens=12))
    guard.record_response(total_input=100, local_input=200, usable_tools=True)
    guard.finish_turn()
    guard.record_response(total_input=107, local_input=250, usable_tools=True)

    assert guard.reason(elapsed_seconds=0, unsubmitted_tokens=5) is None
    assert guard.reason(elapsed_seconds=0, unsubmitted_tokens=6) == "tail_tokens"


def test_tail_falls_back_to_local_estimates_when_a_usage_is_missing() -> None:
    guard = Guillotine(GuillotineConfig(tail_tokens=12))
    guard.record_response(total_input=None, local_input=200, usable_tools=True)
    guard.finish_turn()
    guard.record_response(total_input=500, local_input=212, usable_tools=True)

    assert guard.reason(elapsed_seconds=0) is None
    assert guard.reason(elapsed_seconds=0, unsubmitted_tokens=1) == "tail_tokens"


def test_turn_limit_counts_the_response_that_exceeds_it() -> None:
    guard = Guillotine(GuillotineConfig(max_turns=1))
    guard.record_response(total_input=None, local_input=10, usable_tools=True)
    guard.finish_turn()
    assert guard.reason(elapsed_seconds=0) is None

    guard.record_response(total_input=None, local_input=10, usable_tools=True)
    assert guard.reason(elapsed_seconds=0) == "max_turns"


def test_wall_clock_kills_after_the_exact_threshold() -> None:
    guard = Guillotine(GuillotineConfig(wall_clock_minutes=1))
    assert guard.reason(elapsed_seconds=60) is None
    assert guard.reason(elapsed_seconds=60.001) == "wall_clock"


def test_no_tool_call_streak_resets_on_a_usable_response() -> None:
    guard = Guillotine(GuillotineConfig())
    for usable in (False, True, False):
        guard.record_response(total_input=None, local_input=10, usable_tools=usable)
        guard.finish_turn()
        assert guard.reason(elapsed_seconds=0) is None

    guard.record_response(total_input=None, local_input=10, usable_tools=False)
    assert guard.reason(elapsed_seconds=0) == "no_tool_call"


def test_no_edit_spin_waits_for_the_complete_turn_and_resets_on_a_write() -> None:
    guard = Guillotine(GuillotineConfig(no_edit_turns=2))
    for edited in (False, True, False, False):
        guard.record_response(total_input=None, local_input=10, usable_tools=True)
        guard.record_tool(edited=False, gates=None, full_suite=False)
        assert guard.reason(elapsed_seconds=0) is None
        if edited:
            guard.record_tool(edited=True, gates=None, full_suite=False)
        guard.finish_turn()

    assert guard.reason(elapsed_seconds=0) == "no_edit_spin"


def test_partial_pass_clears_only_its_own_failure_history() -> None:
    guard = Guillotine(GuillotineConfig(same_failure_repeats=2))
    _record_gate(guard, _fail("lint", "Error: bad format"))
    _record_gate(guard, _fail("test", 'Error: bad value in "C:/first/pkg/a.py:7"'))
    _record_gate(guard, GateRun((GateEntry("lint", "passed"),)))
    _record_gate(guard, _fail("lint", "Error: bad format"))
    assert guard.reason(elapsed_seconds=0) is None

    _record_gate(guard, _fail("test", 'Error: bad value in "D:/other/pkg/a.py:2"'))
    assert guard.reason(elapsed_seconds=0) == "same_failure"


def test_acceptance_signatures_use_the_first_failing_test_identifier() -> None:
    guard = Guillotine(GuillotineConfig(same_failure_repeats=2))
    path = "tests/acceptance/test_a.py"
    first = _fail(f"acceptance:{path}", f"FAILED {path}::test_first - wrong", path)
    second = _fail(f"acceptance:{path}", f"FAILED {path}::test_second - wrong", path)
    _record_gate(guard, first)
    _record_gate(guard, second)
    assert guard.reason(elapsed_seconds=0) is None

    _record_gate(guard, second)
    assert guard.reason(elapsed_seconds=0) == "same_failure"
    assert guard.failure_record("same_failure").failing_gate == "acceptance"


def test_mixed_acceptance_results_preserve_the_acceptance_failure_streak() -> None:
    guard = Guillotine(GuillotineConfig(same_failure_repeats=2))
    failing = GateEntry(
        "acceptance:tests/fail.py",
        "failed",
        Path("fail.log"),
        test_paths=("tests/fail.py",),
    )
    passing = GateEntry(
        "acceptance:tests/pass.py", "passed", test_paths=("tests/pass.py",)
    )
    run = GateRun((passing, failing), "Error: wrong value")
    _record_gate(guard, run)
    _record_gate(guard, run)

    assert guard.reason(elapsed_seconds=0) == "same_failure"


def test_full_suite_pass_clears_failure_streaks_and_oscillation() -> None:
    guard = Guillotine(GuillotineConfig(same_failure_repeats=2, oscillation_cycles=2))
    setup = _fail("setup", "Error: missing dependency")
    test = _fail("test", "Error: wrong value")
    _record_gate(guard, setup)
    _record_gate(guard, test)
    _record_gate(guard, GateRun((GateEntry("test", "passed"),)), full_suite=True)

    _record_gate(guard, setup)
    _record_gate(guard, test)
    assert guard.reason(elapsed_seconds=0) is None


def test_oscillation_requires_distinct_alternating_failures() -> None:
    guard = Guillotine(GuillotineConfig(same_failure_repeats=5, oscillation_cycles=2))
    left = _fail("test", "Error: wrong value")
    right = _fail("test", "Error: empty response")
    for run in (left, left, left, right, left):
        _record_gate(guard, run)
        assert guard.reason(elapsed_seconds=0) is None

    _record_gate(guard, right)
    assert guard.reason(elapsed_seconds=0) == "oscillation"


def test_failure_record_bounds_scrubbed_output_and_builds_a_stable_lesson() -> None:
    record = build_failure_record(
        "same_failure",
        gates=_fail("test", "\n".join(f"line {idx}" for idx in range(60))),
        touched_files=("src/z.py", "./src/a.py", "src/a.py"),
    )

    assert record.schema_version == 1
    assert record.failing_gate == "test"
    assert record.raw_log_path == "logs/first.log"
    assert record.touched_files == ["src/a.py", "src/z.py"]
    assert len(record.scrubbed_output.splitlines()) == 40
    assert record.scrubbed_output.splitlines()[-1] == "line 59"
    assert record.lesson == (
        "same_failure (test): line 0\nline 1\nline 2\nline 3\nline 4 [log: logs/first.log]"
    )


def test_failure_without_gate_context_still_has_a_lesson() -> None:
    record = build_failure_record("attempt_cap")

    assert record.model_dump(mode="json") == {
        "schema_version": 1,
        "reason": "attempt_cap",
        "failing_gate": None,
        "scrubbed_output": "",
        "raw_log_path": None,
        "touched_files": [],
    }
    assert record.lesson == "attempt_cap"
