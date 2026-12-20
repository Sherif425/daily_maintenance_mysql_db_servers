"""Checks that apply to every MySQL server, whatever the topology."""

from .base import ERROR, GR_KINDS, INFO, WARNING, Issue, server_check

SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys", "mysql_innodb_cluster_metadata")
_SYS_IN = ",".join(f"'{s}'" for s in SYSTEM_SCHEMAS)

# Error log codes that are normal in many setups (e.g. containers). Reported as INFO.
NOISY_ERROR_CODES = {
    "MY-010068",  # CA certificate is self signed
    "MY-011810",  # insecure --pid-file location
    "MY-013360",  # deprecated plugin / option notice
    "MY-010101",  # secure_file_priv is empty / insecure
    "MY-000067",  # unknown variable (handled elsewhere)
    "MY-013746",  # deprecated option
}


def _fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


@server_check("version.eol", category="configuration")
def version_eol(ctx, node):
    """MySQL version is end of life or not an LTS release."""
    c = node.client
    v = c.version
    if v < (8, 0, 0):
        yield Issue(
            ERROR,
            f"MySQL {c.version_string} is end of life",
            "MySQL 5.7 and older no longer receive security fixes (5.7 ended October 2023).",
            node,
            key="eol",
            manual="Plan an upgrade to MySQL 8.4 LTS (via 8.0). Run `util.checkForServerUpgrade()` in MySQL Shell first.",
        )
    elif v < (8, 1, 0):
        yield Issue(
            WARNING,
            f"MySQL {c.version_string}: the 8.0 series is end of life",
            "MySQL 8.0 reached end of life in April 2026 and no longer receives security fixes.",
            node,
            key="eol",
            manual="Upgrade to MySQL 8.4 LTS. Run `util.checkForServerUpgrade()` in MySQL Shell first.",
        )
    elif v[:2] not in ((8, 4),) and v < (9, 7, 0):
        yield Issue(
            INFO,
            f"MySQL {c.version_string} is an Innovation release",
            "Innovation releases are supported only until the next release. 8.4 is the current LTS.",
            node,
            key="innovation",
        )


@server_check("uptime.restart", category="availability")
def recent_restart(ctx, node):
    """Server restarted in the last 24 hours."""
    up = node.client.stat_int("uptime")
    if 0 < up < 86400:
        yield Issue(
            INFO,
            f"Server restarted {up // 3600}h {(up % 3600) // 60}m ago",
            "A recent restart may be planned maintenance, or a crash. Check the error log entries below.",
            node,
            key="restart",
        )


@server_check("errorlog.recent", category="availability")
def error_log(ctx, node):
    """Errors and warnings written to the error log recently."""
    c = node.client
    if c.version < (8, 0, 22) or not c.has_table("performance_schema", "error_log"):
        return
    hours = ctx.cfg["ERROR_LOG_HOURS"]
    rows = c.query(
        """
        SELECT PRIO, ERROR_CODE, SUBSYSTEM, COUNT(*) AS cnt, MAX(LOGGED) AS last_seen,
               SUBSTRING(MAX(DATA), 1, 600) AS sample
        FROM performance_schema.error_log
        WHERE PRIO IN ('Error', 'Warning') AND LOGGED > NOW() - INTERVAL %s HOUR
        GROUP BY PRIO, ERROR_CODE, SUBSYSTEM
        ORDER BY FIELD(PRIO, 'Error', 'Warning'), cnt DESC
        LIMIT 30
        """,
        (hours,),
    )
    for r in rows:
        code = r["ERROR_CODE"]
        if code in NOISY_ERROR_CODES:
            sev = INFO
        else:
            sev = ERROR if r["PRIO"] == "Error" else WARNING
        yield Issue(
            sev,
            f"Error log {r['PRIO'].lower()} {code} ({r['SUBSYSTEM']}) x{r['cnt']} in last {hours}h",
            f"Last seen {r['last_seen']}.\n\n{r['sample']}",
            node,
            # Includes the last time it was seen: ignoring it hides it until it happens again.
            key=f"{r['PRIO']}:{code}:{r['last_seen']}",
            manual=f"Look up {code} in the MySQL error reference and read the full error log around {r['last_seen']}.",
        )


