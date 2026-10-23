"""Self-hosting (DDS-054): the platform's governance documents become its own knowledge.

The acceptance is the design's own: after `selfhost`, a `knowledge.retrieve` over the
governance collection answers from the contracts; re-running is idempotent per file.
"""
import tempfile
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.selfhost import COLLECTION, selfhost, governance_retrieve
from tests.test_core import ADMIN

ADMIN_GRANTS = ["knowledge.write", "knowledge.read", "rag.read", "ai.generate", "memory.write"]


class SelfhostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # Lifecycle transitions re-run the vehicle admission policy (lifecycle.py), so
        # the governance tenant's install/transition needs a vehicle attached; the
        # selfhost CLI documents the same development shape.
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def test_governance_documents_are_ingested_and_retrievable(self):
        report = selfhost(self.core, ADMIN)
        self.assertEqual(report["missing"], [])
        ingested = {row["path"]: row for row in report["ingested"]}
        self.assertIn("contracts/00-glossary.md", ingested)
        self.assertGreater(ingested["contracts/00-glossary.md"]["chunks"], 0)
        # The acceptance probe: a governance retrieval hits the contract text.
        run = governance_retrieve(self.core, report["token"], "model package signing")
        self.assertTrue(run.get("sources") or run.get("runs"), run)

    def test_reingest_is_idempotent_per_file(self):
        first = selfhost(self.core, ADMIN)
        self.assertTrue(first["ingested"])
        second = selfhost(self.core, ADMIN, token=first["token"])
        self.assertEqual(second["ingested"], [])
        self.assertEqual(len(second["unchanged"]), len(first["ingested"]))
        # Nothing was duplicated in the collection.
        count = self.core.store.db.execute(
            "SELECT COUNT(*) FROM documents WHERE collection_id=?",
            (second["collection_id"],)).fetchone()[0]
        self.assertEqual(count, len(first["ingested"]))

    def test_missing_sources_are_reported_not_raised(self):
        empty = Path(self.temp.name) / "empty-repo"
        (empty / "contracts").mkdir(parents=True)
        (empty / "docs" / "requirements").mkdir(parents=True)
        report = selfhost(self.core, ADMIN, root=empty)
        self.assertEqual(report["ingested"], [])
        self.assertEqual(report["missing"], [])
        # The collection exists even with nothing ingested: a follow-up run uses it.
        names = [c["name"] for c in self.core.dispatch(report["token"], "knowledge.collection.list", {})]
        self.assertIn(COLLECTION, names)


if __name__ == "__main__":
    unittest.main()
