from django.test import TestCase, override_settings

from monitor.checks import Node
from monitor.checks.replication import expand_gtid_set
from monitor.models import Server, Topology
from monitor.runner import collect_issues

from .fakes import FakeClient

KEY = "N2b6l3o3u2n2l9p2C3z7l4b3H6d0eG9tUYl2SXlQ8ZU="


def titles(issues):
    return [i.title for _, i in issues]


def find(issues, text):
    return [i for _, i in issues if text in i.title]


@override_settings(FIELD_ENCRYPTION_KEY=KEY)
class Base(TestCase):
    kind = Topology.SINGLE

    def setUp(self):
        self.topo = Topology.objects.create(name="t", kind=self.kind)

    def node(self, name="db1", client=None, host=None):
        s = Server.objects.create(topology=self.topo, name=name, host=host or name, username="u")
        return Node(s, client)


class SingleInstanceTests(Base):
    def test_healthy_server_has_no_problems(self):
        issues = collect_issues(self.topo, [self.node(client=FakeClient())])
        bad = [i for _, i in issues if i.severity in ("critical", "error", "warning")]
        self.assertEqual(bad, [], titles(issues))

    def test_unreachable_server_is_critical(self):
        issues = collect_issues(self.topo, [self.node(client=None)])
        issues[0][1].node.error = "refused"
        self.assertEqual(issues[0][1].severity, "critical")
        self.assertIn("Cannot connect", issues[0][1].title)

    def test_settings_and_schema_problems_offer_fixes(self):
        client = FakeClient(
            variables={"innodb_flush_log_at_trx_commit": "2", "binlog_expire_logs_seconds": "0", "sync_binlog": "0"},
            rules=[
                (r"TABLE_CONSTRAINTS", [{"TABLE_SCHEMA": "app", "TABLE_NAME": "nopk", "TABLE_ROWS": 5}]),
                (
                    r"ENGINE NOT IN",
                    [{"TABLE_SCHEMA": "app", "TABLE_NAME": "old", "ENGINE": "MyISAM", "TABLE_ROWS": 1, "size": 10}],
                ),
                (
                    r"FROM mysql.user",
                    [
                        {
                            "User": "",
                            "Host": "localhost",
                            "plugin": "caching_sha2_password",
                            "authentication_string": "",
                            "account_locked": "N",
                        },
                        {
                            "User": "app",
                            "Host": "%",
                            "plugin": "caching_sha2_password",
                            "authentication_string": "",
                            "account_locked": "N",
                        },
                        {
                            "User": "sock",
                            "Host": "localhost",
                            "plugin": "auth_socket",
                            "authentication_string": "",
                            "account_locked": "N",
                        },
                    ],
                ),
            ],
        )
        issues = collect_issues(self.topo, [self.node(client=client)])
        fixes = {i.title: (i.fix_id, i.fix_params) for _, i in issues}
        self.assertEqual(fixes["innodb_flush_log_at_trx_commit = 2 (not 1)"][0], "set_persist")
        self.assertEqual(fixes["Binary logs are never purged automatically"][1]["value"], 604800)
        self.assertEqual(fixes["Table app.nopk has no primary key"][0], "add_invisible_pk")
        self.assertEqual(fixes["Table app.old uses the MyISAM engine"][0], "convert_innodb")
        self.assertEqual(fixes["Anonymous account ''@'localhost' exists"][0], "drop_user")
        self.assertEqual(fixes["Account 'app'@'%' has no password"][0], "lock_user")
        self.assertFalse(find(issues, "'sock'"), "socket-auth accounts have no password by design")

    def test_long_query_offers_kill(self):
        client = FakeClient(
            rules=[
                (
                    r"PROCESSLIST\s+WHERE",
                    [
                        {
                            "ID": 42,
                            "USER": "app",
                            "HOST": "x",
                            "DB": "d",
                            "COMMAND": "Query",
                            "TIME": 900,
                            "STATE": "Sending data",
                            "INFO": "SELECT 1",
                        }
                    ],
                )
            ]
        )
        issue = find(collect_issues(self.topo, [self.node(client=client)]), "Query running")[0]
        self.assertEqual((issue.fix_id, issue.fix_params), ("kill_query", {"id": 42}))

    def test_eol_version(self):
        client = FakeClient(version=(5, 7, 44))
        self.assertTrue(find(collect_issues(self.topo, [self.node(client=client)]), "end of life"))

    def test_broken_check_is_reported_not_raised(self):
        def boom(sql, args):
            raise RuntimeError("no privilege")

        client = FakeClient(rules=[(r"FROM mysql.user", boom)])
        issues = collect_issues(self.topo, [self.node(client=client)])
        self.assertTrue(find(issues, "'security.accounts' could not run"))


