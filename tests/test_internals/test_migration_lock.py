import asyncio
import contextlib
import os
import socket
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import insert, inspect, make_url, select
from sqlalchemy.exc import OperationalError

from esmigrate.commons import Direction
from esmigrate.exceptions import InvalidDBConnectionError, MigrationLockedError
from esmigrate.internals import DBManager
from esmigrate.internals.migration_lock import (
    LOCK_LEASE_S,
    LOCK_TABLE,
    LockHeartbeat,
    acquire_mysql_lock,
    acquire_postgresql_lock,
    is_stale,
    mysql_lock_holder,
    mysql_lock_name,
    poll,
    postgresql_lease_settings,
    postgresql_lock_holder,
    postgresql_lock_key,
    process_exists,
    release_mysql_lock,
    release_postgresql_lock,
    renew_server_lock,
    renew_sqlite_lock,
    sqlite_lock_held,
)
from tests.test_internals.db_helpers import execute, history_rows, migration, record, state_rows

EXPIRED = timedelta(seconds=LOCK_LEASE_S + 5)
FRESH = timedelta(seconds=LOCK_LEASE_S - 60)
CLOSED = OperationalError("SELECT 1", None, Exception("connection is closed"))
TAKE_OVER = "UPDATE esm_schema_lock SET owner_host = 'other-host', owner_pid = 99"


@pytest.fixture
def lock_timing(mocker):
    """pytest fixture for shortening the heartbeat and the lease of the migration lock"""

    def patch(heartbeat=0.02, lease=LOCK_LEASE_S):
        mocker.patch("esmigrate.internals.migration_lock.LOCK_HEARTBEAT_S", heartbeat)
        mocker.patch("esmigrate.internals.migration_lock.LOCK_LEASE_S", lease)

    return patch


async def wait_until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def scalar_result(value):
    result = MagicMock()
    result.scalar.return_value = value
    return result


def fake_conn(*values, version=(17, 0)):
    conn = MagicMock()
    conn.dialect.server_version_info = version
    conn.execute = AsyncMock(side_effect=[scalar_result(value) for value in values])
    return conn


def executed(conn):
    return [(str(call.args[0]), *call.args[1:]) for call in conn.execute.await_args_list]


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


async def lock_rows(db):
    async with db._engine.connect() as conn:
        return (await conn.execute(select(LOCK_TABLE))).mappings().all()


async def insert_lock_row(db, host, pid, namespace="default", age=timedelta(0)):
    async with db.lock(timeout=0):
        pass
    async with db._engine.begin() as conn:
        await conn.execute(
            insert(LOCK_TABLE).values(
                namespace=namespace, owner_host=host, owner_pid=pid, acquired_at=datetime.now(UTC) - age
            )
        )


def test_postgresql_lock_key_is_stable_signed_64_bit():
    """Test fails if the advisory lock key is unstable, out of bigint range or shared between identities"""
    key = postgresql_lock_key("db:schema:default")
    assert key == postgresql_lock_key("db:schema:default")
    assert -(2**63) <= key < 2**63
    assert key != postgresql_lock_key("db:other:default")


def test_mysql_lock_name_fits_limit():
    """Test fails if the MySQL lock name exceeds 64 characters or is shared between identities"""
    name = mysql_lock_name("db:db:" + "n" * 64)
    assert name.startswith("esmigrate:")
    assert len(name) <= 64
    assert name != mysql_lock_name("db:db:other")


def test_process_exists_for_running_and_finished_processes():
    """Test fails if the current process is not alive or a finished process is reported alive"""
    assert process_exists(os.getpid())
    assert not process_exists(dead_pid())


def test_process_exists_treats_permission_errors_as_alive(mocker):
    """Test fails if a process owned by another user is considered dead"""
    mocker.patch("esmigrate.internals.migration_lock.os.kill", side_effect=PermissionError)
    assert process_exists(1)


