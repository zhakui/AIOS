"""Schema migration: additive, idempotent, and lossless for existing rows.

The runtime has no migration framework - `CREATE TABLE IF NOT EXISTS` cannot widen a table
that already exists - so a new column is silently absent on upgrade unless it is added
explicitly. These tests pin that behaviour against a real pre-upgrade database rather than
a freshly created one, which is the only shape where the bug would show up.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aios.infra.database.store import Store

# Not a second source of truth: a schema bump (e.g. user_version 5→6 for model
# packages) must not leave this suite asserting the stale number.
CURRENT_VERSION = Store(":memory:").db.execute("PRAGMA user_version").fetchone()[0]

# The exact pre-P2 shapes, as they existed at user_version=3.
LEGACY_SCHEMA = """
CREATE TABLE network_usage(
    app_id TEXT NOT NULL, user_id TEXT NOT NULL, period TEXT NOT NULL,
    bytes INTEGER NOT NULL, PRIMARY KEY(app_id,user_id,period));
CREATE TABLE transfers(
    id TEXT PRIMARY KEY, app_id TEXT NOT NULL, user_id TEXT NOT NULL,
    state TEXT NOT NULL, response TEXT, error TEXT, created REAL NOT NULL);
INSERT INTO network_usage VALUES('com.example.old','driver','2026-10-08',4096);
INSERT INTO transfers VALUES('t1','com.example.old','driver','queued',NULL,NULL,1.0);
"""

# user_version=4 added the network accounting columns but not media blobs.
V4_SCHEMA = LEGACY_SCHEMA + """
ALTER TABLE network_usage ADD COLUMN requests INTEGER NOT NULL DEFAULT 0;
ALTER TABLE network_usage ADD COLUMN failed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE transfers ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE transfers ADD COLUMN expires_at REAL NOT NULL DEFAULT 0;
"""


def legacy_database(directory, version=3):
    path = Path(directory) / "legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript(V4_SCHEMA if version == 4 else LEGACY_SCHEMA)
    connection.execute("PRAGMA user_version=%d" % version)
    connection.commit()
    connection.close()
    return path


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()

    def columns(self, store, table):
        return [row["name"] for row in store.db.execute("PRAGMA table_info(%s)" % table)]

    def test_upgrade_adds_the_new_columns_without_losing_rows(self):
        store = Store(legacy_database(self.temp.name))
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], CURRENT_VERSION)
        for column in ("requests", "failed"):
            self.assertIn(column, self.columns(store, "network_usage"))
        for column in ("attempts", "expires_at"):
            self.assertIn(column, self.columns(store, "transfers"))
        row = store.db.execute("SELECT * FROM network_usage").fetchone()
        # the pre-existing tally survives, and the new counters default to zero
        self.assertEqual(row["bytes"], 4096)
        self.assertEqual(row["period"], "2026-10-08")
        self.assertEqual(row["requests"], 0)
        self.assertEqual(row["failed"], 0)
        transfer = store.db.execute("SELECT id,state FROM transfers").fetchone()
        self.assertEqual((transfer["id"], transfer["state"]), ("t1", "queued"))
        store.close()

    def test_upgrade_is_idempotent(self):
        path = legacy_database(self.temp.name)
        Store(path).close()
        # Re-opening an already-upgraded database must not re-add columns or fail.
        second = Store(path)
        self.assertEqual(second.db.execute("PRAGMA user_version").fetchone()[0], CURRENT_VERSION)
        self.assertEqual(self.columns(second, "network_usage").count("requests"), 1)
        self.assertEqual(second.db.execute("SELECT COUNT(*) FROM network_usage").fetchone()[0], 1)
        second.close()

    def test_v4_database_gains_media_blobs_and_a_generation_counter(self):
        store = Store(legacy_database(self.temp.name, version=4))
        self.assertIn("content", self.columns(store, "media_blobs"))
        self.assertIn("generation", self.columns(store, "media_blobs"))
        counter = store.db.execute("SELECT value FROM meta WHERE key='lease.generation'").fetchone()
        self.assertIsNotNone(counter, "the durable lease generation counter must be seeded on upgrade")
        self.assertEqual(counter[0], "0")
        # the v4 network columns survive the v5 step
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM network_usage").fetchone()[0], 1)
        store.close()

    def test_a_newer_schema_is_refused_rather_than_downgraded(self):
        path = Path(self.temp.name) / "future.db"
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA user_version=%d" % (CURRENT_VERSION + 1))
        connection.commit()
        connection.close()
        with self.assertRaises(RuntimeError):
            Store(path)


if __name__ == "__main__":
    unittest.main()
