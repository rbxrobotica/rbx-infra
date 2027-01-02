"""Keep GitOps copies of the desktop bridges byte-identical to render.py output."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
GITOPS = ROOT / "apps/prod/llm-gateway/desktop-router"


class GitOpsRenderSyncTest(unittest.TestCase):
    def test_committed_gateways_match_render(self):
        for profile in ("mint", "caue"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "gateway.py"
                subprocess.run(
                    [sys.executable, "-B", str(HERE / "render.py"), profile, str(out)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                committed = GITOPS / f"{profile}-gateway.py"
                self.assertEqual(
                    committed.read_bytes(),
                    out.read_bytes(),
                    f"{committed} is stale; regenerate with render.py {profile}",
                )

    def test_generated_gateway_configmaps_use_replace_for_large_payload(self):
        # Rendered bridges are >256KiB, which exceeds kubectl client-side
        # apply's last-applied-configuration annotation limit (incident
        # 2027-01-02). The ConfigMapGenerator must keep per-resource
        # Replace=true so ArgoCD does not fail to create/prune the CM pair.
        kustomization = (GITOPS / "kustomization.yml").read_text()
        self.assertEqual(kustomization.count(
            "argocd.argoproj.io/sync-options: Replace=true"), 2)
        for profile in ("mint", "caue"):
            with self.subTest(profile=profile):
                source = (GITOPS / f"{profile}-gateway.py").read_bytes()
                self.assertGreater(len(source), 256 * 1024)
                self.assertLess(len(source), 900 * 1024)

    def test_grafana_dashboard_is_valid_and_provisioned_by_existing_stack(self):
        import json
        dashboard = json.loads((GITOPS / "thalamus-dashboard.json").read_text())
        self.assertEqual(dashboard["uid"], "thalamus-operational")
        self.assertIn("Thalamus", dashboard["title"])
        self.assertGreaterEqual(len(dashboard["panels"]), 30)
        panel_titles = {panel.get("title") for panel in dashboard["panels"]}
        self.assertIn("Circuit breaker: estado aberto/half-open por modelo", panel_titles)
        self.assertIn("Concluídas x entregues (req/s)", panel_titles)
        self.assertIn("Custo monitorado por modelo (USD)", panel_titles)
        self.assertIn("Armazenamento SQLite: banco e WAL", panel_titles)
        kustomization = (GITOPS / "kustomization.yml").read_text()
        self.assertIn("thalamus-operational.json=thalamus-dashboard.json", kustomization)
        self.assertIn("grafana_dashboard: \"1\"", kustomization)
        sources = {item["datasource"]["uid"] for item in dashboard["panels"]
                   if isinstance(item.get("datasource"), dict)}
        self.assertEqual(sources, {"prometheus"})

    def test_caue_serve_config_matches_live_contract(self):
        text = (GITOPS / "caue-serve.json").read_text()
        self.assertIn('"Proxy": "http://127.0.0.1:8080"', text)
        self.assertIn('"${TS_CERT_DOMAIN}:443"', text)


if __name__ == "__main__":
    unittest.main()
