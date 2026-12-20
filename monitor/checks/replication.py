"""Checks for classic asynchronous (source/replica, a.k.a. master/slave) replication."""

import re

from ..models import Topology
from .base import CRITICAL, ERROR, INFO, WARNING, Issue, server_check, topology_check

GTID_IN_ERROR = re.compile(r"transaction '([0-9a-fA-F-]{36}(?::[A-Za-z0-9_]+)?:\d+)'")

# Topology kinds where inbound async channels are expected/allowed.
CHANNEL_KINDS = (Topology.SINGLE, Topology.ASYNC, Topology.GROUP, Topology.INNODB_CLUSTER)


def async_channels(node):
    """SHOW REPLICA STATUS rows, without Group Replication's internal channels."""
    rows = node.client.replica_status()
    return [r for r in rows if not str(r.get("Channel_Name", "")).startswith("group_replication_")]


def channel_label(ch):
    name = ch.get("Channel_Name") or ""
    return f"channel '{name}'" if name else "default channel"


def _failing_gtid(node, channel):
    c = node.client
    try:
        rows = c.query(
            "SELECT LAST_ERROR_MESSAGE FROM performance_schema.replication_applier_status_by_worker "
            "WHERE CHANNEL_NAME=%s AND LAST_ERROR_NUMBER<>0",
            (channel,),
        )
        rows += c.query(
            "SELECT LAST_ERROR_MESSAGE FROM performance_schema.replication_applier_status_by_coordinator "
            "WHERE CHANNEL_NAME=%s AND LAST_ERROR_NUMBER<>0",
            (channel,),
        )
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        m = GTID_IN_ERROR.search(r["LAST_ERROR_MESSAGE"] or "")
        if m:
            return m.group(1)
    return None


@server_check("replica.threads", kinds=CHANNEL_KINDS, category="replication")
def replica_threads(ctx, node):
    """Replication I/O or SQL (applier) thread stopped or failing."""
    for ch in async_channels(node):
        name = ch.get("Channel_Name") or ""
        label = channel_label(ch)
        src = f"{ch.get('Source_Host')}:{ch.get('Source_Port')}"
        io, sql = ch.get("Replica_IO_Running"), ch.get("Replica_SQL_Running")
        io_err, sql_err = int(ch.get("Last_IO_Errno") or 0), int(ch.get("Last_SQL_Errno") or 0)

        if sql != "Yes":
            if sql_err:
                gtid = _failing_gtid(node, name) if node.client.var_on("gtid_mode") else None
                detail = (
                    f"Replication from {src} stopped on error {sql_err}:\n{ch.get('Last_SQL_Error')}\n\n"
                    "The replica's data now differs from the source for the failed transaction. "
                    "Usually the right fix is to find why (a row missing or duplicated on the replica), repair that "
                    "row, and then START REPLICA. Skipping the transaction gets replication moving but leaves the "
                    "data inconsistent; verify afterwards with pt-table-checksum or rebuild the replica."
                )
                if gtid:
                    fix_id, params = "skip_gtid_transaction", {"channel": name, "gtid": gtid}
                elif not node.client.var_on("gtid_mode"):
                    fix_id, params = "skip_one_event", {"channel": name}
                else:
                    fix_id, params = "", {}
                yield Issue(
                    CRITICAL,
                    f"Replication applier stopped with error {sql_err} ({label})",
                    detail,
                    node,
                    fix_id=fix_id,
                    fix_params=params,
                    key=f"sql:{name}",
                    manual="Inspect performance_schema.replication_applier_status_by_worker for the failing "
                    "statement, repair the row on the replica, then run START REPLICA SQL_THREAD.",
                )
            else:
                yield Issue(
                    ERROR,
                    f"Replication applier (SQL thread) is stopped ({label})",
                    f"Replica of {src}. No error is recorded, so it was probably stopped by hand.",
                    node,
                    fix_id="start_replica",
                    fix_params={"channel": name, "thread": "SQL_THREAD"},
                    key=f"sql:{name}",
                )

        if io != "Yes":
            if io_err:
                hint = {
                    1236: "The source no longer has the binary logs this replica needs (purged). The replica must "
                    "be re-provisioned from a fresh backup or clone, or the missing GTIDs handled.",
                    2003: "The replica cannot reach the source. Check the source is up, the host/port, and firewalls.",
                    2005: "The source host name cannot be resolved.",
                    1045: "The replication user's password is wrong or the account is missing on the source.",
                    2061: "caching_sha2_password needs TLS or GET_SOURCE_PUBLIC_KEY=1 in CHANGE REPLICATION SOURCE TO.",
                    13117: "Fatal error reading from the source; check the source error log.",
                }.get(io_err, "Check the source is reachable and the replication account works.")
                yield Issue(
                    CRITICAL if io == "No" else ERROR,
                    f"Replica cannot read from source {src}: error {io_err} ({label})",
                    f"{ch.get('Last_IO_Error')}\n\n{hint}",
                    node,
                    fix_id="restart_replica_io",
                    fix_params={"channel": name},
                    key=f"io:{name}",
                    manual=hint,
                )
            elif io == "Connecting":
                yield Issue(
                    WARNING,
                    f"Replica is still connecting to source {src} ({label})",
                    "",
                    node,
                    key=f"io:{name}",
                )
            else:
                yield Issue(
                    ERROR,
                    f"Replication I/O thread is stopped ({label})",
                    f"Replica of {src}. No error is recorded, so it was probably stopped by hand.",
                    node,
                    fix_id="start_replica",
                    fix_params={"channel": name, "thread": "IO_THREAD"},
                    key=f"io:{name}",
                )

        lag = ch.get("Seconds_Behind_Source")
        if io == "Yes" and sql == "Yes" and lag is not None:
            lag = int(lag)
            if lag >= ctx.cfg["REPLICA_LAG_ERROR"]:
                sev = ERROR
            elif lag >= ctx.cfg["REPLICA_LAG_WARNING"]:
                sev = WARNING
            else:
                sev = None
            if sev:
                yield Issue(
                    sev,
                    f"Replica is {lag}s behind source {src} ({label})",
                    "Common causes: large transactions, missing primary keys (full scans per row), a slow disk, "
                    "or single-threaded apply. Consider replica_parallel_workers > 1 with "
                    "replica_preserve_commit_order=ON.",
                    node,
                    key=f"lag:{name}",
                )


