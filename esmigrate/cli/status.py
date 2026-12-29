import logging
from collections.abc import Sequence

import click

from esmigrate.cli.common import DB_ERRORS, SCHEMA_ERRORS, connect_db, fail, help_option, pass_config, run
from esmigrate.commons import MigVersion
from esmigrate.contexts import ContextConfig
from esmigrate.internals import GlobLoader, State, VersionStatus, current_version, version_statuses

log = logging.getLogger(__name__)

HEADER = ("Version", "State", "Rollback", "Installed on", "Script")


@click.command()
@help_option
@pass_config
def status(cfg: ContextConfig) -> None:
    """Show the state of every migration"""
    run(run_status(cfg))


async def run_status(cfg: ContextConfig) -> int:
    """Print the state of every migration without taking the lock"""
    try:
        schema_entries = GlobLoader(cfg).load_migrations(cfg.schema_path)
    except tuple(SCHEMA_ERRORS) as err:
        return fail(err, SCHEMA_ERRORS[type(err)])

    try:
        async with connect_db(cfg) as db:
            recorded, running = await db.read_state()
    except tuple(DB_ERRORS) as err:
        return fail(err, DB_ERRORS[type(err)])

    statuses = version_statuses(schema_entries, recorded, running)
    if statuses:
        click.echo(f"{format_table(statuses)}\n")
    click.echo(format_summary(statuses, current_version(recorded)))

    return 0


def format_table(statuses: Sequence[VersionStatus]) -> str:
    """Format the statuses as aligned columns, one line per version"""
    rows: list[tuple[str, ...]] = [HEADER]
    for entry in statuses:
        rows.append(
            (
                str(entry.version),
                f"{entry.state} ({entry.direction})" if entry.direction else str(entry.state),
                "yes" if entry.reversible else "no",
                f"{entry.installed_on:%Y-%m-%d %H:%M:%S} UTC" if entry.installed_on else "",
                entry.script or "",
            )
        )
    widths = [max(len(cell) for cell in column) for column in zip(*rows, strict=True)]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)) for row in rows]
    return "\n".join(line.rstrip() for line in lines)


def format_summary(statuses: Sequence[VersionStatus], current: MigVersion | None) -> str:
    """Format the current version and the migration that runs or blocks it, if any"""
    summary = f"Current version: {current or 0}"
    for entry in statuses:
        if entry.state is State.RUNNING:
            return f"{summary}, {entry.version} is running ({entry.direction})"
        if entry.state in (State.FAILED, State.INTERRUPTED) and (current is None or entry.version > current):
            return (
                f"{summary}, blocked by {entry.version} ({entry.state} {entry.direction}). Fix Elasticsearch, "
                f"then run `esmigrate force {current or 0}` or `esmigrate force {entry.version}`."
            )
    return summary
