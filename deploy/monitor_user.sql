-- Account used by the MySQL Health app. Run on every server (on a Group Replication /
-- InnoDB Cluster primary it replicates to the other members by itself).
-- Change the host part and password to suit your network.

CREATE USER IF NOT EXISTS 'mysqlhealth'@'10.%' IDENTIFIED BY 'change-me' REQUIRE SSL;

-- Read-only part: enough to run every check.
-- SELECT ON *.* is needed so information_schema.TABLES shows every table (missing primary keys,
-- MyISAM tables, fragmentation) and to read mysql.user, performance_schema and the cluster metadata.
GRANT SELECT, PROCESS, REPLICATION CLIENT ON *.* TO 'mysqlhealth'@'10.%';

-- Fix part: only needed if you want to apply fixes from the app. Leave it out for a read-only monitor.
GRANT SYSTEM_VARIABLES_ADMIN,      -- SET PERSIST / SET GLOBAL, GTID_NEXT for skipping/injecting transactions
      CONNECTION_ADMIN,            -- KILL other users' queries and connections
      REPLICATION_SLAVE_ADMIN,     -- START/STOP REPLICA, skip counter
      GROUP_REPLICATION_ADMIN,     -- START/STOP GROUP_REPLICATION, bootstrap
      CREATE USER,                 -- lock accounts without a password, drop anonymous accounts
      ALTER, INSERT                -- add primary keys, convert to InnoDB, OPTIMIZE TABLE
   ON *.* TO 'mysqlhealth'@'10.%';

-- Optional: needed to KILL sessions of accounts that have SYSTEM_USER (such as root),
-- and to lock/drop such accounts. It is a powerful privilege; grant it only if you need that.
-- GRANT SYSTEM_USER ON *.* TO 'mysqlhealth'@'10.%';

-- InnoDB Cluster fixes run MySQL Shell AdminAPI commands (rejoinInstance, rescan,
-- rebootClusterFromCompleteOutage). Those need a cluster admin account: either register the cluster's
-- servers in the app with the account created by dba.configureInstance({clusterAdmin: ...}), or
-- create one with cluster.setupAdminAccount('mysqlhealth'@'10.%').