def test_process_exists_never_signals_on_windows(mocker, monkeypatch):
    """Test fails if the Windows path calls os.kill, which would send CTRL_C_EVENT instead of probing"""
    kill = mocker.patch("esmigrate.internals.migration_lock.os.kill")
    monkeypatch.setattr("esmigrate.internals.migration_lock.os.name", "nt")
    assert process_exists(12345)
    kill.assert_not_called()


@pytest.mark.parametrize(
    ("host", "alive", "age", "stale"),
    [
        ("local", True, FRESH, False),
        ("local", False, FRESH, True),
        ("local", True, EXPIRED, True),
        ("other-host", False, FRESH, False),
        ("other-host", False, EXPIRED, True),
    ],
)
def test_is_stale_for_expired_or_dead_holders(mocker, host, alive, age, stale):
    """Test fails if a holder is not stale exactly when its lease expired or its local process is dead"""
    mocker.patch("esmigrate.internals.migration_lock.process_exists", return_value=alive)
    host = socket.gethostname() if host == "local" else host
    assert is_stale(host, 4242, datetime.now(UTC) - age) is stale


@pytest.mark.parametrize(("age", "stale"), [(FRESH, False), (EXPIRED, True)])
def test_is_stale_uses_the_lease_on_windows(monkeypatch, age, stale):
    """Test fails if a dead holder on Windows is not released by the lease alone"""
    pid = dead_pid()
    with monkeypatch.context() as patch:
        patch.setattr("esmigrate.internals.migration_lock.os.name", "nt")
        result = is_stale(socket.gethostname(), pid, datetime.now(UTC) - age)
    assert result is stale


async def test_poll_retries_until_success_or_timeout(mocker):
    """Test fails if poll does not retry within the timeout or keeps going after it"""
    mocker.patch("esmigrate.internals.migration_lock.LOCK_POLL_INTERVAL", 0.01)
    attempts = AsyncMock(side_effect=[False, False, True])
    assert await poll(attempts, timeout=5)
    assert attempts.await_count == 3
    never = AsyncMock(return_value=False)
    assert not await poll(never, timeout=0)
    assert never.await_count == 1


@pytest.mark.parametrize(
    ("version", "settings"),
    [
        ((17, 2), {"idle_session_timeout": "120s"}),
        ((14, 0), {"idle_session_timeout": "120s"}),
        ((13, 9), {"tcp_keepalives_idle": "60", "tcp_keepalives_interval": "15", "tcp_keepalives_count": "4"}),
        (None, {"tcp_keepalives_idle": "60", "tcp_keepalives_interval": "15", "tcp_keepalives_count": "4"}),
    ],
)
def test_postgresql_lease_settings_by_version(version, settings):
    """Test fails if a server is not given the session timeout it supports, adding up to the lease"""
    assert postgresql_lease_settings(fake_conn(version=version)) == settings


def test_postgresql_lease_settings_follow_the_lease(mocker):
    """Test fails if the session timeout is not derived from the lease constant when it is read"""
    mocker.patch("esmigrate.internals.migration_lock.LOCK_LEASE_S", 8)
    assert postgresql_lease_settings(fake_conn()) == {"idle_session_timeout": "8s"}


@pytest.mark.parametrize("version", [(17, 0), (13, 0)])
async def test_postgresql_lock_acquires_and_releases(version):
    """Test fails if the lease does not start after the advisory lock is taken and end after it is released"""
    settings = postgresql_lease_settings(fake_conn(version=version))
    conn = fake_conn(True, *settings, True, *settings, version=version)
    await acquire_postgresql_lock(conn, 42, timeout=0)
    assert executed(conn) == [
        ("SELECT pg_try_advisory_lock(:key)", {"key": 42}),
        *(("SELECT set_config(:name, :value, false)", {"name": n, "value": v}) for n, v in settings.items()),
    ]
    conn.execute.reset_mock()
    await release_postgresql_lock(conn, 42)
    assert executed(conn) == [
        ("SELECT pg_advisory_unlock(:key)", {"key": 42}),
        *((f"RESET {name}",) for name in settings),
    ]


