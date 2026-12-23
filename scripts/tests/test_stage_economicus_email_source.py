"""No real pass, credentials, network, kubectl or cluster in this suite."""

import base64
from contextlib import redirect_stdout, redirect_stderr
import importlib.util
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "stage-economicus-email-source.py"
spec = importlib.util.spec_from_file_location("mail_source", SCRIPT)
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)

UID = "11111111-2222-4333-8444-555555555555"
MARKER = b"synthetic:$=a+b/with'punctuation!"
KEY = "iteruno-info-password"
NAME = "economicus-email-secrets"


class MailSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "config"
        self.config.touch(mode=0o600)
        self.args = ["--kubeconfig", str(self.config), "--context", "rbx", "--cluster-uid", UID]
        self.cluster = {"server": "https://example.invalid", "certificate-authority-data": "DATA+OMITTED"}
        self.provider = {"remoteNamespace": "rbx-ia-br",
                         "auth": {"serviceAccount": {"name": "external-secrets-reader"}},
                         "server": {"url": "https://kubernetes.default.svc.cluster.local"}}
        self.status = {"conditions": [{"type": "Ready", "status": "True"}]}
        self.readable = ["economicus-secrets"]
        self.present = None
        self.value = MARKER + b"\nnotes: never sent to kube\n"
        self.commands = []
        self.writes = []
        self.clash = False
        self.fail_read = False
        self.race = False
        self.read_pass = 0
        self.mock = patch.object(stage.subprocess, "run", side_effect=self.fake)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def fake(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[0] == "pass":
            self.read_pass += 1
            if self.race:
                self.present = ("rbx-ia-br", "secret/" + NAME)
            ret = self.value
        elif "config" in argv:
            ret = {"current-context": "rbx", "clusters": [{"cluster": self.cluster}]}
        elif "create" in argv:
            self.writes.append((argv, kwargs["input"]))
            if self.clash:
                raise subprocess.CalledProcessError(1, argv, output=MARKER, stderr=kwargs["input"])
            ret = ("secret/" + NAME + "\n").encode()
        elif "--raw" in argv:
            target = argv[-1]
            if target == "/readyz":
                ret = b"ok"
            elif target.endswith("/kube-system"):
                ret = {"metadata": {"uid": UID}}
            elif "/secretstores/" in target:
                ret = {"status": self.status, "spec": {"provider": {"kubernetes": self.provider}}}
            elif "/externalsecrets/" in target:
                ret = {"status": self.status}
            elif "/roles/" in target:
                ret = {"rules": [{"resources": ["secrets"], "apiGroups": [""],
                                  "resourceNames": self.readable, "verbs": ["get"]}]}
            elif target in ("/api/v1/namespaces/rbx-ia-br", "/api/v1/namespaces/economicus"):
                ret = {"status": {"phase": "Active"}}
            else:
                raise AssertionError("unexpected API path")
        elif "get" in argv and "--ignore-not-found=true" in argv:
            if self.fail_read:
                raise subprocess.TimeoutExpired(argv, 12, stderr=MARKER)
            obj = argv[argv.index("get") + 1]
            namespace = argv[argv.index("-n") + 1]
            ret = obj.encode() if (namespace, obj) == self.present else b""
        else:
            raise AssertionError("unexpected invocation")
        if isinstance(ret, dict):
            ret = json.dumps(ret).encode()
        return subprocess.CompletedProcess(argv, 0, ret, b"")

    def invoke(self, create=True):
        buf = StringIO()
        with redirect_stdout(buf), redirect_stderr(buf):
            code = stage.main(self.args + (["--create-source"] if create else []))
        trace = buf.getvalue().encode() + repr(self.commands).encode()
        for token in (MARKER, base64.b64encode(MARKER), b"notes: never"):
            self.assertNotIn(token, trace)
        return code

    def blocked(self):
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.read_pass, 0)
        self.assertFalse(self.writes)

    def test_readonly_by_default(self):
        self.assertEqual(self.invoke(False), 0)
        self.assertEqual(self.read_pass, 0)
        self.assertFalse(self.writes)
        self.assertTrue(all("get" in cmd or "config" in cmd for cmd in self.commands))

    def test_one_create_one_file_no_notes_or_environment(self):
        self.args.extend(["--tunnel-port", "16443"])
        self.assertEqual(self.invoke(), 0)
        self.assertEqual([cmd for cmd in self.commands if cmd[0] == "pass"],
                         [["pass", "show", "rbx/mail/iteruno-info-password"]])
        (cmd, data), = self.writes
        self.assertEqual(cmd[-7:], ["-n", "rbx-ia-br", "create", "-f", "-", "-o", "name"])
        self.assertIn("https://127.0.0.1:16443", cmd)
        self.assertEqual(json.loads(data), {
            "kind": "Secret", "apiVersion": "v1", "type": "Opaque",
            "metadata": {"name": NAME, "namespace": "rbx-ia-br"},
            "data": {KEY: base64.b64encode(MARKER).decode("ascii")},
        })

    def test_wrong_cluster(self):
        self.args[-1] = "22222222-2222-4333-8444-555555555555"
        self.blocked()

    def test_private_kubeconfig(self):
        self.config.chmod(0o644)
        self.blocked()
        self.assertFalse(self.commands)

    def test_insecure_transport(self):
        self.cluster["insecure-skip-tls-verify"] = True
        self.blocked()

    def test_existing_source(self):
        self.present = ("rbx-ia-br", "secret/" + NAME)
        self.blocked()

    def test_existing_target(self):
        self.present = ("economicus", "secret/" + NAME)
        self.blocked()

    def test_consumer_present(self):
        for obj in ["deployment.apps/economicus-mail-worker", "externalsecret.external-secrets.io/" + NAME]:
            with self.subTest(obj=obj):
                self.present = ("economicus", obj)
                self.blocked()

    def test_drifted_role(self):
        self.readable.append(NAME)
        self.blocked()

    def test_wrong_store(self):
        self.provider["remoteNamespace"] = "default"
        self.blocked()

    def test_unhealthy(self):
        self.status["conditions"][0]["status"] = "False"
        self.blocked()

    def test_missing_permissions_or_timeout(self):
        self.fail_read = True
        self.blocked()

    def test_invalid_password(self):
        for bad in [b"", b"\nnotes", b"\0", MARKER + b"\r\n", b" ", b"x" * 4097]:
            with self.subTest(size=len(bad)):
                self.value = bad
                self.assertEqual(self.invoke(), 1)
                self.assertFalse(self.writes)

    def test_recheck_after_unlock(self):
        self.race = True
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.read_pass, 1)
        self.assertFalse(self.writes)

    def test_collision_no_retry_no_patch_no_leak(self):
        self.clash = True
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(len(self.writes), 1)
        self.assertFalse(any(op in cmd for cmd in self.commands for op in ("apply", "patch", "replace")))


if __name__ == "__main__":
    unittest.main()
