# Relay

Relay turns a project brief into a plan for review, then builds and audits each approved task in a Git worktree. Passing changes land on an integration branch. The terminal dashboard shows progress and spend while Relay runs.

## Install on Windows

Use Windows 10 or 11, Git for Windows, and Python 3.12 or later. Put Git and the project's build tools on `PATH`. The Python sample also needs a host `python` command for worktree bootstrap.

From the Relay source directory in PowerShell, install Relay with uv.

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe --editable .
$relayExe = (Resolve-Path .\.venv\Scripts\relay.exe).Path
& $relayExe --help
```

The absolute path lets you call Relay from a project checkout without activating its environment. On Linux and macOS, the virtual environment's executables are under `.venv/bin/`.

## Configure a project

Change to the project's main checkout. For a new project, run `git init -b main` there first. Relay needs an initial commit before it can build.

```powershell
& $relayExe init
```

Edit `.relay/BRIEF.md` to describe the behavior you want and how to tell when it works. Check the generated `relay.toml`, or start from a sample and adapt its commands and paths to your checkout.

| Project | Sample | Assumes |
| --- | --- | --- |
| Python | [relay.toml](examples/python/relay.toml) | Editable install with a `dev` extra providing pytest, Ruff, and mypy |
| Node | [relay.toml](examples/node/relay.toml) | npm lockfile, Vitest or Jest, ESLint, and TypeScript |
| Gradle | [relay.toml](examples/gradle/relay.toml) | Committed Gradle wrapper, a JDK, and a separate `acceptanceTest` task |

- Set the provider and model for each role. Choose an auditor from a different model family than the builders. Set the API keys in the shell environment using the names in `api_key_env`.
- Replace the sample prices with provider rates in USD per million tokens, including the cache rates where applicable. Set planning, run, task, builder, and auditor caps before generating a plan. Relay caps locally calculated reservations and charges. Keep the prices current and check your provider's billed usage. [Provider API notes](docs/provider-notes.md)
- Use argument arrays for commands. Keep `.relay` and protected acceptance tests out of ordinary lint, typecheck, and test gates. Relay runs approved acceptance tests separately. Declare runner configuration paths in `policy.runner_config_paths` so standard tasks cannot edit them.

Worktree bootstrap uses host `PATH`. Put repository-relative launchers such as `./gradlew` in `worktree.sync`, which can also use executables in `worktree.path_prepend`. The default worktree root is a sibling directory named `<project>.relay-wt`.

Commit the project inputs and base code, then check setup.

```powershell
& $relayExe doctor
```

`doctor` checks local configuration and runs project setup and gates in a scratch checkout when applicable. Add `--live` to check model metadata over the network. Relay runs configured commands, build scripts, and tests with your OS permissions, so use repositories, dependencies, and build commands you trust.

## Plan, approve, and run

1. Run `& $relayExe plan`. Review `.relay/SPEC.md`, `.relay/INVARIANTS.md`, `.relay/tasks.json`, and the tests under `.relay/acceptance/`.
2. Run `& $relayExe approve` after review. Relay validates the plan and records its hash and each approved acceptance test's hash.
3. Run `& $relayExe run` from the main checkout. Keep the integration branch out of all checkouts during the run. The dashboard shows task status, the current attempt's turn, tail tokens and last tool, spend and caps, and the last five events.

Press **Ctrl+C** once to stop after the current tool call and wait for `STOPPED_INTERRUPTED`. Relay discards an active attempt without charging it against the retry count. Run `& $relayExe resume` to continue the same approved plan.

Use `& $relayExe status` for current tasks and spend, or `& $relayExe report` for a Markdown summary with audit advisories and costs by role. Raw gate logs are in `.relay/runs/<run_id>/logs/`. If a worktree is held open by an editor or terminal, release it and use `& $relayExe doctor --fix` to retry cleanup.

After `DONE`, review the commits on the integration branch. The examples below use the default branch name.

```powershell
git log --oneline HEAD..relay/integration
git diff HEAD..relay/integration
```

## Develop and verify

```powershell
uv pip install --python .venv/Scripts/python.exe --editable '.[dev]'
.\check.ps1
```

On Linux or macOS, install the development dependencies into a virtual environment and run `sh check.sh`.

The Windows acceptance checklist covers the opt-in live smoke run, dashboard, interruption, and sample configs. [M9 acceptance checklist](docs/acceptance.md)
