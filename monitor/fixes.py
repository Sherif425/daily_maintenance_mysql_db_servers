"""Fixes that checks can offer.

Every fix turns the parameters stored on a Finding into the exact statements that will run, so the user sees
them before confirming. Parameters are validated and identifiers are quoted here, never by the checks.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Callable

from .db import quote_ident, quote_str

SAFE = "safe"  # Only changes a setting or restarts a stopped thread. Easy to undo.
CAUTION = "caution"  # Affects sessions, accounts or table structure. Review before running.
DANGER = "danger"  # Can lose or diverge data, or changes cluster membership. Last resort.

RISK_HELP = {
    SAFE: "Changes a setting or starts something that is stopped. Easy to undo.",
    CAUTION: "Affects running sessions, accounts or table structure. Read the statements before running.",
    DANGER: "Can make data differ between servers or changes cluster membership. Use only after "
    "reading the details and the error log.",
}

_VAR = re.compile(r"^[a-z_][a-z0-9_]*$")
_VALUE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_GTID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(:[A-Za-z_][A-Za-z0-9_]*)?:\d+$"
)
_ADDR = re.compile(r"^[A-Za-z0-9._\-\[\]:]+:\d+$")


class FixParamError(ValueError):
    pass


@dataclass
class Fix:
    id: str
    title: str
    risk: str
    build: Callable  # (params, version_tuple) -> list[str]
    kind: str = "sql"  # "sql" or "mysqlsh" (JavaScript run by MySQL Shell)
    cleanup: Callable = None  # (params, version) -> list[str]; always run after build statements, even on error
    settle_seconds: int = 0  # wait before re-checking, for fixes that converge asynchronously
    notes: str = ""
    extra: dict = field(default_factory=dict)

    def statements(self, params, version=(8, 4, 0)):
        return self.build(params or {}, version)

    def cleanup_statements(self, params, version=(8, 4, 0)):
        return self.cleanup(params or {}, version) if self.cleanup else []


FIXES: dict = {}


def register(fix):
    FIXES[fix.id] = fix
    return fix


def get_fix(fix_id):
    return FIXES.get(fix_id)


# -- helpers -----------------------------------------------------------------
def _int(params, key):
    try:
        return int(params[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise FixParamError(f"{key} must be an integer") from exc


def _table(params):
    return f"{quote_ident(params['schema'])}.{quote_ident(params['table'])}"


def _account(params):
    return f"{quote_str(params['user'])}@{quote_str(params['host'])}"


def _replica(version):
    return "REPLICA" if version >= (8, 0, 22) else "SLAVE"


def _for_channel(params):
    ch = params.get("channel") or ""
    return f" FOR CHANNEL {quote_str(ch)}" if ch else ""


def _set(version, persist=True):
    return "SET PERSIST" if persist and version >= (8, 0, 0) else "SET GLOBAL"


def _set_persist(params, version):
    var = str(params.get("variable", ""))
    val = params.get("value")
    if not _VAR.match(var):
        raise FixParamError(f"invalid variable name {var!r}")
    if isinstance(val, int):
        rendered = str(val)
    elif isinstance(val, str) and _VALUE.match(val):
        rendered = val if val.upper() in ("ON", "OFF") or val.isdigit() else quote_str(val)
    else:
        raise FixParamError(f"invalid value {val!r}")
    return [f"{_set(version)} {var} = {rendered}"]


# -- general -------------------------------------------------------------------
register(
    Fix(
        "set_persist",
        "Change the setting (persisted across restarts)",
        SAFE,
        _set_persist,
        notes="Uses SET PERSIST, which writes mysqld-auto.cnf. Undo with RESET PERSIST <variable>.",
    )
)

register(
    Fix(
        "kill_query",
        "Kill the running statement (keeps the connection)",
        CAUTION,
        lambda p, v: [f"KILL QUERY {_int(p, 'id')}"],
        notes="The client gets an error for the statement; a write is rolled back.",
    )
)

register(
    Fix(
        "kill_connection",
        "Kill the connection (rolls back its open transaction)",
        CAUTION,
        lambda p, v: [f"KILL {_int(p, 'id')}"],
        notes="Rolling back a big transaction can itself take a long time.",
    )
)

register(
    Fix(
        "add_invisible_pk",
        "Add an invisible auto-increment primary key",
        CAUTION,
        lambda p, v: [
            f"ALTER TABLE {_table(p)} ADD COLUMN my_row_id BIGINT UNSIGNED NOT NULL "
            f"AUTO_INCREMENT INVISIBLE PRIMARY KEY FIRST"
        ],
        notes="Rebuilds the table. Fails if the table already has an AUTO_INCREMENT column; then add a "
        "primary key on that column instead.",
    )
)

register(
    Fix(
        "convert_innodb",
        "Convert the table to InnoDB",
        CAUTION,
        lambda p, v: [f"ALTER TABLE {_table(p)} ENGINE=InnoDB"],
        notes="Rebuilds the table and locks it for writes while copying (MyISAM does not support online DDL).",
    )
)

register(
    Fix(
        "optimize_table",
        "Rebuild the table to reclaim free space",
        CAUTION,
        lambda p, v: [f"OPTIMIZE TABLE {_table(p)}"],
        notes="Online for InnoDB, but heavy on I/O. Prefer quiet hours.",
    )
)

register(Fix("drop_user", "Drop the account", CAUTION, lambda p, v: [f"DROP USER {_account(p)}"]))

register(
    Fix(
        "lock_user",
        "Lock the account",
        CAUTION,
        lambda p, v: [f"ALTER USER {_account(p)} ACCOUNT LOCK"],
        notes="Undo with ALTER USER ... ACCOUNT UNLOCK after giving it a password.",
    )
)

register(
    Fix(
        "set_super_read_only",
        "Make the server read-only for applications",
        CAUTION,
        lambda p, v: [
            f"{_set(v, p.get('persist', True))} super_read_only = "
            f"{'ON' if str(p.get('value', 'ON')).upper() == 'ON' else 'OFF'}"
        ],
        notes="Any application writing to this server will start getting errors.",
    )
)

register(
    Fix(
        "set_writable",
        "Make the server writable",
        CAUTION,
        lambda p, v: [f"{_set(v)} super_read_only = OFF", f"{_set(v)} read_only = OFF"],
        notes="Only do this on the server that should be the single source/primary.",
    )
)


# -- async replication ---------------------------------------------------------
def _start_replica(p, v):
    thread = p.get("thread", "")
    if thread not in ("", "IO_THREAD", "SQL_THREAD"):
        raise FixParamError("invalid thread")
    return [f"START {_replica(v)} {thread}".rstrip() + _for_channel(p)]


register(Fix("start_replica", "Start the replication thread", SAFE, _start_replica, settle_seconds=3))

register(
    Fix(
        "restart_replica_io",
        "Restart the replication I/O thread (reconnect to the source)",
        SAFE,
        lambda p, v: [
            f"STOP {_replica(v)} IO_THREAD{_for_channel(p)}",
            f"START {_replica(v)} IO_THREAD{_for_channel(p)}",
        ],
        settle_seconds=5,
        notes="Only helps if the cause (network, credentials, source down) has been fixed.",
    )
)


def _skip_gtid(p, v):
    gtid = str(p.get("gtid", ""))
    if not _GTID.match(gtid):
        raise FixParamError("invalid GTID")
    r = _replica(v)
    return [
        f"STOP {r} SQL_THREAD{_for_channel(p)}",
        f"SET GTID_NEXT = {quote_str(gtid)}",
        "BEGIN",
        "COMMIT",
        "SET GTID_NEXT = 'AUTOMATIC'",
        f"START {r} SQL_THREAD{_for_channel(p)}",
    ]


register(
    Fix(
        "skip_gtid_transaction",
        "Skip the failing transaction (commit an empty one with its GTID)",
        DANGER,
        _skip_gtid,
        settle_seconds=3,
        notes="The replica will be missing whatever that transaction changed. If another error follows, the "
        "replica has probably drifted further and should be re-cloned.",
    )
)


def _skip_event(p, v):
    r = _replica(v)
    var = "sql_replica_skip_counter" if v >= (8, 0, 26) else "sql_slave_skip_counter"
    return [f"STOP {r} SQL_THREAD{_for_channel(p)}", f"SET GLOBAL {var} = 1", f"START {r} SQL_THREAD{_for_channel(p)}"]


register(
    Fix(
        "skip_one_event",
        "Skip the failing event group",
        DANGER,
        _skip_event,
        settle_seconds=3,
        notes="The replica will be missing whatever that event changed.",
    )
)


def _inject(p, v):
    gtids = p.get("gtids") or []
    if not gtids or not all(_GTID.match(str(g)) for g in gtids):
        raise FixParamError("invalid GTID list")
    out = []
    for g in gtids:
        out += [f"SET GTID_NEXT = {quote_str(g)}", "BEGIN", "COMMIT"]
    out.append("SET GTID_NEXT = 'AUTOMATIC'")
    return out


register(
    Fix(
        "inject_empty_gtids",
        "Inject empty transactions with the errant GTIDs on the source",
        DANGER,
        _inject,
        extra={"target_param": "target_server_id"},
        notes="Runs on the SOURCE, not on the replica. Afterwards every server considers those GTIDs executed, "
        "but the changes themselves exist only on the replica.",
    )
)


# -- Group Replication -----------------------------------------------------------
register(
    Fix(
        "start_group_replication",
        "Start Group Replication (rejoin the group)",
        CAUTION,
        lambda p, v: ["START GROUP_REPLICATION"],
        settle_seconds=10,
        notes="Fails if this member has transactions the group doesn't (errant transactions); the error says so.",
    )
)

register(
    Fix(
        "restart_group_replication",
        "Restart Group Replication on this member",
        CAUTION,
        lambda p, v: ["STOP GROUP_REPLICATION", "START GROUP_REPLICATION"],
        settle_seconds=10,
    )
)

register(
    Fix(
        "bootstrap_group",
        "Bootstrap the group from this member",
        DANGER,
        lambda p, v: ["SET GLOBAL group_replication_bootstrap_group = ON", "START GROUP_REPLICATION"],
        cleanup=lambda p, v: ["SET GLOBAL group_replication_bootstrap_group = OFF"],
        settle_seconds=10,
        notes="Only when every member is down. Bootstrapping while another part of the group is still running "
        "elsewhere creates two groups (split brain).",
    )
)


# -- InnoDB Cluster (MySQL Shell) ---------------------------------------------------
def _addr(p):
    a = str(p.get("address", ""))
    if not _ADDR.match(a):
        raise FixParamError("invalid address")
    return json.dumps(a)


register(
    Fix(
        "ic_rescan",
        "Rescan the cluster and add unmanaged members to the metadata",
        SAFE,
        lambda p, v: ["dba.getCluster().rescan({addUnmanaged: true})"],
        kind="mysqlsh",
    )
)

register(
    Fix(
        "ic_rejoin_instance",
        "Rejoin the instance to the cluster (MySQL Shell)",
        CAUTION,
        lambda p, v: [f"dba.getCluster().rejoinInstance({_addr(p)})"],
        kind="mysqlsh",
        settle_seconds=10,
    )
)

register(
    Fix(
        "ic_reboot_cluster",
        "Reboot the cluster from complete outage (MySQL Shell)",
        DANGER,
        lambda p, v: ["dba.rebootClusterFromCompleteOutage()"],
        kind="mysqlsh",
        settle_seconds=15,
        notes="MySQL Shell picks the member with the most transactions and refuses if members disagree.",
    )
)
