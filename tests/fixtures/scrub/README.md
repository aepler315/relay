# Runner log fixtures

Each fixture was captured from a failing command on Windows. The tests consume
the captured text and require only the Relay development dependencies. The
Gradle report URL uses `<worktree>` in place of the capture directory.

| Fixture | Runner | Capture command |
| --- | --- | --- |
| `pytest.txt` | pytest 9.2.0 | `python -m pytest -q --color=no --tb=short test_arithmetic.py` |
| `mypy.txt` | mypy 2.4.1 | `python -m mypy --show-error-codes --no-error-summary typed.py` |
| `tsc.txt` | TypeScript 5.9.3 | `node node_modules/typescript/bin/tsc --pretty false --noEmit --skipLibCheck typed.ts` |
| `jest.txt` | Jest 30.2.0 | `node --no-warnings node_modules/jest/bin/jest.js --runInBand --no-colors math.test.js` |
| `gradle.txt` | Gradle 9.6.0 and JUnit 4.13.2 | `gradle --offline --console=plain --no-daemon test` |

The pytest file asserted `2 + 2 == 5` in `test_alpha` and
`"relay".isupper()` in `test_beta`, with plugin autoload disabled. The mypy
file contained `count: int = "one"` and `len(2)`. The TypeScript file contained
`let count: number = "one";` and `add(1, 2);`.

The Jest suite named `arithmetic` expected `2 + 2` to be `5` in `adds values`
and `2 * 2` to be `6` in `doubles values`. The Gradle Java project used the
same assertions in `sample.ArithmeticTest.addsValues` and `doublesValues`
with the Java plugin and `test { useJUnit() }`.
