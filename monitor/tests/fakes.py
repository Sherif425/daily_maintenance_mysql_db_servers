"""A fake MySQLClient that answers queries from a list of (regex, rows) rules."""

import re

from monitor.db import _normalise_key


class FakeClient:
    def __init__(self, variables=None, status=None, rules=None, replica=None, version=(8, 4, 3)):
        self.variables = {
            k.lower(): v
            for k, v in {
                "version": ".".join(map(str, version)),
                "server_uuid": "uuid-self",
                "server_id": "10",
                "log_bin": "ON",
                "binlog_expire_logs_seconds": "2592000",
                "binlog_format": "ROW",
                "sync_binlog": "1",
                "innodb_flush_log_at_trx_commit": "1",
                "performance_schema": "ON",
                "slow_query_log": "ON",
                "character_set_server": "utf8mb4",
                "max_connections": "151",
                "open_files_limit": "10000",
                "innodb_buffer_pool_size": str(8 * 1024**3),
                "gtid_mode": "ON",
                "super_read_only": "OFF",
                "read_only": "OFF",
                "port": "3306",
                "hostname": "db",
                "relay_log_recovery": "ON",
                **(variables or {}),
            }.items()
        }
        self.status = {k.lower(): v for k, v in {"uptime": "999999", **(status or {})}.items()}
        self.rules = list(rules or [])
        self._replica = replica or []
        self.version = version
        self.version_string = self.variables["version"]
        self.executed = []

    def var(self, name, default=None):
        return self.variables.get(name.lower(), default)

    def var_on(self, name):
        return str(self.var(name, "")).upper() in ("ON", "1")

    def stat_int(self, name, default=0):
        return int(self.status.get(name.lower(), default))

    def query(self, sql, args=None):
        for pattern, rows in self.rules:
            if re.search(pattern, sql, re.S | re.I):
                return rows(sql, args) if callable(rows) else rows
        return []

    def one(self, sql, args=None):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def scalar(self, sql, args=None):
        row = self.one(sql, args)
        return next(iter(row.values())) if row else None

    def replica_status(self):
        return [{_normalise_key(k): v for k, v in r.items()} for r in self._replica]

    def has_table(self, schema, table):
        return True

    def execute(self, sql):
        self.executed.append(sql)
        return [], 0, []

    def close(self):
        pass
