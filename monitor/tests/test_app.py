from unittest import mock

from django.contrib.auth.models import Permission, User
from django.core.management import call_command
from django.test import TestCase, override_settings

from monitor.models import CheckRun, Finding, FixAction, Server, Topology
from monitor.runner import FixRefused, apply_fix, auto_fix_safe

KEY = "N2b6l3o3u2n2l9p2C3z7l4b3H6d0eG9tUYl2SXlQ8ZU="


@override_settings(FIELD_ENCRYPTION_KEY=KEY)
class AppTests(TestCase):
    def setUp(self):
        self.topo = Topology.objects.create(name="prod", kind=Topology.SINGLE)
        self.server = Server(topology=self.topo, name="db1", host="db1", username="mon")
        self.server.set_password("s3cret")
        self.server.save()
        self.run = CheckRun.objects.create(topology=self.topo, status=CheckRun.DONE)

    def finding(self, fix_id="set_persist", params=None, run=None):
        return Finding.objects.create(
            run=run or self.run,
            server=self.server,
            check_id="x",
            category="c",
            severity="warning",
            title="t",
            fingerprint="fp",
            fix_id=fix_id,
            fix_params=params or {"variable": "sync_binlog", "value": 1},
        )

    def test_password_is_encrypted(self):
        self.assertNotIn("s3cret", Server.objects.get().password_encrypted)
        self.assertEqual(Server.objects.get().get_password(), "s3cret")

    @mock.patch("monitor.runner._run_sql", return_value=(True, ["SET PERSIST sync_binlog = 1"], "ok"))
    def test_apply_fix_records_audit_and_verifies(self, run_sql):
        f = self.finding()
        with mock.patch(
            "monitor.runner.run_checks", side_effect=lambda *a, **k: CheckRun.objects.create(topology=self.topo)
        ):
            action = apply_fix(f)
        self.assertTrue(action.success)
        self.assertTrue(action.verified)
        f.refresh_from_db()
        self.assertEqual(f.status, Finding.FIXED)
        self.assertEqual(FixAction.objects.count(), 1)

    def test_fix_from_old_run_is_refused(self):
        f = self.finding()
        CheckRun.objects.create(topology=self.topo, status=CheckRun.DONE)
        with self.assertRaises(FixRefused):
            apply_fix(f)

    @mock.patch("monitor.runner._run_sql", return_value=(True, [], "ok"))
    def test_auto_fix_only_runs_safe_fixes(self, run_sql):
        self.finding("set_persist")
        self.finding("kill_connection", {"id": 5})
        actions = auto_fix_safe(self.run)
        self.assertEqual([a.fix_id for a in actions], ["set_persist"])

    def test_views_require_login_and_permission(self):
        f = self.finding()
        self.assertEqual(self.client.get("/").status_code, 302)
        user = User.objects.create_user("viewer", password="pw")
        self.client.force_login(user)
        for url in ("/", f"/topology/{self.topo.pk}/", f"/run/{self.run.pk}/", "/fixes/", "/checks/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        with mock.patch("monitor.views.preview_fix", return_value=(f.fix, self.server, ["SET x"], "")):
            self.assertContains(self.client.get(f"/finding/{f.pk}/fix/"), "permission")
        with mock.patch("monitor.views.apply_fix") as af:
            self.client.post(f"/finding/{f.pk}/fix/")
            af.assert_not_called()
        user.user_permissions.add(Permission.objects.get(codename="apply_fix"))
        with mock.patch("monitor.views.apply_fix") as af:
            af.return_value = FixAction.objects.create(
                server_label="db1", fix_id="set_persist", risk="safe", statements="", success=True, verified=True
            )
            self.client.post(f"/finding/{f.pk}/fix/")
            af.assert_called_once()

    def test_danger_fix_needs_typed_server_name(self):
        user = User.objects.create_superuser("admin", password="pw")
        self.client.force_login(user)
        f = self.finding("bootstrap_group", {})
        with mock.patch("monitor.views.apply_fix") as af:
            self.client.post(f"/finding/{f.pk}/fix/", {"confirm": "yes", "typed": "wrong"})
            af.assert_not_called()
            af.return_value = FixAction.objects.create(
                server_label="db1", fix_id="x", risk="danger", statements="", success=True
            )
            self.client.post(f"/finding/{f.pk}/fix/", {"confirm": "yes", "typed": "db1"})
            af.assert_called_once()

    def test_ignored_findings_stay_ignored(self):
        from monitor.checks import Issue

        f = self.finding()
        f.fingerprint = "x|%d|k" % self.server.pk
        f.status = Finding.IGNORED
        f.save()
        with (
            mock.patch("monitor.runner.connect_all", return_value=[]),
            mock.patch(
                "monitor.runner.collect_issues",
                return_value=[(None, Issue("warning", "t", node=mock.Mock(server=self.server), key="k"))],
            ),
        ):
            with mock.patch("monitor.runner.fingerprint", return_value=f.fingerprint):
                from monitor.runner import run_checks

                run = run_checks(self.topo)
        self.assertEqual(run.findings.get().status, Finding.IGNORED)
        self.assertEqual(run.warning_count, 0)

    def test_run_checks_command_with_unreachable_server(self):
        self.server.host = "127.0.0.1"
        self.server.port = 1
        self.server.save()
        with self.assertRaises(SystemExit):
            call_command("run_checks", "--fail-on", "critical", stdout=mock.MagicMock())
        run = self.topo.latest_run()
        self.assertEqual(run.critical_count, 1)


def topology_post(kind, hosts, **extra):
    data = {
        "name": "t1",
        "kind": kind,
        "enabled": "on",
        "login-username": "mon",
        "login-password": "pw",
        "member-TOTAL_FORMS": "9",
        "member-INITIAL_FORMS": "0",
        "member-MIN_NUM_FORMS": "0",
        "member-MAX_NUM_FORMS": "9",
    }
    for i, host in enumerate(hosts):
        data[f"member-{i}-host"] = host
        data[f"member-{i}-port"] = "3306"
    data.update(extra)
    return data


@override_settings(FIELD_ENCRYPTION_KEY=KEY)
class AddTopologyTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("admin", password="pw"))

    def post(self, *args, **kwargs):
        with (
            mock.patch("monitor.views.MySQLClient", side_effect=OSError("unreachable")),
            mock.patch("monitor.discovery.MySQLClient", side_effect=OSError("unreachable")),
        ):
            return self.client.post("/topology/new/", topology_post(*args, **kwargs), follow=True)

    def test_form_asks_for_addresses_and_login(self):
        page = self.client.get("/topology/new/").content.decode()
        for label in ("Host or IP address", "Port", "MySQL user", "Password", "Add another server"):
            self.assertIn(label, page)

    def test_single_instance_creates_one_server(self):
        resp = self.post("single", ["10.0.0.15"])
        server = Server.objects.get()
        self.assertEqual(
            (server.topology.name, server.host, server.port, server.name), ("t1", "10.0.0.15", 3306, "10.0.0.15")
        )
        self.assertEqual(server.get_password(), "pw")
        self.assertContains(resp, "cannot connect")

    def test_cluster_creates_every_member_with_shared_login(self):
        self.post("innodb_cluster", ["10.0.0.1", "10.0.0.2", "10.0.0.3"])
        servers = Server.objects.order_by("host")
        self.assertEqual([s.host for s in servers], ["10.0.0.1", "10.0.0.2", "10.0.0.3"])
        self.assertTrue(all(s.username == "mon" and s.get_password() == "pw" for s in servers))

    def test_replication_needs_source_and_replica(self):
        resp = self.post("async", ["10.0.0.1"])
        self.assertContains(resp, "Enter the source and at least one replica")
        self.assertFalse(Topology.objects.exists())

    def test_missing_host_or_duplicates_rejected(self):
        self.assertContains(self.post("single", []), "host or IP address")
        self.assertContains(self.post("group", ["a", "a"]), "entered twice")
        self.assertFalse(Topology.objects.exists())


