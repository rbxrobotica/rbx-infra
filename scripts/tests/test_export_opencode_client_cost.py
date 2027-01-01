import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "export-opencode-client-cost.py"
spec = importlib.util.spec_from_file_location("opencode_cost", SCRIPT)
opencode_cost = importlib.util.module_from_spec(spec)
spec.loader.exec_module(opencode_cost)


def make_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY, parent_id TEXT, model TEXT, cost REAL,
            tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
            tokens_cache_read INTEGER, tokens_cache_write INTEGER,
            time_created INTEGER, time_updated INTEGER, idle_outcome TEXT
        )"""
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses-1", None, json.dumps({"providerID": "deepseek", "id": "deepseek-flash", "variant": "high"}),
         1.218279629, 100, 20, 5, 30, 0, 1000, 2000, "succeeded"),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses-2", "ses-1", None, None, 4, 2, 0, 0, 0, 3000, 4000, "failed"),
    )
    conn.commit()
    conn.close()


class OpenCodeClientCostExportTests(unittest.TestCase):
    def test_exports_client_reported_cost_without_claiming_billing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode.db"
            make_db(db)
            doc = opencode_cost.export(db, now="2026-12-31T00:00:00Z")
        self.assertEqual(doc["schema"], "rbx.finops.opencode-client-reported.v1")
        self.assertEqual(doc["summary"]["sessions"], 2)
        self.assertEqual(doc["summary"]["client_reported_cost_total_micros"], 1218280)
        self.assertEqual(doc["summary"]["billed_cost_total_micros"], None)
        self.assertEqual(doc["summary"]["reconciled_cost_total_micros"], None)
        first = doc["records"][0]
        self.assertEqual(first["client_reported_cost_micros"], 1218280)
        self.assertEqual(first["client_reported_cost_currency"], "USD")
        self.assertEqual(first["client_reported_cost_currency_basis"],
                         "assumed_opencode_usd_cost_contract_no_currency_column")
        self.assertIn("currency_assumption", doc["source"])
        self.assertEqual(first["observed_usage"]["input_tokens"], 100)
        self.assertIsNone(first["monitored_cost_micros"])
        self.assertIsNone(first["billed_cost_micros"])
        self.assertIsNone(first["reconciled_cost_micros"])
        self.assertEqual(first["reconciliation_status"], "unreconciled")
        second = doc["records"][1]
        self.assertIsNone(second["client_reported_cost_micros"])
        self.assertIsNone(second["provider_id"])

    def test_rejects_negative_client_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode.db"
            make_db(db)
            conn = sqlite3.connect(db)
            conn.execute("UPDATE session_v2 SET cost=-0.01 WHERE id='ses-1'")
            conn.commit()
            conn.close()
            with self.assertRaises(ValueError):
                opencode_cost.export(db)


if __name__ == "__main__":
    unittest.main()