class AsyncReplicationTests(Base):
    kind = Topology.ASYNC

    def replica(self, **over):
        row = {
            "Channel_Name": "",
            "Source_Host": "src",
            "Source_Port": 3306,
            "Slave_IO_Running": "Yes",
            "Slave_SQL_Running": "Yes",
            "Last_IO_Errno": 0,
            "Last_IO_Error": "",
            "Last_SQL_Errno": 0,
            "Last_SQL_Error": "",
            "Seconds_Behind_Master": 0,
        }
        row.update(over)
        return row

    def test_sql_error_with_gtid_offers_skip(self):
        gtid = "3E11FA47-71CA-11E1-9E33-C80AA9429562:23".lower()
        rep = FakeClient(
            variables={"super_read_only": "ON"},
            replica=[self.replica(Slave_SQL_Running="No", Last_SQL_Errno=1062, Last_SQL_Error="Duplicate entry")],
            rules=[
                (
                    r"applier_status_by_worker",
                    [{"LAST_ERROR_MESSAGE": f"Worker 1 failed executing transaction '{gtid}' at source log"}],
                )
            ],
        )
        issues = collect_issues(self.topo, [self.node("src", FakeClient()), self.node("rep", rep)])
        issue = find(issues, "applier stopped with error 1062")[0]
        self.assertEqual(issue.severity, "critical")
        self.assertEqual(issue.fix_id, "skip_gtid_transaction")
        self.assertEqual(issue.fix_params["gtid"], gtid)

    def test_stopped_threads_and_lag(self):
        rep = FakeClient(variables={"super_read_only": "ON"}, replica=[self.replica(Slave_IO_Running="No")])
        issues = collect_issues(self.topo, [self.node("src", FakeClient()), self.node("rep", rep)])
        self.assertEqual(find(issues, "I/O thread is stopped")[0].fix_params, {"channel": "", "thread": "IO_THREAD"})

        rep = FakeClient(variables={"super_read_only": "ON"}, replica=[self.replica(Seconds_Behind_Master=4000)])
        issues = collect_issues(self.topo, [self.node("src2", FakeClient()), self.node("rep2", rep)])
        self.assertEqual(find(issues, "4000s behind")[0].severity, "error")

    def test_writable_replica_and_duplicate_server_id(self):
        rep = FakeClient(replica=[self.replica()])
        issues = collect_issues(self.topo, [self.node("src", FakeClient()), self.node("rep", rep)])
        self.assertEqual(find(issues, "Replica is writable")[0].fix_id, "set_super_read_only")
        self.assertTrue(find(issues, "server_id 10 is used by"))

    def test_errant_gtids_inject_on_source(self):
        src, rep = (
            FakeClient(variables={"server_id": "1"}),
            FakeClient(variables={"server_id": "2", "super_read_only": "ON"}, replica=[self.replica()]),
        )
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        src.rules = [(r"GTID_SUBTRACT", [{"x": f"{uuid}:1-2"}]), (r"gtid_executed", [{"x": "s"}])]
        rep.rules = [(r"gtid_executed", [{"x": "r"}])]
        src_node = self.node("src", src)
        issues = collect_issues(self.topo, [src_node, self.node("rep", rep)])
        issue = find(issues, "errant transactions")[0]
        self.assertEqual(issue.fix_params["gtids"], [f"{uuid}:1", f"{uuid}:2"])
        self.assertEqual(issue.fix_params["target_server_id"], src_node.server.pk)


