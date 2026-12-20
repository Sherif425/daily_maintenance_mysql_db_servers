"""Thin wrapper around PyMySQL used by checks and fixes."""

import re
import ssl

import pymysql
from django.conf import settings
from pymysql.cursors import DictCursor


def quote_ident(name: str) -> str:
    """Quote a schema/table/column name with backticks."""
    return "`" + str(name).replace("`", "``") + "`"


def quote_str(value: str) -> str:
    """Quote a string literal (for statements that cannot take bind parameters)."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


# Older servers use SLAVE/MASTER column names. Normalise to the 8.0.22+ names.
_RENAMES = [("Slave", "Replica"), ("slave", "replica"), ("Master", "Source"), ("master", "source")]


def _normalise_key(key: str) -> str:
    for old, new in _RENAMES:
        key = key.replace(old, new)
    return key


class MySQLClient:
    def __init__(self, server, connect_timeout=None, read_timeout=None):
        self.server = server
        cfg = settings.MYSQLHEALTH
        kwargs = dict(
            host=server.host,
            port=server.port,
            user=server.username,
            password=server.get_password(),
            connect_timeout=connect_timeout or cfg["CONNECT_TIMEOUT"],
            read_timeout=read_timeout or cfg["READ_TIMEOUT"],
            write_timeout=read_timeout or cfg["READ_TIMEOUT"],
            cursorclass=DictCursor,
            autocommit=True,
            charset="utf8mb4",
        )
        if server.ssl_ca:
            ctx = ssl.create_default_context(cafile=server.ssl_ca)
            kwargs["ssl"] = ctx
        self.conn = pymysql.connect(**kwargs)
        self._vars = None
        self._status = None
        self._version = None

    # -- basic helpers -------------------------------------------------------
    def query(self, sql, args=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return list(cur.fetchall())

    def one(self, sql, args=None):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def scalar(self, sql, args=None):
        row = self.one(sql, args)
        return next(iter(row.values())) if row else None

    def execute(self, sql):
        """Run one statement and return (rows, warnings) as text-friendly data."""
        with self.conn.cursor() as cur:
            cur.execute(sql)
            rows = list(cur.fetchall()) if cur.description else []
            affected = cur.rowcount
            cur.execute("SHOW WARNINGS")
            warnings = list(cur.fetchall())
        return rows, affected, warnings

    def close(self):
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001 - closing a dead connection is fine
            pass

    # -- cached facts --------------------------------------------------------
    @property
    def variables(self):
        if self._vars is None:
            self._vars = {r["Variable_name"].lower(): r["Value"] for r in self.query("SHOW GLOBAL VARIABLES")}
        return self._vars

    @property
    def status(self):
        if self._status is None:
            self._status = {r["Variable_name"].lower(): r["Value"] for r in self.query("SHOW GLOBAL STATUS")}
        return self._status

    def var(self, name, default=None):
        return self.variables.get(name.lower(), default)

    def var_on(self, name):
        return str(self.var(name, "")).upper() in ("ON", "1", "TRUE")

    def stat_int(self, name, default=0):
        try:
            return int(self.status.get(name.lower(), default))
        except (TypeError, ValueError):
            return default

    @property
    def version(self):
        """Tuple like (8, 4, 3)."""
        if self._version is None:
            raw = self.var("version", "0.0.0")
            nums = re.findall(r"\d+", raw)[:3]
            self._version = tuple(int(n) for n in nums) + (0,) * (3 - len(nums))
        return self._version

    @property
    def version_string(self):
        return self.var("version", "?")

    def replica_status(self):
        """Rows of SHOW REPLICA STATUS (one per channel), with modern column names."""
        sql = "SHOW REPLICA STATUS" if self.version >= (8, 0, 22) else "SHOW SLAVE STATUS"
        rows = self.query(sql)
        return [{_normalise_key(k): v for k, v in r.items()} for r in rows]

    @property
    def replica_keyword(self):
        return "REPLICA" if self.version >= (8, 0, 22) else "SLAVE"

    def has_table(self, schema, table):
        return bool(
            self.scalar(
                "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
                (schema, table),
            )
        )