@pytest.mark.parametrize(("holder", "message"), [(4242, "by PostgreSQL backend pid 4242"), (None, "held$")])
async def test_postgresql_lock_reports_holder(holder, message):
    """Test fails if a busy advisory lock is not reported with the holding backend when known"""
    conn = fake_conn(False, holder)
    with pytest.raises(MigrationLockedError, match=message):
        await acquire_postgresql_lock(conn, -(2**40) - 7, timeout=0)
    assert conn.execute.await_args_list[1].args[1] == {"classid": 0xFFFFFEFF, "objid": 0xFFFFFFF9}
    assert conn.execute.await_count == 2


async def test_mysql_lock_acquires_and_releases():
    """Test fails if the lease does not start after GET_LOCK, with a rounded timeout, and end after RELEASE_LOCK"""
    conn = fake_conn(1, None, 1, None)
    await acquire_mysql_lock(conn, "esmigrate:x", timeout=1.2)
    await release_mysql_lock(conn, "esmigrate:x")
    assert executed(conn) == [
        ("SELECT GET_LOCK(:name, :timeout)", {"name": "esmigrate:x", "timeout": 2}),
        ("SET SESSION wait_timeout = :lease", {"lease": LOCK_LEASE_S}),
        ("SELECT RELEASE_LOCK(:name)", {"name": "esmigrate:x"}),
        ("SET SESSION wait_timeout = DEFAULT",),
    ]


@pytest.mark.parametrize(("acquired", "holder", "message"), [(0, 17, "by MySQL connection 17"), (None, None, "held$")])
async def test_mysql_lock_reports_holder(acquired, holder, message):
    """Test fails if a busy or failed GET_LOCK is not reported with the holding connection when known"""
    conn = fake_conn(acquired, holder)
    with pytest.raises(MigrationLockedError, match=message):
        await acquire_mysql_lock(conn, "esmigrate:x", timeout=0)
    assert conn.execute.await_count == 2


@pytest.mark.parametrize("holder", [4242, None])
async def test_postgresql_lock_holder_reads_the_granted_lock(holder):
    """Test fails if the holder of an advisory lock is not looked up by both halves of its key"""
    conn = fake_conn(holder)
    assert await postgresql_lock_holder(conn, -(2**40) - 7) == holder
    ((query, parameters),) = executed(conn)
    assert "FROM pg_locks WHERE locktype = 'advisory' AND granted" in query
    assert parameters == {"classid": 0xFFFFFEFF, "objid": 0xFFFFFFF9}


@pytest.mark.parametrize("holder", [17, None])
async def test_mysql_lock_holder_reads_the_named_lock(holder):
    """Test fails if the holder of a named lock is not looked up by its name"""
    conn = fake_conn(holder)
    assert await mysql_lock_holder(conn, "esmigrate:x") == holder
    assert executed(conn) == [("SELECT IS_USED_LOCK(:name)", {"name": "esmigrate:x"})]


@pytest.mark.parametrize(("value", "renewed"), [(1, True), (None, False)])
async def test_server_lock_renewal_queries_the_lock_session(value, renewed):
    """Test fails if a renewal does not query the lock connection or misreports its answer"""
    conn = fake_conn(value)
    assert await renew_server_lock(conn) is renewed
    assert executed(conn) == [("SELECT 1",)]


async def test_server_lock_renewal_propagates_database_errors():
    """Test fails if a renewal on a closed lock session hides the database error"""
    conn = fake_conn()
    conn.execute.side_effect = CLOSED
    with pytest.raises(OperationalError, match="connection is closed"):
        await renew_server_lock(conn)


async def test_sqlite_lock_is_held_and_released(db_url):
    """Test fails if the SQLite lock row is not present while held and removed afterwards"""
    async with DBManager.connect(db_url) as db:
        async with db.lock():
            rows = await lock_rows(db)
            assert [(row["namespace"], row["owner_host"], row["owner_pid"]) for row in rows] == [
                ("default", socket.gethostname(), os.getpid())
            ]
        assert await lock_rows(db) == []


