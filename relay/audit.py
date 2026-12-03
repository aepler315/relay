"""Verify proposed audit findings independently of the auditor's worktree."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from relay.config import RelayConfig
from relay.gates import run_acceptance
from relay.git_ops import CleanupWarning, SetupError, Worktree
from relay.plan import extract_clause_ids
from relay.roles.auditor import AuditorResult
from relay.state.events import (
    AuditOutcome,
    FindingDisqualificationReason,
    StandingFinding,
)
from relay.state.models import Task, VersionedState
from relay.tools.auditor import AuditFinding, audit_test_path
from relay.tools.paths import PathPolicy, is_test_argument_path, normalize_path


class RecordedFinding(AuditFinding):
    disqualification: FindingDisqualificationReason | None = None
    log_path: str | None = None


class AuditFindings(VersionedState):
    verdict: Literal["accept", "reject"] | None
    outcome: AuditOutcome
    findings: list[RecordedFinding]


@dataclass(frozen=True, slots=True)
class VerifiedAudit:
    record: AuditFindings
    standing: list[StandingFinding]
    test_bytes: dict[str, bytes]


def _verify_test(
    config: RelayConfig,
    source: Worktree,
    run_id: str,
    commit_sha: str,
    task: Task,
    tasks: Iterable[Task],
    path: str,
    data: bytes,
    index: int,
    log_dir: Path,
    on_warning: Callable[[CleanupWarning], None],
) -> tuple[FindingDisqualificationReason | None, str | None]:
    name = f"{source.path.name}-verify-{index}"
    verification = Worktree.create(
        source.repo,
        source.config,
        run_id,
        name,
        commit_sha,
        api_key_envs=source.api_key_envs,
        log_path=log_dir / f"{name}-bootstrap.log",
    )
    try:
        verification.sync(log_dir / f"{name}-sync.log")
        policy = PathPolicy(
            verification.path,
            protected_paths=config.policy.protected_paths,
            runner_config_paths=config.policy.runner_config_paths,
            exclude=config.worktree.exclude,
        )
        try:
            inspected = audit_test_path(policy, task, tasks, path)
        except (OSError, ValueError):
            return "invalid_test_path", None
        try:
            if any(
                child.name.casefold() == inspected.path.name.casefold()
                for child in inspected.path.parent.iterdir()
            ):
                return "invalid_test_path", None
        except FileNotFoundError:
            # The accepted parent directory may need to be recreated after sync.
            pass
        inspected.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with inspected.path.open("xb") as test_file:
                test_file.write(data)
        except FileExistsError:
            return "invalid_test_path", None
        result = run_acceptance(
            config, cwd=verification.path, log_dir=log_dir, test_paths=(path,)
        )
        entry = result.entries[0]
        log = entry.log_path.as_posix() if entry.log_path else None
        if entry.error == "timeout":
            return "test_timeout", log
        if entry.error in {"invalid_test_path", "missing_test"}:
            return "invalid_test_path", log
        if entry.returncode is None:
            reason: Literal["command_not_found", "setup_failed"] = (
                "command_not_found"
                if entry.error == "command_not_found"
                else "setup_failed"
            )
            raise SetupError(
                "sync", reason, tuple(config.tests.single), result.first_failure_output
            )
        if entry.returncode == 0:
            return "test_passed", log
        if entry.returncode in config.tests.disqualify_exit_codes:
            return "disqualify_exit_code", log
        patterns = tuple(map(re.compile, config.tests.disqualify_patterns))
        if patterns and entry.log_path is not None:
            with entry.log_path.open(encoding="utf-8", errors="replace") as raw_log:
                if any(
                    pattern.search(line.rstrip("\r\n"))
                    for line in raw_log
                    for pattern in patterns
                ):
                    return "disqualify_pattern", log
        return None, log
    finally:
        for warning in verification.teardown():
            on_warning(warning)


def _evidence_key(path: str) -> str | None:
    try:
        normalized = normalize_path(path)
    except ValueError:
        return None
    return normalized.casefold() if is_test_argument_path(normalized) else None


def verify_audit(
    config: RelayConfig,
    source: Worktree,
    run_id: str,
    commit_sha: str,
    task: Task,
    tasks: list[Task],
    submitted: AuditorResult,
    log_dir: Path,
    on_warning: Callable[[CleanupWarning], None],
) -> VerifiedAudit:
    """Use only captured test bytes and the gated commit to determine the outcome."""
    if submitted.verdict is None:
        raise ValueError("A submitted verdict is required for verification")
    relay_dir = source.repo / ".relay"
    refs = {"POLICY-RUNNER-CONFIG"}
    for document in ("SPEC.md", "INVARIANTS.md"):
        refs.update(
            extract_clause_ids((relay_dir / document).read_text(encoding="utf-8-sig"))
        )
    captured_paths = {path.casefold(): path for path in submitted.test_bytes}
    recorded: list[RecordedFinding] = []
    standing: list[StandingFinding] = []
    tests: dict[str, bytes] = {}
    for index, finding in enumerate(submitted.verdict.findings, start=1):
        claim = " ".join(finding.claim.split())[:300]
        qualification: FindingDisqualificationReason | None = None
        log: str | None = None
        if finding.severity == "blocker":
            requested = _evidence_key(finding.evidence.path)
            canonical = None if requested is None else captured_paths.get(requested)
            if requested is None or requested in submitted.invalid_test_paths:
                qualification = "invalid_test_path"
            elif canonical is None:
                qualification = "no_test"
            elif not finding.refs or not refs.issuperset(finding.refs):
                qualification = "unresolved_ref"
            else:
                data = submitted.test_bytes[canonical]
                qualification, log = _verify_test(
                    config,
                    source,
                    run_id,
                    commit_sha,
                    task,
                    tasks,
                    canonical,
                    data,
                    index,
                    log_dir,
                    on_warning,
                )
                if qualification is None:
                    standing.append(
                        StandingFinding(refs=finding.refs, claim=claim, path=canonical)
                    )
                    tests.setdefault(canonical, data)
        recorded.append(
            RecordedFinding(
                severity="advisory" if qualification else finding.severity,
                refs=finding.refs,
                claim=claim,
                evidence=finding.evidence,
                disqualification=qualification,
                log_path=log,
            )
        )
    record = AuditFindings(
        verdict=submitted.verdict.verdict,
        outcome="reject" if standing else "accept",
        findings=recorded,
    )
    return VerifiedAudit(record, standing, tests)
