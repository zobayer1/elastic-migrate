import asyncio

import pytest

from esmigrate import cli
from esmigrate.commons import Direction, Migration, MigVersion, ScriptData
from esmigrate.exceptions import Errors
from esmigrate.internals import DBManager
from tests.test_cli.helpers import (
    hold_lock,
    invoke,
    lock_rows,
    raw_rows,
    seed,
    write_schema,
)

HINT = "Fix Elasticsearch, then run"


def seed_down(context, text, success):
    async def record_down():
        version = MigVersion.parse(text)
        script = ScriptData(version, "seeded", "esm", f"V{version.base}_{version.rank}__seeded.down.esm", "")
        async with DBManager.connect(context.schema_db) as db:
            run = await db.start_run(Direction.DOWN, Migration(down=script))
            if success is not None:
                await db.finish_run(run, success, 1, "")

    asyncio.run(record_down())


def set_dates(context):
    raw_rows(
        context,
        "UPDATE esm_schema_state SET installed_on = '2026-11-02 10:15:0' || installed_rank || '.123456'",
    )


def summary(result):
    assert result.exit_code == 0, result.output
    return result.stdout.splitlines()[-1]


def test_cli_status_prints_every_version(runner, context, schema_dir):
    """Test fails if the table is not aligned, sorted or complete, or a line ends with spaces"""
    for name in ("V1_0__create.up.esm", "V1_0__create.down.esm", "V1_5__late.esm", "V2_0__alias.esm"):
        write_schema(schema_dir, name)
    write_schema(schema_dir, "V2_1__reindex.up.esm")
    write_schema(schema_dir, "V2_1__reindex.down.esm")
    seed(context, ("1.0", True), ("1.10", True), ("2.0", False))
    set_dates(context)
    result = invoke(runner, "status")
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "Version  State        Rollback  Installed on             Script\n"
        "1.0      applied      yes       2026-11-02 10:15:01 UTC  V1_0__seeded.esm\n"
        "1.5      skipped      no                                 V1_5__late.esm\n"
        "1.10     missing      no        2026-11-02 10:15:02 UTC  V1_10__seeded.esm\n"
        "2.0      failed (up)  no        2026-11-02 10:15:03 UTC  V2_0__seeded.esm\n"
        "2.1      pending      yes                                V2_1__reindex.up.esm\n"
        "\n"
        "Current version: 1.10, blocked by 2.0 (failed up). "
        "Fix Elasticsearch, then run `esmigrate force 1.10` or `esmigrate force 2.0`.\n"
    )


def test_cli_status_with_nothing_known(runner, context):
    """Test fails if an empty database and schema directory print a table or an error"""
    result = invoke(runner, "status")
    assert result.exit_code == 0, result.output
    assert result.stdout == "Current version: 0\n"


def test_cli_status_before_the_first_upgrade(runner, context, schema_dir):
    """Test fails if pending migrations on an empty database are not listed"""
    write_schema(schema_dir, "V1_0__create.esm")
    result = invoke(runner, "status")
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "Version  State    Rollback  Installed on  Script\n"
        "1.0      pending  no                      V1_0__create.esm\n"
        "\n"
        "Current version: 0\n"
    )


def test_cli_status_leaves_unknown_values_empty(runner, context):
    """Test fails if a row without a date and script prints None or trailing spaces"""
    seed(context, ("1.0", True))
    raw_rows(context, "UPDATE esm_schema_state SET installed_on = NULL, script = NULL")
    result = invoke(runner, "status")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[1] == "1.0      missing  no"


def test_cli_status_of_an_up_to_date_database(runner, context, schema_dir):
    """Test fails if the summary of a database without problems shows more than the current version"""
    write_schema(schema_dir, "V1_0__create.esm")
    seed(context, ("1.0", True), ("1.1", True))
    assert summary(invoke(runner, "status")) == "Current version: 1.1"


@pytest.mark.parametrize(("success", "state"), [(False, "failed"), (None, "interrupted")])
def test_cli_status_explains_a_blocking_up(runner, context, success, state):
    """Test fails if a failed or interrupted up is not shown as blocking, with both ways to resolve it"""
    seed(context, ("1.1", True), ("2.0", success))
    result = invoke(runner, "status")
    assert summary(result) == (
        f"Current version: 1.1, blocked by 2.0 ({state} up). {HINT} `esmigrate force 1.1` or `esmigrate force 2.0`."
    )
    assert f"2.0      {state} (up)" in result.stdout


