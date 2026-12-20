"""Checks for Group Replication and InnoDB Cluster (which is Group Replication + metadata + Router)."""

from ..models import Topology
from .base import CRITICAL, ERROR, GR_KINDS, INFO, WARNING, Issue, server_check, topology_check
from .replication import expand_gtid_set

IC = (Topology.INNODB_CLUSTER,)


def members(node):
    """Group membership as seen by this node."""
    return node.client.query(
        "SELECT MEMBER_ID, MEMBER_HOST, MEMBER_PORT, MEMBER_STATE, MEMBER_ROLE, MEMBER_VERSION "
        "FROM performance_schema.replication_group_members WHERE CHANNEL_NAME='group_replication_applier'"
    )


def gr_plugin_active(node):
    return (
        node.client.scalar("SELECT PLUGIN_STATUS FROM information_schema.PLUGINS WHERE PLUGIN_NAME='group_replication'")
        == "ACTIVE"
    )


def self_state(node):
    uuid = node.client.var("server_uuid")
    for m in members(node):
        if m["MEMBER_ID"] == uuid:
            return m["MEMBER_STATE"], m["MEMBER_ROLE"]
    return "OFFLINE", ""


def _online_view(ctx):
    """(node, members) for the first reachable node that is ONLINE in the group."""

    def find():
        for n in ctx.live:
            if not gr_plugin_active(n):
                continue
            view = members(n)
            me = [m for m in view if m["MEMBER_ID"] == n.client.var("server_uuid")]
            if me and me[0]["MEMBER_STATE"] == "ONLINE":
                return n, view
        return None, []

    return ctx.memo("gr_online_view", find)


def _is_ic(ctx):
    return ctx.kind == Topology.INNODB_CLUSTER


@server_check("gr.member_state", kinds=GR_KINDS, category="availability")
def member_state(ctx, node):
    """This server is not an ONLINE member of the group."""
    if not gr_plugin_active(node):
        yield Issue(
            CRITICAL,
            "Group Replication plugin is not installed/active",
            "This server cannot be part of the group.",
            node,
            key="plugin",
            manual="INSTALL PLUGIN group_replication SONAME 'group_replication.so'; and configure it "
            + (
                "(for InnoDB Cluster use dba.configureInstance() and cluster.addInstance() in MySQL Shell)."
                if _is_ic(ctx)
                else "(group name, local address, seeds)."
            ),
        )
        return
    state, role = self_state(node)
    rejoin_hint = (
        f"In MySQL Shell: dba.getCluster().rejoinInstance('{node.server.address}')"
        if _is_ic(ctx)
        else "START GROUP_REPLICATION;"
    )
    online_node, _ = _online_view(ctx)
    group_up = online_node is not None
    if state in ("OFFLINE", "ERROR") and group_up:
        errant = node.client.scalar(
            "SELECT GTID_SUBTRACT(@@GLOBAL.gtid_executed, %s)",
            (online_node.client.scalar("SELECT @@GLOBAL.gtid_executed"),),
        )
        if errant:
            primary = _primary_node(ctx)
            gtids = expand_gtid_set(errant)
            yield Issue(
                CRITICAL,
                f"Server is {state} and has transactions the group does not have",
                f"Errant GTID set: {errant}\n\nSomething was written to this server while it was outside the "
                "group, so it cannot rejoin (START GROUP_REPLICATION fails). Options:\n"
                "1. If those changes do not matter, inject empty transactions with the same GTIDs on the primary "
                "(the fix below), then start Group Replication on this server.\n"
                "2. Otherwise re-provision this server from the group with the clone plugin"
                + (
                    " (cluster.removeInstance() then cluster.addInstance() with recoveryMethod: 'clone')."
                    if _is_ic(ctx)
                    else "."
                ),
                node,
                fix_id="inject_empty_gtids" if gtids and primary else "",
                fix_params={"gtids": gtids or [], "target_server_id": primary.server.pk if primary else None},
                key="errant",
                manual=rejoin_hint,
            )
            return
    if state == "OFFLINE":
        if group_up:
            yield Issue(
                CRITICAL,
                "Server is not running Group Replication (OFFLINE)",
                "The group is running without this member, so it has less fault tolerance. Starting Group "
                "Replication makes it rejoin and catch up (by incremental recovery or clone).",
                node,
                fix_id="start_group_replication",
                key="state",
                manual=rejoin_hint,
            )
        # If no member is ONLINE the topology check offers a bootstrap fix instead.
    elif state == "ERROR":
        yield Issue(
            CRITICAL,
            "Group Replication is in ERROR state on this server",
            "The member left the group after a failure (e.g. it has transactions the group doesn't, or recovery "
            "failed). Look at the error log entries for this server. Restarting Group Replication works when the "
            "cause was transient (network, recovery credentials since fixed).",
            node,
            fix_id="restart_group_replication",
            key="state",
            manual=rejoin_hint,
        )
    elif state == "RECOVERING":
        yield Issue(
            WARNING,
            "Server is RECOVERING (catching up with the group)",
            "Normal right after joining. If it stays RECOVERING, check the error log for recovery channel errors "
            "(wrong recovery user/password, missing binary logs on donors).",
            node,
            key="recovering",
        )


