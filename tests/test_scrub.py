from pathlib import Path

import pytest

from relay.scrub import scrub_log, scrub_output

_FIXTURES = Path(__file__).parent / "fixtures" / "scrub"


@pytest.mark.parametrize(
    ("fixture", "failing_ids", "first_error"),
    [
        (
            "pytest",
            ("test_arithmetic.py::test_alpha", "test_arithmetic.py::test_beta"),
            "assert (2 + 2) == 5",
        ),
        (
            "mypy",
            ("typed.py:assignment", "typed.py:arg-type"),
            'Incompatible types in assignment (expression has type "str", variable has type "int") [assignment]',
        ),
        (
            "tsc",
            ("typed.ts:TS2322", "typed.ts:TS2304"),
            "TS2322: Type 'string' is not assignable to type 'number'.",
        ),
        (
            "jest",
            (
                "math.test.js::arithmetic › adds values",
                "math.test.js::arithmetic › doubles values",
            ),
            "expect(received).toBe(expected) // Object.is equality Expected: 5 Received: 4",
        ),
        (
            "gradle",
            ("ArithmeticTest::doublesValues", "ArithmeticTest::addsValues"),
            "java.lang.AssertionError",
        ),
    ],
)
def test_runner_log_extracts_distinct_ids_and_first_error(
    fixture: str, failing_ids: tuple[str, ...], first_error: str
) -> None:
    path = _FIXTURES / f"{fixture}.txt"
    original = path.read_bytes()

    result = scrub_log(path)

    assert result.log_path == path
    assert result.failing_ids == failing_ids
    assert result.normalized_first_error == first_error
    assert result == scrub_log(path)
    assert len(result.output.splitlines()) <= 40
    assert path.read_bytes() == original


def test_generic_windows_strip_ansi_and_repeated_frames(tmp_path: Path) -> None:
    path = tmp_path / "raw.txt"
    output = (
        "unrelated preamble\r\n"
        "unrelated banner\r\n"
        "context\r\n"
        "context\r\n"
        "\x1b[31mRuntimeError: bad input\x1b[0m\r\n"
        "    at run (script.js:3:8)\r\n"
        "    at main (script.js:8:12)\r\n"
        "    at run (script.js:3:8)\r\n"
        "\x1b]8;;https://example.com\x1b\\FAILED: second problem\x1b]8;;\x07\r\n"
        "context\r\n"
        "end\r\n"
        "unrelated footer\r\n"
    )

    result = scrub_output(output, path)

    assert result.log_path == path
    assert result.failing_ids == ()
    assert result.normalized_first_error == "RuntimeError: bad input"
    assert "unrelated preamble" not in result.output
    assert "unrelated footer" not in result.output
    assert result.output.splitlines().count("context") == 2
    assert result.output.count("at run (script.js:3:8)") == 1
    assert "at main (script.js:8:12)" in result.output
    assert "FAILED: second problem" in result.output
    assert "\x1b" not in result.output
    assert "example.com" not in result.output


def test_output_bound_preserves_head_tail_and_all_failure_ids(tmp_path: Path) -> None:
    diagnostics = [f"file_{i}.ts(1,2): error TS1000: issue {i}" for i in range(81)]
    result = scrub_output("\n".join(diagnostics), tmp_path / "raw.txt")

    lines = result.output.splitlines()
    assert len(lines) == 40
    assert lines[0] == diagnostics[0]
    assert lines[-1] == diagnostics[-1]
    assert lines[20] == "... 42 lines omitted ..."
    assert diagnostics[40] not in lines
    assert result.failing_ids == tuple(f"file_{i}.ts:TS1000" for i in range(81))
    assert result.normalized_first_error == "TS1000: issue 0"


def test_path_and_line_changes_do_not_change_first_error(tmp_path: Path) -> None:
    path = tmp_path / "raw.txt"
    before = scrub_output(
        'Error: invalid value 7 in "C:\\work tree\\src\\config.toml" at line 25', path
    )
    after = scrub_output(
        'Error: invalid value 7 in "/tmp/other/src/config.toml" at line 3', path
    )
    different = scrub_output(
        'Error: invalid value 9 in "/tmp/other/src/config.toml" at line 3', path
    )

    assert before.normalized_first_error == after.normalized_first_error
    assert before.normalized_first_error == 'Error: invalid value 7 in "<path>"'
    assert different.normalized_first_error != before.normalized_first_error


