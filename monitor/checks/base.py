"""Check registry and the objects checks work with."""

from dataclasses import dataclass, field
from typing import Callable, Optional

from django.conf import settings

from ..models import Finding, Topology

ALL_KINDS = (Topology.SINGLE, Topology.ASYNC, Topology.GROUP, Topology.INNODB_CLUSTER)
GR_KINDS = (Topology.GROUP, Topology.INNODB_CLUSTER)

CRITICAL, ERROR, WARNING, INFO = Finding.CRITICAL, Finding.ERROR, Finding.WARNING, Finding.INFO


@dataclass
class Node:
    """A configured server plus its live connection (or the reason it has none)."""

    server: object
    client: Optional[object] = None
    error: str = ""

    @property
    def ok(self):
        return self.client is not None

    @property
    def name(self):
        return self.server.name


@dataclass
class Issue:
    severity: str
    title: str
    detail: str = ""
    node: Optional[Node] = None
    fix_id: str = ""
    fix_params: dict = field(default_factory=dict)
    key: str = ""
    manual: str = ""
    category: str = ""


@dataclass
class CheckDef:
    id: str
    func: Callable
    kinds: tuple
    category: str
    scope: str  # "server" or "topology"
    description: str


REGISTRY: list[CheckDef] = []


def _register(scope, check_id, kinds, category):
    def deco(func):
        REGISTRY.append(
            CheckDef(
                id=check_id,
                func=func,
                kinds=tuple(kinds),
                category=category,
                scope=scope,
                description=(func.__doc__ or "").strip().splitlines()[0] if func.__doc__ else check_id,
            )
        )
        return func

    return deco


def server_check(check_id, kinds=ALL_KINDS, category="configuration"):
    """Decorator: func(ctx, node) is called once per reachable server and yields Issues."""
    return _register("server", check_id, kinds, category)


def topology_check(check_id, kinds=ALL_KINDS, category="replication"):
    """Decorator: func(ctx) is called once per topology and yields Issues."""
    return _register("topology", check_id, kinds, category)


class CheckContext:
    def __init__(self, topology, nodes):
        self.topology = topology
        self.nodes = nodes
        self.cfg = settings.MYSQLHEALTH
        self.cache = {}

    @property
    def kind(self):
        return self.topology.kind

    @property
    def live(self):
        return [n for n in self.nodes if n.ok]

    def memo(self, key, fn):
        if key not in self.cache:
            self.cache[key] = fn()
        return self.cache[key]

    def node_for_address(self, host, port):
        """Find the configured node matching a host/port reported by MySQL."""
        port = int(port or 3306)
        host = (host or "").lower()
        for n in self.nodes:
            if int(n.server.port) == port and n.server.host.lower() == host:
                return n
        for n in self.live:  # fall back to report_host/hostname reported by the server itself
            names = {str(n.client.var("hostname", "")).lower(), str(n.client.var("report_host", "") or "").lower()}
            if host in names and int(n.client.var("port", 3306)) == port:
                return n
        return None
