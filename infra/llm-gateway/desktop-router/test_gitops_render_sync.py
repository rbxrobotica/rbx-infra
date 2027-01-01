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

    def test_caue_serve_config_matches_live_contract(self):
        text = (GITOPS / "caue-serve.json").read_text()
        self.assertIn('"Proxy": "http://127.0.0.1:8080"', text)
        self.assertIn('"${TS_CERT_DOMAIN}:443"', text)


if __name__ == "__main__":
    unittest.main()
