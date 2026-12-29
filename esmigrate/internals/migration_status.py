from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from esmigrate.commons import Direction, Migration, MigVersion


class State(StrEnum):
    """State values for versions"""

    APPLIED = "applied"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    RUNNING = "running"
    PENDING = "pending"
    SKIPPED = "skipped"
    MISSING = "missing"


@dataclass(frozen=True)
class RecordedVersion:
    """Version recorded in the schema database, with its latest run"""

    version: MigVersion
    direction: Direction
    installed_rank: int | None
    installed_on: datetime | None
    script: str | None
    success: bool | None
    run_id: int | None


@dataclass(frozen=True)
class VersionStatus:
    """State of one version, from its files and its recorded row"""

    version: MigVersion
    state: State
    direction: Direction | None
    reversible: bool
    installed_on: datetime | None
    script: str | None


def current_version(recorded: Iterable[RecordedVersion]) -> MigVersion | None:
    """Return the last applied version, if any"""
    latest_applied = max(
        (row for row in recorded if row.success is True),
        key=lambda row: row.installed_rank or 0,
        default=None,
    )

    return latest_applied.version if latest_applied is not None else None


def version_statuses(
    migrations: Iterable[Migration], recorded: Iterable[RecordedVersion], running: bool
) -> list[VersionStatus]:
    """Work out the state of every version known from the files or the database"""
    files = {migration.version: migration for migration in migrations}
    rows = {row.version: row for row in recorded}

    current = current_version(rows.values()) or MigVersion(0, 0)

    statuses: list[VersionStatus] = []
    for version in sorted(files.keys() | rows.keys()):
        migration = files.get(version)
        row = rows.get(version)

        if row is None:
            state = State.SKIPPED if version < current else State.PENDING
        elif row.success is False:
            state = State.FAILED
        elif row.success is None:
            state = State.RUNNING if running else State.INTERRUPTED
        elif migration is None:
            state = State.MISSING
        else:
            state = State.APPLIED

        direction = (
            row.direction if row is not None and state in (State.FAILED, State.RUNNING, State.INTERRUPTED) else None
        )
        reversible = migration.reversible if migration is not None else False
        installed_on = row.installed_on if row is not None else None

        script = row.script if row is not None else None
        script_data = (migration.up or migration.down) if migration is not None else None
        if script is None and script_data is not None:
            script = script_data.path

        statuses.append(
            VersionStatus(
                version=version,
                state=state,
                direction=direction,
                reversible=reversible,
                installed_on=installed_on,
                script=script,
            )
        )
    return statuses