@server_check("gr.settings", kinds=GR_KINDS, category="configuration")
def gr_settings(ctx, node):
    """Group Replication settings that hurt availability."""
    if not gr_plugin_active(node):
        return
    c = node.client
    if not c.var_on("group_replication_start_on_boot"):
        yield Issue(
            WARNING,
            "group_replication_start_on_boot is OFF",
            "After a restart this server will not rejoin the group by itself.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "group_replication_start_on_boot", "value": "ON"},
            key="boot",
        )
    if str(c.var("group_replication_autorejoin_tries", "3")) == "0":
        yield Issue(
            INFO,
            "group_replication_autorejoin_tries is 0",
            "After a short network glitch this member will not try to rejoin automatically.",
            node,
            fix_id="set_persist",
            fix_params={"variable": "group_replication_autorejoin_tries", "value": 3},
            key="autorejoin",
        )
    state, role = self_state(node)
    if state == "ONLINE" and role == "SECONDARY" and not c.var_on("super_read_only"):
        yield Issue(
            ERROR,
            "Secondary member is writable (super_read_only=OFF)",
            "Group Replication normally keeps secondaries super_read_only. Writes here will be rejected or conflict.",
            node,
            fix_id="set_super_read_only",
            fix_params={"value": "ON", "persist": False},
            key="sro",
        )


@server_check("gr.queues", kinds=GR_KINDS, category="performance")
def gr_queues(ctx, node):
    """Member falling behind (certification or applier queue backlog)."""
    if not gr_plugin_active(node):
        return
    row = node.client.one(
        "SELECT COUNT_TRANSACTIONS_IN_QUEUE AS cert, COUNT_TRANSACTIONS_REMOTE_IN_APPLIER_QUEUE AS applier, "
        "COUNT_CONFLICTS_DETECTED AS conflicts FROM performance_schema.replication_group_member_stats "
        "WHERE MEMBER_ID=@@server_uuid"
    )
    if not row:
        return
    limit = ctx.cfg["GR_QUEUE_WARNING"]
    for col, label in (("cert", "certification"), ("applier", "applier")):
        val = int(row[col] or 0)
        if val >= limit:
            yield Issue(
                WARNING,
                f"{val} transactions waiting in the {label} queue",
                "This member is slower than the group. Flow control may throttle writes on the primary. Check disk "
                "I/O, large transactions, and replica_parallel_workers.",
                node,
                key=label,
            )


