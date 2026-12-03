import sys
from datetime import UTC, datetime
from pathlib import Path
from stat import S_IREAD, S_IWRITE

import pytest
from pydantic import JsonValue

from relay.config import RelayConfig
from relay.providers.base import ToolCall
from relay.state.decisions import format_decision
from relay.state.events import DecisionNoted, Event
from relay.state.io import atomic_write_bytes
from relay.state.models import Acceptance, Task
from relay.tools.builder import BUILDER_TOOLS, BuilderTools, ToolResult

_NOW = datetime(2026, 12, 2, 0, 5, tzinfo=UTC)


def _config(**context: int) -> RelayConfig:
    role = {"provider": "fake", "model": "fake", "max_output_tokens": 100}
    return RelayConfig.model_validate(
        {
            "gates": {
                "commands": {
                    "lint": [sys.executable, "-c", "print('lint output')"],
                },
            },
            "tests": {
                "single": [
                    sys.executable,
                    "-c",
                    "import sys; print(sys.argv[1]); sys.exit(1)",
                    "{path}",
                ],
                "batch": [sys.executable, "-c", "raise AssertionError()", "{paths}"],
            },
            "context": context,
            "worktree": {"exclude": ["**/.venv/"]},
            "providers": {"fake": {"kind": "fake", "api_key_env": "TEST_KEY"}},
            "roles": {
                name: role
                for name in (
                    "mapper",
                    "architect",
                    "builder",
                    "builder_escalated",
                    "auditor",
                )
            },
            "prices": {
                "fake": dict.fromkeys(
                    ("input", "cached_input", "cache_write", "output"), 0.0
                ),
            },
        }
    )


def _tools(
    root: Path,
    config: RelayConfig | None = None,
    *,
    kind: str = "standard",
    events: list[Event] | None = None,
) -> BuilderTools:
    if events is None:
        events = []
    cwd = root / "worktree"
    cwd.mkdir(exist_ok=True)
    task = Task(
        id="T-1",
        kind="scaffold" if kind == "scaffold" else "standard",
        title="Add greeting",
        description="Add a greeting",
        spec_refs=["S-1"],
        target_files=["src/a.py"],
        acceptance=Acceptance(test_files=["tests/acceptance/test_a.py"]),
        audit_tests=["audit/test_a.py"],
        attempt_seq=1,
    )
    return BuilderTools(
        config or _config(),
        cwd=cwd,
        log_dir=root / "logs",
        task=task,
        emit=events.append,
        now=lambda: _NOW,
        protected=["previous/tests/test_previous.py"],
    )


def _call(tools: BuilderTools, name: str, **args: JsonValue) -> ToolResult:
    return tools.execute(ToolCall(id="call", name=name, arguments=args))


def test_builder_tool_schemas_are_exact() -> None:
    assert [tool.name for tool in BUILDER_TOOLS] == [
        "read_file",
        "search",
        "list_dir",
        "edit_file",
        "write_file",
        "run_gates",
        "read_log",
        "note_decision",
        "finish",
    ]
    assert all(
        tool.input_schema["additionalProperties"] is False for tool in BUILDER_TOOLS
    )


@pytest.mark.parametrize(
    ("before", "old", "new", "after"),
    [
        (
            b"\xef\xbb\xbfline 1\r\nline 2\r\n",
            "line 1\r\nline 2",
            "line 3\rline 4\r\nline 5",
            b"\xef\xbb\xbfline 3\r\nline 4\r\nline 5\r\n",
        ),
        (b"a\rb\r", "a\rb", "c\r\nd", b"c\nd\n"),
        (b"a\r\nb\n", "a\nb", "x\ny", b"x\r\ny\r\n"),
        (b"a\nb\r\n", "a\nb", "x\ny", b"x\ny\n"),
    ],
)
def test_edit_normalizes_matches_and_preserves_bom_and_selected_endings(
    tmp_path: Path, before: bytes, old: str, new: str, after: bytes
) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "worktree" / "file.txt"
    path.write_bytes(before)
    result = _call(tools, "edit_file", path="file.txt", old=old, new=new)
    assert result.edited
    assert path.read_bytes() == after
    assert tools.touched_files == ("file.txt",)