class GroupReplicationTests(Base):
    kind = Topology.GROUP

    def gr_client(self, uuid, host, state="ONLINE", role="SECONDARY", view=None, **variables):
        c = FakeClient(
            variables={
                "server_uuid": uuid,
                "server_id": uuid[-1],
                "hostname": host,
                "group_replication_start_on_boot": "ON",
                "group_replication_single_primary_mode": "ON",
                "super_read_only": "ON" if role == "SECONDARY" else "OFF",
                **variables,
            }
        )
        members = view if view is not None else []
        c.rules = [
            (r"PLUGIN_STATUS", [{"s": "ACTIVE"}]),
            (r"replication_group_members", lambda sql, a: members),
            (r"GTID_SUBTRACT", [{"x": ""}]),
            (r"gtid_executed", [{"x": ""}]),
        ]
        return c

    def m(self, uuid, host, state="ONLINE", role="SECONDARY"):
        return {
            "MEMBER_ID": uuid,
            "MEMBER_HOST": host,
            "MEMBER_PORT": 3306,
            "MEMBER_STATE": state,
            "MEMBER_ROLE": role,
            "MEMBER_VERSION": "8.4.3",
        }

    def test_offline_member_gets_start_fix(self):
        view = [self.m("u1", "gr1", role="PRIMARY"), self.m("u2", "gr2")]
        n1 = self.node("gr1", self.gr_client("u1", "gr1", role="PRIMARY", view=view))
        n2 = self.node("gr2", self.gr_client("u2", "gr2", view=view))
        n3 = self.node("gr3", self.gr_client("u3", "gr3", view=[self.m("u3", "gr3", "OFFLINE", "")]))
        issues = collect_issues(self.topo, [n1, n2, n3])
        issue = find(issues, "not running Group Replication")[0]
        self.assertEqual((issue.node.name, issue.fix_id), ("gr3", "start_group_replication"))
        self.assertTrue(find(issues, "only 2 member(s)"))

    def test_whole_group_down_offers_bootstrap_on_most_advanced(self):
        nodes = []
        for i in (1, 2, 3):
            c = self.gr_client(f"u{i}", f"gr{i}", view=[])
            c.rules.insert(0, (r"GTID_SUBSET", [{"x": 1 if i == 2 else 0}]))
            nodes.append(self.node(f"gr{i}", c))
        issue = find(collect_issues(self.topo, nodes), "group is down")[0]
        self.assertEqual((issue.node.name, issue.fix_id), ("gr2", "bootstrap_group"))

    def test_quorum_loss_has_no_automatic_fix(self):
        view = [
            self.m("u1", "gr1", role="PRIMARY"),
            self.m("u2", "gr2", "UNREACHABLE"),
            self.m("u3", "gr3", "UNREACHABLE"),
        ]
        issues = collect_issues(self.topo, [self.node("gr1", self.gr_client("u1", "gr1", role="PRIMARY", view=view))])
        issue = find(issues, "lost quorum")[0]
        self.assertEqual((issue.severity, issue.fix_id), ("critical", ""))

    def test_writable_secondary(self):
        view = [self.m("u1", "gr1", role="PRIMARY"), self.m("u2", "gr2"), self.m("u3", "gr3")]
        nodes = [
            self.node("gr1", self.gr_client("u1", "gr1", role="PRIMARY", view=view)),
            self.node("gr2", self.gr_client("u2", "gr2", view=view, super_read_only="OFF")),
            self.node("gr3", self.gr_client("u3", "gr3", view=view)),
        ]
        issue = find(collect_issues(self.topo, nodes), "Secondary member is writable")[0]
        self.assertEqual(issue.fix_params, {"value": "ON", "persist": False})


class InnoDBClusterTests(GroupReplicationTests):
    kind = Topology.INNODB_CLUSTER

    def test_whole_group_down_offers_bootstrap_on_most_advanced(self):
        nodes = [self.node(f"ic{i}", self.gr_client(f"u{i}", f"ic{i}", view=[])) for i in (1, 2, 3)]
        issue = find(collect_issues(self.topo, nodes), "InnoDB Cluster is down")[0]
        self.assertEqual(issue.fix_id, "ic_reboot_cluster")

    def test_member_missing_from_group_offers_shell_rejoin(self):
        view = [self.m("u1", "ic1", role="PRIMARY"), self.m("u2", "ic2")]
        c1 = self.gr_client("u1", "ic1", role="PRIMARY", view=view)
        c1.rules.insert(
            0,
            (
                r"mysql_innodb_cluster_metadata.instances",
                [
                    {"address": "ic1:3306", "mysql_server_uuid": "u1", "cluster_name": "c"},
                    {"address": "ic2:3306", "mysql_server_uuid": "u2", "cluster_name": "c"},
                    {"address": "ic3:3306", "mysql_server_uuid": "u3", "cluster_name": "c"},
                ],
            ),
        )
        c1.rules.insert(0, (r"schema_version", [{"major": 2, "minor": 2, "patch": 0}]))
        c1.rules.insert(
            0,
            (
                r"\.routers",
                [{"router_name": "r1", "address": "app1", "version": "8.4", "last_check_in": None, "hours_ago": None}],
            ),
        )
        issues = collect_issues(
            self.topo, [self.node("ic1", c1), self.node("ic2", self.gr_client("u2", "ic2", view=view))]
        )
        issue = find(issues, "ic3:3306 is in the metadata but not in the group")[0]
        self.assertEqual((issue.fix_id, issue.fix_params), ("ic_rejoin_instance", {"address": "ic3:3306"}))
        self.assertTrue(find(issues, "Router app1::r1 has not checked in ever"))


class GtidSetTests(TestCase):
    def test_expand(self):
        u = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertEqual(expand_gtid_set(f"{u}:1-3:7,\n{u}:9"), [f"{u}:1", f"{u}:2", f"{u}:3", f"{u}:7", f"{u}:9"])
        self.assertEqual(expand_gtid_set(f"{u}:tag:5"), [f"{u}:tag:5"])
        self.assertIsNone(expand_gtid_set(f"{u}:1-1000", limit=10))
