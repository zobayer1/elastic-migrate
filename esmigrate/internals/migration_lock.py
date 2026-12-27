import asyncio
import hashlib
import math
import os
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    Column,
    ColumnElement,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    delete,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from esmigrate.exceptions import MigrationLockedError
from esmigrate.models import UTCDateTime

TCP_KEEPALIVE_COUNT = 4
LOCK_LEASE_S = 120
LOCK_HEARTBEAT_S = 30
LOCK_POLL_INTERVAL = 0.5
LOCK_METADATA = MetaData()
LOCK_TABLE = Table(
    "esm_schema_lock",
    LOCK_METADATA,
    Column("namespace", String(64), primary_key=True),
    Column("owner_host", String(255), nullable=False),
    Column("owner_pid", Integer, nullable=False),
    Column("acquired_at", UTCDateTime, nullable=False),
)


class LockHeartbeat:
    """Background renewal of a held migration lock"""

    def __init__(self, renew: Callable[[], Awaitable[bool]]) -> None:
        self._renew = renew
        self._renewed_at = datetime.now(UTC)
        self._stopped = asyncio.Event()
        self._failed = False

    async def _beat(self) -> None:
        """Renew the lock once, treating any failure as a lost lock"""
        now = datetime.now(UTC)
        try:
            async with asyncio.timeout(LOCK_HEARTBEAT_S):
                renewed = await self._renew()
        except Exception:
            renewed = False
        if renewed:
            self._renewed_at = now
        else:
            self._failed = True

    async def run(self) -> None:
        """Renew the lock at every interval until stopped or lost"""
        while not self._failed:
            try:
                async with asyncio.timeout(LOCK_HEARTBEAT_S):
                    await self._stopped.wait()
                return
            except TimeoutError:
                await self._beat()

    def stop(self) -> None:
        """End the heartbeat after any renewal in progress"""
        self._stopped.set()

    @property
    def lost(self) -> bool:
        """Whether a renewal failed or the lease ran out"""
        return self._failed or (datetime.now(UTC) - self._renewed_at > timedelta(seconds=LOCK_LEASE_S))


def lock_digest(identity: str) -> bytes:
    """Hash a lock identity"""
    return hashlib.sha256(f"esmigrate:{identity}".encode()).digest()


def postgresql_lock_key(identity: str) -> int:
    """Derive the signed 64-bit PostgreSQL advisory lock key"""
    return int.from_bytes(lock_digest(identity)[:8], "big", signed=True)


def mysql_lock_name(identity: str) -> str:
    """Derive a MySQL lock name within its 64-character limit"""
    return f"esmigrate:{lock_digest(identity).hex()[:54]}"


def process_exists(pid: int) -> bool:
    """Tell whether a process is running, assuming it is on Windows"""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_stale(host: str, pid: int, renewed_at: datetime) -> bool:
    """Tell whether a holder let its lease expire or died on this host"""
    if datetime.now(UTC) - renewed_at > timedelta(seconds=LOCK_LEASE_S):
        return True
    return host == socket.gethostname() and not process_exists(pid)


def own_lock_filter(namespace: str) -> ColumnElement[bool]:
    """Return the condition that selects the lock row of this process"""
    return and_(
        LOCK_TABLE.c.namespace == namespace,
        LOCK_TABLE.c.owner_host == socket.gethostname(),
        LOCK_TABLE.c.owner_pid == os.getpid(),
    )


def postgresql_lease_settings(conn: AsyncConnection) -> dict[str, str]:
    """Return the session settings that end a silent lock session after the lease"""
    if (conn.dialect.server_version_info or ()) >= (14,):
        return {"idle_session_timeout": f"{LOCK_LEASE_S}s"}
    return {
        "tcp_keepalives_idle": f"{max(1, LOCK_LEASE_S // 2)}",
        "tcp_keepalives_interval": f"{max(1, LOCK_LEASE_S // 8)}",
        "tcp_keepalives_count": f"{TCP_KEEPALIVE_COUNT}",
    }


async def postgresql_lock_holder(conn: AsyncConnection, key: int) -> int | None:
    """Return the backend pid that holds the advisory lock, if any"""
    return (
        await conn.execute(
            text(
                "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND classid = :classid AND objid = :objid"
            ),
            {"classid": (key >> 32) & 0xFFFFFFFF, "objid": key & 0xFFFFFFFF},
        )
    ).scalar()


async def mysql_lock_holder(conn: AsyncConnection, name: str) -> int | None:
    """Return the connection ID that holds the named lock, if any"""
    return (await conn.execute(text("SELECT IS_USED_LOCK(:name)"), {"name": name})).scalar()


async def sqlite_lock_held(engine: AsyncEngine, namespace: str) -> bool:
    """Return whether a non-stale SQLite lock row exists for the namespace"""
    async with engine.connect() as conn:
        exists = await conn.run_sync(lambda sync_conn: inspect(sync_conn).has_table(LOCK_TABLE.name))
        if not exists:
            return False

        row = (
            await conn.execute(
                select(
                    LOCK_TABLE.c.owner_host,
                    LOCK_TABLE.c.owner_pid,
                    LOCK_TABLE.c.acquired_at,
                ).where(LOCK_TABLE.c.namespace == namespace)
            )
        ).first()
        if row is None:
            return False

    return not is_stale(row.owner_host, row.owner_pid, row.acquired_at)


