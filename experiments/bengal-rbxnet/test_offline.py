"""Local fixtures only. Never start a container, submit a Job or open a database."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SPEC = importlib.util.spec_from_file_location("staged_compare", HERE / "compare_copy.py")
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


def fixture(parent, component):
    path = parent / component
    files = set(CHECK.REQUIRED[component])
    if component == "ergo":
        files.update({"config/ergo_history.db-wal", "config/ergo_history.db-shm"})
    else:
        files.update({"config/users/test/profile", "config/moddata/test"})
    for name in files:
        candidate = path / name
        candidate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        candidate.write_bytes(b"synthetic content only")
        candidate.chmod(0o600)
    return path


class CopyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.source = fixture(root, "ergo")
        self.copy = shutil.copytree(self.source, root / "restored")

    def check_rejected(self):
        with self.assertRaises(ValueError):
            CHECK.compare("ergo", self.source, self.copy)

    def test_same_bytes_do_not_prove_application_recovery(self):
        r = CHECK.compare("ergo", self.source, self.copy)
        self.assertTrue(r["copy_matches"])
        self.assertFalse(r["application_restore_proven"])

    def test_missing_wal_only_in_copy(self):
        (self.copy / "config/ergo_history.db-wal").unlink()
        self.check_rejected()

    def test_missing_database_even_on_both_sides(self):
        for root in (self.source, self.copy):
            (root / "config/ircd.db").unlink()
        self.check_rejected()

    def test_changed_bytes(self):
        (self.copy / "config/ircd.db").write_bytes(b"changed")
        self.check_rejected()

    def test_bad_permissions_even_on_both_sides(self):
        for root in (self.source, self.copy):
            (root / ".env").chmod(0o644)
        self.check_rejected()

    def test_symlink(self):
        (self.copy / "bad").symlink_to(self.source)
        self.check_rejected()

    def test_hardlink(self):
        os.link(self.copy / ".env", self.copy / "bad")
        self.check_rejected()

    def test_do_not_compare_source_with_itself(self):
        with self.assertRaises(ValueError):
            CHECK.compare("ergo", self.source, self.source)

    def test_separate_znc_state(self):
        a = fixture(self.source.parent, "znc")
        b = shutil.copytree(a, self.source.parent / "second")
        self.assertTrue(CHECK.compare("znc", a, b)["copy_matches"])
        (b / "config/users/test/profile").unlink()
        with self.assertRaises(ValueError):
            CHECK.compare("znc", a, b)


class OfflineJob(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy, cls.job = yaml.safe_load_all((HERE / "catalog-probe.yaml.example").read_text())
        cls.template = cls.job["spec"]["template"]
        cls.pod = cls.template["spec"]
        cls.container, = cls.pod["containers"]

    def test_suspended_and_bounded(self):
        j = self.job["spec"]
        self.assertTrue(j["suspend"])
        self.assertEqual((j["backoffLimit"], j["parallelism"], j["completions"]), (0, 1, 1))
        self.assertLessEqual(j["activeDeadlineSeconds"], 120)
        self.assertEqual(self.pod["restartPolicy"], "Never")
        self.assertFalse(self.pod["hostNetwork"])
        self.assertFalse(self.pod["automountServiceAccountToken"])
        self.assertFalse(self.pod["enableServiceLinks"])
        self.assertTrue(self.pod["securityContext"]["runAsNonRoot"])
        self.assertTrue(self.container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(self.container["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(self.container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertFalse({"serviceAccountName", "volumes", "initContainers", "hostPID", "hostIPC"} & self.pod.keys())
        self.assertFalse({"env", "envFrom", "volumeMounts", "ports"} & self.container.keys())

    def test_pilot_only(self):
        self.assertNotIn("nodeName", self.pod)
        self.assertEqual(self.pod["nodeSelector"], {"kubernetes.io/hostname": "bengal", "kubernetes.io/arch": "amd64"})
        self.assertEqual(self.pod["tolerations"], [
            {"key": "rbx.io/os-pilot", "operator": "Equal", "value": "ubuntu-2604", "effect": "NoSchedule"}])
        self.assertEqual(self.container["imagePullPolicy"], "Always")
        self.assertRegex(self.container["image"], r"^ghcr.io/rbxrobotica/rbx-catalog-console@sha256:[a-f0-9]{64}$")

    def test_route_exclusion_and_registry_reference(self):
        raw = subprocess.check_output(["kubectl", "kustomize", str(ROOT / "apps/prod/rbx-catalog")],
                                      env={**os.environ, "KUBECONFIG": os.devnull}, timeout=30)
        current = [r for r in yaml.safe_load_all(raw) if r]
        deploy, = [r for r in current if r["kind"] == "Deployment" and r["metadata"]["name"] == "rbx-catalog-console"]
        prod = deploy["spec"]["template"]["spec"]
        self.assertEqual(self.pod["imagePullSecrets"], prod["imagePullSecrets"])
        self.assertEqual(self.container["resources"], prod["containers"][0]["resources"])
        labels = self.template["metadata"]["labels"]
        services = [r for r in current if r["kind"] == "Service" and r["spec"].get("selector")]
        self.assertTrue(services)
        for service in services:
            self.assertFalse(service["spec"]["selector"].items() <= labels.items())
        self.assertEqual(self.policy["metadata"]["namespace"], "rbx-catalog")
        self.assertEqual(self.job["metadata"]["namespace"], "rbx-catalog")
        self.assertEqual(self.policy["spec"]["podSelector"], {"matchLabels": labels})
        self.assertEqual(self.policy["spec"]["ingress"], [])
        dns, console = self.policy["spec"]["egress"]
        self.assertEqual(dns["to"], [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                                      "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}])
        self.assertEqual(dns["ports"], [{"protocol": proto, "port": 53} for proto in ("UDP", "TCP")])
        self.assertEqual(console["to"], [{"podSelector": {"matchLabels": deploy["spec"]["selector"]["matchLabels"]}}])
        self.assertEqual(console["ports"], [{"protocol": "TCP", "port": 3000}])

    def test_probe_syntax_only(self):
        self.assertEqual(self.container["command"], ["node", "-e"])
        code, = self.container["args"]
        subprocess.run(["node", "--check", "-"], input=code, text=True, check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
