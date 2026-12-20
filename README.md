# MySQL Health: daily checks and fixes for MySQL servers

This is a MySQL maintenance app: a Django app that checks MySQL servers for errors and warnings and fixes what can be fixed safely. It understands four kinds of setups:

| Type | What it adds on top of the per-server checks |
|---|---|
| Single instance | Nothing extra |
| Source/replica (master/slave) | Replication threads, errors, lag, errant GTIDs, read-only replicas, server IDs, version order |
| Group Replication | Member state, quorum, primary, group size, queues, start-on-boot, rejoin/bootstrap |
| InnoDB Cluster | Everything for Group Replication, plus cluster metadata vs. the real group and MySQL Router check-ins, with fixes run through MySQL Shell |

![Check run](docs/run.png)

## How fixing works

Every finding that can be fixed has a **Fix…** button. Clicking it never changes anything by itself. It opens a page that shows:

- the exact SQL (or MySQL Shell command) that will run, and on which server
- a risk level:
  - **safe**: changes a setting or starts something that is stopped. One click.
  - **caution**: kills sessions, changes accounts or tables. You tick a confirmation box first.
  - **danger**: can make data differ between servers or changes cluster membership (skipping a failed replicated transaction, bootstrapping a group, rebooting a cluster). You also type the server name.

After a fix runs, the app checks the topology again and tells you whether the problem is gone. Every attempt is recorded in the **Fix log** with who ran it, the statements, and the full output.

A few things are never automatic, because a wrong guess causes split brain or data loss. Forcing quorum on a group that lost its majority is one of them. For those the finding explains what to do by hand.

Only users with the *Can apply fixes to MySQL servers* permission (or superusers) can run fixes. Anyone logged in can view results.

![Fix confirmation](docs/fix.png)

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

export DJANGO_DEBUG=1                                          # local only; see .env.example for production
export FIELD_ENCRYPTION_KEY=$(python manage.py generate_key)   # save this somewhere safe
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Open http://127.0.0.1:8000, log in and click **Add topology**. Pick the type, and the page asks for the servers that type needs:

- **Single instance**: one host or IP address and port.
- **Source/replica**: the source first, then each replica.
- **Group Replication / InnoDB Cluster**: every member, or just one. When you save, the app reads the group membership (and, for InnoDB Cluster, the cluster metadata) from it and adds the other members with the same login. **Find group/cluster members** on the topology page does the same later, for example after you add a member to the cluster.

Enter the MySQL user and password once for all of them. The app tries to connect when you save and tells you if it can't. Then click **Run checks now**.

You can also add servers from a script. The password comes from an environment variable so it does not end up in shell history:

```bash
export MH_SERVER_PASSWORD='...'
python manage.py add_server prod-cluster db1 db1.example.com --user mysqlhealth --kind innodb_cluster
python manage.py add_server prod-cluster db2 db2.example.com --user mysqlhealth
```

MySQL passwords are stored encrypted with `FIELD_ENCRYPTION_KEY`. If you lose the key, you have to enter the passwords again.

## The MySQL account

[`deploy/monitor_user.sql`](deploy/monitor_user.sql) creates the account with comments on what each grant is for. In short:

- **Checks only:** `SELECT, PROCESS, REPLICATION CLIENT ON *.*`
- **Fixes as well:** add `SYSTEM_VARIABLES_ADMIN, CONNECTION_ADMIN, REPLICATION_SLAVE_ADMIN, GROUP_REPLICATION_ADMIN, CREATE USER, ALTER, INSERT`
- **Killing root's sessions:** also needs `SYSTEM_USER` (optional)
- **InnoDB Cluster fixes:** these run MySQL Shell's AdminAPI, so register the cluster's servers with a cluster admin account (the one `dba.configureInstance({clusterAdmin: ...})` created, or one made with `cluster.setupAdminAccount()`), and install `mysqlsh` on the app host. Set `MH_MYSQLSH_PATH` if it is not on `PATH`.

If a check is missing a privilege, it shows up as an info finding ("Check '...' could not run") instead of stopping the run.

## Running it daily

`python manage.py run_checks` checks every enabled topology and prints a summary. Options:

| Option | What it does |
|---|---|
| `prod-cluster other` | Only these topologies |
| `--auto-fix-safe` | Apply **safe** fixes automatically (or turn on *auto fix safe* per topology) |
| `--no-auto-fix` | Never apply fixes, whatever the topology says |
| `--purge` | Delete runs older than `MH_KEEP_RUNS_DAYS` (90) |
| `--fail-on error` | Exit with code 2 when anything at that severity or worse is found, for Nagios/Zabbix-style monitoring |

Scheduled runs never apply caution or danger fixes. Examples for a [systemd timer](deploy/mysqlhealth-check.timer) and [cron](deploy/crontab.example) are in `deploy/`.

## Production