async def renew_server_lock(conn: AsyncConnection) -> bool:
    """Renew the lease of the lock session with a query"""
    return (await conn.execute(text("SELECT 1"))).scalar() == 1


async def poll(attempt: Callable[[], Awaitable[bool]], timeout: float) -> bool:
    """Retry an attempt until it succeeds or the timeout passes"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if await attempt():
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(LOCK_POLL_INTERVAL, remaining))


async def acquire_postgresql_lock(conn: AsyncConnection, key: int, timeout: float) -> None:
    """Take the PostgreSQL advisory lock, apply lease settings, or name the holder on timeout"""

    async def attempt() -> bool:
        return bool((await conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})).scalar())

    if not await poll(attempt, timeout):
        holder = await postgresql_lock_holder(conn, key)
        detail = f" by PostgreSQL backend pid {holder}" if holder is not None else ""
        raise MigrationLockedError(f"Migration lock is held{detail}")

    for name, value in postgresql_lease_settings(conn).items():
        await conn.execute(
            text("SELECT set_config(:name, :value, false)"),
            {"name": name, "value": value},
        )


async def release_postgresql_lock(conn: AsyncConnection, key: int) -> None:
    """Release the PostgreSQL advisory lock and reset its lease settings"""
    await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
    for name in postgresql_lease_settings(conn):
        await conn.execute(text(f"RESET {name}"))


async def acquire_mysql_lock(conn: AsyncConnection, name: str, timeout: float) -> None:
    """Take the MySQL named lock and start its lease, naming the holder on timeout"""
    acquired = (
        await conn.execute(text("SELECT GET_LOCK(:name, :timeout)"), {"name": name, "timeout": math.ceil(timeout)})
    ).scalar()
    if acquired != 1:
        holder = await mysql_lock_holder(conn, name)
        detail = f" by MySQL connection {holder}" if holder is not None else ""
        raise MigrationLockedError(f"Migration lock is held{detail}")
    await conn.execute(
        text("SET SESSION wait_timeout = :lease"),
        {"lease": LOCK_LEASE_S},
    )


async def release_mysql_lock(conn: AsyncConnection, name: str) -> None:
    """Release the MySQL named lock and reset its lease"""
    await conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
    await conn.execute(text("SET SESSION wait_timeout = DEFAULT"))


async def try_insert_sqlite_lock(engine: AsyncEngine, namespace: str, host: str, pid: int) -> bool:
    """Try to insert the SQLite lock row, returning False when it is held"""
    try:
        async with engine.begin() as conn:
            await conn.execute(
                insert(LOCK_TABLE).values(
                    namespace=namespace, owner_host=host, owner_pid=pid, acquired_at=datetime.now(UTC)
                )
            )
    except IntegrityError:
        return False
    return True


async def acquire_sqlite_lock(engine: AsyncEngine, namespace: str, timeout: float) -> None:
    """Take the SQLite lock row, taking over stale rows and naming the holder on timeout"""
    host, pid = socket.gethostname(), os.getpid()
    async with engine.begin() as conn:
        await conn.run_sync(LOCK_METADATA.create_all)
    holder: dict[str, object] = {}

    async def attempt() -> bool:
        if await try_insert_sqlite_lock(engine, namespace, host, pid):
            return True
        async with engine.begin() as conn:
            query = select(LOCK_TABLE).where(LOCK_TABLE.c.namespace == namespace)
            row = (await conn.execute(query)).mappings().first()
            holder.update(row or {})
            if row is None or not is_stale(row["owner_host"], row["owner_pid"], row["acquired_at"]):
                return False
            await conn.execute(
                delete(LOCK_TABLE).where(
                    LOCK_TABLE.c.namespace == namespace,
                    LOCK_TABLE.c.owner_host == row["owner_host"],
                    LOCK_TABLE.c.owner_pid == row["owner_pid"],
                    LOCK_TABLE.c.acquired_at == row["acquired_at"],
                )
            )
        return await try_insert_sqlite_lock(engine, namespace, host, pid)

    if not await poll(attempt, timeout):
        renewed_at = holder.get("acquired_at")
        stamp = renewed_at.strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(renewed_at, datetime) else "unknown"
        raise MigrationLockedError(
            f"Migration lock is held by {holder.get('owner_host')} pid {holder.get('owner_pid')}, "
            f"last renewed at {stamp}"
        )


async def renew_sqlite_lock(engine: AsyncEngine, namespace: str) -> bool:
    """Renew the lease of this process, returning False when the lock was lost"""
    now = datetime.now(UTC)
    async with engine.begin() as conn:
        query = update(LOCK_TABLE).where(own_lock_filter(namespace)).values(acquired_at=now)
        result = await conn.execute(query)
    return result.rowcount > 0


async def release_sqlite_lock(engine: AsyncEngine, namespace: str) -> None:
    """Delete the SQLite lock row of this process"""
    async with engine.begin() as conn:
        await conn.execute(delete(LOCK_TABLE).where(own_lock_filter(namespace)))


async def force_release_sqlite_lock(engine: AsyncEngine, namespace: str) -> bool:
    """Delete the SQLite lock row of the namespace, whoever holds it"""
    async with engine.begin() as conn:
        await conn.run_sync(LOCK_METADATA.create_all)
        result = await conn.execute(delete(LOCK_TABLE).where(LOCK_TABLE.c.namespace == namespace))
    return result.rowcount > 0
