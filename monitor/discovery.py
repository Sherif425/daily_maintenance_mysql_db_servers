"""Find the other members of a Group Replication group or InnoDB Cluster from the servers already known."""

import logging

from .db import MySQLClient
from .models import Server, Topology

log = logging.getLogger("monitor")


def _split_address(address):
    host, _, port = address.rpartition(":")
    return (host, int(port)) if host and port.isdigit() else (address, 3306)


def discover_members(topology):
    """Add group/cluster members that are not configured yet. Returns (added servers, error text or "")."""
    if topology.kind not in (Topology.GROUP, Topology.INNODB_CLUSTER):
        return [], ""
    servers = list(topology.servers.all())
    if not servers:
        return [], "Add at least one member first."
    known_uuids, members, errors = set(), {}, []
    for server in servers:
        try:
            client = MySQLClient(server)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{server.address}: {exc}")
            continue
        try:
            known_uuids.add(client.var("server_uuid"))
            if topology.kind == Topology.INNODB_CLUSTER and client.has_table(
                "mysql_innodb_cluster_metadata", "instances"
            ):
                # The metadata also lists members that are down right now.
                for r in client.query("SELECT address, mysql_server_uuid FROM mysql_innodb_cluster_metadata.instances"):
                    members.setdefault(r["mysql_server_uuid"], _split_address(r["address"]))
            for r in client.query(
                "SELECT MEMBER_ID, MEMBER_HOST, MEMBER_PORT FROM performance_schema.replication_group_members "
                "WHERE CHANNEL_NAME='group_replication_applier' AND MEMBER_HOST <> ''"
            ):
                members.setdefault(r["MEMBER_ID"], (r["MEMBER_HOST"], int(r["MEMBER_PORT"] or 3306)))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{server.address}: {exc}")
        finally:
            client.close()

    template = servers[0]
    taken = {(s.host.lower(), s.port) for s in servers}
    names = {s.name for s in servers}
    added = []
    for uuid, (host, port) in sorted(members.items(), key=lambda kv: kv[1]):
        if uuid in known_uuids or (host.lower(), port) in taken:
            continue
        name = host.split(".")[0] if host.split(".")[0] not in names else f"{host}:{port}"
        server = Server(
            topology=topology,
            name=name[:100],
            host=host,
            port=port,
            username=template.username,
            password_encrypted=template.password_encrypted,
            ssl_ca=template.ssl_ca,
        )
        server.save()
        added.append(server)
        taken.add((host.lower(), port))
        names.add(server.name)
        log.info("discovered %s member %s", topology, server)
    error = "" if members or not errors else "Could not read the group membership: " + "; ".join(errors)
    return added, error
