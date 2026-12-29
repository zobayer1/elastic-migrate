from datetime import UTC, datetime

import pytest

from esmigrate.commons import Direction, MigVersion
from esmigrate.internals import State, VersionStatus, current_version, version_statuses
from esmigrate.internals.migration_status import RecordedVersion
from tests.test_internals.db_helpers import migration

INSTALLED_ON = datetime(2026, 11, 2, 10, 15, 3, tzinfo=UTC)


def recorded(
    text="1.0", success: bool | None = True, direction=Direction.UP, rank=1, script: str | None = "recorded.esm"
):
    return RecordedVersion(
        version=MigVersion.parse(text),
        installed_rank=rank,
        installed_on=INSTALLED_ON,
        script=script,
        success=success,
        direction=direction,
        run_id=rank,
    )


def states(statuses):
    return [(str(status.version), str(status.state)) for status in statuses]


@pytest.mark.parametrize("direction", list(Direction))
@pytest.mark.parametrize("on_disk", [True, False])
@pytest.mark.parametrize(
    ("success", "running", "state"),
    [
        (False, False, State.FAILED),
        (False, True, State.FAILED),
        (None, False, State.INTERRUPTED),
        (None, True, State.RUNNING),
    ],
)
def test_unresolved_version_keeps_its_state_and_direction(direction, on_disk, success, running, state):
    """Test fails if a failed or unfinished version loses its state or direction, with or without its files"""
    migrations = [migration("1.0")] if on_disk else []
    (status,) = version_statuses(migrations, [recorded(success=success, direction=direction)], running)
    assert status == VersionStatus(
        version=MigVersion(1, 0),
        state=state,
        direction=direction,
        reversible=on_disk,
        installed_on=INSTALLED_ON,
        script="recorded.esm",
    )


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize(("on_disk", "state"), [(True, State.APPLIED), (False, State.MISSING)])
def test_successful_version_is_applied_or_missing(on_disk, state, running):
    """Test fails if an applied version is not told from one without files, or shows a direction"""
    migrations = [migration("1.0")] if on_disk else []
    (status,) = version_statuses(migrations, [recorded()], running)
    assert status == VersionStatus(
        version=MigVersion(1, 0),
        state=state,
        direction=None,
        reversible=on_disk,
        installed_on=INSTALLED_ON,
        script="recorded.esm",
    )


def test_unrecorded_version_is_pending():
    """Test fails if a version without a row is not pending or shows a date or direction"""
    (status,) = version_statuses([migration("1.0", down=False)], [], False)
    assert status == VersionStatus(
        version=MigVersion(1, 0),
        state=State.PENDING,
        direction=None,
        reversible=False,
        installed_on=None,
        script="V1_0__twitter.up.esm",
    )


def test_nothing_known_gives_no_statuses():
    """Test fails if an empty database and schema directory give any status"""
    assert version_statuses([], [], False) == []


@pytest.mark.parametrize("rows", [[], [recorded(script=None)]])
def test_down_only_migration_shows_its_down_script(rows):
    """Test fails if a migration without an up script shows no script, before or after it is recorded"""
    (status,) = version_statuses([migration("1.0", up=False)], rows, False)
    assert status.script == "V1_0__twitter.down.esm"
    assert status.reversible is True


def test_recorded_version_without_any_script():
    """Test fails if a version with neither a recorded script nor files is dropped"""
    (status,) = version_statuses([], [recorded(script=None)], False)
    assert (status.state, status.script) == (State.MISSING, None)


def test_versions_from_files_and_rows_are_merged_in_version_order():
    """Test fails if versions are repeated, left out or sorted as text"""
    migrations = [migration(text) for text in ("1.10", "1.9", "2.0")]
    rows = [recorded("1.9", rank=1), recorded("1.10", rank=2), recorded("1.2", rank=3)]
    assert states(version_statuses(migrations, rows, False)) == [
        ("1.2", "missing"),
        ("1.9", "applied"),
        ("1.10", "applied"),
        ("2.0", "pending"),
    ]


def test_unapplied_version_below_the_current_one_is_skipped():
    """Test fails if a version that upgrade never applies is reported as pending"""
    migrations = [migration(text) for text in ("1.0", "1.5", "2.0", "2.1")]
    rows = [recorded("1.0", rank=1), recorded("2.0", rank=2)]
    assert states(version_statuses(migrations, rows, False)) == [
        ("1.0", "applied"),
        ("1.5", "skipped"),
        ("2.0", "applied"),
        ("2.1", "pending"),
    ]


@pytest.mark.parametrize(("success", "state"), [(False, "failed"), (None, "interrupted")])
def test_unresolved_version_does_not_skip_the_ones_below(success, state):
    """Test fails if a failed or interrupted version counts as the current one"""
    migrations = [migration(text) for text in ("1.0", "1.5", "2.0")]
    rows = [recorded("1.0", rank=1), recorded("2.0", success, rank=2)]
    assert states(version_statuses(migrations, rows, False)) == [
        ("1.0", "applied"),
        ("1.5", "pending"),
        ("2.0", state),
    ]


def test_current_version_is_the_last_installed_one():
    """Test fails if the current version depends on the order of the rows or is the highest version"""
    migrations = [migration("1.5"), migration("2.5")]
    rows = [recorded("2.0", rank=2), recorded("3.0", rank=1)]
    assert states(version_statuses(migrations, rows, False)) == [
        ("1.5", "skipped"),
        ("2.0", "missing"),
        ("2.5", "pending"),
        ("3.0", "missing"),
    ]


@pytest.mark.parametrize("rows", [[], [recorded(success=False)], [recorded(success=None)]])
def test_current_version_without_an_applied_one(rows):
    """Test fails if an empty database or an unresolved version gives a current version"""
    assert current_version(rows) is None


def test_current_version_ignores_unresolved_versions_and_row_order():
    """Test fails if the current version is not the last installed one that succeeded"""
    rows = [recorded("1.10", rank=2), recorded("1.9", rank=1), recorded("2.0", False, rank=3)]
    assert current_version(rows) == MigVersion(1, 10)


def test_version_statuses_accepts_generators():
    """Test fails if an input that can only be read once loses the current version"""
    migrations = [migration("1.0"), migration("1.5"), migration("2.0")]
    rows = [recorded("1.0", rank=1), recorded("2.0", rank=2)]
    assert version_statuses(iter(migrations), iter(rows), False) == version_statuses(migrations, rows, False)