@topology_check("gr.group_health", kinds=GR_KINDS, category="availability")
def group_health(ctx):
    """Group membership, quorum, primary and size."""
    online_node, view = _online_view(ctx)
    if online_node is None:
        reachable = [n for n in ctx.live if gr_plugin_active(n)]
        if not reachable:
            return
        # Whole group is down. Pick the member with the most transactions to bootstrap from.
        best = _most_advanced(reachable)
        if _is_ic(ctx):
            yield Issue(
                CRITICAL,
                "The InnoDB Cluster is down: no member is ONLINE",
                "Every reachable member is OFFLINE or in ERROR (complete outage). MySQL Shell's "
                "rebootClusterFromCompleteOutage() checks which member has the most data and restarts the cluster "
                "from it. Make sure every member that is still running is reachable before you do this.",
                best or reachable[0],
                fix_id="ic_reboot_cluster",
                key="outage",
                manual='mysqlsh --uri <admin>@<member> -e "dba.rebootClusterFromCompleteOutage()"',
            )
        else:
            yield Issue(
                CRITICAL,
                "The group is down: no member is ONLINE",
                "Every reachable member is OFFLINE or in ERROR. The group has to be bootstrapped again from the "
                "member with the most transactions"
                + (
                    f" ({best.name}). After that, start Group Replication on the others."
                    if best
                    else ". No single member has a superset of the others' transactions, so pick one by hand."
                ),
                best,
                fix_id="bootstrap_group" if best else "",
                key="outage",
                manual="On the most advanced member: SET GLOBAL group_replication_bootstrap_group=ON; "
                "START GROUP_REPLICATION; SET GLOBAL group_replication_bootstrap_group=OFF; then START "
                "GROUP_REPLICATION on each other member.",
            )
        return

    total = len(view)
    online = [m for m in view if m["MEMBER_STATE"] == "ONLINE"]
    bad = [m for m in view if m["MEMBER_STATE"] in ("UNREACHABLE", "ERROR")]
    if len(online) * 2 <= total:
        yield Issue(
            CRITICAL,
            f"Group has lost quorum: {len(online)} of {total} members ONLINE",
            "Without a majority the group blocks all writes. If the unreachable members are really gone, the group "
            "can be unblocked by forcing a new membership from an ONLINE member. Doing that while the others are "
            "still alive somewhere causes split brain, so this is not done automatically.",
            online_node,
            key="quorum",
            manual=(
                "MySQL Shell: dba.getCluster().forceQuorumUsingPartitionOf('<online member>')"
                if _is_ic(ctx)
                else "SET GLOBAL group_replication_force_members='<host:port of each ONLINE member's local address>';"
                " then SET GLOBAL group_replication_force_members='';"
            ),
        )
    for m in bad:
        node = ctx.node_for_address(m["MEMBER_HOST"], m["MEMBER_PORT"])
        yield Issue(
            ERROR,
            f"Member {m['MEMBER_HOST']}:{m['MEMBER_PORT']} is {m['MEMBER_STATE']} (as seen by {online_node.name})",
            "UNREACHABLE usually means the host is down or the network between members is broken. The group will "
            "expel it after group_replication_member_expel_timeout.",
            node,
            key=f"member:{m['MEMBER_ID']}",
        )
    if total < 3:
        yield Issue(
            WARNING,
            f"Group has only {total} member(s)",
            "With fewer than 3 members the group cannot survive the loss of any member without losing quorum.",
            online_node,
            key="size",
        )
    elif total % 2 == 0:
        yield Issue(
            INFO,
            f"Group has an even number of members ({total})",
            "An odd number gives the same fault tolerance with one fewer server (e.g. 3 or 5).",
            online_node,
            key="even",
        )
    single_primary = online_node.client.var_on("group_replication_single_primary_mode")
    primaries = [m for m in online if m["MEMBER_ROLE"] == "PRIMARY"]
    if single_primary and not primaries:
        yield Issue(
            CRITICAL,
            "No PRIMARY member in single-primary mode",
            "Nothing can accept writes.",
            online_node,
            key="noprimary",
        )
    versions = {m["MEMBER_VERSION"] for m in online if m.get("MEMBER_VERSION")}
    if len(versions) > 1:
        yield Issue(
            WARNING,
            "Members run different MySQL versions: " + ", ".join(sorted(versions)),
            "Fine during a rolling upgrade; otherwise finish the upgrade. Older members cannot become primary.",
            online_node,
            key="versions",
        )
    # Members this app doesn't know about.
    for m in view:
        if not ctx.node_for_address(m["MEMBER_HOST"], m["MEMBER_PORT"]):
            yield Issue(
                INFO,
                f"Group member {m['MEMBER_HOST']}:{m['MEMBER_PORT']} is not configured in this app",
                "Add it as a server in this topology so it is checked too.",
                online_node,
                key=f"unknown:{m['MEMBER_ID']}",
            )
    # Online members with a different idea of the membership (possible partition).
    reference = {m["MEMBER_ID"] for m in online}
    for n in ctx.live:
        if n is online_node or not gr_plugin_active(n):
            continue
        state, _ = self_state(n)
        if state != "ONLINE":
            continue
        other = {m["MEMBER_ID"] for m in members(n) if m["MEMBER_STATE"] == "ONLINE"}
        if other != reference:
            yield Issue(
                ERROR,
                f"{n.name} and {online_node.name} disagree on which members are ONLINE",
                "This can mean a network partition. Check connectivity between members on the "
                "group_replication_local_address port (33061 by default).",
                n,
                key=f"view:{n.name}",
            )


def _primary_node(ctx):
    """Configured node that is the PRIMARY (single-primary mode), or None."""
    online_node, view = _online_view(ctx)
    for m in view:
        if m["MEMBER_ROLE"] == "PRIMARY" and m["MEMBER_STATE"] == "ONLINE":
            n = ctx.node_for_address(m["MEMBER_HOST"], m["MEMBER_PORT"])
            if n and n.ok:
                return n
    return None


def _most_advanced(nodes):
    """Return the node whose gtid_executed contains every other node's, or None."""
    sets = {n.name: n.client.scalar("SELECT @@GLOBAL.gtid_executed") or "" for n in nodes}
    for cand in nodes:
        if all(cand.client.scalar("SELECT GTID_SUBSET(%s, %s)", (sets[o.name], sets[cand.name])) == 1 for o in nodes):
            return cand
    return None