Set the variables in [`.env.example`](.env.example) (`DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `FIELD_ENCRYPTION_KEY`, `DJANGO_DEBUG=0`). Then run behind HTTPS with gunicorn:

```bash
python manage.py collectstatic --noinput
gunicorn mysqlhealth.wsgi -b 127.0.0.1:8000 --timeout 900
```

Use a long timeout: fixes that wait for a group member to rejoin or a cluster to reboot can take minutes. A [Dockerfile](Dockerfile) is included. It does not contain MySQL Shell.

The app keeps its own data in SQLite by default. Set `APP_DB_ENGINE=mysql` and the `APP_DB_*` variables to use MySQL (install `mysqlclient`).

## What is checked

| Check | Looks for | Applies to |
|---|---|---|
| `connectivity` | Server unreachable or login fails | all |
| `version.eol` | 5.7 and 8.0 are end of life; Innovation releases | all |
| `uptime.restart` | Restart in the last 24 h | all |
| `errorlog.recent` | Errors/warnings in `performance_schema.error_log` (8.0.22+) | all |
| `perf_schema.disabled` | performance_schema off | all |
| `connections.usage` | Near `max_connections`; many aborted connects | all |
| `open_files.usage` | Near `open_files_limit` | all |
| `innodb.buffer_pool` | Low hit ratio; default 128 MB buffer pool with more data than that | all |
| `processlist.long_queries` | Queries running over `MH_LONG_QUERY_SECONDS` | all |
| `innodb.long_transactions` | Transactions open over `MH_LONG_TRX_SECONDS`; long history list | all |
| `innodb.lock_waits` | Sessions blocked on row locks, and who blocks them | all |
| `schema.no_primary_key` | Tables without a primary key (an error under Group Replication) | all |
| `schema.non_innodb` | MyISAM and other non-InnoDB tables | all |
| `schema.fragmented` | Tables with a lot of reclaimable free space | all |
| `security.accounts` | Accounts with no password, anonymous accounts, `root@'%'` | all |
| `config.durability` | `innodb_flush_log_at_trx_commit` or `sync_binlog` not 1 | all |
| `config.binlog` | Binary log off, never purged, not ROW format | all |
| `config.slow_log` | Slow query log off | all |
| `perf.tmp_disk_tables` | Many temporary tables spilling to disk | all |
| `config.charset` | Server character set not utf8mb4 | all |
| `disk.binlog_size` | Binary logs over 50 GB | all |
| `replica.threads` | I/O or SQL thread stopped or failed (with the failing GTID), lag | all (any async channel) |
| `replica.read_only` | Writable replica; `relay_log_recovery` off | source/replica |
| `async.source` | No writable source, or more than one | source/replica |
| `async.errant_gtids` | Replica has transactions its source doesn't | source/replica |
| `async.version_order` | Replica older than its source | source/replica |
| `topology.unique_ids` | Duplicate `server_id` / `server_uuid` | replicated |
| `topology.gtid_mode` | Mixed or disabled GTID mode | source/replica |
| `gr.member_state` | Member OFFLINE, ERROR, RECOVERING, or holding errant transactions | group, cluster |
| `gr.settings` | `start_on_boot` off, `autorejoin_tries` 0, writable secondary | group, cluster |
| `gr.queues` | Certification/applier queue backlog | group, cluster |
| `gr.group_health` | Whole group down, quorum lost, unreachable members, no primary, size, versions, split views | group, cluster |
| `ic.metadata` | Metadata missing or out of date; members in metadata but not in the group and vice versa | cluster |
| `ic.routers` | Routers that stopped checking in; no router registered | cluster |

The **Checks** page in the app lists the same thing.

## Fixes

| Fix | Risk | Used for |
|---|---|---|
| `set_persist` | safe | Durability, binlog expiry, slow log, `start_on_boot`, `autorejoin_tries`, `max_connections` |
| `start_replica` | safe | Replication thread stopped without an error |
| `restart_replica_io` | safe | Replica can't read from the source (after you fix the cause) |
| `ic_rescan` | safe | Group member missing from the cluster metadata |
| `kill_query`, `kill_connection` | caution | Long queries, long transactions, lock blockers |
| `add_invisible_pk` | caution | Table without a primary key (8.0.23+) |
| `convert_innodb` | caution | MyISAM/Aria tables |
| `optimize_table` | caution | Fragmented tables |
| `lock_user`, `drop_user` | caution | Accounts with no password, anonymous accounts |
| `set_super_read_only`, `set_writable` | caution | Writable replica or secondary; read-only source |
| `start_group_replication`, `restart_group_replication` | caution | OFFLINE or ERROR group member |
| `ic_rejoin_instance` | caution | Cluster member that left the group (MySQL Shell `rejoinInstance`) |
| `skip_gtid_transaction`, `skip_one_event` | danger | Replica stopped on an SQL error |
| `inject_empty_gtids` | danger | Errant GTIDs on a replica or a group member (runs on the source/primary) |
| `bootstrap_group` | danger | Whole group down (bootstraps from the member whose GTID set contains all the others) |
| `ic_reboot_cluster` | danger | Whole InnoDB Cluster down (`rebootClusterFromCompleteOutage`) |

## Ignoring findings

**Ignore** hides a finding you accept, such as a setting you chose on purpose. It stays hidden in later runs and doesn't count towards the totals. Error log findings include the time they were last seen, so a new occurrence of the same error shows up again.

## Tests

```bash
DJANGO_DEBUG=1 python manage.py test monitor
```

The unit tests use a fake MySQL client. The app was also tested by hand against real MySQL 8.4 servers in Docker: a single server, a source and replica, a 3-member Group Replication group, and a 3-member InnoDB Cluster. Each was broken on purpose and repaired from the app.
