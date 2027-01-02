"""Validate inert review overlays locally. No API requests or manifest dumps."""
from copy import deepcopy
import os
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PREVIEW = ROOT / "experiments" / "worker-placement"
SITES = {
    "initelo": ("initelo", "websites", "20m", "24Mi"),
    "merovelis-site": ("merovelis", "merovelis", "50m", "64Mi"),
}
HOST = "kubernetes.io/hostname"
GATE = "rbx.io.node-restriction.kubernetes.io/public-web"
PILOTS = {"bengal": ("rbx.io/os-pilot", "ubuntu-2604"),
          "corbetti": ("rbx.io/worker-pilot", "corbetti")}


def render(path):
    raw = subprocess.check_output(
        ["kubectl", "kustomize", str(path)], cwd=ROOT,
        env={**os.environ, "KUBECONFIG": os.devnull}, timeout=30)
    resources = {}
    for item in yaml.safe_load_all(raw):
        if item is None:
            continue
        meta = item["metadata"]
        key = (item["apiVersion"], item["kind"], meta.get("namespace"), meta["name"])
        if key in resources:
            raise ValueError("duplicate resource identity")
        resources[key] = item
    return resources


def eligible(spec, labels, taints):
    """Model only the preview's required expressions and NoSchedule taints."""
    required = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    terms = required["nodeSelectorTerms"]
    expressions = terms[0]["matchExpressions"]
    if len(terms) != 1 or len(expressions) != 3:
        raise ValueError("expected a single conjunctive rule")
    for expr in expressions:
        present = labels.get(expr["key"]) in expr["values"]
        if expr["operator"] not in ("In", "NotIn"):
            raise ValueError("unexpected operator")
        if present != (expr["operator"] == "In"):
            return False
    return all({"key": k, "value": v, "operator": "Equal", "effect": "NoSchedule"}
               in spec["tolerations"] for k, v in taints)


class WorkerPlacement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {}
        for name, (base, namespace, _, _) in SITES.items():
            key = ("apps/v1", "Deployment", namespace, name)
            actual = render(PREVIEW / name)
            original = render(ROOT / "apps" / "prod" / base)
            cls.cases[name] = (key, original, actual)

    def test_only_one_pod_policy_changes_per_preview(self):
        for name, (key, original, actual) in self.cases.items():
            with self.subTest(site=name):
                self.assertTrue(original.keys() == actual.keys())
                self.assertEqual([k for k in actual if actual[k] != original[k]], [key])
                before = original[key]["spec"]
                spec = actual[key]["spec"]
                self.assertEqual(spec["replicas"], 2)
                self.assertEqual(spec["minReadySeconds"], 30)
                self.assertEqual(spec["strategy"], {
                    "type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}})
                pod = spec["template"]["spec"]
                self.assertIs(pod["automountServiceAccountToken"], False)
                self.assertFalse(set(pod) - {"containers", "securityContext", "imagePullSecrets",
                                           "volumes", "affinity", "tolerations", "automountServiceAccountToken"})
                self.assertEqual(pod.get("volumes", []), [] if name != "initelo" else [
                    {"name": "tmp", "emptyDir": {"sizeLimit": "16Mi"}}])
                self.assertEqual(len(pod["containers"]), 1)
                container = pod["containers"][0]
                self.assertFalse(set(container) & {"envFrom", "env"})
                self.assertTrue("readinessProbe" in container and "livenessProbe" in container)
                _, _, cpu, memory = SITES[name]
                self.assertEqual(container["resources"]["requests"], {"cpu": cpu, "memory": memory})
                # Compare without printing data from any rendered object on failure.
                expected = deepcopy(original[key])
                target = expected["spec"]["template"]["spec"]
                self.assertFalse({"affinity", "tolerations"} & target.keys())
                for field in ("minReadySeconds", "strategy"):
                    self.assertNotIn(field, before)
                    expected["spec"][field] = spec[field]
                for field in ("affinity", "tolerations", "automountServiceAccountToken"):
                    target[field] = pod[field]
                self.assertTrue(expected == actual[key], "unrelated deployment drift")

    def test_two_distinct_hosts_per_revision(self):
        for name, (key, _, actual) in self.cases.items():
            with self.subTest(site=name):
                template = actual[key]["spec"]["template"]
                pod = template["spec"]
                self.assertEqual(template["metadata"]["labels"]["app.kubernetes.io/name"], name)
                self.assertEqual(set(pod["affinity"]), {"nodeAffinity", "podAntiAffinity"})
                self.assertEqual(pod["affinity"]["podAntiAffinity"], {
                    "requiredDuringSchedulingIgnoredDuringExecution": [{
                        "labelSelector": {"matchLabels": {"app.kubernetes.io/name": name}},
                        "matchLabelKeys": ["pod-template-hash"], "topologyKey": HOST}]})
                self.assertEqual(len(pod["tolerations"]), 2)
                for host, taint in PILOTS.items():
                    labels = {HOST: host, GATE: "approved"}
                    self.assertTrue(eligible(pod, labels, [taint]))
                    self.assertFalse(eligible(pod, {HOST: host}, [taint]))
                    self.assertFalse(eligible(pod, {**labels, GATE: "pending"}, [taint]))
                    self.assertFalse(eligible(pod, {**labels, "workload": "analytics"}, [taint]))
                    self.assertFalse(eligible(pod, labels, [taint, ("other", "reserved")]))
                for host in ("tiger", "altaica", "sumatrae", "jaguar", "unknown"):
                    self.assertFalse(eligible(pod, {HOST: host, GATE: "approved"}, []))

    def test_loss_of_either_worker_blocks_full_placement(self):
        # The same-revision hostname anti-affinity above limits the pair
        # to one replica per eligible hostname, even with idle CPU elsewhere.
        for name, (key, _, actual) in self.cases.items():
            pod = actual[key]["spec"]["template"]["spec"]
            for withheld in (None, "bengal", "corbetti"):
                with self.subTest(site=name, withheld=withheld):
                    slots = set()
                    for node, taint in PILOTS.items():
                        labels = {HOST: node}
                        if node != withheld:
                            labels[GATE] = "approved"
                        if eligible(pod, labels, [taint]):
                            slots.add(node)
                    self.assertEqual(len(slots), 2 if withheld is None else 1)

    def test_first_registration_is_quarantined_and_not_approved(self):
        fragment = yaml.safe_load((PREVIEW / "corbetti-agent.yaml.example").read_text())
        key, value = PILOTS["corbetti"]
        self.assertTrue(fragment == {
            "node-name": "corbetti", "node-taint": [f"{key}={value}:NoSchedule"]})


if __name__ == "__main__":
    unittest.main()