async def test_sqlite_lock_fails_immediately_when_held(db_url):
    """Test fails if a second holder is not rejected with the holder's host, pid and time"""
    message = rf"held by {socket.gethostname()} pid {os.getpid()}, last renewed at 20\d\d-\d\d-\d\dT[\d:]+Z$"
    async with DBManager.connect(db_url) as first, DBManager.connect(db_url) as second, first.lock():
        with pytest.raises(MigrationLockedError, match=message):
            async with second.lock(timeout=0):
                pass


async def test_sqlite_lock_is_per_namespace(db_url):
    """Test fails if namespaces block each other"""
    async with (
        DBManager.connect(db_url, namespace="alpha") as alpha,
        DBManager.connect(db_url, namespace="beta") as beta,
        alpha.lock(),
        beta.lock(timeout=0),
    ):
        assert len(await lock_rows(alpha)) == 2


async def test_sqlite_lock_waits_for_release(db_url, mocker):
    """Test fails if a waiter does not get the lock once the holder releases it within the timeout"""
    mocker.patch("esmigrate.internals.migration_lock.LOCK_POLL_INTERVAL", 0.05)
    async with DBManager.connect(db_url) as first, DBManager.connect(db_url) as second:
        released = asyncio.Event()

        async def hold():
            async with first.lock():
                await asyncio.sleep(0.2)
            released.set()

        holder = asyncio.create_task(hold())
        await asyncio.sleep(0.05)
        async with second.lock(timeout=5):
            assert released.is_set()
        await holder


async def test_sqlite_lock_takes_over_stale_lock_on_same_host(db_url):
    """Test fails if a lock left by a dead process on this host is not taken over"""
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, socket.gethostname(), dead_pid())
        async with db.lock(timeout=0):
            assert [row["owner_pid"] for row in await lock_rows(db)] == [os.getpid()]


@pytest.mark.parametrize("owner", ["other-host", "same-host-live"])
async def test_sqlite_lock_respects_live_or_remote_holders(db_url, owner):
    """Test fails if a lock renewed within the lease by another host or a live local process is taken over"""
    host, pid = ("other-host", dead_pid()) if owner == "other-host" else (socket.gethostname(), 1)
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, host, pid, age=FRESH)
        with pytest.raises(MigrationLockedError, match=f"held by {host} pid {pid}"):
            async with db.lock(timeout=0):
                pass


@pytest.mark.parametrize("owner", ["other-host", "same-host-live"])
async def test_sqlite_lock_takes_over_expired_lock(db_url, owner):
    """Test fails if a lock that was not renewed within the lease is not taken over from any holder"""
    host, pid = ("other-host", 99) if owner == "other-host" else (socket.gethostname(), 1)
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, host, pid, age=EXPIRED)
        async with db.lock(timeout=0):
            rows = await lock_rows(db)
            assert [(row["owner_host"], row["owner_pid"]) for row in rows] == [(socket.gethostname(), os.getpid())]


async def test_sqlite_lock_keeps_lock_renewed_during_takeover(db_url, mocker):
    """Test fails if a holder that renews between the stale check and the takeover loses its lock"""
    path = make_url(db_url).database
    assert path is not None

    def renew_after_check(host, pid, renewed_at):
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE esm_schema_lock SET acquired_at = '2099-01-01 00:00:00.000000'")
        return True

    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, "other-host", 99, age=EXPIRED)
        mocker.patch("esmigrate.internals.migration_lock.is_stale", side_effect=renew_after_check)
        with pytest.raises(MigrationLockedError, match="held by other-host pid 99, last renewed at 20"):
            async with db.lock(timeout=0):
                pass
        rows = await lock_rows(db)
        assert [(row["owner_host"], row["acquired_at"].year) for row in rows] == [("other-host", 2099)]


async def test_sqlite_lock_renewal_updates_only_its_own_row(db_url):
    """Test fails if a renewal does not move the time of its own row or touches another namespace"""
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, socket.gethostname(), os.getpid(), namespace="other", age=EXPIRED)
        await insert_lock_row(db, socket.gethostname(), os.getpid(), age=EXPIRED)
        before = datetime.now(UTC)
        assert await renew_sqlite_lock(db._engine, "default") is True
        renewed = {row["namespace"]: row["acquired_at"] for row in await lock_rows(db)}
        assert before <= renewed["default"] <= datetime.now(UTC)
        assert renewed["other"] < before


