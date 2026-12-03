"""Reduce a command log to deterministic diagnostics and bounded context."""

import re
from dataclasses import dataclass, replace
from pathlib import Path

_MAX_LINES = 40
_CONTEXT_LINES = 2
_ANSI = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]"
)
_STACK_FRAME = re.compile(
    r"""^\s+(?:at (?:.+\(.*\)|\S+:\d+(?::\d+)?)|File ["'].*["'], line \d+(?:, in .+)?)$"""
)

_PYTEST_SECTION = re.compile(r"^=+\s+(.+?)\s+=+$")
_PYTEST_DETAIL = re.compile(r"^E\s+(.+)$")
_PYTEST_NODE = r"(?P<node>.+?::[^\s\[]+(?:\[.*?\])?)"
_PYTEST_SUMMARY = re.compile(
    rf"^(?P<status>FAILED|ERROR)\s+{_PYTEST_NODE}(?: - (?P<reason>.+))?$"
)
_PYTEST_VERBOSE = re.compile(
    rf"^{_PYTEST_NODE}\s+(?P<status>FAILED|ERROR)(?:\s+\[\s*\d+%\])?$"
)
_PYTEST_REPORTS = {"FAILURES": "FAILED", "ERRORS": "ERROR"}
_MYPY = re.compile(
    r"^(?P<path>.+?\.[A-Za-z]\w*):\d+(?::\d+)?: error: (?P<message>.+?)"
    r"(?:\s+\[(?P<code>[\w-]+)\])?$"
)
_TSC = re.compile(
    r"^(?P<path>.+?)(?:\(\d+,\d+\):|:\d+:\d+\s+-)"
    r"\s+error (?P<code>TS\d+): (?P<message>.+)$"
)
_JEST_SUITE = re.compile(r"^FAIL\s+(?P<path>.+?)(?:\s+\([^)]*\))?$")
_JEST_TEST = re.compile(r"^\s+●\s+(.+)$")
_GRADLE_TEST = re.compile(r"^(?P<class>[\w.$]+) > (?P<test>.+) FAILED$")
_GENERIC_ERROR = re.compile(r"\b(?:[\w]+(?:Error|Exception)|(?i:error|failed))\b")

_PATH = re.compile(
    r"""(?P<quote>['"])(?:(?:[A-Za-z]:)?[\\/]|\.\.?[\\/]|[^'"\s]+[\\/])[^'"]+(?P=quote)"""
    r"|(?<![\w./\\])(?:file:/+|(?:[A-Za-z]:)?[\\/]+|[\w.@-]+[\\/])"
    r"[\w.@~-][\w.@/\\~-]*(?::\d+){0,2}"
    r"|(?<![\w./\\])[\w.-]+\.[A-Za-z]\w*(?:(?::\d+){1,2}|\(\d+(?:,\d+)?\))"
)
_AT_SOURCE = re.compile(r"\s+at\s+[\w./\\:-]+\.[A-Za-z]\w*(?::\d+){1,2}(?=$|\s)")
_LINE_LOCATION = re.compile(r"(?:,\s*|\s+(?:at\s+)?)line \d+(?:,? column \d+)?\b")


@dataclass(frozen=True, slots=True)
class ScrubbedLog:
    """An excerpt and failure metadata from a raw command log."""

    log_path: Path
    output: str
    failing_ids: tuple[str, ...]
    normalized_first_error: str | None


@dataclass(frozen=True, slots=True)
class _Diagnostic:
    line: int
    detail_end: int
    identifier: str | None = None
    message: str | None = None


def scrub_log(path: Path) -> ScrubbedLog:
    """Read a UTF-8 command log, allowing lossy decoding only in the excerpt."""
    return scrub_output(path.read_text(encoding="utf-8-sig", errors="replace"), path)


def scrub_output(output: str, log_path: Path) -> ScrubbedLog:
    """Scrub captured text and retain the unchanged path to its raw log."""
    lines = _clean(output)
    diagnostics = _known_diagnostics(lines)
    if not diagnostics:
        diagnostics = [
            _Diagnostic(index, index, message=line.strip())
            for index, line in enumerate(lines)
            if _GENERIC_ERROR.search(line)
        ]

    identifiers = tuple(
        dict.fromkeys(d.identifier for d in diagnostics if d.identifier is not None)
    )
    first_error = next((d.message for d in diagnostics if d.message), None)
    excerpt = _excerpt(lines, diagnostics)
    return ScrubbedLog(
        log_path, excerpt, identifiers, _normalize(first_error) if first_error else None
    )


