import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from esmigrate.exceptions import Errors
from esmigrate.internals import DBManager, migration_lock, version_statuses
from tests.integration.conftest import PROFILE
from tests.integration.test_migrations import CREATE_INDEX, doc_count, versions, write_schemas

CREATE_DOCUMENT = """PUT /{index}/_create/1?refresh=true
{"user": "alice"}
"""

HOLDER = """
import asyncio, sys
from esmigrate.internals import DBManager

async def main():
    async with DBManager.connect(sys.argv[1]) as db, db.lock():
        print("locked", flush=True)
        await asyncio.get_running_loop().run_in_executor(None, sys.stdin.read)

asyncio.run(main())
"""

SHORT_LEASE_S = 3
SHORT_HEARTBEAT_S = 1
UPGRADE = "from esmigrate.cli import main; main()"
SHORT_LEASE_UPGRADE = f"""
from esmigrate.internals import migration_lock

migration_lock.LOCK_LEASE_S = {SHORT_LEASE_S}
migration_lock.LOCK_HEARTBEAT_S = {SHORT_HEARTBEAT_S}
{UPGRADE}
"""


class GatedElasticsearch(ThreadingHTTPServer):
    """Proxy that holds every request to Elasticsearch until the gate opens"""

    daemon_threads = True

    def __init__(self, es_url):
        super().__init__(("127.0.0.1", 0), GatedRequest)
        self.es_url = es_url
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests = []
        self.received = threading.Event()
        self.gate = threading.Event()


class GatedRequest(BaseHTTPRequestHandler):
    def forward(self):
        server = self.server
        assert isinstance(server, GatedElasticsearch)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        server.requests.append(f"{self.command} {self.path}")
        server.received.set()
        server.gate.wait()
        headers = {"Content-Type": self.headers.get("Content-Type", "application/json")}
        response = httpx.request(self.command, f"{server.es_url}{self.path}", content=body, headers=headers, timeout=30)
        with suppress(ConnectionError):
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers["Content-Type"])
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

    do_PUT = do_POST = forward

    def log_message(self, format, *args):
        pass


@pytest.fixture
def gated_es(es_url, es_index):
    """pytest fixture for an Elasticsearch that answers only after its gate opens"""
    server = GatedElasticsearch(es_url)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.gate.set()
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture
def isolated_env(tmp_path):
    """pytest fixture for subprocess environments that only see the integration config file"""
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    return env


@pytest.fixture
def lock_holder(db_url, isolated_env):
    """pytest fixture for a separate process that holds the migration lock until released"""
    processes = []

    def start():
        process = subprocess.Popen(
            [sys.executable, "-c", HOLDER, db_url],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=isolated_env,
        )
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        processes.append(process)
        return process

    yield start
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None and not stream.closed:
                stream.close()


def release(process):
    assert process.stdin is not None
    process.stdin.close()
    assert process.wait(timeout=30) == 0