@pytest.mark.parametrize("owner", [None, "other-host", "other-pid"])
async def test_sqlite_lock_renewal_reports_lost_lock(db_url, owner):
    """Test fails if renewing a lock that is gone or was taken over succeeds or changes the new holder's row"""
    async with DBManager.connect(db_url) as db:
        async with db.lock():
            pass
        if owner:
            host, pid = ("other-host", os.getpid()) if owner == "other-host" else (socket.gethostname(), 1)
            await insert_lock_row(db, host, pid, age=FRESH)
        rows = await lock_rows(db)
        assert await renew_sqlite_lock(db._engine, "default") is False
        assert await lock_rows(db) == rows


async def test_sqlite_lock_reports_unknown_holder_when_row_vanishes(db_url, mocker):
    """Test fails if a lock row disappearing between attempts is not reported cleanly"""
    mocker.patch("esmigrate.internals.migration_lock.try_insert_sqlite_lock", AsyncMock(return_value=False))
    async with DBManager.connect(db_url) as db:
        with pytest.raises(MigrationLockedError, match="held by None pid None, last renewed at unknown"):
            async with db.lock(timeout=0):
                pass


async def test_sqlite_release_keeps_other_holders_rows(db_url):
    """Test fails if releasing removes a lock row owned by another process"""
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, "other-host", 99, namespace="other")
        async with db.lock():
            pass
        assert [row["namespace"] for row in await lock_rows(db)] == ["other"]


async def test_force_unlock_removes_stuck_sqlite_lock(db_url):
    """Test fails if force_unlock does not remove a stuck lock and report whether one existed"""
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, "other-host", 99)
        assert await db.force_unlock() is True
        assert await db.force_unlock() is False
        async with db.lock(timeout=0):
            pass


async def test_sqlite_lock_check_does_not_create_the_table(db_url):
    """Test fails if checking a database that was never locked fails or creates the lock table"""
    async with DBManager.connect(db_url) as db:
        assert await db.is_locked() is False
        async with db._engine.connect() as conn:
            assert not await conn.run_sync(lambda sync_conn: inspect(sync_conn).has_table(LOCK_TABLE.name))


async def test_sqlite_lock_check_follows_the_lock(db_url):
    """Test fails if the lock is not reported exactly while it is held, or is reported for another namespace"""
    async with DBManager.connect(db_url) as db, DBManager.connect(db_url, namespace="other") as other:
        async with db.lock():
            assert await db.is_locked() is True
            assert await other.is_locked() is False
        assert await db.is_locked() is False


@pytest.mark.parametrize(
    ("host", "age", "held"),
    [("other-host", FRESH, True), ("other-host", EXPIRED, False), ("local", FRESH, False)],
)
async def test_sqlite_lock_check_ignores_stale_holders(db_url, host, age, held):
    """Test fails if an expired or dead holder counts as running, or if the check changes the lock row"""
    host = socket.gethostname() if host == "local" else host
    async with DBManager.connect(db_url) as db:
        await insert_lock_row(db, host, dead_pid(), age=age)
        before = await lock_rows(db)
        assert await sqlite_lock_held(db._engine, "default") is held
        assert await lock_rows(db) == before


def fake_engine(dialect, conn):
    engine = MagicMock()
    engine.dialect.name = dialect
    engine.url.database = "appdb"
    conn.execution_options = AsyncMock(return_value=conn)
    conn.invalidate = AsyncMock()
    conn.dialect.name = dialect

    @contextlib.asynccontextmanager
    async def connect():
        yield conn

    engine.connect = connect
    return engine