@topology_check("ic.metadata", kinds=IC, category="availability")
def ic_metadata(ctx):
    """InnoDB Cluster metadata matches the actual group."""
    online_node, view = _online_view(ctx)
    if online_node is None:
        return
    c = online_node.client
    if not c.has_table("mysql_innodb_cluster_metadata", "instances"):
        yield Issue(
            CRITICAL,
            "InnoDB Cluster metadata schema is missing",
            "The group is running but mysql_innodb_cluster_metadata does not exist, so this is plain Group "
            "Replication, or the metadata was dropped. MySQL Router cannot route to it.",
            online_node,
            key="nometa",
            manual="Change this topology's type to Group Replication, or adopt it in MySQL Shell with "
            "dba.createCluster('<name>', {adoptFromGR: true}).",
        )
        return
    try:
        ver = c.one("SELECT major, minor, patch FROM mysql_innodb_cluster_metadata.schema_version")
    except Exception:  # noqa: BLE001
        ver = None
    if ver and int(ver["major"]) < 2:
        yield Issue(
            WARNING,
            f"InnoDB Cluster metadata schema is version {ver['major']}.{ver['minor']}.{ver['patch']}",
            "Old metadata limits what MySQL Shell and Router can do.",
            online_node,
            key="metaver",
            manual="MySQL Shell: dba.upgradeMetadata()",
        )
    meta = c.query(
        "SELECT i.address, i.mysql_server_uuid, c.cluster_name FROM mysql_innodb_cluster_metadata.instances i "
        "JOIN mysql_innodb_cluster_metadata.clusters c ON c.cluster_id=i.cluster_id"
    )
    group_uuids = {m["MEMBER_ID"]: m for m in view}
    meta_uuids = {m["mysql_server_uuid"]: m for m in meta}
    cluster = meta[0]["cluster_name"] if meta else "?"
    for uuid, m in group_uuids.items():
        if uuid not in meta_uuids:
            yield Issue(
                WARNING,
                f"{m['MEMBER_HOST']}:{m['MEMBER_PORT']} is in the group but not in the cluster metadata",
                f"Cluster '{cluster}' does not know about this member, so MySQL Router won't send traffic to it. "
                "cluster.rescan() adds it to the metadata.",
                online_node,
                fix_id="ic_rescan",
                key=f"notinmeta:{uuid}",
                manual="MySQL Shell: dba.getCluster().rescan()",
            )
    for uuid, m in meta_uuids.items():
        if uuid not in group_uuids:
            node = ctx.node_for_address(*(m["address"].rsplit(":", 1) + ["3306"])[:2])
            if node and node.ok:
                continue  # it is reachable; member_state on that node reports it with a direct fix
            yield Issue(
                ERROR,
                f"Cluster member {m['address']} is in the metadata but not in the group",
                f"It is missing from cluster '{cluster}', probably down. If the server is up, rejoin it; if it is "
                "gone for good, remove it from the cluster so the metadata is accurate.",
                online_node,
                fix_id="ic_rejoin_instance",
                fix_params={"address": m["address"]},
                key=f"missing:{uuid}",
                manual=f"MySQL Shell: dba.getCluster().rejoinInstance('{m['address']}')  or, if it is gone, "
                f"dba.getCluster().removeInstance('{m['address']}', {{force: true}})",
            )


@topology_check("ic.routers", kinds=IC, category="availability")
def ic_routers(ctx):
    """MySQL Router instances registered in the cluster metadata."""
    online_node, _ = _online_view(ctx)
    if online_node is None or not online_node.client.has_table("mysql_innodb_cluster_metadata", "routers"):
        return
    hours = ctx.cfg["ROUTER_STALE_HOURS"]
    rows = online_node.client.query(
        "SELECT router_name, address, version, last_check_in, "
        "TIMESTAMPDIFF(HOUR, last_check_in, NOW()) AS hours_ago FROM mysql_innodb_cluster_metadata.routers"
    )
    if not rows:
        yield Issue(
            INFO,
            "No MySQL Router is registered with this cluster",
            "Applications should connect through MySQL Router so they follow the primary on failover.",
            online_node,
            key="norouter",
        )
    for r in rows:
        ident = f"{r['address']}::{r['router_name']}"
        if r["last_check_in"] is None or (r["hours_ago"] is not None and int(r["hours_ago"]) >= hours):
            yield Issue(
                WARNING,
                f"Router {ident} has not checked in "
                + ("ever" if r["last_check_in"] is None else f"for {r['hours_ago']}h"),
                "Either the router is down (applications using it cannot connect) or it was decommissioned and its "
                "metadata entry should be removed.",
                online_node,
                key=f"router:{ident}",
                manual=f"If it is gone: MySQL Shell: dba.getCluster().removeRouterMetadata('{ident}')",
            )