@server_check("perf_schema.disabled", category="configuration")
def perf_schema(ctx, node):
    """performance_schema is disabled."""
    if not node.client.var_on("performance_schema"):
        yield Issue(
            WARNING,
            "performance_schema is disabled",
            "Several checks (error log, lock waits, Group Replication stats) need it.",
            node,
            key="ps",
            manual="Set performance_schema=ON in my.cnf and restart mysqld.",
        )


@server_check("connections.usage", category="performance")
def connections(ctx, node):
    """Connection usage close to max_connections."""
    c = node.client
    maxc = int(c.var("max_connections", 151))
    used = c.stat_int("max_used_connections")
    now = c.stat_int("threads_connected")
    limit = ctx.cfg["CONNECTION_USAGE_WARNING"]
    if maxc and now / maxc >= limit:
        new = int(maxc * 1.5)
        yield Issue(
            ERROR,
            f"{now} of {maxc} connections in use right now",
            "New clients will soon get 'Too many connections'. Raise max_connections or find the client leaking connections.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "max_connections", "value": new},
            key="now",
        )
    elif maxc and used / maxc >= limit:
        new = int(maxc * 1.5)
        yield Issue(
            WARNING,
            f"Peak connections reached {used} of {maxc} since startup",
            "The server came close to refusing connections at some point.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "max_connections", "value": new},
            key="peak",
        )
    aborted = c.stat_int("aborted_connects")
    total = c.stat_int("connections")
    if total > 1000 and aborted / total > 0.05:
        yield Issue(
            WARNING,
            f"{aborted} of {total} connection attempts were aborted ({aborted * 100 // total}%)",
            "Usually wrong passwords, missing privileges, or network/TLS problems. Check the error log and "
            "performance_schema.host_cache.",
            node,
            key="aborted",
        )


@server_check("open_files.usage", category="performance")
def open_files(ctx, node):
    """Open files close to open_files_limit."""
    c = node.client
    limit = int(c.var("open_files_limit", 0) or 0)
    opened = c.stat_int("open_files")
    if limit and opened / limit > 0.85:
        yield Issue(
            WARNING,
            f"{opened} of {limit} file handles in use",
            "When the limit is hit, MySQL cannot open tables.",
            node,
            key="files",
            manual="Raise LimitNOFILE in the systemd unit (or ulimit -n) and open_files_limit in my.cnf, then restart.",
        )


@server_check("innodb.buffer_pool", category="performance")
def buffer_pool(ctx, node):
    """InnoDB buffer pool too small for the workload."""
    c = node.client
    reqs = c.stat_int("innodb_buffer_pool_read_requests")
    disk = c.stat_int("innodb_buffer_pool_reads")
    size = int(c.var("innodb_buffer_pool_size", 0) or 0)
    if reqs > 100000:
        hit = 1 - disk / reqs
        if hit < 0.99:
            yield Issue(
                WARNING,
                f"Buffer pool hit ratio is {hit * 100:.2f}% (buffer pool {_fmt_bytes(size)})",
                "Too many reads go to disk. A bigger innodb_buffer_pool_size usually helps "
                "(commonly 50-75% of RAM on a dedicated server).",
                node,
                key="hit",
                manual="SET PERSIST innodb_buffer_pool_size = <bytes>;  -- resizes online; size it to your RAM.",
            )
    if size <= 134217728:
        data = c.scalar(
            f"SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) FROM information_schema.TABLES "
            f"WHERE ENGINE='InnoDB' AND TABLE_SCHEMA NOT IN ({_SYS_IN})"
        )
        if int(data or 0) > size:
            yield Issue(
                WARNING,
                f"innodb_buffer_pool_size is still the 128 MB default but InnoDB data is {_fmt_bytes(data)}",
                "",
                node,
                key="default",
                manual="SET PERSIST innodb_buffer_pool_size = <bytes>;  -- e.g. 50-75% of RAM on a dedicated server.",
            )