@pytest.mark.parametrize(
    ("dialect", "schema", "values", "acquire", "release", "argument"),
    [
        ("postgresql", None, ["public"], "acquire_postgresql_lock", "release_postgresql_lock", "appdb:public:billing"),
        ("postgresql", "tenant", [], "acquire_postgresql_lock", "release_postgresql_lock", "appdb:tenant:billing"),
        ("mysql", None, [], "acquire_mysql_lock", "release_mysql_lock", "appdb:appdb:billing"),
    ],
)
async def test_db_manager_lock_dispatches_by_dialect(mocker, dialect, schema, values, acquire, release, argument):
    """Test fails if server databases do not lock on an autocommit connection with a schema-aware key"""
    conn = fake_conn(*values)
    acquire_mock = mocker.patch(f"esmigrate.internals.db_manager.{acquire}", AsyncMock())
    release_mock = mocker.patch(f"esmigrate.internals.db_manager.{release}", AsyncMock())
    db = DBManager(fake_engine(dialect, conn), namespace="billing", schema=schema)
    async with db.lock(timeout=3):
        acquire_mock.assert_awaited_once()
        release_mock.assert_not_awaited()
    release_mock.assert_awaited_once()
    conn.execution_options.assert_awaited_once_with(isolation_level="AUTOCOMMIT")
    expected = postgresql_lock_key(argument) if dialect == "postgresql" else mysql_lock_name(argument)
    assert acquire_mock.await_args.args[1:] == (expected, 3)


@pytest.mark.parametrize(
    ("dialect", "schema", "values", "function", "identity"),
    [
        ("postgresql", None, ["public"], "postgresql_lock_holder", "appdb:public:billing"),
        ("postgresql", "tenant", [], "postgresql_lock_holder", "appdb:tenant:billing"),
        ("mysql", None, [], "mysql_lock_holder", "appdb:appdb:billing"),
    ],
)
@pytest.mark.parametrize("holder", [17, None])
async def test_server_lock_check_uses_the_key_of_the_lock(mocker, dialect, schema, values, function, identity, holder):
    """Test fails if the check looks for another key than lock() takes or misreports whether it has a holder"""
    conn = fake_conn(*values)
    find_holder = mocker.patch(f"esmigrate.internals.db_manager.{function}", AsyncMock(return_value=holder))
    db = DBManager(fake_engine(dialect, conn), namespace="billing", schema=schema)
    assert await db.is_locked() is (holder is not None)
    expected = postgresql_lock_key(identity) if dialect == "postgresql" else mysql_lock_name(identity)
    find_holder.assert_awaited_once()
    assert find_holder.await_args is not None
    assert find_holder.await_args.args[1:] == (expected,)


async def test_db_manager_lock_rejects_unsupported_dialect():
    """Test fails if a database without lock support is used without an error"""
    db = DBManager(fake_engine("mssql", fake_conn()))
    with pytest.raises(InvalidDBConnectionError, match="not supported for mssql"):
        async with db.lock():
            pass


async def test_lock_check_rejects_unsupported_dialect():
    """Test fails if the lock check runs on a database without lock support"""
    db = DBManager(fake_engine("mssql", fake_conn()))
    with pytest.raises(InvalidDBConnectionError, match="not supported for mssql"):
        await db.is_locked()


async def test_force_unlock_is_not_applicable_to_server_databases():
    """Test fails if force_unlock claims to act on advisory locks"""
    assert await DBManager(fake_engine("postgresql", fake_conn())).force_unlock() is None


async def test_heartbeat_renews_until_stopped(lock_timing):
    """Test fails if the heartbeat does not keep renewing the lock or goes on after it is stopped"""
    lock_timing()
    renew = AsyncMock(return_value=True)
    heartbeat = LockHeartbeat(renew)
    task = asyncio.create_task(heartbeat.run())
    await wait_until(lambda: renew.await_count >= 3)
    heartbeat.stop()
    await asyncio.wait_for(task, 1)
    count = renew.await_count
    await asyncio.sleep(0.06)
    assert renew.await_count == count
    assert not heartbeat.lost


