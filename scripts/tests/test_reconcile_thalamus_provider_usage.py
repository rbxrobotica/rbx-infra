import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "reconcile-thalamus-provider-usage.py"
spec = importlib.util.spec_from_file_location("thalamus_provider_reconcile", SCRIPT)
recon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recon)

EXPORT = {
    "schema": "rbx.finops.thalamus-operational-ledger.v1",
    "generated_at": "2027-01-02T16:00:00Z",
    "records": [
        {"request_id": "r1", "created_at": "2027-01-02T12:00:00Z", "attempts": [
            {"provider": "deepseek", "monitored_cost_micros": 500,
             "reserved_at": "2027-01-02T12:00:01Z"},
            {"provider": "deepseek", "monitored_cost_micros": 100,
             "reserved_at": "2027-01-02T12:00:02Z"},
        ]},
        {"request_id": "r2", "created_at": "2027-01-02T13:00:00Z", "attempts": [
            {"provider": "openai", "monitored_cost_micros": 300,
             "reserved_at": "2027-01-02T13:00:01Z"},
            {"provider": "mistral", "monitored_cost_micros": None,
             "reserved_at": "2027-01-02T13:00:02Z"},
        ]},
    ],
}

USAGE = {
    "schema": "rbx.finops.provider-usage.v1",
    "as_of": "2027-01-02T15:55:00Z",
    "providers": [
        {"provider": "deepseek", "window_start": "2027-01-02T00:00:00Z",
         "window_end": "2027-01-03T00:00:00Z", "currency": "USD",
         "billed_cost_micros": 600, "paid_amount_micros": 550,
         "invoice_id": "inv-ds-1", "source": "usage_api",
         "evidence_ref": "provider-export:deepseek:2027-01-02"},
        {"provider": "openai", "window_start": "2027-01-02T00:00:00Z",
         "window_end": "2027-01-03T00:00:00Z", "currency": "USD",
         "billed_cost_micros": 320, "paid_amount_micros": None,
         "invoice_id": "inv-oa-1", "source": "invoice",
         "evidence_ref": "invoice:oa:1"},
    ],
}


class ProviderReconciliationTests(unittest.TestCase):
    def test_variance_and_reconciliation_follow_adr0031_vocabulary(self):
        doc = recon.reconcile(EXPORT, USAGE)
        by_provider = {item["provider"]: item for item in doc["providers"]}
        self.assertEqual(by_provider["deepseek"]["monitored_cost_micros"], 600)
        self.assertEqual(by_provider["deepseek"]["billed_cost_micros"], 600)
        self.assertEqual(by_provider["deepseek"]["billing_variance_micros"], 0)
        self.assertEqual(by_provider["deepseek"]["status"], "reconciled")
        self.assertEqual(by_provider["deepseek"]["reconciled_cost_micros"], 600)
        self.assertEqual(by_provider["openai"]["monitored_cost_micros"], 300)
        self.assertEqual(by_provider["openai"]["billing_variance_micros"], 20)
        self.assertEqual(by_provider["openai"]["status"], "variance")
        self.assertIsNone(by_provider["openai"]["reconciled_cost_micros"])
        self.assertEqual(doc["measures"]["monitored_cost_micros"], 900)
        self.assertEqual(doc["measures"]["billed_cost_micros"], 920)
        self.assertIsNone(doc["measures"]["reconciled_cost_micros"])
        self.assertEqual(doc["measures"]["billing_variance_micros"], 20)
        self.assertEqual(doc["measures"]["paid_amount_micros"], 550)
        self.assertEqual(doc["measures"]["reconciliation_status"], "variance_detected")
        self.assertIsNone(doc["measures"]["budget_limit_micros"])
        self.assertFalse(doc["source"]["ledger_modified"])
        self.assertEqual(doc["unreconciled"]["counts"], {})

    def test_tolerance_can_reconcile_within_bound(self):
        doc = recon.reconcile(EXPORT, USAGE, tolerance_ratio=0.10)
        self.assertEqual(doc["measures"]["reconciliation_status"], "reconciled")
        self.assertEqual(doc["measures"]["reconciled_cost_micros"], 920)
        by_provider = {item["provider"]: item for item in doc["providers"]}
        self.assertEqual(by_provider["openai"]["status"], "reconciled")

    def test_missing_evidence_and_unmatched_attempts_remain_explicit(self):
        usage = {
            "schema": "rbx.finops.provider-usage.v1",
            "providers": [
                {"provider": "deepseek", "window_start": "2027-01-02T00:00:00Z",
                 "window_end": "2027-01-03T00:00:00Z", "currency": "USD",
                 "billed_cost_micros": None, "source": "missing"},
            ],
        }
        doc = recon.reconcile(EXPORT, usage)
        entry = doc["providers"][0]
        self.assertEqual(entry["status"], "missing_provider_evidence")
        self.assertIsNone(entry["billed_cost_micros"])
        self.assertIsNone(entry["reconciled_cost_micros"])
        self.assertEqual(doc["measures"]["reconciliation_status"], "incomplete")
        self.assertEqual(doc["unreconciled"]["counts"], {"openai": 1})
        # mistral attempt had no settled monitored cost, so it is not allocated.
        self.assertEqual(doc["measures"]["monitored_cost_micros"], 600)

    def test_invalid_inputs_are_rejected_without_secrets(self):
        bad_schema = dict(USAGE, schema="wrong")
        with self.assertRaises(ValueError):
            recon.reconcile(EXPORT, bad_schema)
        overlap = {
            "schema": "rbx.finops.provider-usage.v1",
            "providers": [
                {"provider": "deepseek", "window_start": "2027-01-02T00:00:00Z",
                 "window_end": "2027-01-03T00:00:00Z", "currency": "USD",
                 "billed_cost_micros": 1},
                {"provider": "deepseek", "window_start": "2027-01-02T12:00:00Z",
                 "window_end": "2027-01-04T00:00:00Z", "currency": "USD",
                 "billed_cost_micros": 1},
            ],
        }
        with self.assertRaises(ValueError):
            recon.reconcile(EXPORT, overlap)
        negative = {
            "schema": "rbx.finops.provider-usage.v1",
            "providers": [
                {"provider": "deepseek", "window_start": "2027-01-02T00:00:00Z",
                 "window_end": "2027-01-03T00:00:00Z", "currency": "USD",
                 "billed_cost_micros": -5},
            ],
        }
        with self.assertRaises(ValueError):
            recon.reconcile(EXPORT, negative)

    def test_cli_reads_and_writes_json_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            export_path = Path(tmp) / "export.json"
            usage_path = Path(tmp) / "usage.json"
            output_path = Path(tmp) / "out.json"
            export_path.write_text(json.dumps(EXPORT))
            usage_path.write_text(json.dumps(USAGE))
            rc = recon.main(["--export-file", str(export_path),
                             "--provider-usage-file", str(usage_path),
                             "--output", str(output_path)])
            self.assertEqual(rc, 0)
            out = json.loads(output_path.read_text())
            self.assertEqual(out["schema"], recon.SCHEMA)
            self.assertEqual(export_path.read_text(), json.dumps(EXPORT))


if __name__ == "__main__":
    unittest.main()