@server_check("processlist.long_queries", category="performance")
def long_queries(ctx, node):
    """Queries running longer than the threshold."""
    secs = ctx.cfg["LONG_QUERY_SECONDS"]
    rows = node.client.query(
        """
        SELECT ID, USER, HOST, DB, COMMAND, TIME, STATE, SUBSTRING(INFO, 1, 500) AS INFO
        FROM information_schema.PROCESSLIST
        WHERE COMMAND NOT IN ('Sleep', 'Daemon', 'Binlog Dump', 'Binlog Dump GTID', 'Connect', 'Killed')
          AND USER NOT IN ('system user', 'event_scheduler')
          AND ID <> CONNECTION_ID() AND TIME >= %s AND INFO IS NOT NULL
        ORDER BY TIME DESC LIMIT 20
        """,
        (secs,),
    )
    for r in rows:
        yield Issue(
            WARNING,
            f"Query running for {r['TIME']}s (connection {r['ID']}, {r['USER']}@{r['HOST']})",
            f"Database: {r['DB']}\nState: {r['STATE']}\n\n{r['INFO']}",
            node,
            fix_id="kill_query",
            fix_params={"id": int(r["ID"])},
            key=str(r["ID"]),
        )


@server_check("innodb.long_transactions", category="performance")
def long_transactions(ctx, node):
    """Transactions open longer than the threshold (block purge, hold locks)."""
    secs = ctx.cfg["LONG_TRX_SECONDS"]
    rows = node.client.query(
        """
        SELECT t.trx_mysql_thread_id AS id, TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS age,
               t.trx_rows_locked, t.trx_rows_modified, p.USER, p.HOST, p.COMMAND,
               SUBSTRING(t.trx_query, 1, 300) AS q
        FROM information_schema.INNODB_TRX t
        LEFT JOIN information_schema.PROCESSLIST p ON p.ID = t.trx_mysql_thread_id
        WHERE t.trx_started < NOW() - INTERVAL %s SECOND
        ORDER BY t.trx_started LIMIT 20
        """,
        (secs,),
    )
    for r in rows:
        if not r["id"]:
            continue
        yield Issue(
            WARNING,
            f"Transaction open for {r['age']}s (connection {r['id']}, {r['USER']}@{r['HOST']})",
            f"Rows locked: {r['trx_rows_locked']}, rows modified: {r['trx_rows_modified']}, "
            f"command: {r['COMMAND']}\nCurrent statement: {r['q'] or '(idle in transaction)'}\n\n"
            "Long transactions hold locks and stop InnoDB purging old row versions (history list grows). "
            "Killing the connection rolls back its uncommitted work.",
            node,
            fix_id="kill_connection",
            fix_params={"id": int(r["id"])},
            key=str(r["id"]),
        )
    hist = node.client.scalar("SELECT COUNT FROM information_schema.INNODB_METRICS WHERE NAME='trx_rseg_history_len'")
    if hist and int(hist) > 1_000_000:
        yield Issue(
            WARNING,
            f"InnoDB history list length is {int(hist):,}",
            "Purge is falling behind, usually because of a long-running transaction. Queries get slower and "
            "the undo tablespace grows.",
            node,
            key="history",
        )


@server_check("innodb.lock_waits", category="performance")
def lock_waits(ctx, node):
    """Sessions blocked on row locks for a long time."""
    c = node.client
    if c.version < (8, 0, 1):
        return
    secs = ctx.cfg["LOCK_WAIT_SECONDS"]
    rows = c.query(
        """
        SELECT r.trx_mysql_thread_id AS waiting_pid,
               TIMESTAMPDIFF(SECOND, r.trx_wait_started, NOW()) AS wait_age_secs,
               SUBSTRING(r.trx_query, 1, 300) AS waiting_query,
               b.trx_mysql_thread_id AS blocking_pid, SUBSTRING(b.trx_query, 1, 300) AS blocking_query,
               CONCAT(l.OBJECT_SCHEMA, '.', l.OBJECT_NAME) AS locked_table
        FROM performance_schema.data_lock_waits w
        JOIN information_schema.INNODB_TRX r ON r.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID
        JOIN information_schema.INNODB_TRX b ON b.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
        LEFT JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID
        WHERE r.trx_wait_started < NOW() - INTERVAL %s SECOND
        ORDER BY r.trx_wait_started LIMIT 10
        """,
        (secs,),
    )
    for r in rows:
        if not r["blocking_pid"]:
            continue
        yield Issue(
            WARNING,
            f"Connection {r['waiting_pid']} waiting {r['wait_age_secs']}s for a lock held by connection {r['blocking_pid']}",
            f"Table: {r['locked_table']}\nWaiting: {r['waiting_query']}\nBlocking: {r['blocking_query'] or '(idle in transaction)'}"
            "\n\nThe fix kills the blocking connection, which rolls back its open transaction.",
            node,
            fix_id="kill_connection",
            fix_params={"id": int(r["blocking_pid"])},
            key=f"{r['waiting_pid']}-{r['blocking_pid']}",
        )


