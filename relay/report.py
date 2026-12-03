"""Render a Markdown report from Relay's existing state without taking a lock."""

from collections import defaultdict
from decimal import Decimal
from html import escape
from pathlib import Path
from re import sub

from relay.audit import AuditFindings
from relay.ledger import LedgerSnapshot, RoleName
from relay.run_state import RunJournal
from relay.state.events import AuditDone, GatesPassed, WarningEvent
from relay.status import read_status


def _text(value: str) -> str:
    line = " ".join(value.split())
    line = "".join(char for char in line if char.isprintable())
    return sub(r"([\\`*\[\]~])", r"\\\1", escape(line, quote=False))


def _advisories(run: RunJournal) -> list[str]:
    attempts = dict.fromkeys(
        (event.task, event.attempt_seq)
        for event in run.journal.records
        if isinstance(event, GatesPassed | AuditDone)
    )
    lines = []
    for task, attempt in attempts:
        path = run.directory / "attempts" / task / str(attempt) / "audit_findings.json"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        findings = AuditFindings.model_validate_json(data)
        for finding in findings.findings:
            if finding.severity != "advisory":
                continue
            claim = _text(finding.claim)
            details = [_text(ref) for ref in finding.refs]
            if finding.evidence.path:
                details.append(_text(finding.evidence.path))
            if finding.disqualification is not None:
                details.append(f"disqualified as `{finding.disqualification}`")
            suffix = f" ({', '.join(details)})" if details else ""
            lines.append(f"- **{_text(task)}**, attempt {attempt}. {claim}{suffix}")
    return lines


def _costs(*ledgers: LedgerSnapshot) -> list[str]:
    totals: dict[RoleName, Decimal] = defaultdict(Decimal)
    for ledger in ledgers:
        for call in ledger.calls:
            totals[call.role] += call.charged_usd
    if not totals:
        return ["No charges recorded."]
    return [
        "| Role | Cost (USD) |",
        "| --- | ---: |",
        *(f"| `{role}` | ${total:.6f} |" for role, total in sorted(totals.items())),
    ]


def report(root: Path) -> str:
    """Summarize tasks, audit advisories, warnings, and recorded role charges."""
    snapshot = read_status(root)
    merged: list[str] = []
    parked: list[str] = []
    if snapshot.tasks is not None:
        for task in snapshot.tasks.tasks:
            label = f"- **{_text(task.id)}**. {_text(task.title)}"
            if task.status == "merged":
                merged.append(label)
            elif task.status == "parked":
                reason = f" (`{task.park_reason}`)" if task.park_reason else ""
                parked.append(f"{label}{reason}")

    warnings = [
        f"- {_text(notice)}" for notice in snapshot.notices + snapshot.leak_notices
    ]
    warnings.extend(
        f"- `{event.code}`. {_text(event.detail)}"
        for event in snapshot.planning_events.records
        if isinstance(event, WarningEvent)
    )
    run = snapshot.run
    advisories: list[str] = []
    if run is not None:
        warnings.extend(
            f"- `{event.code}`. {_text(event.detail)}"
            for event in run.journal.records
            if isinstance(event, WarningEvent)
        )
        advisories = _advisories(run)

    ledgers = [snapshot.planning_ledger]
    if snapshot.ledger is not None:
        ledgers.append(snapshot.ledger)
    lines = ["# Relay report", "", snapshot.state_line]
    if run is not None:
        lines.append(f"Run `{run.current.run_id}`")
    for title, content in (
        ("Merged tasks", merged),
        ("Parked tasks", parked),
        ("Audit advisories", advisories),
        ("Warnings", warnings),
        ("Cost by role", _costs(*ledgers)),
    ):
        lines.extend(("", f"## {title}", "", *(content or ["None."])))
    return "\n".join(lines) + "\n"