def start_upgrade(tmp_path, env, code=UPGRADE):
    return subprocess.Popen(
        [sys.executable, "-c", code, "--profile", PROFILE, "upgrade"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


@pytest.fixture
def interrupted_upgrade(profile, schema_dir, es_index, gated_es, tmp_path, isolated_env):
    """pytest fixture for an upgrade process whose first of two scripts waits for Elasticsearch"""
    write_schemas(schema_dir, es_index, {"V1_0__create.esm": CREATE_INDEX, "V1_1__document.esm": CREATE_DOCUMENT})
    processes = []

    def start(code=UPGRADE):
        profile(elastic_host=gated_es.url)
        process = start_upgrade(tmp_path, isolated_env, code)
        processes.append(process)
        assert gated_es.received.wait(timeout=30)
        profile(lock_timeout=30)
        return process

    yield start
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.communicate()


def test_lock_held_by_another_process_blocks_upgrade(esmigrate, schema_dir, es, es_index, stored_rows, lock_holder):
    """Test fails if upgrade runs while another process holds the lock, or stays blocked after release"""
    write_schemas(schema_dir, es_index, {"V1_0__create.esm": CREATE_INDEX})
    holder = lock_holder()
    result = esmigrate("upgrade")
    assert result.exit_code == Errors.ERR_DB_LOCKED, result.output
    assert "Migration lock is held" in result.output
    assert stored_rows() == []
    release(holder)
    result = esmigrate("upgrade")
    assert result.exit_code == 0, result.output
    assert versions(stored_rows()) == [("1.0", True)]


def test_concurrent_upgrades_apply_each_script_once(
    profile, schema_dir, es, es_index, stored_rows, lock_holder, tmp_path, isolated_env
):
    """Test fails if two upgrades racing for the lock both apply scripts or either one fails"""
    write_schemas(schema_dir, es_index, {"V1_0__create.esm": CREATE_INDEX, "V1_1__document.esm": CREATE_DOCUMENT})
    profile(lock_timeout=60)
    holder = lock_holder()
    runs = [start_upgrade(tmp_path, isolated_env) for _ in range(2)]
    release(holder)
    outputs = [run.communicate(timeout=120)[0] for run in runs]
    assert [run.returncode for run in runs] == [0, 0], outputs
    assert sum("Schema database upgraded to 1.1" in output for output in outputs) == 1
    assert sum("nothing to do" in output for output in outputs) == 1
    assert versions(stored_rows()) == [("1.0", True), ("1.1", True)]
    assert doc_count(es, es_index) == 1


def test_lock_of_killed_process_does_not_block(esmigrate, schema_dir, es, es_index, lock_holder):
    """Test fails if a lock left by a killed process blocks later runs"""
    write_schemas(schema_dir, es_index, {"V1_0__create.esm": CREATE_INDEX})
    holder = lock_holder()
    holder.send_signal(signal.SIGKILL)
    holder.wait()
    result = esmigrate("upgrade")
    assert result.exit_code == 0, result.output


def test_killed_upgrade_frees_the_lock_before_its_lease_ends(esmigrate, stored_rows, interrupted_upgrade):
    """Test fails if the lock of an upgrade killed during a script is held until the lease ends"""
    process = interrupted_upgrade()
    process.send_signal(signal.SIGKILL)
    process.wait()
    result = esmigrate("upgrade")
    assert result.exit_code == Errors.ERR_DB_IN_ERROR_STATE, result.output
    assert "Version 1.0 was interrupted" in result.output
    assert versions(stored_rows()) == [("1.0", None)]


def test_frozen_upgrade_loses_the_lock_and_stops(
    esmigrate, profile, es, es_index, stored_rows, gated_es, interrupted_upgrade, monkeypatch
):
    """Test fails if a live upgrade loses the lock, a frozen one keeps it, or it starts a script after waking up"""
    monkeypatch.setattr(migration_lock, "LOCK_LEASE_S", SHORT_LEASE_S)
    process = interrupted_upgrade(SHORT_LEASE_UPGRADE)
    time.sleep(2 * SHORT_LEASE_S)
    profile(lock_timeout=0)
    result = esmigrate("upgrade")
    assert result.exit_code == Errors.ERR_DB_LOCKED, result.output

    process.send_signal(signal.SIGSTOP)
    profile(lock_timeout=30)
    result = esmigrate("upgrade")
    assert result.exit_code == Errors.ERR_DB_IN_ERROR_STATE, result.output
    assert "Version 1.0 was interrupted" in result.output

    process.send_signal(signal.SIGCONT)
    gated_es.gate.set()
    output = process.communicate(timeout=30)[0]
    assert process.returncode == Errors.ERR_DB_LOCKED, output
    assert "Migration lock was lost" in output
    assert versions(stored_rows()) == [("1.0", True)]
    assert gated_es.requests == [f"PUT /{es_index}"]

    result = esmigrate("upgrade")
    assert result.exit_code == 0, result.output
    assert versions(stored_rows()) == [("1.0", True), ("1.1", True)]
    assert doc_count(es, es_index) == 1


async def wait_until_unlocked(db):
    async with asyncio.timeout(10):
        while await db.is_locked():
            await asyncio.sleep(0.1)


async def test_lock_check_follows_another_process(db_url, lock_holder):
    """Test fails if a lock held by another process is missed, reported after it ends or taken by the check"""
    async with DBManager.connect(db_url) as db, DBManager.connect(db_url, namespace="other") as other:
        assert await db.is_locked() is False
        holder = await asyncio.to_thread(lock_holder)
        assert await db.is_locked() is True
        assert await other.is_locked() is False
        await asyncio.to_thread(release, holder)
        await wait_until_unlocked(db)
        holder = await asyncio.to_thread(lock_holder)
        assert await db.is_locked() is True
        holder.send_signal(signal.SIGKILL)
        await asyncio.to_thread(holder.wait)
        await wait_until_unlocked(db)
        async with db.lock(timeout=0):
            assert await other.is_locked() is False


def test_state_tells_a_running_upgrade_from_an_interrupted_one(db_url, interrupted_upgrade):
    """Test fails if an upgrade is not running while its process lives and interrupted after it is killed"""

    async def read(ended=False):
        async with DBManager.connect(db_url) as db:
            if ended:
                await wait_until_unlocked(db)
            statuses = version_statuses([], *await db.read_state())
            return [(str(status.version), str(status.state), str(status.direction)) for status in statuses]

    process = interrupted_upgrade()
    assert asyncio.run(read()) == [("1.0", "running", "up")]
    process.send_signal(signal.SIGKILL)
    process.wait()
    assert asyncio.run(read(ended=True)) == [("1.0", "interrupted", "up")]


def test_status_follows_an_upgrade_in_another_process(esmigrate, db_url, interrupted_upgrade):
    """Test fails if the status command misreports a live or killed upgrade, or waits for its lock"""

    async def wait_for_release():
        async with DBManager.connect(db_url) as db:
            await wait_until_unlocked(db)

    process = interrupted_upgrade()
    result = esmigrate("status")
    assert result.exit_code == 0, result.output
    assert "1.0      running (up)" in result.stdout
    assert "1.1      pending" in result.stdout
    assert result.stdout.endswith("Current version: 0, 1.0 is running (up)\n")

    process.send_signal(signal.SIGKILL)
    process.wait()
    asyncio.run(wait_for_release())
    result = esmigrate("status")
    assert result.exit_code == 0, result.output
    assert "1.0      interrupted (up)" in result.stdout
    assert "Current version: 0, blocked by 1.0 (interrupted up)." in result.stdout


def test_status_after_an_upgrade(esmigrate, schema_dir, es, es_index):
    """Test fails if applied versions or their dates are not read back from a real database"""
    write_schemas(schema_dir, es_index, {"V1_0__create.esm": CREATE_INDEX, "V1_1__document.esm": CREATE_DOCUMENT})
    started = datetime.now(UTC).replace(microsecond=0)
    assert esmigrate("upgrade").exit_code == 0
    result = esmigrate("status")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split()[:3] for line in lines[1:3]] == [["1.0", "applied", "no"], ["1.1", "applied", "no"]]
    assert lines[-1] == "Current version: 1.1"
    for line in lines[1:3]:
        installed_on = datetime.strptime(" ".join(line.split()[3:5]), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        assert started <= installed_on <= datetime.now(UTC)


def test_audit_log_records_lock(esmigrate, profile, schema_dir, es_index, tmp_path):
    """Test fails if a real run does not record lock acquisition and release"""
    write_schemas(schema_dir, es_index, {"V1_0__create.esm": CREATE_INDEX})
    profile(log_file=str(tmp_path / "audit.log"))
    assert esmigrate("upgrade").exit_code == 0
    text = (tmp_path / "audit.log").read_text()
    assert "Migration lock acquired" in text
    assert "Migration lock released after" in text