@server_check("replica.read_only", kinds=(Topology.ASYNC,), category="replication")
def replica_read_only(ctx, node):
    """Replica accepts writes (super_read_only is off)."""
    if async_channels(node) and not node.client.var_on("super_read_only"):
        yield Issue(
            WARNING,
            "Replica is writable (super_read_only=OFF)",
            "Writes made directly on a replica are not on the source, and are the most common reason replication "
            "later breaks with duplicate-key or missing-row errors. If an application writes here on purpose, "
            "ignore this.",
            node,
            fix_id="set_super_read_only",
            fix_params={"value": "ON"},
            key="sro",
        )
    if async_channels(node) and not node.client.var_on("relay_log_recovery"):
        yield Issue(
            INFO,
            "relay_log_recovery is OFF on a replica",
            "With it ON the replica recovers cleanly after a crash by re-fetching relay logs.",
            node,
            key="rlr",
            manual="Set relay_log_recovery=ON in my.cnf (read-only variable; needs a restart).",
        )


def _sources(ctx):
    """Reachable nodes in an async topology that don't replicate from anyone."""
    return [n for n in ctx.live if not async_channels(n)]


@topology_check("async.source", kinds=(Topology.ASYNC,))
def async_source(ctx):
    """There should be exactly one writable source."""
    if len(ctx.live) < len(ctx.nodes):
        return  # unreachable nodes are reported separately; avoid misleading role guesses
    sources = _sources(ctx)
    if not sources:
        yield Issue(
            INFO,
            "Every server replicates from another (circular replication or the source is not in this topology)",
            "Add the source server to this topology so it can be checked too.",
            key="nosrc",
        )
    writable = [n for n in sources if not n.client.var_on("read_only")]
    if len(sources) >= 1 and not writable:
        for n in sources:
            yield Issue(
                WARNING,
                f"Source {n.name} is read-only",
                "Applications cannot write. If this is the intended primary (e.g. after a switchover), make it "
                "writable.",
                n,
                fix_id="set_writable",
                key="src_ro",
            )
    if len(writable) > 1:
        yield Issue(
            WARNING,
            f"{len(writable)} writable servers do not replicate from anyone: " + ", ".join(n.name for n in writable),
            "Only one server should take writes in source/replica replication.",
            key="multisrc",
        )


@topology_check("async.version_order", kinds=(Topology.ASYNC,))
def version_order(ctx):
    """Replica runs an older MySQL version than its source."""
    for n in ctx.live:
        for ch in async_channels(n):
            src = ctx.node_for_address(ch.get("Source_Host"), ch.get("Source_Port"))
            if src and src.ok and src.client.version > n.client.version:
                yield Issue(
                    WARNING,
                    f"Replica {n.name} ({n.client.version_string}) is older than its source {src.name} "
                    f"({src.client.version_string})",
                    "Replicating from a newer to an older version is not supported. Upgrade replicas first.",
                    n,
                    key=f"ver:{src.name}",
                )