@override_settings(FIELD_ENCRYPTION_KEY=KEY)
class DiscoveryTests(TestCase):
    def test_finds_other_cluster_members(self):
        from monitor.discovery import discover_members

        from .fakes import FakeClient

        topo = Topology.objects.create(name="c", kind=Topology.INNODB_CLUSTER)
        s = Server(topology=topo, name="first", host="10.0.0.1", username="mon")
        s.set_password("pw")
        s.save()
        client = FakeClient(
            variables={"server_uuid": "u1"},
            rules=[
                (
                    r"cluster_metadata.instances",
                    [
                        {"address": "ic1:3306", "mysql_server_uuid": "u1"},
                        {"address": "ic2:3306", "mysql_server_uuid": "u2"},
                        {"address": "ic3.example.com:3307", "mysql_server_uuid": "u3"},
                    ],
                ),
                (r"replication_group_members", [{"MEMBER_ID": "u2", "MEMBER_HOST": "ic2", "MEMBER_PORT": 3306}]),
            ],
        )
        with mock.patch("monitor.discovery.MySQLClient", return_value=client):
            added, error = discover_members(topo)
        self.assertEqual(error, "")
        self.assertEqual(
            [(a.name, a.host, a.port) for a in added], [("ic2", "ic2", 3306), ("ic3", "ic3.example.com", 3307)]
        )
        self.assertEqual(added[0].get_password(), "pw")
        with mock.patch("monitor.discovery.MySQLClient", return_value=client):
            self.assertEqual(discover_members(topo)[0], [])