async def test_heartbeat_stops_without_waiting_for_the_next_renewal():
    """Test fails if ending a run waits for the heartbeat interval or renews once more"""
    renew = AsyncMock(return_value=True)
    heartbeat = LockHeartbeat(renew)
    task = asyncio.create_task(heartbeat.run())
    await asyncio.sleep(0)
    heartbeat.stop()
    await asyncio.wait_for(task, 1)
    renew.assert_not_awaited()


async def hang():
    await asyncio.Event().wait()


@pytest.mark.parametrize("failure", [[False, True], [CLOSED, True], [OSError("network"), True], hang])
async def test_heartbeat_loses_the_lock_on_the_first_failed_renewal(lock_timing, failure):
    """Test fails if a refused, failing or hanging renewal is raised, retried or not reported as a lost lock"""
    lock_timing()
    renew = AsyncMock(side_effect=failure)
    heartbeat = LockHeartbeat(renew)
    assert not heartbeat.lost
    await asyncio.wait_for(heartbeat.run(), 5)
    assert heartbeat.lost
    assert renew.await_count == 1


async def test_heartbeat_lets_a_renewal_finish_when_stopped(lock_timing):
    """Test fails if stopping the heartbeat interrupts a query on the lock connection"""
    lock_timing(heartbeat=0.5)
    started, answered = asyncio.Event(), asyncio.Event()

    async def renew():
        started.set()
        await answered.wait()
        return True

    heartbeat = LockHeartbeat(renew)
    task = asyncio.create_task(heartbeat.run())
    await asyncio.wait_for(started.wait(), 5)
    heartbeat.stop()
    await asyncio.sleep(0.02)
    assert not task.done()
    answered.set()
    await asyncio.wait_for(task, 1)
    assert not heartbeat.lost


async def test_heartbeat_loses_the_lock_when_the_lease_runs_out(lock_timing):
    """Test fails if a process that was frozen for longer than the lease still counts as the holder"""
    lock_timing(heartbeat=30, lease=0.05)
    heartbeat = LockHeartbeat(AsyncMock(return_value=True))
    assert not heartbeat.lost
    await asyncio.sleep(0.1)
    assert heartbeat.lost


async def test_heartbeat_counts_the_lease_from_the_start_of_a_renewal(lock_timing):
    """Test fails if the time a slow renewal takes is added to the lease"""
    lock_timing(heartbeat=0.3, lease=0.1)
    started = asyncio.Event()

    async def renew():
        started.set()
        await asyncio.sleep(0.2)
        return True

    heartbeat = LockHeartbeat(renew)
    task = asyncio.create_task(heartbeat.run())
    await asyncio.wait_for(started.wait(), 5)
    heartbeat.stop()
    await asyncio.wait_for(task, 5)
    assert heartbeat.lost


async def test_lock_outlives_the_lease_while_held(db_url, lock_timing):
    """Test fails if a run that takes longer than the lease loses its lock to another run"""
    lock_timing(heartbeat=0.5, lease=1.5)
    async with DBManager.connect(db_url) as first, DBManager.connect(db_url) as second:
        async with first.lock():
            await asyncio.sleep(2)
            with pytest.raises(MigrationLockedError, match="Migration lock is held by"):
                async with second.lock(timeout=0):
                    pass
            await record(first)
        async with second.lock(timeout=0):
            pass


@pytest.mark.parametrize("error", [None, ValueError])
async def test_lock_heartbeat_ends_with_the_block(db_url, error):
    """Test fails if the heartbeat does not run while the lock is held or outlives the block"""
    async with DBManager.connect(db_url) as db:
        before = asyncio.all_tasks()
        with pytest.raises(error) if error else contextlib.nullcontext():
            async with db.lock():
                assert len(asyncio.all_tasks() - before) == 1
                if error:
                    raise error
        assert asyncio.all_tasks() == before
        assert await lock_rows(db) == []