@pytest.mark.parametrize(("success", "state"), [(False, "failed"), (None, "interrupted")])
def test_cli_status_explains_a_blocking_down(runner, context, success, state):
    """Test fails if a failed or interrupted down is shown as an up or its version as the current one"""
    seed(context, ("1.1", True), ("2.0", True))
    seed_down(context, "2.0", success)
    result = invoke(runner, "status")
    assert summary(result) == (
        f"Current version: 1.1, blocked by 2.0 ({state} down). {HINT} `esmigrate force 1.1` or `esmigrate force 2.0`."
    )
    assert f"2.0      {state} (down)" in result.stdout


def test_cli_status_suggests_force_0_without_an_applied_version(runner, context):
    """Test fails if a failed first migration does not point to `force 0`"""
    seed(context, ("1.0", False))
    assert summary(invoke(runner, "status")) == (
        f"Current version: 0, blocked by 1.0 (failed up). {HINT} `esmigrate force 0` or `esmigrate force 1.0`."
    )


def test_cli_status_is_not_blocked_by_an_older_failure(runner, context):
    """Test fails if a failed version below the current one, which upgrade ignores, is shown as blocking"""
    seed(context, ("1.0", True), ("1.1", True))
    raw_rows(context, "UPDATE esm_schema_state SET success = 0 WHERE version_rank = 0")
    result = invoke(runner, "status")
    assert summary(result) == "Current version: 1.1"
    assert "1.0      failed (up)" in result.stdout


@pytest.mark.parametrize("direction", ["up", "down"])
def test_cli_status_shows_a_running_migration(runner, context, direction):
    """Test fails if an unfinished run with a live lock holder is blocking or suggests `force`"""
    seed(context, ("1.0", True), ("1.1", None if direction == "up" else True))
    if direction == "down":
        seed_down(context, "1.1", None)
    hold_lock(context)
    result = invoke(runner, "status")
    assert summary(result) == f"Current version: 1.0, 1.1 is running ({direction})"
    assert f"1.1      running ({direction})" in result.stdout


def test_cli_status_neither_takes_nor_waits_for_the_lock(runner, context, mocker):
    """Test fails if status needs the migration lock or changes the lock of another run"""
    context.lock_timeout = 60
    seed(context, ("1.0", True))
    hold_lock(context)
    before = lock_rows(context)
    lock = mocker.patch("esmigrate.internals.DBManager.lock")
    assert summary(invoke(runner, "status")) == "Current version: 1.0"
    lock.assert_not_called()
    assert lock_rows(context) == before


def test_cli_status_reads_its_own_namespace(runner, context):
    """Test fails if status shows versions of another namespace"""
    seed(context, ("1.0", True))
    seed(context, ("3.0", False), namespace="other")
    result = invoke(runner, "status")
    assert summary(result) == "Current version: 1.0"
    assert "3.0" not in result.stdout


def test_cli_status_keeps_logs_out_of_stdout(runner, context, schema_dir):
    """Test fails if log lines reach stdout or --quiet hides the status"""
    write_schema(schema_dir, "V1_0__create.esm")
    loud = runner.invoke(cli.main, ["--verbose", "--profile", "test", "status"])
    quiet = runner.invoke(cli.main, ["--quiet", "--profile", "test", "status"])
    assert loud.exit_code == quiet.exit_code == 0
    assert "Using profile test" in loud.stderr
    assert quiet.stderr == ""
    assert loud.stdout == quiet.stdout
    assert loud.stdout.startswith("Version  State")


def test_cli_status_fails_without_a_schema_directory(runner, context, tmp_path):
    """Test fails if a missing schema directory is not reported"""
    context.schema_dir = str(tmp_path / "missing")
    result = invoke(runner, "status")
    assert result.exit_code == Errors.ERR_INVALID_SCHEMA_DIRECTORY
    assert "NotADirectoryError: schema_dir is not a directory" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["V1__bad.esm"], "InvalidSchemaPatternError: Invalid file names:"),
        (["V1_0__a.esm", "V1_0__b.esm"], "InvalidSchemaFileError: Invalid migrations:"),
    ],
)
def test_cli_status_fails_with_invalid_files(runner, context, schema_dir, names, message):
    """Test fails if invalid file names or migrations are not reported"""
    for name in names:
        write_schema(schema_dir, name)
    result = invoke(runner, "status")
    assert result.exit_code == Errors.ERR_INVALID_SCHEMA_FILE
    assert message in result.stderr
    assert result.stdout == ""
