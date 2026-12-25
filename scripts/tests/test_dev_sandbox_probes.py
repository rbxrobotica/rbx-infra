"""Offline contract. The launcher only sees a recording kubectl substitute."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "apps/dev-sandboxes/robson-pg-recovery/postgres.yml"


class ProbeTests(unittest.TestCase):
    def test_readiness_budget_and_liveness(self):
        deploy, = [doc for doc in yaml.safe_load_all(MANIFEST.read_text())
                   if doc and doc.get("kind") == "Deployment"]
        pg, = deploy["spec"]["template"]["spec"]["containers"]
        self.assertEqual(pg["name"], "postgres")
        ready, live = pg["readinessProbe"], pg["livenessProbe"]
        self.assertEqual(ready["exec"], live["exec"])
        self.assertEqual(ready["exec"]["command"][0], "pg_isready")
        for probe, delay, timeout in ((ready, 5, 3), (live, 15, 5)):
            self.assertEqual(probe["initialDelaySeconds"], delay)
            self.assertEqual(probe["timeoutSeconds"], timeout)
            self.assertEqual(probe["periodSeconds"], 10)
            self.assertEqual(probe["failureThreshold"], 3)

    def launch(self, result, *args):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "kubectl"
            log = Path(tmp) / "calls"
            binary.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$CALLS"
case "$1 $2" in
  "create namespace") exit "$CREATE_STATUS" ;;
  "get pod") echo fake-pod ;;
esac
exit 0
""")
            binary.chmod(0o700)
            # No inherited context, user profile or Kubernetes credentials.
            for name in ("dirname", "date", "tail"):
                (Path(tmp) / name).symlink_to("/usr/bin/" + name)
            run = subprocess.run(
                ["/bin/bash", str(ROOT / "scripts/dev-sandbox.sh"), "create",
                 "robson-pg", "--id", "12345", *args],
                env={"HOME": tmp, "PATH": tmp, "CALLS": str(log),
                     "CREATE_STATUS": str(result), "USER": "tester"},
                capture_output=True, timeout=5, check=False)
            return run.returncode, log.read_text().splitlines()

    def test_collision_or_create_error_cannot_touch_existing_data(self):
        for rc in (1, 2):
            for args, ns in (([], "dev-robson-tester-12345"),
                             (["--agent"], "agent-robson-12345")):
                with self.subTest(rc=rc, args=args):
                    code, calls = self.launch(rc, *args)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(calls, ["create namespace " + ns])

    def test_fresh_namespace_only(self):
        code, calls = self.launch(0, "--agent")
        self.assertEqual(code, 0)
        self.assertEqual(calls[0], "create namespace agent-robson-12345")
        self.assertIn("rbx.io/ttl=24h", calls[1])
        self.assertTrue(calls[2].startswith("apply -n agent-robson-12345 -f "))
        self.assertTrue(calls[2].endswith("/postgres.yml"))
        self.assertTrue(calls[3].startswith("rollout status "))
        self.assertFalse(any(call.startswith("delete ") for call in calls))
