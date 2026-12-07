"""Assemble audit context without builder conversation or generated summaries."""

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

import tomli_w

from relay.config import RelayConfig
from relay.gates import GateRun
from relay.git_ops import git_checked
from relay.plan import extract_clause_ids
from relay.state.models import Task, TaskPlan
from relay.tools.paths import PathPolicy
from relay.tools.text import utf8_prefix

AUDITOR_INSTRUCTIONS = """Review the gated changes against the cited requirements.
Only test public interfaces named in SPEC.md or target_files. Follow the repository's
test naming conventions. Probe missing exports within test functions so the failure
is an assertion, not a collection error. Use write_audit_test to create a standalone
test and run_test to check it. Each blocker will be reproduced with only its evidence
file in a fresh checkout. Cite a defined specification clause for each blocker.
If a shared manifest such as pyproject.toml, package.json, or build.gradle weakens
test, lint, or typecheck settings, cite POLICY-RUNNER-CONFIG and write a standalone
test asserting those settings were not weakened. Call submit_verdict by itself."""

_TRUNCATION = "[Audit diff truncated. Use read_file to inspect omitted changes.]\n"
_LOCKFILES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "poetry.lock",
    "cargo.lock",
    "composer.lock",
    "gemfile.lock",
}


@dataclass(frozen=True, slots=True)
class AuditDiff:
    text: str
    truncated: bool = False


def bounded_audit_diff(
    cwd: Path,
    stage_commit: str,
    gated_commit: str,
    max_tokens: int,
    *,
    api_key_envs: Iterable[str] = (),
) -> AuditDiff:
    """Summarize binaries and lockfiles and keep the result within the byte estimate."""
    keys = tuple(api_key_envs)

    def diff(*options: str, paths: tuple[str, ...] = ()) -> bytes:
        return git_checked(
            cwd,
            "--literal-pathspecs",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-renames",
            "--ignore-submodules=none",
            "--submodule=short",
            *options,
            "--end-of-options",
            stage_commit,
            gated_commit,
            "--",
            *paths,
            api_key_envs=keys,
        )

    def stat(path: str) -> str:
        return diff("--stat=120,80", paths=(path,)).decode("utf-8", errors="replace")

    parts: list[tuple[str, str, bool]] = []
    for row in diff("--numstat", "-z").split(b"\0"):
        if not row:
            continue
        added, removed, raw_path = row.split(b"\t", 2)
        path = os.fsdecode(raw_path)
        basename = PurePosixPath(path).name.casefold()
        collapsed = b"-" in (added, removed) or (
            basename in _LOCKFILES or basename.endswith(".lock")
        )
        text = (
            stat(path)
            if collapsed
            else diff("--patch", paths=(path,)).decode("utf-8", errors="replace")
        )
        parts.append((path, text, collapsed))

    limit = max_tokens * 3
    texts = [text for _, text, _ in parts]
    sizes = [len(text.encode("utf-8")) for text in texts]
    total = sum(sizes)
    if total <= limit:
        return AuditDiff("".join(texts))

    room = max(0, limit - len(_TRUNCATION.encode("utf-8")))
    for index in sorted(range(len(parts)), key=sizes.__getitem__, reverse=True):
        if total <= room:
            break
        path, text, collapsed = parts[index]
        if collapsed:
            continue
        summary = stat(path)
        excerpt = utf8_prefix(text, min(450, room // 3)).rstrip()
        compact = f"{summary}{excerpt}\n" if excerpt else summary
        if len(compact.encode("utf-8")) >= sizes[index]:
            compact = summary
        if (size := len(compact.encode("utf-8"))) < sizes[index]:
            texts[index] = compact
            total -= sizes[index] - size
    return AuditDiff(utf8_prefix(_TRUNCATION + "".join(texts), limit), truncated=True)


def _cited_clauses(document: str, refs: set[str]) -> str:
    selected = False
    lines: list[str] = []
    for line in document.splitlines():
        clauses = extract_clause_ids(line)
        if clauses:
            selected = bool(clauses & refs)
        if selected:
            lines.append(line)
    return "\n".join(lines)


_DISCOVERY_SUFFIXES = ("_test", "_spec", "TestCase", "Tests", "Test", "Spec")


def audit_test_name(name: str) -> str:
    """Derive an audit filename that keeps the runner's discovery pattern.

    test_add.py -> test_add_audit.py, widget.test.ts -> widget_audit.test.ts,
    add_test.go -> add_audit_test.go, WidgetTest.java -> WidgetAuditTest.java.
    """
    base, dot, rest = name.partition(".")
    for suffix in _DISCOVERY_SUFFIXES:
        if base.endswith(suffix) and len(base) > len(suffix):
            marker = "_audit" if suffix.startswith("_") else "Audit"
            base = f"{base.removesuffix(suffix)}{marker}{suffix}"
            break
    else:
        base = f"{base}_audit"
    return f"{base}{dot}{rest}"


def audit_test_location(task: Task) -> str:
    """Name where write_audit_test accepts files, so the auditor does not guess."""
    tests = sorted(PurePosixPath(path) for path in task.acceptance.test_files)
    if not tests:
        return "This task has no acceptance tests, so write_audit_test is unavailable."
    parents = sorted({test.parent.as_posix() for test in tests})
    first = tests[0]
    example = first.with_name(audit_test_name(first.name))
    return (
        "write_audit_test only accepts a new file directly inside "
        + ", ".join(f"{parent}/" for parent in parents)
        + ". Name it like the acceptance tests there, never __init__.py, and never "
        f"reuse an existing acceptance or audit test name. Example: {example.as_posix()}"
    )


def render_audit_prompt(
    config: RelayConfig,
    *,
    cwd: Path,
    relay_dir: Path,
    task: Task,
    gates: GateRun,
    log_handles: Mapping[Path, str],
    diff: AuditDiff,
) -> str:
    """Render the gated task, cited clauses, commands, diff, results, and tests."""
    sections = [
        (
            "Task",
            task.model_dump_json(
                include={*TaskPlan.model_fields, "audit_tests"}, indent=2
            ),
        )
    ]
    for document in ("SPEC.md", "INVARIANTS.md"):
        body = (relay_dir / document).read_text(encoding="utf-8-sig")
        sections.append((document, _cited_clauses(body, set(task.spec_refs))))
    tables = {"tests": config.tests, "policy": config.policy}
    sections.append(
        (
            "relay.toml",
            tomli_w.dumps(
                {
                    name: table.model_dump(mode="json", exclude_none=True)
                    for name, table in tables.items()
                }
            ),
        )
    )
    sections.append(("Audit test location", audit_test_location(task)))
    sections.append(("Gated diff", diff.text))
    sections.append(
        (
            "Gate results",
            json.dumps(
                [
                    {
                        **asdict(entry),
                        "log_path": log_handles[entry.log_path]
                        if entry.log_path is not None
                        else None,
                    }
                    for entry in gates.entries
                ],
                indent=2,
                ensure_ascii=False,
            ),
        )
    )
    policy = PathPolicy(cwd)
    for path in (*task.acceptance.test_files, *task.audit_tests):
        test = policy.inspect(path)
        if test.hidden or not test.path.is_file():
            raise ValueError(f"Invalid gated test path: {path!r}")
        sections.append(
            (
                f"Test {path}",
                test.path.read_bytes().decode("utf-8-sig", errors="replace"),
            )
        )
    return "\n\n".join(f"## {label}\n{body}" for label, body in sections)