async def test_start_run_fails_after_the_lock_is_lost(db_url, lock_timing):
    """Test fails if a script starts or is recorded after another run took the lock, or if its lock is removed"""
    lock_timing()
    async with DBManager.connect(db_url) as db:
        async with db.lock():
            run = await db.start_run(Direction.UP, migration("1.0"))
            execute(db_url, TAKE_OVER)
            await wait_until(lambda: db._heartbeat is not None and db._heartbeat.lost)
            await db.finish_run(run, True, 5, "")
            with pytest.raises(MigrationLockedError, match="Migration lock was lost, check for other runs"):
                await db.start_run(Direction.UP, migration("1.1"))
        assert [row[1:5] for row in state_rows(db_url)] == [(1, 0, 1, 1)]
        assert len(history_rows(db_url)) == 1
        assert [row["owner_host"] for row in await lock_rows(db)] == ["other-host"]


async def test_start_run_fails_when_the_process_was_frozen(db_url, lock_timing):
    """Test fails if a process that wakes up after the lease starts a script before its next heartbeat"""
    lock_timing(heartbeat=30, lease=0.1)
    async with DBManager.connect(db_url) as db, db.lock():
        await asyncio.sleep(0.15)
        with pytest.raises(MigrationLockedError, match="Migration lock was lost"):
            await db.start_run(Direction.UP, migration("1.0"))
        assert state_rows(db_url) == history_rows(db_url) == []


LOCK_FUNCTIONS = [
    ("sqlite", "acquire_sqlite_lock", "renew_sqlite_lock", "release_sqlite_lock"),
    ("postgresql", "acquire_postgresql_lock", "renew_server_lock", "release_postgresql_lock"),
    ("mysql", "acquire_mysql_lock", "renew_server_lock", "release_mysql_lock"),
]


def mocked_lock(mocker, dialect, acquire, renew, release, renewed=True):
    conn = fake_conn()
    mocker.patch(f"esmigrate.internals.db_manager.{acquire}", AsyncMock())
    renew_mock = mocker.patch(f"esmigrate.internals.db_manager.{renew}", AsyncMock(return_value=renewed))
    release_mock = mocker.patch(f"esmigrate.internals.db_manager.{release}", AsyncMock())
    return DBManager(fake_engine(dialect, conn), schema="tenant"), conn, renew_mock, release_mock


@pytest.mark.parametrize("names", LOCK_FUNCTIONS)
@pytest.mark.parametrize("renewed", [True, False])
async def test_lock_is_released_unless_it_was_lost(mocker, lock_timing, names, renewed):
    """Test fails if a database is not renewed with its own query, or a lost lock is released or its session reused"""
    lock_timing()
    db, conn, renew, release = mocked_lock(mocker, *names, renewed=renewed)
    async with db.lock():
        await wait_until(lambda: renew.await_count >= 1)
        await asyncio.sleep(0)
        release.assert_not_awaited()
    assert release.await_count == int(renewed)
    assert conn.invalidate.await_count == int(not renewed and names[0] != "sqlite")


@pytest.mark.parametrize("names", LOCK_FUNCTIONS)
async def test_lock_is_released_after_a_renewal_in_progress(mocker, lock_timing, names):
    """Test fails if leaving the block interrupts a renewal or releases the lock before it finishes"""
    lock_timing(heartbeat=0.3)
    db, _, renew, release = mocked_lock(mocker, *names)
    started = asyncio.Event()
    events = []

    async def slow_renewal(*_):
        started.set()
        await asyncio.sleep(0.05)
        events.append("renewed")
        return True

    renew.side_effect = slow_renewal
    release.side_effect = lambda *_: events.append("released")
    async with db.lock():
        await asyncio.wait_for(started.wait(), 5)
    assert events == ["renewed", "released"]


@pytest.mark.parametrize("names", LOCK_FUNCTIONS)
@pytest.mark.parametrize("error", [None, ValueError])
async def test_lock_release_errors_are_ignored(mocker, names, error):
    """Test fails if a session the server closed hides the original error or fails a finished run"""
    db, conn, _, release = mocked_lock(mocker, *names)
    release.side_effect = CLOSED
    with pytest.raises(error) if error else contextlib.nullcontext():
        async with db.lock():
            if error:
                raise error
    release.assert_awaited_once()
    assert conn.invalidate.await_count == int(names[0] != "sqlite")
