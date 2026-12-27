# Migration lock

`upgrade`, `rollback` and `reset` take a lock for the profile's database, schema and namespace before reading the
history and release it when they finish, also after errors, so runs against the same history wait for each other or
fail. Runs for different namespaces or schemas do not block each other.

| Database | Mechanism | Process killed | Machine lost or process frozen |
|---|---|---|---|
| PostgreSQL 14 and newer | advisory lock | released when the connection closes | released when the lease ends |
| PostgreSQL 13 and older | advisory lock | released when the connection closes | machine lost: released when the lease ends; process frozen: **not released** |
| MySQL | `GET_LOCK` | released when the connection closes | released when the lease ends |
| SQLite | row in `esm_schema_lock` | taken over at once on the same machine (not on Windows), otherwise when the lease ends | taken over when the lease ends |

:::{versionchanged} 3.0.0
The lock has a lease. In 2.x, the lock of a lost machine or a frozen process stayed held until the database server closed
the connection, which can take hours, and on SQLite until `esmigrate unlock`, unless the holder's process no longer
existed on the same machine.
:::

:::{warning}
On PostgreSQL 13 and older, a frozen process keeps the lock until it wakes up or is killed. These versions have no
`idle_session_timeout`, and the TCP keepalives used instead detect a lost machine but not a frozen process. To free the
lock, kill the frozen process, or end its session with `pg_terminate_backend` and the backend ID from the error message.
:::

## Lease and heartbeat

The lock is a lease of 120 seconds. While a run holds the lock, a heartbeat renews the lease every 30 seconds, so a run
can take as long as it needs. A run that stops renewing loses the lock when the lease ends, and the next run can take it.

```{raw} html
:file: _diagrams/lock-timing.html
```

In the chart, run B has a `lock_timeout` long enough to wait, and run A is killed or frozen in the middle of a script:

- **Normal run:** run A holds the lock for longer than one lease. Run B gets it as soon as run A finishes.
- **Process killed:** the lock is free at once, but run B stops with exit code `21`, because run A left a script
  unfinished.
- **Process frozen:** for example a suspended machine. The lock stays held until 120 seconds after the last heartbeat.
  Run B then takes it and stops with exit code `21`. When run A wakes up, it finishes and records the script in
  progress, does not start the next one and stops with exit code `23`.

A run also treats the lock as lost when a renewal fails or gets no answer within 30 seconds, for example because the
database closed the connection. It then stops in the same way, before its next script. If the lock is lost during the
last script, the run still succeeds, because everything was applied and recorded.

On PostgreSQL and MySQL the server ends the lock connection of a silent run: through `idle_session_timeout` on
PostgreSQL 14 and newer, TCP keepalives on older PostgreSQL versions, and `wait_timeout` on MySQL. Machines that share a
SQLite file compare timestamps, so keep their clocks in sync.

## Waiting for the lock

By default a run fails immediately when the lock is held, with exit code `23` and a message naming the holder (host and
process on SQLite, the backend or connection ID on PostgreSQL and MySQL). Set `lock_timeout` to wait instead, for
example in pipelines that may overlap:

```json
{
  "profiles": [
    {
      "default": {
        "schema_db": "sqlite:///esmigrate.db",
        "schema_dir": "./migrations",
        "lock_timeout": 120
      }
    }
  ]
}
```

## Removing a stuck SQLite lock

If a run was killed on another machine or on Windows, its lock can be taken over when the lease ends. To remove it
sooner, first make sure that no run is active:

```bash
esmigrate unlock
```