def _clean(output: str) -> list[str]:
    lines: list[str] = []
    frames: set[str] = set()
    skipped_frame_indent: int | None = None
    for raw_line in _ANSI.sub("", output).splitlines():
        line = raw_line.rstrip()
        frame = line.lstrip()
        indent = len(line) - len(frame)
        if skipped_frame_indent is not None:
            if indent > skipped_frame_indent:
                continue
            skipped_frame_indent = None
        if lines and lines[-1] == line:
            continue
        if _STACK_FRAME.fullmatch(line):
            if frame in frames:
                if frame.startswith("File "):
                    skipped_frame_indent = indent
                continue
            frames.add(frame)
        lines.append(line)
    return lines


def _file_identifier(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _known_diagnostics(lines: list[str]) -> list[_Diagnostic]:
    diagnostics: list[_Diagnostic] = []
    pytest_section = ""
    pytest_details: dict[str, tuple[int, str]] = {}
    pytest_nodes: dict[str, int] = {}
    jest_suite: str | None = None

    for index, line in enumerate(lines):
        if section := _PYTEST_SECTION.fullmatch(line):
            pytest_section = section[1]
        if pytest_section in _PYTEST_REPORTS and (detail := _PYTEST_DETAIL.match(line)):
            status = _PYTEST_REPORTS[pytest_section]
            pytest_details.setdefault(status, (len(diagnostics), detail[1]))
            diagnostics.append(_Diagnostic(index, index))
        elif report := _PYTEST_SUMMARY.match(line) or _PYTEST_VERBOSE.match(line):
            pytest_nodes.setdefault(report["status"], len(diagnostics))
            diagnostics.append(
                _Diagnostic(
                    index, index, report["node"], report.groupdict().get("reason")
                )
            )
        elif mypy := _MYPY.match(line):
            path = mypy["path"]
            code = mypy["code"]
            message = mypy["message"]
            identifier = _file_identifier(path)
            if code:
                identifier += f":{code}"
                message += f" [{code}]"
            diagnostics.append(_Diagnostic(index, index, identifier, message))
        elif tsc := _TSC.match(line):
            path = tsc["path"]
            code = tsc["code"]
            message = tsc["message"]
            diagnostics.append(
                _Diagnostic(
                    index,
                    index,
                    f"{_file_identifier(path)}:{code}",
                    f"{code}: {message}",
                )
            )
        elif gradle := _GRADLE_TEST.match(line):
            end, message = _indented_detail(lines, index)
            diagnostics.append(
                _Diagnostic(index, end, f"{gradle['class']}::{gradle['test']}", message)
            )
        elif suite := _JEST_SUITE.match(line):
            jest_suite = _file_identifier(suite["path"])
        elif line.startswith("Test Suites:"):
            jest_suite = None
        elif jest_suite and (test := _JEST_TEST.match(line)):
            end, message = _indented_detail(lines, index, assertion_values=True)
            test_id = (
                None
                if test[1] == "Test suite failed to run"
                else f"{jest_suite}::{test[1]}"
            )
            diagnostics.append(_Diagnostic(index, end, test_id, message))

    # Pytest prints error details before failures even if a test failed first.
    for status, (position, message) in pytest_details.items():
        target = pytest_nodes.get(status, position)
        diagnostics[target] = replace(diagnostics[target], message=message)

    return diagnostics


def _indented_detail(
    lines: list[str], index: int, *, assertion_values: bool = False
) -> tuple[int, str | None]:
    """Read the first detail and Jest assertion values before any stack frames."""
    first = index + 1
    end = index
    message: list[str] = []
    for offset in range(first, min(first + 16, len(lines))):
        line = lines[offset]
        if not line:
            continue
        if not line[0].isspace() or _JEST_TEST.match(line) or _STACK_FRAME.match(line):
            break
        if not message or (
            assertion_values and line.lstrip().startswith(("Expected", "Received"))
        ):
            message.append(line.strip())
            end = offset
        if not assertion_values:
            break
    return end, " ".join(message) or None


def _normalize(error: str) -> str | None:
    error = _AT_SOURCE.sub("", error)
    error = _LINE_LOCATION.sub("", error)
    error = _PATH.sub(
        lambda match: (
            f"{match['quote']}<path>{match['quote']}" if match["quote"] else "<path>"
        ),
        error,
    )
    return " ".join(error.split()) or None


def _excerpt(lines: list[str], diagnostics: list[_Diagnostic]) -> str:
    if diagnostics:
        selected: set[int] = set()
        for diagnostic in diagnostics:
            selected.update(
                range(
                    max(0, diagnostic.line - _CONTEXT_LINES),
                    min(len(lines), diagnostic.detail_end + _CONTEXT_LINES + 1),
                )
            )
        lines = [lines[index] for index in sorted(selected)]

    if len(lines) > _MAX_LINES:
        head = _MAX_LINES // 2
        tail = _MAX_LINES - head - 1
        omitted = len(lines) - head - tail
        lines = [*lines[:head], f"... {omitted} lines omitted ...", *lines[-tail:]]
    return "\n".join(lines).strip("\n")