@server_check("schema.no_primary_key", category="schema")
def tables_without_pk(ctx, node):
    """InnoDB tables without a primary key."""
    rows = node.client.query(
        f"""
        SELECT t.TABLE_SCHEMA, t.TABLE_NAME, t.TABLE_ROWS
        FROM information_schema.TABLES t
        LEFT JOIN information_schema.TABLE_CONSTRAINTS c
          ON c.TABLE_SCHEMA=t.TABLE_SCHEMA AND c.TABLE_NAME=t.TABLE_NAME AND c.CONSTRAINT_TYPE='PRIMARY KEY'
        WHERE t.TABLE_TYPE='BASE TABLE' AND t.TABLE_SCHEMA NOT IN ({_SYS_IN}) AND c.CONSTRAINT_NAME IS NULL
        ORDER BY t.TABLE_SCHEMA, t.TABLE_NAME LIMIT 200
        """
    )
    gr = ctx.kind in GR_KINDS
    for r in rows:
        fq = f"{r['TABLE_SCHEMA']}.{r['TABLE_NAME']}"
        yield Issue(
            ERROR if gr else WARNING,
            f"Table {fq} has no primary key",
            (
                "Group Replication rejects writes to tables without a primary key."
                if gr
                else "Row-based replication applies updates to it with full table scans, and some tools refuse it."
            )
            + f"\nApproximate rows: {r['TABLE_ROWS']}.\n\nThe fix adds an invisible auto-increment column "
            "`my_row_id` as primary key. Applications that use SELECT * do not see it. "
            "This rebuilds the table (online DDL, but it takes time on big tables).",
            node,
            fix_id="add_invisible_pk" if node.client.version >= (8, 0, 23) else "",
            fix_params={"schema": r["TABLE_SCHEMA"], "table": r["TABLE_NAME"]},
            key=fq,
            manual="Add a proper primary key on a unique, non-null column if the table has one.",
        )


@server_check("schema.non_innodb", category="schema")
def non_innodb_tables(ctx, node):
    """Tables using MyISAM or another non-transactional engine."""
    rows = node.client.query(
        f"""
        SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE, TABLE_ROWS, DATA_LENGTH+INDEX_LENGTH AS size
        FROM information_schema.TABLES
        WHERE TABLE_TYPE='BASE TABLE' AND TABLE_SCHEMA NOT IN ({_SYS_IN})
          AND ENGINE NOT IN ('InnoDB') AND ENGINE IS NOT NULL
        ORDER BY TABLE_SCHEMA, TABLE_NAME LIMIT 200
        """
    )
    gr = ctx.kind in GR_KINDS
    for r in rows:
        fq = f"{r['TABLE_SCHEMA']}.{r['TABLE_NAME']}"
        # MEMORY/CSV/ARCHIVE etc. are usually chosen on purpose; only offer the fix for MyISAM/Aria.
        convertible = r["ENGINE"] in ("MyISAM", "Aria")
        yield Issue(
            ERROR if gr else WARNING,
            f"Table {fq} uses the {r['ENGINE']} engine",
            (
                "Group Replication only replicates InnoDB tables; writes to this table fail."
                if gr
                else "Non-InnoDB tables are not crash safe and do not support transactions."
            )
            + f"\nSize: {_fmt_bytes(r['size'])}, approximate rows: {r['TABLE_ROWS']}.",
            node,
            fix_id="convert_innodb" if convertible else "",
            fix_params={"schema": r["TABLE_SCHEMA"], "table": r["TABLE_NAME"]},
            key=fq,
        )


