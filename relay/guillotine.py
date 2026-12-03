"""Deterministic stop conditions and failure records for builder attempts."""

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field

from relay.config import GuillotineConfig
from relay.gates import GateEntry, GateRun
from relay.scrub import scrub_output
from relay.state.events import AttemptFailureReason, StandingFinding
from relay.state.models import RepoPath, VersionedState
from relay.tools.paths import normalize_path

KillReason = Literal[
    "tail_tokens",
    "max_turns",
    "same_failure",
    "oscillation",
    "no_edit_spin",
    "attempt_cap",
    "wall_clock",
    "no_tool_call",
]


class FailureRecord(VersionedState):
    reason: AttemptFailureReason
    failing_gate: str | None = None
    scrubbed_output: str = ""
    raw_log_path: str | None = None
    touched_files: list[RepoPath] = Field(default_factory=list)

    @property
    def lesson(self) -> str:
        lesson: str = self.reason
        if self.failing_gate:
            lesson += f" ({self.failing_gate})"
        if self.scrubbed_output:
            excerpt = "\n".join(self.scrubbed_output.splitlines()[:5])
            lesson += f": {excerpt}"
        if self.raw_log_path is not None:
            lesson += f" [log: {self.raw_log_path}]"
        return lesson


def audit_rejection_lesson(findings: list[StandingFinding]) -> str:
    return "\n".join(
        f"Audit: {finding.claim} [{', '.join(finding.refs)}], failing test {finding.path}"
        for finding in findings[:5]
    )


@dataclass(frozen=True, slots=True)
class _Signature:
    gate: str
    test_id: str | None
    error_sha256: str


@dataclass(frozen=True, slots=True)
class _GateFailure:
    signature: _Signature
    scrubbed_output: str
    raw_log_path: str | None


def _gate_name(entry: GateEntry) -> str:
    # A configured gate may have a colon in its name. Acceptance entries also
    # carry the paths passed to their test command.
    if entry.test_paths and entry.name.startswith("acceptance:"):
        return "acceptance"
    return entry.name


def _first_failure(gates: GateRun) -> _GateFailure | None:
    failure = gates.first_failure
    if failure is None:
        return None
    scrubbed = scrub_output(gates.first_failure_output, failure.log_path or Path())
    test_id = next(iter(scrubbed.failing_ids), None)
    if test_id is None and len(failure.test_paths) == 1:
        test_id = failure.test_paths[0]
    error_sha256 = sha256((scrubbed.normalized_first_error or "").encode("utf-8"))
    return _GateFailure(
        _Signature(_gate_name(failure), test_id, error_sha256.hexdigest()),
        scrubbed.output,
        failure.log_path.as_posix() if failure.log_path is not None else None,
    )


def _failure_record(
    reason: AttemptFailureReason,
    failure: _GateFailure | None,
    touched_files: Iterable[str],
) -> FailureRecord:
    paths = {normalize_path(path) for path in touched_files}
    return FailureRecord(
        reason=reason,
        failing_gate=failure.signature.gate if failure is not None else None,
        scrubbed_output=failure.scrubbed_output if failure is not None else "",
        raw_log_path=failure.raw_log_path if failure is not None else None,
        touched_files=sorted(paths, key=lambda path: (path.casefold(), path)),
    )


def build_failure_record(
    reason: AttemptFailureReason,
    *,
    gates: GateRun | None = None,
    touched_files: Iterable[str] = (),
) -> FailureRecord:
    """Format failure evidence without changing the worktree or the run journal."""
    return _failure_record(
        reason, _first_failure(gates) if gates is not None else None, touched_files
    )


class Guillotine:
    def __init__(self, config: GuillotineConfig) -> None:
        self.config = config
        self._turns = 0
        self._first_input: int | None = None
        self._first_local_input = 0
        self._tail = 0
        self._no_edit = 0
        self._no_tool = 0
        self._edited = False
        self._gate_failures: dict[str, tuple[_GateFailure, int]] = {}
        self._history: list[_Signature] = []

    @property
    def turns(self) -> int:
        return self._turns

    def tail_tokens(self, unsubmitted_tokens: int = 0) -> int:
        return self._tail + unsubmitted_tokens

    def record_response(
        self, *, total_input: int | None, local_input: int, usable_tools: bool
    ) -> None:
        self._turns += 1
        self._no_tool = 0 if usable_tools else self._no_tool + 1
        if self._turns == 1:
            self._first_input = total_input
            self._first_local_input = local_input
        if self._first_input is not None and total_input is not None:
            self._tail = total_input - self._first_input
        else:
            self._tail = local_input - self._first_local_input

    def record_tool(
        self, *, edited: bool, gates: GateRun | None, full_suite: bool
    ) -> None:
        self._edited |= edited
        if gates is None:
            return
        if full_suite and gates.passed:
            self._gate_failures.clear()
            self._history.clear()
            return

        passing = {
            _gate_name(entry) for entry in gates.entries if entry.status == "passed"
        }
        passing.difference_update(
            _gate_name(entry) for entry in gates.entries if entry.status != "passed"
        )
        if passing:
            self._history = [
                entry for entry in self._history if entry.gate not in passing
            ]
            for gate in passing:
                self._gate_failures.pop(gate, None)

        if (failure := _first_failure(gates)) is not None:
            signature = failure.signature
            previous, count = self._gate_failures.get(signature.gate, (failure, 0))
            repeats = count + 1 if previous.signature == signature else 1
            self._gate_failures[signature.gate] = (failure, repeats)
            self._history.append(signature)

    def finish_turn(self) -> None:
        """Count a turn only after all of its tool results have been processed."""
        self._no_edit = 0 if self._edited else self._no_edit + 1
        self._edited = False

    def reason(
        self, *, elapsed_seconds: float, unsubmitted_tokens: int = 0
    ) -> KillReason | None:
        limits = self.config
        if self.tail_tokens(unsubmitted_tokens) > limits.tail_tokens:
            return "tail_tokens"
        if self._turns > limits.max_turns:
            return "max_turns"
        if any(
            count >= limits.same_failure_repeats
            for _, count in self._gate_failures.values()
        ):
            return "same_failure"
        cycle_length = limits.oscillation_cycles * 2
        if len(self._history) >= cycle_length:
            recent = self._history[-cycle_length:]
            if (
                recent[0] != recent[1]
                and recent == recent[:2] * limits.oscillation_cycles
            ):
                return "oscillation"
        if self._no_edit >= limits.no_edit_turns:
            return "no_edit_spin"
        if elapsed_seconds > limits.wall_clock_minutes * 60:
            return "wall_clock"
        if self._no_tool >= 2:
            return "no_tool_call"
        return None

    def failure_record(
        self, reason: AttemptFailureReason, *, touched_files: Iterable[str] = ()
    ) -> FailureRecord:
        failure = (
            self._gate_failures[self._history[-1].gate][0] if self._history else None
        )
        return _failure_record(reason, failure, touched_files)