def test_pytest_preserves_parameters_and_deduplicates_verbose_summary(
    tmp_path: Path,
) -> None:
    output = (
        "tests/test_values.py::test_value[x - y] FAILED [ 50%]\n"
        "tests/test_values.py::test_value[y - x] FAILED [100%]\n"
        "=================== FAILURES ===================\n"
        "E   AssertionError: expected value\n"
        "=================== short test summary info ===================\n"
        "FAILED tests/test_values.py::test_value[x - y] - AssertionError: expected value\n"
        "FAILED tests/test_values.py::test_value[y - x] - AssertionError: expected other\n"
    )

    result = scrub_output(output, tmp_path / "raw.txt")

    assert result.failing_ids == (
        "tests/test_values.py::test_value[x - y]",
        "tests/test_values.py::test_value[y - x]",
    )
    assert result.normalized_first_error == "AssertionError: expected value"


def test_pytest_first_failure_uses_its_own_detail(tmp_path: Path) -> None:
    result = scrub_output(
        "test_edge.py::test_assertion FAILED [ 50%]\n"
        "test_edge.py::test_fixture ERROR [100%]\n"
        "=================== ERRORS ===================\n"
        "E   RuntimeError: fixture unavailable\n"
        "=================== FAILURES ===================\n"
        "E   AssertionError: expected complete value\n"
        "=================== short test summary info ===================\n"
        "FAILED test_edge.py::test_assertion - AssertionError: expected ...\n"
        "ERROR test_edge.py::test_fixture - RuntimeError: fixture unavailable\n",
        tmp_path / "raw.txt",
    )

    assert result.failing_ids == (
        "test_edge.py::test_assertion",
        "test_edge.py::test_fixture",
    )
    assert result.normalized_first_error == "AssertionError: expected complete value"


def test_generic_timestamp_is_not_a_test_identifier(tmp_path: Path) -> None:
    result = scrub_output(
        "2026-12-01 20:12:02: error: process exited with status 1",
        tmp_path / "raw.txt",
    )

    assert result.failing_ids == ()


def test_repeated_python_frame_omits_its_source_line(tmp_path: Path) -> None:
    output = (
        "Traceback (most recent call last):\n"
        '  File "broken.py", line 1, in outer\n'
        "    inner()\n"
        '  File "broken.py", line 2, in inner\n'
        "    callback()\n"
        '  File "broken.py", line 1, in outer\n'
        "    inner()\n"
        "ValueError: invalid callback\n"
    )

    result = scrub_output(output, tmp_path / "raw.txt")

    assert result.output.splitlines() == [
        '  File "broken.py", line 2, in inner',
        "    callback()",
        "ValueError: invalid callback",
    ]


def test_pretty_tsc_and_mypy_columns_preserve_codes(tmp_path: Path) -> None:
    result = scrub_output(
        "\x1b[96msrc/app.ts\x1b[0m:1:5 - error TS2322: Wrong type.\n"
        "1 let count: number = 'zero';\n"
        "      ~~~~~\n"
        "C:\\workspace\\pkg\\check.py:3:4: error: Wrong assignment [assignment]\n"
        "C:\\workspace\\pkg\\check.py:9:4: error: Wrong assignment [assignment]\n",
        tmp_path / "raw.txt",
    )

    assert result.failing_ids == (
        "src/app.ts:TS2322",
        "C:/workspace/pkg/check.py:assignment",
    )
    assert result.normalized_first_error == "TS2322: Wrong type."


def test_log_without_failures_uses_bounded_plain_output(tmp_path: Path) -> None:
    path = tmp_path / "raw.txt"
    path.write_bytes(b"running \xff\n\n\n" + b"OK\n")

    result = scrub_log(path)

    assert result.output == "running \ufffd\n\nOK"
    assert result.failing_ids == ()
    assert result.normalized_first_error is None