@server_check("schema.fragmented", category="performance")
def fragmented_tables(ctx, node):
    """Tables with a lot of free space that OPTIMIZE TABLE would reclaim."""
    min_bytes = ctx.cfg["FRAGMENTED_MIN_BYTES"]
    ratio = ctx.cfg["FRAGMENTED_RATIO"]
    rows = node.client.query(
        f"""
        SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE, DATA_LENGTH+INDEX_LENGTH AS used, DATA_FREE
        FROM information_schema.TABLES
        WHERE TABLE_TYPE='BASE TABLE' AND TABLE_SCHEMA NOT IN ({_SYS_IN})
          AND DATA_FREE >= %s AND DATA_FREE >= %s * (DATA_LENGTH+INDEX_LENGTH)
        ORDER BY DATA_FREE DESC LIMIT 50
        """,
        (min_bytes, ratio),
    )
    for r in rows:
        fq = f"{r['TABLE_SCHEMA']}.{r['TABLE_NAME']}"
        yield Issue(
            INFO,
            f"Table {fq} has {_fmt_bytes(r['DATA_FREE'])} of free space ({_fmt_bytes(r['used'])} used)",
            "OPTIMIZE TABLE rebuilds the table and returns the space to the operating system "
            "(with innodb_file_per_table). It runs online for InnoDB but takes I/O; prefer quiet hours.",
            node,
            fix_id="optimize_table",
            fix_params={"schema": r["TABLE_SCHEMA"], "table": r["TABLE_NAME"]},
            key=fq,
        )


@server_check("security.accounts", category="security")
def accounts(ctx, node):
    """Accounts with no password, anonymous accounts, root from anywhere."""
    c = node.client
    rows = c.query("SELECT User, Host, plugin, authentication_string, account_locked FROM mysql.user")
    for r in rows:
        user, host = r["User"], r["Host"]
        label = f"'{user}'@'{host}'"
        locked = str(r.get("account_locked", "N")).upper() == "Y"
        if user == "":
            yield Issue(
                ERROR,
                f"Anonymous account {label} exists",
                "Anyone can log in without a user name.",
                node,
                fix_id="drop_user",
                fix_params={"user": user, "host": host},
                key=label,
                category="security",
            )
            continue
        if locked or user.startswith("mysql."):
            continue
        no_pw_plugins = (
            "auth_socket",
            "unix_socket",
            "authentication_ldap_sasl",
            "authentication_pam",
            "authentication_ldap_simple",
            "authentication_kerberos",
            "authentication_fido",
            "authentication_webauthn",
            "authentication_oci",
            "auth_pam",
        )
        if not r["authentication_string"] and r["plugin"] not in no_pw_plugins:
            yield Issue(
                ERROR,
                f"Account {label} has no password",
                "Anyone who can reach the server can log in as this account. The fix locks the account; "
                "unlock it with ALTER USER ... ACCOUNT UNLOCK after setting a password.",
                node,
                fix_id="lock_user",
                fix_params={"user": user, "host": host},
                key=label,
                category="security",
            )
        if user == "root" and host == "%":
            yield Issue(
                WARNING,
                "root can log in from any host ('root'@'%')",
                "Restrict root to localhost and use named admin accounts for remote work.",
                node,
                key="root%",
                manual="CREATE USER 'admin'@'<your-subnet>' ...; GRANT ...; then DROP USER 'root'@'%';",
                category="security",
            )


@server_check("config.durability", category="configuration")
def durability(ctx, node):
    """Settings that can lose committed transactions on a crash."""
    c = node.client
    if str(c.var("innodb_flush_log_at_trx_commit")) != "1":
        yield Issue(
            WARNING,
            f"innodb_flush_log_at_trx_commit = {c.var('innodb_flush_log_at_trx_commit')} (not 1)",
            "Up to about one second of committed transactions can be lost if the server or OS crashes.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "innodb_flush_log_at_trx_commit", "value": 1},
            key="flush",
        )
    if c.var_on("log_bin") and str(c.var("sync_binlog")) != "1":
        yield Issue(
            WARNING,
            f"sync_binlog = {c.var('sync_binlog')} (not 1)",
            "Binary log events can be lost on a crash, which can break replicas and point-in-time recovery.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "sync_binlog", "value": 1},
            key="sync_binlog",
        )