def expand_gtid_set(gtid_set, limit=200):
    """Turn 'uuid:1-3:7,uuid2:5' into ['uuid:1','uuid:2','uuid:3','uuid:7','uuid2:5'].

    Returns None when the set has more than `limit` transactions.
    """
    out = []
    for part in (gtid_set or "").replace("\n", "").split(","):
        part = part.strip()
        if not part:
            continue
        pieces = part.split(":")
        uuid = pieces[0]
        tag = ""
        for p in pieces[1:]:
            if not re.match(r"^\d", p):  # 8.3+ tagged GTIDs: uuid:tag:1-5
                tag = p + ":"
                continue
            lo, _, hi = p.partition("-")
            lo, hi = int(lo), int(hi or lo)
            if len(out) + (hi - lo + 1) > limit:
                return None
            out.extend(f"{uuid}:{tag}{i}" for i in range(lo, hi + 1))
    return out


@topology_check("async.errant_gtids", kinds=(Topology.ASYNC,))
def errant_gtids(ctx):
    """Replica has transactions that never happened on its source (errant GTIDs)."""
    for n in ctx.live:
        if not n.client.var_on("gtid_mode"):
            continue
        for ch in async_channels(n):
            src = ctx.node_for_address(ch.get("Source_Host"), ch.get("Source_Port"))
            if not src or not src.ok:
                continue
            replica_set = n.client.scalar("SELECT @@GLOBAL.gtid_executed")
            source_set = src.client.scalar("SELECT @@GLOBAL.gtid_executed")
            errant = src.client.scalar("SELECT GTID_SUBTRACT(%s, %s)", (replica_set, source_set))
            if errant:
                gtids = expand_gtid_set(errant)
                yield Issue(
                    ERROR,
                    f"Replica {n.name} has errant transactions not on its source {src.name}",
                    f"Errant GTID set: {errant}\n\nSomeone wrote directly to the replica. These transactions will "
                    "break failover: if this replica is promoted, the other replicas try to fetch them. "
                    "Either undo the changes on the replica, or (if the data is fine) inject empty transactions with "
                    "the same GTIDs on the source so every server agrees. The fix does the latter.",
                    n,
                    fix_id="inject_empty_gtids" if gtids else "",
                    fix_params={"gtids": gtids or [], "target_server_id": src.server.pk},
                    key=f"errant:{src.name}",
                    manual="Too many errant transactions to inject automatically; consider re-cloning the replica."
                    if not gtids
                    else "",
                )


@topology_check("topology.unique_ids", kinds=(Topology.ASYNC, Topology.GROUP, Topology.INNODB_CLUSTER))
def unique_ids(ctx):
    """Two servers share a server_id or server_uuid."""
    for var in ("server_id", "server_uuid"):
        seen = {}
        for n in ctx.live:
            seen.setdefault(str(n.client.var(var)), []).append(n)
        for value, nodes in seen.items():
            if len(nodes) > 1:
                yield Issue(
                    CRITICAL,
                    f"{var} {value} is used by {', '.join(n.name for n in nodes)}",
                    "Replication silently skips or loops events between servers with the same id. "
                    + (
                        "Delete auto.cnf in the datadir of the cloned server and restart it to get a new UUID."
                        if var == "server_uuid"
                        else "Give each server a unique server_id in my.cnf."
                    ),
                    key=f"{var}:{value}",
                )


@topology_check("topology.gtid_mode", kinds=(Topology.ASYNC,))
def gtid_consistency(ctx):
    """GTID mode differs between servers."""
    modes = {n.name: str(n.client.var("gtid_mode")) for n in ctx.live}
    if len(set(modes.values())) > 1:
        yield Issue(
            WARNING,
            "gtid_mode differs between servers: " + ", ".join(f"{k}={v}" for k, v in modes.items()),
            "Mixed GTID modes are only valid during a migration. GTID-based replication makes failover much simpler.",
            key="gtid",
        )
    off = [n for n in ctx.live if str(n.client.var("gtid_mode")).upper() != "ON"]
    if off and len(set(modes.values())) == 1:
        yield Issue(
            INFO,
            "GTIDs are not enabled",
            "With gtid_mode=ON and auto-positioning, replicas can be re-pointed to a new source without finding "
            "binary log coordinates by hand.",
            key="gtid_off",
        )
