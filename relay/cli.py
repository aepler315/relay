"""Relay's command-line interface."""

from pathlib import Path
from subprocess import SubprocessError
from typing import Annotated

import typer

from relay import lifecycle
from relay.git_ops import main_checkout
from relay.state.events import RunStopped
from relay.state.lock import RepoLockedError
from relay.status import status as read_status
from relay.tui import RunDashboard

app = typer.Typer(no_args_is_help=True, add_completion=False)
_COMMAND_ERRORS = (OSError, SubprocessError, ValueError, RepoLockedError)


@app.callback()
def main() -> None:
    """Relay orchestrates gated changes from a project brief."""


@app.command()
def init() -> None:
    """Create starter configuration and a project brief."""
    from relay.setup import init_repo

    cwd = Path.cwd()
    try:
        root = main_checkout(cwd)
        created = init_repo(root)
    except (OSError, SubprocessError, ValueError) as exc:
        typer.echo(f"Relay could not initialize from {cwd}: {exc}", err=True)
        raise typer.Exit(1) from exc

    if created:
        for path in created:
            typer.echo(f"Created {path}")
    else:
        typer.echo("Relay is already initialized.")


def _root() -> Path:
    return main_checkout(Path.cwd())


@app.command()
def doctor(
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            help="Recover pending state and sweep worktree trash and abandoned attempt branches.",
        ),
    ] = False,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Check configured models over the network without generating text.",
        ),
    ] = False,
) -> None:
    """Check Git, Relay configuration, and project setup."""
    from relay.doctor import doctor as check_doctor

    try:
        result = check_doctor(_root(), fix=fix, live=live)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    for message in result.messages:
        typer.echo(message)
    if not result.ok:
        raise typer.Exit(1)


def _print_run_stop(stop: RunStopped) -> None:
    if stop.state == "DONE":
        typer.echo("DONE. Nothing is left to build.")
        return
    reason = f" ({stop.reason})" if stop.reason else ""
    typer.echo(f"{stop.state}{reason}")
    if stop.state == "STOPPED_CAP":
        typer.echo("Use `relay resume --add-usd N` to raise the run budget.")
    elif stop.state == "STOPPED_ALL_PARKED":
        typer.echo("Use `relay status` to see parked and blocked tasks.")
    elif stop.state == "STOPPED_INTERRUPTED":
        typer.echo("Use `relay resume` to continue.")
    raise typer.Exit(1)


@app.command()
def plan() -> None:
    """Generate project requirements, tasks, and acceptance tests for approval."""
    from relay.planning import generate_plan
    from relay.providers._http import ProviderError
    from relay.providers.base import DefinitivelyUnbilledError

    def warn(message: str) -> None:
        typer.echo(f"Warning: {message}", err=True)

    try:
        tasks = generate_plan(_root(), warn=warn)
    except (*_COMMAND_ERRORS, ProviderError, DefinitivelyUnbilledError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(
        f"AWAITING_APPROVAL. Planned {len(tasks.tasks)} tasks. Run `relay approve` to review them."
    )


@app.command()
def approve() -> None:
    """Validate and approve the live plan and its acceptance tests."""
    try:
        for message in lifecycle.approve(_root()):
            typer.echo(message)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command()
def run(
    allow_diverged_integration: Annotated[
        bool,
        typer.Option(
            help="Allow a new run to start from the integration tip when it differs from HEAD."
        ),
    ] = False,
) -> None:
    """Start the approved plan or continue an unfinished run."""
    try:
        with RunDashboard() as dashboard:
            stopped = lifecycle.run(
                _root(),
                allow_diverged_integration=allow_diverged_integration,
                dashboard=dashboard,
            )
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    _print_run_stop(stopped)


@app.command()
def resume(
    add_usd: Annotated[
        float | None, typer.Option(help="Add dollars to the run budget.")
    ] = None,
) -> None:
    """Recover and continue an unfinished run."""
    try:
        with RunDashboard() as dashboard:
            stopped = lifecycle.resume(_root(), add_usd=add_usd, dashboard=dashboard)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    _print_run_stop(stopped)


@app.command()
def reset(
    yes: Annotated[
        bool, typer.Option("--yes", help="Abandon this run without prompting.")
    ] = False,
) -> None:
    """Abandon the current run and keep commits on the integration branch."""
    try:
        merged = lifecycle.reset(
            _root(),
            confirm=lambda: yes or typer.confirm("Abandon the current Relay run?"),
        )
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if merged is None:
        typer.echo("No run was reset.")
    else:
        typer.echo(
            f"Run reset. Merged tasks kept on the integration branch: {', '.join(merged) or 'none'}"
        )
        typer.echo("Run `relay plan` from a checkout containing the merged commits.")


@app.command()
def status() -> None:
    """Show the run state, task statuses, and spend without changing repository state."""
    try:
        for message in read_status(_root()):
            typer.echo(message)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command()
def report() -> None:
    """Print a Markdown report without changing Relay state."""
    from relay.report import report as read_report

    try:
        typer.echo(read_report(_root()), nl=False)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command()
def amend_test(
    task: Annotated[str, typer.Argument(help="Task whose tests were edited.")],
    force: Annotated[
        bool, typer.Option("--force", help="Allow an amendment even if gates fail.")
    ] = False,
) -> None:
    """Accept human edits to an approved task's tests."""
    from relay.amendment import amend_test as accept_amendment

    try:
        for message in accept_amendment(_root(), task, force=force):
            typer.echo(message)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command()
def unpark(
    task: str,
    lesson: Annotated[str, typer.Option(help="Guidance for the next attempt.")] = "",
    add_task_usd: Annotated[
        float | None, typer.Option(help="Add dollars to the task budget.")
    ] = None,
    escalated: Annotated[
        bool, typer.Option(help="Begin the next retry cycle on the escalated tier.")
    ] = False,
) -> None:
    """Put a parked task back into the queue."""
    try:
        for message in lifecycle.unpark(
            _root(), task, lesson=lesson, add_task_usd=add_task_usd, escalated=escalated
        ):
            typer.echo(message)
    except _COMMAND_ERRORS as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
