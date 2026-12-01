"""``siftwise server start|migrate``: run the API server. Needs the server extra.

The light CLI registers these commands too, so they import the server modules only when run,
after checking they're installed: without the extra they exit 2 with the install command.
"""

import logging
import os
import sys
import threading
from typing import Annotated

import typer

from siftwise import extras

EXIT_USAGE = 2

app = typer.Typer(
    # The backslash escapes rich markup, which would eat "[server]".
    help="Run the siftwise API server (needs the server extra: pip install 'siftwise\\[server]').",
    no_args_is_help=True,
)


def require_server(command: str = "siftwise server") -> None:
    missing = extras.missing(extras.SERVER_MODULES)
    if missing:
        typer.echo(
            f"error: `{command}` needs the server dependencies "
            f"(missing: {', '.join(missing)}): {extras.install_hint('server')}",
            err=True,
        )
        raise typer.Exit(EXIT_USAGE)


@app.command("migrate")
def migrate_command() -> None:
    """Apply the database migrations (SIFTWISE_DATABASE_URL).

    Safe to run from several replicas at once: an advisory lock serializes them.
    """
    require_server()
    from siftwise import migrate
    from siftwise.config import get_settings

    migrate.upgrade(get_settings().database_url)


@app.command("prune")
def prune_command(
    older_than: Annotated[
        str,
        typer.Option(
            "--older-than",
            help="Delete CI runs older than this, counted back from each repo's newest run "
            "(e.g. 180d; at least 120d with the default 90-day stats window).",
        ),
    ],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Count what would go; delete nothing.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask for confirmation.")] = False,
    repo: Annotated[str | None, typer.Option(help="Prune only this repo.")] = None,
) -> None:
    """Delete old CI runs and everything that belongs to them (SIFTWISE_DATABASE_URL).

    Can't be undone: back up the database first. Keeps each repo's newest 500 CI runs and
    newest 10 main runs whatever their age, the tests, and the stats. Run --dry-run first.
    """
    require_server("siftwise server prune")
    try:
        from siftwise.core import retention

        days = retention.parse_days(older_than)
    except ValueError as error:
        typer.echo(f"error: --older-than: {error}", err=True)
        raise typer.Exit(EXIT_USAGE) from None
    from sqlalchemy import create_engine, pool

    from siftwise.config import get_settings

    settings = get_settings()

    def confirm(result: retention.PruneResult) -> bool:
        if yes:
            return True
        if not sys.stdin.isatty():
            typer.echo("error: not deleting without --yes (no terminal to confirm on)", err=True)
            raise typer.Exit(EXIT_USAGE)
        rows = sum(p.counts.total for p in result.plans) + result.sessions
        return typer.confirm(f"Delete these {rows:,} rows? This can't be undone", default=False)

    engine = create_engine(settings.database_url, poolclass=pool.NullPool)
    try:
        result = retention.prune(
            engine,
            days,
            window_days=settings.stats_window_days,
            repo=repo,
            dry_run=dry_run,
            confirm=confirm,
            log=typer.echo,
        )
    except retention.PruneRefused as refused:
        typer.echo(f"error: {refused}", err=True)
        raise typer.Exit(EXIT_USAGE) from None
    finally:
        engine.dispose()
    if dry_run:
        typer.echo("dry run: nothing deleted")
    elif result.dry_run:
        typer.echo("not confirmed: nothing deleted")
    elif result.deleted.total or result.sessions:
        typer.echo(
            "Postgres reuses the freed space for new uploads; files don't shrink. To give it "
            "back to the disk: VACUUM FULL (locks each table while it runs) or pg_repack."
        )


def _check_retention(days: int, window_days: int) -> None:
    from siftwise.core import retention

    try:
        retention.check_days(days, window_days)
    except retention.PruneRefused as refused:
        typer.echo(f"error: SIFTWISE_RETENTION_DAYS={days}: {refused}", err=True)
        raise typer.Exit(EXIT_USAGE) from None


def start_scheduled_prune(url: str, days: int, window_days: int) -> threading.Thread:
    """The daily prune of SIFTWISE_RETENTION_DAYS, in a daemon thread of this process (not
    the API workers): first 10 minutes after start, then every 24 hours."""
    from sqlalchemy import create_engine, pool

    from siftwise.core import retention

    logger = logging.getLogger("siftwise.retention")
    engine = create_engine(url, poolclass=pool.NullPool)
    thread = threading.Thread(
        target=retention.run_scheduled,
        args=(engine, days, window_days, threading.Event(), logger.warning),
        name="siftwise-prune",
        daemon=True,
    )
    thread.start()
    typer.echo(
        f"SIFTWISE_RETENTION_DAYS={days}: pruning runs older than {days} days daily "
        "(first in 10 minutes)",
        err=True,
    )
    return thread


@app.command("start")
def start_command(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
    run_migrations: Annotated[
        bool, typer.Option("--migrate/--no-migrate", help="Apply migrations first.")
    ] = True,
    forwarded_allow_ips: Annotated[
        str | None,
        typer.Option(
            help="Proxies whose X-Forwarded-Proto/-For/-Host to believe (comma-separated "
            "IPs or networks, '*' for any; default 127.0.0.1, or SIFTWISE_FORWARDED_ALLOW_IPS). "
            "Behind a TLS proxy, the dashboard needs it for its cookie and Origin checks."
        ),
    ] = None,
) -> None:
    """Apply the migrations, then serve the API.

    Reads SIFTWISE_DATABASE_URL and SIFTWISE_API_TOKEN (also from .env).
    """
    require_server()
    import uvicorn

    from siftwise import migrate
    from siftwise.config import get_settings

    settings = get_settings()
    if not settings.api_token:
        typer.echo(
            "warning: SIFTWISE_API_TOKEN is not set: only tokens made with `siftwise token "
            "create` get in, and with none every request except /healthz gets 503",
            err=True,
        )
    if forwarded_allow_ips is not None:
        # The app reads it when uvicorn imports it (siftwise.api.main), from the environment.
        os.environ["SIFTWISE_FORWARDED_ALLOW_IPS"] = forwarded_allow_ips
        get_settings.cache_clear()
    if settings.retention_days is not None:
        _check_retention(settings.retention_days, settings.stats_window_days)
    if run_migrations:
        migrate.upgrade(settings.database_url)
    if settings.retention_days is not None:
        start_scheduled_prune(
            settings.database_url, settings.retention_days, settings.stats_window_days
        )
    # The app handles forwarded headers itself (api/forwarded.py: the host too), with the
    # same trust list; uvicorn's own copy would hide the proxy's address from it.
    uvicorn.run("siftwise.api.main:app", host=host, port=port, proxy_headers=False)
