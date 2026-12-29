# Commands

```text
esmigrate [OPTIONS] COMMAND [ARGS]...
```

## Global options

| Option | Description |
|---|---|
| `-p`, `--profile NAME` | Profile to load (default `default`). |
| `-v`, `--verbose` | Show debug output, including one line per Elasticsearch request. |
| `-q`, `--quiet` | Show warnings and errors only. Cannot be combined with `--verbose`. |
| `--log-file FILE` | Write a debug log file, overriding the profile's `log_file`. |
| `--version` | Show the version. |
| `--help` | Show help; `esmigrate COMMAND --help` works without any configuration. |

Status messages go to standard error; standard output only carries real output (`config`, `status`, `--version`, the
banner).

## `init`

Creates the schema version table if needed and reports the latest applied version. If it finds a table from
ElasticMigrate v1, it upgrades it to the current layout and keeps the old table as `esm_schema_version_v1_backup`. Every
other command refuses to run against a v1 table (exit code `22`). See [](databases.md).

## `config`

Prints the effective profile with secrets masked.

## `upgrade`

```text
esmigrate upgrade [-s VERSION]
```

Runs every pending script, in version order, up to the latest one or up to `-s/--schema-version` (for example
`-s 1.10`). Scripts at or below the latest recorded version are skipped. `upgrade` refuses to run while the latest
recorded script has failed (exit code `21`).

## `rollback`

Removes failed entries from the history so that `upgrade` can run again after you fix the script. It does not undo
changes in Elasticsearch: fix the cause, adjust the script if needed, then run `upgrade`.

## `reset`

Removes the whole history of the profile's namespace. Elasticsearch is not touched; the next `upgrade` runs every
script again.

## `status`

Shows the state of every migration in the profile's namespace, from the files in `schema_dir` and the schema database.
It never takes the migration lock, so it also works while another run is in progress.

```text
Version  State        Rollback  Installed on             Script
1.0      applied      yes       2026-11-02 10:15:03 UTC  V1_0__create_tweets_index.up.esm
1.1      applied      no        2026-11-02 10:15:04 UTC  V1_1__seed_tweets.esm
2.0      failed (up)  yes       2026-11-02 10:15:05 UTC  V2_0__add_tweets_alias.up.esm
2.1      pending      yes                                V2_1__reindex_tweets.up.esm

Current version: 1.1, blocked by 2.0 (failed up). Fix Elasticsearch, then run `esmigrate force 1.1` or `esmigrate force 2.0`.
```

| State | Meaning |
|---|---|
| `applied` | The up script succeeded. |
| `failed (up)`, `failed (down)` | The script failed. No migration runs until this is resolved. |
| `interrupted (up)`, `interrupted (down)` | The process ended before the script finished. No migration runs until this is resolved. |
| `running (up)`, `running (down)` | The script is running now, in a process that holds the migration lock. |
| `pending` | Not applied yet; the next `upgrade` runs it. |
| `skipped` | Not applied, but older than the current version, so `upgrade` never runs it. |
| `missing` | Applied, but its files are no longer in `schema_dir`. |

`Rollback` tells whether the migration has a down script. The current version is the last one applied, or `0` when
nothing is. The exit code is `0` even when a version is blocked, so check the output rather than the exit code.

```{note}
An interrupted version can briefly show as `running`: `status` can only see that the lock is held, not which version its
holder works on. This happens when another command, such as an `upgrade` that is about to refuse to run, holds the lock
at that moment. After a crash of the whole machine, the lock itself can outlive the process for up to two minutes. Run
`status` again if in doubt. See [](locking.md).
```

## `unlock`

```text
esmigrate unlock [-y]
```

Removes a stuck SQLite migration lock left by a crashed run, after confirmation (`-y/--yes` skips it). PostgreSQL and
MySQL locks are released automatically and need no unlocking. See [](locking.md).

`upgrade`, `rollback` and `reset` hold the migration lock while they run.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success, including "nothing to do". |
| `2` | Invalid command-line usage. |
| `10` | Profile not found. |
| `11` | Invalid configuration (profile values, certificates, log file). |
| `20` | Schema database unreachable, unsupported or missing its schema. |
| `21` | Schema database error, or the latest script failed. |
| `22` | Schema version table uses the v1 layout; run `esmigrate init`. |
| `23` | Migration lock held by another run, or lost during this one. |
| `30` | `schema_dir` is not a directory. |
| `31` | Script file name or content cannot be read or does not match the pattern. |
| `32` | Script cannot be parsed. |
| `40` | Invalid `--schema-version`. |
| `50` | Elasticsearch returned an error response. |
| `51` | Elasticsearch unreachable, timed out or failed TLS. |