def test_write_normalizes_content_and_creates_valid_parents(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "worktree" / "src" / "nested" / "file.txt"
    assert _call(
        tools, "write_file", path="./src/nested/file.txt", content="a\r\nb\rc"
    ).edited
    assert path.read_bytes() == b"a\nb\nc"
    path.write_bytes(b"\xef\xbb\xbfa\r\nb\r\n")
    assert _call(
        tools, "write_file", path="src/nested/file.txt", content="c\r\nd\r"
    ).edited
    assert path.read_bytes() == b"\xef\xbb\xbfc\r\nd\r\n"
    path.write_bytes(b"a\rb\r")
    assert _call(
        tools, "write_file", path="src/nested/file.txt", content="c\r\nd\r"
    ).edited
    assert path.read_bytes() == b"c\nd\n"
    assert tools.touched_files == ("src/nested/file.txt",)


def test_write_keeps_leading_content_marker_in_bom_bearing_file(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "worktree" / "file.txt"
    path.write_bytes(b"\xef\xbb\xbfabc\r\n")
    assert _call(tools, "write_file", path="file.txt", content="\ufeffXYZ\n").edited
    assert path.read_bytes() == b"\xef\xbb\xbf\xef\xbb\xbfXYZ\r\n"


@pytest.mark.parametrize("raw", [b"text\x00is binary", b"\xff"])
def test_text_tools_refuse_binary_and_non_utf8(tmp_path: Path, raw: bytes) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "worktree" / "file.txt"
    path.write_bytes(raw)
    assert _call(tools, "read_file", path="file.txt").text.startswith("Error:")
    assert _call(
        tools, "edit_file", path="file.txt", old="text", new="x"
    ).text.startswith("Error:")
    assert _call(tools, "write_file", path="file.txt", content="x").text.startswith(
        "Error:"
    )
    assert path.read_bytes() == raw
    assert not tools.touched_files


@pytest.mark.parametrize("old", ["", "absent", "same"])
def test_edit_requires_a_single_nonempty_match(tmp_path: Path, old: str) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "worktree" / "file.txt"
    path.write_bytes(b"same same")
    assert _call(tools, "edit_file", path="file.txt", old=old, new="x").text.startswith(
        "Error:"
    )
    assert path.read_bytes() == b"same same"


def test_edit_rejects_overlapping_matches(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "worktree" / "file.txt"
    path.write_bytes(b"aaa")
    result = _call(tools, "edit_file", path="file.txt", old="aa", new="x")
    assert result.text.startswith("Error:")
    assert path.read_bytes() == b"aaa"


@pytest.mark.parametrize(
    "path",
    [
        ".RELAY/attempt.txt",
        ".GIT/config",
        "TESTS/ACCEPTANCE/case.py",
        "nested/CONFTEST.PY",
        "previous/tests/TEST_PREVIOUS.PY",
        ".venv/out.txt",
        "new/NUL.txt",
        "new/file.txt:ads",
        "../outside.txt",
    ],
)
def test_builder_writes_enforce_path_policy(tmp_path: Path, path: str) -> None:
    tools = _tools(tmp_path)
    assert _call(tools, "write_file", path=path, content="no").text.startswith("Error:")
    assert list((tmp_path / "worktree").iterdir()) == []


def test_scaffold_can_write_runner_config(tmp_path: Path) -> None:
    tools = _tools(tmp_path, kind="scaffold")
    assert _call(tools, "write_file", path="CONFTEST.PY", content="# config").edited


def test_path_guards_apply_to_resolved_aliases_and_directory_entries(
    tmp_path: Path,
) -> None:
    tools = _tools(tmp_path)
    root = tmp_path / "worktree"
    targets = {
        "hidden": root / ".RELAY",
        "protected": root / "TESTS" / "ACCEPTANCE",
        "outside": tmp_path / "external",
    }
    for target in targets.values():
        target.mkdir(parents=True)
        (target / "file.txt").write_text("needle", encoding="utf-8")
    visible = root / "visible"
    visible.mkdir()
    try:
        for name, target in targets.items():
            (visible / name).symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if sys.platform == "win32" and exc.winerror == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevation")
        raise
    for name in targets:
        result = _call(
            tools, "write_file", path=f"visible/{name}/sub/file.txt", content="no"
        )
        assert result.text.startswith("Error:")
    assert _call(tools, "read_file", path="visible/hidden/file.txt").text.startswith(
        "Error:"
    )
    assert _call(tools, "read_file", path="visible/outside/file.txt").text.startswith(
        "Error:"
    )
    listing = _call(tools, "list_dir", path="visible").text
    assert "hidden" not in listing and "outside" not in listing


def test_read_search_list_caps_and_excluded_paths(tmp_path: Path) -> None:
    tools = _tools(
        tmp_path,
        _config(
            tool_output_max_bytes=70,
            read_max_lines=2,
            line_max_chars=30,
            search_max_results=1,
            list_max_entries=2,
        ),
    )
    root = tmp_path / "worktree"
    for path, content in [
        ("src/a.txt", "needle " + "🙂" * 120 + "\nsecond\nthird\n"),
        ("src/b.txt", "needle\n"),
        ("src/c.txt", "c"),
        ("src/.RELAY/secret.txt", "needle"),
        ("src/.venv/excluded.txt", "needle"),
    ]:
        file = root / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(content, encoding="utf-8")
    read = _call(tools, "read_file", path="src/a.txt").text
    assert len(read.encode()) <= 70
    assert "3 total lines" in read and "truncated" in read and "third" not in read
    assert "needle" in _call(tools, "read_file", path="src/.venv/excluded.txt").text
    search = _call(tools, "search", pattern="needle", glob="SRC/**/*.TXT").text
    assert len(search.encode()) <= 70
    assert "src/a.txt" in search and "src/b.txt" not in search
    assert (
        "needle"
        not in _call(tools, "search", pattern="needle", glob="**/excluded.txt").text
    )
    assert _call(tools, "search", pattern="needle", glob="bad**glob").text.startswith(
        "Error:"
    )
    listing = _call(tools, "list_dir", path="src").text
    assert len(listing.encode()) <= 70
    assert "4 total entries" in listing and "truncated" in listing
    assert ".venv" in listing and ".RELAY" not in listing and "c.txt" not in listing


def test_search_does_not_match_a_virtual_line_after_the_last_newline(
    tmp_path: Path,
) -> None:
    tools = _tools(tmp_path)
    (tmp_path / "worktree" / "file.txt").write_bytes(b"line\n")
    assert _call(tools, "search", pattern="^$").text == "No matches."


def test_walk_skips_file_names_that_cannot_be_encoded_as_utf8(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows does not use POSIX filename bytes")
    tools = _tools(tmp_path)
    directory = tmp_path / "worktree" / "dir"
    directory.mkdir()
    (directory / "visible.txt").write_bytes(b"needle")
    try:
        (directory / "invalid\udcff.txt").write_bytes(b"needle")
    except OSError:
        pytest.skip("Filesystem rejects non-UTF-8 names")
    assert "visible.txt" in _call(tools, "list_dir", path="dir").text
    assert "dir/visible.txt:1: needle" in _call(tools, "search", pattern="needle").text


def test_write_preserves_existing_executable_mode(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows has no POSIX executable mode")
    tools = _tools(tmp_path)
    script = tmp_path / "worktree" / "tool"
    script.write_bytes(b"old")
    script.chmod(0o755)
    assert _call(tools, "write_file", path="tool", content="new").edited
    assert script.stat().st_mode & 0o777 == 0o755


def test_atomic_write_cleans_temp_if_windows_destination_is_read_only(
    tmp_path: Path,
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows prevents replacing a read-only file")
    path = tmp_path / "read-only"
    path.write_bytes(b"old")
    path.chmod(S_IREAD)
    try:
        with pytest.raises(PermissionError):
            atomic_write_bytes(path, b"new", mode=S_IREAD)
        assert path.read_bytes() == b"old"
        assert list(tmp_path.iterdir()) == [path]
    finally:
        path.chmod(S_IREAD | S_IWRITE)


def test_gate_selection_and_session_log_allowlist(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    root = tmp_path / "worktree"
    for path in ("tests/acceptance/test_a.py", "audit/test_a.py"):
        file = root / path
        file.parent.mkdir(parents=True)
        file.touch()
    assert _call(tools, "run_gates", names=["unknown"]).text.startswith("Error:")
    partial = _call(tools, "run_gates", names=["lint"])
    assert partial.gates is not None
    assert partial.gates.passed and not partial.full_suite
    gate_log = partial.gates.entries[0].log_path
    assert gate_log is not None
    handle = gate_log.relative_to(tmp_path / "logs").as_posix()
    assert handle in partial.text
    assert "lint output" in _call(tools, "read_log", path=handle, start=1, end=1).text
    assert _call(
        _tools(tmp_path), "read_log", path=handle, start=1, end=1
    ).text.startswith("Error:")
    assert _call(
        tools, "read_log", path=f"../{handle}", start=1, end=1
    ).text.startswith("Error:")
    full = _call(tools, "run_gates")
    assert full.gates is not None
    assert full.full_suite
    assert [entry.name for entry in full.gates.entries] == [
        "lint",
        "acceptance:tests/acceptance/test_a.py",
        "acceptance:audit/test_a.py",
    ]
    assert not full.gates.passed


def test_capped_gate_replies_do_not_authorize_unreturned_logs(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    call = ToolCall(id="one", name="run_gates", arguments={"names": ["lint"]})
    result = tools.execute(call, max_output_bytes=12)
    assert result.gates is not None
    gate_log = result.gates.entries[0].log_path
    assert gate_log is not None
    handle = gate_log.relative_to(tmp_path / "logs").as_posix()
    assert handle not in result.text
    assert _call(tools, "read_log", path=handle, start=1, end=1).text.startswith(
        "Error:"
    )


def test_decisions_are_sanitized_and_canonical_in_utc(tmp_path: Path) -> None:
    events: list[Event] = []
    tools = _tools(tmp_path, events=events)
    for invalid in ["src\nforged.py", "src\u2028fake.py", "NUL.txt", "../outside"]:
        result = _call(tools, "note_decision", text="decision", files=[invalid])
        assert result.text.startswith("Error:")
    assert events == []
    result = _call(
        tools,
        "note_decision",
        text="\tUse\n  the fast path. ",
        files=[".\\src\\a.py", "src/b.py"],
    )
    assert not result.text.startswith("Error:")
    event = events[0]
    assert isinstance(event, DecisionNoted)
    assert (
        format_decision(event)
        == "- [2026-12-02][T-1] Use the fast path. (src/a.py, src/b.py)"
    )
    assert _call(tools, "finish", summary="done").finish == "done"


def test_invalid_tool_args_are_errors_without_side_effects(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    replies = [
        _call(tools, "write_file", path="new/file.txt", content="\ud800"),
        _call(tools, "write_file", path="new/file.txt", content="value", extra=True),
        _call(tools, "read_file", path="new/file.txt", start="2"),
        _call(tools, "read_file", path="new/file.txt", start=2, end=1),
        _call(tools, "search", pattern="("),
        _call(tools, "finish", summary=5),
        _call(tools, "not_a_tool", path="new/file.txt"),
    ]
    assert all(reply.text.startswith("Error:") for reply in replies)
    assert list((tmp_path / "worktree").iterdir()) == []
