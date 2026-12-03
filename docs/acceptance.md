# Relay M9 acceptance checklist

Run the full checks in a Windows PowerShell session from the Relay source directory.

```powershell
.\check.ps1
```

## Opt-in live smoke

The live smoke calls real providers and can incur charges. Use a fresh, disposable Windows checkout containing only the smoke fixture. Set a provider spending limit where available, configure current nonzero model prices, and set `caps.plan_usd` and `caps.run_usd` to a combined maximum of **$2**. Keep both caps in place for the smoke. Use a different model family for the auditor and builders.

From the Relay source directory, use the dev virtual environment to create the local fixture. Keep the absolute `$relayExe` path from the Windows setup to run commands in the fixture. [Windows setup](../README.md#install-on-windows)

```powershell
$smokeRepo = & .\.venv\Scripts\python.exe scripts/m9_smoke.py
Set-Location -LiteralPath $smokeRepo
```

- [ ] The fixture starts with committed `arithmetic.py` and asks for addition, subtraction, then multiplication. Check the provider configuration, prices, and caps. Confirm `& $relayExe doctor` passes and run `& $relayExe doctor --live` to verify model access.
- [ ] Run `& $relayExe plan`. Confirm exactly three tasks, at least one protected acceptance test per task, and a valid dependency chain. Review the requirements, invariants, task targets, and acceptance files before approval.
- [ ] Run `& $relayExe approve`, then `& $relayExe run`. Confirm it prints `DONE` and `& $relayExe status` reports three merged tasks.
- [ ] Read `.relay/runs/<run_id>/events.jsonl`. For each merged attempt, confirm `GATES_PASSED`, `AUDIT_DONE` with `outcome="accept"`, and `MERGED` in that order. Confirm the terminal stop is `DONE`.
- [ ] Inspect `git log --format='%h %s%n%b' HEAD..relay/integration`. Confirm three task commits with matching `Relay-Run`, `Relay-Task`, `Relay-Attempt`, and `Relay-Test` trailers. Check that the main checkout remains at its starting commit.
- [ ] Check `& $relayExe report` and the planning and run ledgers. For each `call_id`, count the settled cost where available and the reservation otherwise. Confirm the combined recorded spend is under $2 and compare it with provider billing.

## Live dashboard and Ctrl+C

The automated check sends a simulated `SIGINT` during a fake-provider tool turn. It verifies the journal, cleanup, and resume without real provider calls.

```powershell
& .\.venv\Scripts\python.exe -m pytest tests/test_interrupt.py::test_sigint_finishes_the_current_tool_discards_and_resumes
```

Use a separate disposable approved run in Windows Terminal or another interactive PowerShell console. Keep provider calls within the budget agreed for that run. To give yourself time to interrupt a tool call, use a test project whose ordinary gate runs long enough to observe it, within the project's configured gate timeout.

- [ ] Start `relay run`. Check that the dashboard updates during the attempt and shows the task table, active attempt, turn, tail tokens and limit, last tool, run/task/attempt spend and caps, and up to five recent events.
- [ ] During a builder tool call on an active attempt, press **Ctrl+C** once. Wait for the call to finish and Relay to print `STOPPED_INTERRUPTED`. Check that the shell prompt returns without a traceback.
- [ ] Run `relay status` in the main checkout. Check that the interrupted task is `pending`, previously merged tasks are still `merged`, and the run is `STOPPED_INTERRUPTED`. In `.relay/tasks.json`, check that the task's `attempt_seq` stayed consumed and its retry counters did not advance.
- [ ] Confirm a discard followed by a stop for the same run and verify cleanup. The commands below use the default worktree root and show the journal, registered worktrees, and remaining attempt branches.

```powershell
$runId = (Get-Content -Raw .relay/current_run.json | ConvertFrom-Json).run_id
Get-Content ".relay/runs/$runId/events.jsonl" | ForEach-Object {
    ConvertFrom-Json -InputObject $_ -ErrorAction Stop
} | Format-Table type, task, attempt_seq, state, reason
git worktree list
git branch --list "relay/$runId/*"
```

The active attempt must have `ATTEMPT_DISCARDED` with `reason="interrupted"`, then `RUN_STOPPED` with `state="STOPPED_INTERRUPTED"` and a null reason. The discarded attempt's branch and directory under the sibling `<repo>.relay-wt/<run_id>/` must be gone. An integration worktree may remain for resume.

- [ ] Run `relay resume`. Confirm a `RUN_RESUMED` event, a fresh worktree with a higher `attempt_seq` for the discarded task, and eventual `DONE`.

## Sample configs

- [ ] In disposable Python, Node, and Gradle Git projects, copy the appropriate sample to `relay.toml` and follow its setup comments. Commit the project inputs so the scratch checkout can see them. Confirm that `relay doctor` resolves the configured executables and passes scratch setup and gates. [Python](../examples/python/relay.toml) · [Node](../examples/node/relay.toml) · [Gradle](../examples/gradle/relay.toml)
- [ ] Confirm each ordinary gate ignores `.relay` and `tests/acceptance`. Confirm its `tests.single` command selects an acceptance test by path or, for Gradle, by the class whose name matches the file stem. For Python and Node, check that `tests.batch` runs two named acceptance files together.
- [ ] Check that a deliberately failing assertion produces a test failure and that an import, syntax, or compile failure produces a configured disqualification signal. For Node, check the Jest or Vitest runner used by the project. For Gradle, check Java compilation or a missing symbol.
- [ ] Verify that worktree staging and reset exclude Node's `node_modules` or Gradle's `.gradle` and `build` contents. Confirm the Gradle sample resolves `./gradlew` on Windows, protects its Java acceptance directory, and uses the dedicated runner without `tests.batch`.