@server_check("config.binlog", category="configuration")
def binlog(ctx, node):
    """Binary log disabled or never purged."""
    c = node.client
    if not c.var_on("log_bin"):
        sev = ERROR if ctx.kind != "single" else INFO
        yield Issue(
            sev,
            "Binary logging is disabled",
            "Without binary logs there is no point-in-time recovery and the server cannot be a replication source.",
            node,
            key="off",
            manual="Enable log_bin in my.cnf (it is on by default in 8.0+) and restart.",
        )
        return
    expire = int(c.var("binlog_expire_logs_seconds", 0) or 0)
    days_old = int(c.var("expire_logs_days", 0) or 0)
    if expire == 0 and days_old == 0:
        yield Issue(
            WARNING,
            "Binary logs are never purged automatically",
            "binlog_expire_logs_seconds is 0, so binary logs grow until the disk fills.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "binlog_expire_logs_seconds", "value": 604800},
            key="expire",
        )
    if str(c.var("binlog_format", "ROW")).upper() != "ROW":
        yield Issue(
            WARNING if ctx.kind == "single" else ERROR,
            f"binlog_format is {c.var('binlog_format')}",
            "ROW is the safe default and is required by Group Replication.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "binlog_format", "value": "ROW"},
            key="format",
        )


@server_check("config.slow_log", category="configuration")
def slow_log(ctx, node):
    """Slow query log is off."""
    if not node.client.var_on("slow_query_log"):
        yield Issue(
            INFO,
            "Slow query log is off",
            "Turning it on makes it much easier to find the queries behind performance problems.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "slow_query_log", "value": "ON"},
            key="slow",
        )


@server_check("perf.tmp_disk_tables", category="performance")
def tmp_tables(ctx, node):
    """Many implicit temporary tables go to disk."""
    c = node.client
    disk = c.stat_int("created_tmp_disk_tables")
    total = c.stat_int("created_tmp_tables")
    if total > 10000 and disk / total > 0.25:
        yield Issue(
            INFO,
            f"{disk * 100 // total}% of internal temporary tables were created on disk",
            "Queries with GROUP BY/ORDER BY on large results or TEXT columns spill to disk. "
            "Check slow queries; raising tmp_table_size/max_heap_table_size can help.",
            node,
            key="tmp",
        )


@server_check("config.charset", category="configuration")
def charset(ctx, node):
    """Server default character set is not utf8mb4."""
    cs = str(node.client.var("character_set_server", ""))
    if cs and cs != "utf8mb4":
        yield Issue(
            INFO,
            f"character_set_server is {cs}",
            "utf8mb4 is the default since 8.0 and stores all Unicode characters (utf8mb3 is deprecated).",
            node,
            key="cs",
        )


@server_check("disk.binlog_size", category="availability")
def binlog_disk(ctx, node):
    """Binary logs take a lot of disk."""
    c = node.client
    if not c.var_on("log_bin"):
        return
    try:
        logs = c.query("SHOW BINARY LOGS")
    except Exception:  # noqa: BLE001 - needs REPLICATION CLIENT; skip quietly
        return
    total = sum(int(r.get("File_size", 0) or 0) for r in logs)
    if total > 50 * 1024**3:
        yield Issue(
            WARNING,
            f"Binary logs use {_fmt_bytes(total)} across {len(logs)} files",
            "Make sure the disk has room, and that binlog_expire_logs_seconds suits your backup schedule.",
            node,
            key="size",
        )


@server_check("replication.server_id", category="replication")
def server_id_default(ctx, node):
    """server_id left at a default value in a replicated topology."""
    if ctx.kind == "single":
        return
    if str(node.client.var("server_id")) in ("0", "1"):
        yield Issue(
            WARNING,
            f"server_id is {node.client.var('server_id')} (a default value)",
            "Every server in a replication topology needs its own unique server_id.",
            node,
            key="default",
            manual="Set a unique server_id in my.cnf (SET PERSIST server_id works too, but takes effect for new replication connections only).",
        )
