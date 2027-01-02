"""Regression guards for the desktop policy Deployments and probes.

Incident 2027-01-01: mint-policy readiness used a 1s timeout under tiger CPU
contention; the pod was removed from Service endpoints and Mint returned 503
before provider dispatch. Both desktop policies must remain in GitOps with
bounded 5s probes, startup probes and content-hashed policy ConfigMaps.
"""
import json
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
THALAMUS = ROOT / "apps/prod/thalamus"


class PolicyGitOpsProbeTests(unittest.TestCase):
    def test_kustomization_owns_both_policy_deployments_and_policy_config(self):
        kustomization = yaml.safe_load((THALAMUS / "kustomization.yml").read_text())
        self.assertIn("desktop-policy.yml", kustomization["resources"])
        generators = {item["name"]: item for item in kustomization["configMapGenerator"]}
        self.assertIn("mint-desktop-policy", generators)
        self.assertIn("caue-desktop-policy", generators)
        for name in ("mint-desktop-policy", "caue-desktop-policy"):
            self.assertIn("policy.json=", " ".join(generators[name]["files"]))
        images = {item["name"]: item for item in kustomization.get("images", [])}
        self.assertIn("ghcr.io/rbxrobotica/thalamus-core", images)
        tag = images["ghcr.io/rbxrobotica/thalamus-core"].get("newTag", "")
        self.assertRegex(tag, r"^sha-[0-9a-f]{7,}$")

    def test_policy_deployments_have_bounded_probes_and_durable_audit(self):
        docs = [doc for doc in yaml.safe_load_all(
            (THALAMUS / "desktop-policy.yml").read_text()) if doc]
        deployments = {doc["metadata"]["name"]: doc for doc in docs
                       if doc.get("kind") == "Deployment"}
        self.assertEqual(set(deployments), {"mint-policy", "caue-policy"})
        for name, deployment in deployments.items():
            with self.subTest(deployment=name):
                spec = deployment["spec"]["template"]["spec"]
                container = spec["containers"][0]
                readiness = container["readinessProbe"]
                liveness = container["livenessProbe"]
                startup = container["startupProbe"]
                self.assertEqual(readiness["httpGet"]["path"], "/readyz")
                self.assertEqual(readiness["timeoutSeconds"], 5)
                self.assertGreaterEqual(readiness["periodSeconds"], 10)
                self.assertEqual(readiness["failureThreshold"], 3)
                self.assertEqual(liveness["httpGet"]["path"], "/healthz")
                self.assertEqual(liveness["timeoutSeconds"], 5)
                self.assertEqual(startup["httpGet"]["path"], "/healthz")
                self.assertEqual(startup["timeoutSeconds"], 5)
                env = {item["name"]: item.get("value") for item in container["env"]}
                self.assertEqual(env["THALAMUS_DURABLE_AUDIT"], "on")
                self.assertEqual(env["THALAMUS_RBX_API"], "off")
                self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
                self.assertIn("ghcr-pull-secret", [item["name"] for item in spec["imagePullSecrets"]])
                self.assertEqual(container["image"],
                                 "ghcr.io/rbxrobotica/thalamus-core:latest")
                strategy = deployment["spec"]["strategy"]
                self.assertEqual(strategy["type"], "RollingUpdate")
                self.assertEqual(strategy["rollingUpdate"]["maxUnavailable"], 0)
                self.assertEqual(strategy["rollingUpdate"]["maxSurge"], 1)

    def test_bridge_startup_and_readiness_probes_use_native_tcp(self):
        for name, expected_port in (
                ("mint-deepseek-deploy.yml", "desktop"),
                ("thalamus-caue-deploy.yml", "callback")):
            with self.subTest(deployment=name):
                deployment = yaml.safe_load(
                    (ROOT / "apps/prod/llm-gateway/desktop-router" / name).read_text())
                container = deployment["spec"]["template"]["spec"]["containers"][0]
                for field in ("startupProbe", "readinessProbe"):
                    probe = container[field]
                    self.assertNotIn("exec", probe)
                    self.assertEqual(probe["tcpSocket"]["port"], expected_port)
                    self.assertLessEqual(probe["timeoutSeconds"], 2)
                self.assertNotIn("python3", json.dumps(container["startupProbe"]))
                self.assertNotIn("python3", json.dumps(container["readinessProbe"]))

    def test_caue_jwt_verification_has_writable_bounded_temp_volume(self):
        deployment = yaml.safe_load((ROOT / "apps/prod/llm-gateway/desktop-router"
                                     / "thalamus-caue-deploy.yml").read_text())
        spec = deployment["spec"]["template"]["spec"]
        gateway = spec["containers"][0]
        self.assertTrue(gateway["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(spec["securityContext"]["fsGroup"], 10001)
        self.assertIn({"name": "TMPDIR", "value": "/tmp"}, gateway["env"])
        self.assertIn({"name": "auth-temp", "mountPath": "/tmp"}, gateway["volumeMounts"])
        volume = next(item for item in spec["volumes"] if item["name"] == "auth-temp")
        self.assertEqual(volume["emptyDir"], {"medium": "Memory", "sizeLimit": "16Mi"})

    def test_bridge_deployments_enable_bounded_response_replay_from_secret(self):
        for name, secret in (("mint-deepseek-deploy.yml", "mint-response-vault"),
                             ("thalamus-caue-deploy.yml", "caue-response-vault")):
            with self.subTest(deployment=name):
                deployment = yaml.safe_load(
                    (ROOT / "apps/prod/llm-gateway/desktop-router" / name).read_text())
                container = deployment["spec"]["template"]["spec"]["containers"][0]
                env = {item["name"]: item for item in container["env"]}
                self.assertEqual(env["THALAMUS_RESPONSE_REPLAY"]["value"], "1")
                self.assertEqual(env["THALAMUS_RESPONSE_RETENTION_SECONDS"]["value"], "900")
                self.assertEqual(env["THALAMUS_RESPONSE_STORE_LIMIT_BYTES"]["value"],
                                 "134217728")
                key_env = env["THALAMUS_RESPONSE_KEY"]
                self.assertNotIn("value", key_env)
                self.assertEqual(key_env["valueFrom"]["secretKeyRef"],
                                 {"name": secret, "key": "key"})
                previous_env = env["THALAMUS_RESPONSE_PREVIOUS_KEYS"]
                self.assertNotIn("value", previous_env)
                self.assertEqual(previous_env["valueFrom"]["secretKeyRef"],
                                 {"name": secret, "key": "previous-key",
                                  "optional": True})

    def test_policy_json_grants_same_desktop_models(self):
        for name in ("mint-desktop-policy.json", "caue-desktop-policy.json"):
            doc = json.loads((THALAMUS / "policies" / name).read_text())
            self.assertEqual(len(doc["policies"]), 1)
            models = [item["id"] for item in doc["policies"][0]["permitted_backends"]]
            self.assertEqual(models, ["deepseek-flash", "gpt-6-luna", "mistral-5-nano"])
            self.assertTrue(doc["policies"][0]["audit_required"])
            self.assertEqual(doc["listen"], "0.0.0.0:8080")


if __name__ == "__main__":
    unittest.main()
