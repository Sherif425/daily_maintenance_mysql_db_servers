from django.test import TestCase

from monitor.fixes import FIXES, FixParamError, get_fix


class FixBuilderTests(TestCase):
    def test_identifiers_and_strings_are_quoted(self):
        sql = get_fix("convert_innodb").statements({"schema": "a`b", "table": "t"})
        self.assertEqual(sql, ["ALTER TABLE `a``b`.`t` ENGINE=InnoDB"])
        sql = get_fix("drop_user").statements({"user": "x'; DROP TABLE y; --", "host": "%"})
        self.assertEqual(sql, ["DROP USER 'x''; DROP TABLE y; --'@'%'"])

    def test_set_persist_validates(self):
        self.assertEqual(
            get_fix("set_persist").statements({"variable": "sync_binlog", "value": 1}), ["SET PERSIST sync_binlog = 1"]
        )
        self.assertEqual(
            get_fix("set_persist").statements({"variable": "sync_binlog", "value": 1}, (5, 7, 40)),
            ["SET GLOBAL sync_binlog = 1"],
        )
        for bad in ({"variable": "x; DROP", "value": 1}, {"variable": "x", "value": "1; DROP"}):
            with self.assertRaises(FixParamError):
                get_fix("set_persist").statements(bad)

    def test_kill_requires_integer(self):
        with self.assertRaises(FixParamError):
            get_fix("kill_query").statements({"id": "1; DROP"})

    def test_replica_keywords_follow_version(self):
        fix = get_fix("start_replica")
        self.assertEqual(
            fix.statements({"channel": "", "thread": "SQL_THREAD"}, (8, 4, 0)), ["START REPLICA SQL_THREAD"]
        )
        self.assertEqual(
            fix.statements({"channel": "c1", "thread": "IO_THREAD"}, (5, 7, 40)),
            ["START SLAVE IO_THREAD FOR CHANNEL 'c1'"],
        )

    def test_skip_gtid(self):
        g = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee:5"
        sql = get_fix("skip_gtid_transaction").statements({"channel": "", "gtid": g})
        self.assertEqual(sql[1:5], [f"SET GTID_NEXT = '{g}'", "BEGIN", "COMMIT", "SET GTID_NEXT = 'AUTOMATIC'"])
        with self.assertRaises(FixParamError):
            get_fix("skip_gtid_transaction").statements({"gtid": "'; DROP"})

    def test_bootstrap_always_turns_flag_off(self):
        fix = get_fix("bootstrap_group")
        self.assertEqual(fix.cleanup_statements({}), ["SET GLOBAL group_replication_bootstrap_group = OFF"])

    def test_shell_address_validated(self):
        self.assertEqual(
            get_fix("ic_rejoin_instance").statements({"address": "db-3.example:3306"}),
            ['dba.getCluster().rejoinInstance("db-3.example:3306")'],
        )
        with self.assertRaises(FixParamError):
            get_fix("ic_rejoin_instance").statements({"address": 'x"); os.exit(1); (":1'})

    def test_every_fix_has_a_known_risk(self):
        for fix in FIXES.values():
            self.assertIn(fix.risk, ("safe", "caution", "danger"), fix.id)
