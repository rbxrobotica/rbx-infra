"""Offline, rendered contract for the dormant and connected Economicus mailbox."""

import json
import os
import subprocess
import unittest

import yaml


SOURCE = "rbx-ia-br"
APP = "economicus"
MAIL = "economicus-email-secrets"
KEY = "iteruno-info-password"
WORKER = "economicus-mail-worker"


def render(namespace):
    raw = subprocess.check_output(["kubectl", "kustomize", "apps/prod/" + namespace])
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(raw)}


class MailContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = render(APP)
        cls.source = render(SOURCE)

    def test_only_worker_may_receive_mailbox(self):
        # Check consumers and mirrors. An alert can mention the Secret in its help text.
        consumers = {"Deployment", "Job", "CronJob", "Pod", "StatefulSet", "DaemonSet",
                     "ReplicaSet", "ExternalSecret", "Ingress", "IngressRoute", "Middleware"}
        for (kind, name), obj in self.app.items():
            if kind in consumers and (kind, name) not in {("Deployment", WORKER), ("ExternalSecret", MAIL)}:
                serialized = json.dumps(obj["spec"])
                self.assertFalse(MAIL in serialized or KEY in serialized, f"mailbox ref in {kind}/{name}")
        for ns in (self.source, self.app):
            self.assertNotIn(("Secret", MAIL), ns)
        self.assertIn(("Deployment", APP), self.app)
        self.assertIn(("Job", "economicus-db-migrate"), self.app)

    def test_source_reader_and_store(self):
        store = self.app["SecretStore", "kubernetes-store"]["spec"]["provider"]["kubernetes"]
        self.assertEqual(store["remoteNamespace"], SOURCE)
        self.assertEqual(store["auth"]["serviceAccount"]["name"], "external-secrets-reader")
        binding = self.source["RoleBinding", "external-secrets-reader-economicus"]
        self.assertEqual(binding["metadata"]["namespace"], SOURCE)
        self.assertEqual(binding["subjects"], [
            {"namespace": APP, "kind": "ServiceAccount", "name": "external-secrets-reader"}])
        self.assertEqual(binding["roleRef"]["kind"], "Role")
        role = self.source["Role", binding["roleRef"]["name"]]
        self.assertEqual(role["metadata"]["namespace"], SOURCE)
        names = ["economicus-secrets"]
        if ("ExternalSecret", MAIL) in self.app:
            names.append(MAIL)
        self.assertEqual(role["rules"], [
            {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"], "resourceNames": names}])

    def test_mailbox_wiring(self):
        # The staging PR can land before the separate worker rollout.
        if ("Deployment", WORKER) not in self.app:
            self.assertNotIn(("ExternalSecret", MAIL), self.app)
            self.assertNotEqual(os.environ.get("EXPECT_MAIL_WORKER"), "1")
            return
        external = self.app["ExternalSecret", MAIL]
        self.assertEqual(external["metadata"]["namespace"], APP)
        spec = external["spec"]
        self.assertEqual(spec["secretStoreRef"], {"kind": "SecretStore", "name": "kubernetes-store"})
        self.assertEqual(spec["target"], {"name": MAIL, "creationPolicy": "Owner"})
        self.assertNotIn("dataFrom", spec)
        self.assertEqual(spec["data"], [
            {"secretKey": KEY, "remoteRef": {"key": MAIL, "property": KEY}}])

        deployment = self.app["Deployment", WORKER]
        self.assertEqual(deployment["metadata"]["namespace"], APP)
        pod = deployment["spec"]["template"]
        spec = pod["spec"]
        self.assertIs(spec["automountServiceAccountToken"], False)
        self.assertFalse(spec.get("initContainers"))
        worker, = spec["containers"]
        self.assertEqual(worker["args"], ["mail-worker"])
        self.assertNotIn("envFrom", worker)
        env = {item["name"]: item for item in worker["env"]}
        self.assertEqual(set(env), {"DATABASE_URL", "ECONOMICUS_MAILBOXES"})
        self.assertEqual(env["DATABASE_URL"]["valueFrom"]["secretKeyRef"],
                         {"name": "economicus-secrets", "key": "DATABASE_URL"})
        mailbox, = json.loads(env["ECONOMICUS_MAILBOXES"]["value"])
        self.assertEqual(mailbox["unit"], "iteruno")
        self.assertEqual(mailbox["address"], "info@iteruno.com")
        self.assertNotIn("password", mailbox)
        self.assertEqual(mailbox["password_file"], "/run/secrets/email/" + KEY)
        self.assertEqual((mailbox["imap_host"], mailbox["smtp_host"]), ("mail.rbxsystems.ch",) * 2)
        mount, = worker["volumeMounts"]
        self.assertEqual(mount["mountPath"], "/run/secrets/email")
        self.assertIs(mount["readOnly"], True)
        self.assertNotIn("subPath", mount)
        self.assertNotIn("subPathExpr", mount)
        self.assertEqual(spec["volumes"], [{"name": mount["name"],
                                           "secret": {"secretName": MAIL, "defaultMode": 0o440}}])
        selector = self.app["Service", APP]["spec"]["selector"]
        self.assertFalse(selector.items() <= pod["metadata"]["labels"].items())


if __name__ == "__main__":
    unittest.main()
