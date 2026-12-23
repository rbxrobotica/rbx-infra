#!/usr/bin/env python3
"""Preflight or create the Economicus mailbox source once, before worker rollout."""

import argparse
import base64
import json
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
from uuid import UUID


SOURCE = "rbx-ia-br"
APP = "economicus"
SECRET = "economicus-email-secrets"
KEY = "iteruno-info-password"
ENTRY = "rbx/mail/" + KEY


class Stop(Exception):
    """Only fixed messages are suitable for operator output."""


def run(argv, data=None):
    # Never forward subprocess diagnostics (the API may echo rejected input).
    try:
        return subprocess.run(
            argv, input=data if data is not None else b"", capture_output=True,
            timeout=45, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise Stop("command failed or timed out; diagnostics withheld") from None


def require(condition, message):
    if not condition:
        raise Stop(message)


def ready(obj):
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in obj.get("status", {}).get("conditions", []))


def client(args):
    path = args.kubeconfig.expanduser()
    mode = path.lstat()
    require(stat.S_ISREG(mode.st_mode) and not mode.st_mode & 0o077
            and mode.st_uid == os.getuid(), "use an owned private kubeconfig")
    cmd = ["kubectl", "--kubeconfig", str(path), "--context", args.context]
    view = json.loads(run(cmd + ["config", "view", "--minify", "-o", "json"]))
    cluster = view["clusters"][0]["cluster"]
    require(view["current-context"] == args.context
            and cluster["server"].startswith("https://")
            and not cluster.get("insecure-skip-tls-verify")
            and not cluster.get("proxy-url")
            and (cluster.get("certificate-authority-data") or cluster.get("certificate-authority")),
            "expected the trusted context and verified TLS")
    if args.tunnel_port is not None:
        require(1024 <= args.tunnel_port <= 65535, "invalid local tunnel port")
        cmd += ["--server", f"https://127.0.0.1:{args.tunnel_port}"]
    return cmd + ["--request-timeout=12s"]


def preflight(cmd, expected):
    def get(path):
        return json.loads(run(cmd + ["get", "--raw", path]))

    require(run(cmd + ["get", "--raw", "/readyz"]).strip() == b"ok", "API not ready")
    uid = get("/api/v1/namespaces/kube-system")["metadata"]["uid"]
    require(uid == str(expected), "wrong cluster identity")
    for ns in (SOURCE, APP):
        obj = get("/api/v1/namespaces/" + ns)
        require(obj["status"]["phase"] == "Active", "namespace not active")

    api = f"/apis/external-secrets.io/v1/namespaces/{APP}/"
    store = get(api + "secretstores/kubernetes-store")
    k8s = store["spec"]["provider"]["kubernetes"]
    require(ready(store) and k8s["remoteNamespace"] == SOURCE
            and k8s["auth"]["serviceAccount"]["name"] == "external-secrets-reader"
            and k8s["server"]["url"] == "https://kubernetes.default.svc.cluster.local",
            "unexpected or unhealthy SecretStore")
    require(ready(get(api + "externalsecrets/economicus-secrets")),
            "existing application ExternalSecret not ready")

    # Only prepare a dormant source before the consumer PR. Do not race a rollout.
    role = get(f"/apis/rbac.authorization.k8s.io/v1/namespaces/{SOURCE}/roles/read-economicus-secret")
    require(role["rules"] == [{"apiGroups": [""], "resources": ["secrets"],
                               "resourceNames": ["economicus-secrets"], "verbs": ["get"]}],
            "reader role changed; review rollout state")
    for ns, obj in (
        (APP, "deployment.apps/economicus-mail-worker"),
        (APP, "externalsecret.external-secrets.io/" + SECRET),
        (APP, "secret/" + SECRET),
        (SOURCE, "secret/" + SECRET),
    ):
        result = run(cmd + ["-n", ns, "get", obj, "--ignore-not-found=true", "-o", "name"])
        require(not result.strip(), "source or consumer already present; refusing to stage")


def payload():
    # pass stores the password on line one. Never copy notes or trim the password.
    password = run(["pass", "show", ENTRY]).partition(b"\n")[0]
    require(0 < len(password) <= 4096 and password == password.strip()
            and all(c >= 32 and c != 127 for c in password), "invalid mailbox password format")
    return json.dumps({
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"namespace": SOURCE, "name": SECRET},
        "data": {KEY: base64.b64encode(password).decode("ascii")},
    }).encode("ascii")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--cluster-uid", required=True, type=UUID, help="trusted kube-system UID")
    parser.add_argument("--tunnel-port", type=int, help="existing loopback SSH port, TLS required")
    parser.add_argument("--create-source", action="store_true",
                        help="operator-approved create only; default is read-only without pass")
    args = parser.parse_args(argv)
    try:
        cmd = client(args)
        preflight(cmd, args.cluster_uid)
        if not args.create_source:
            print("Preflight passed. No mailbox password read or resource created.")
            return 0
        body = payload()
        # Unlocking GPG might take time. Recheck the binding and rollout gates.
        preflight(cmd, args.cluster_uid)
        try:
            result = run(cmd + ["-n", SOURCE, "create", "-f", "-", "-o", "name"], body)
            require(result.strip() == ("secret/" + SECRET).encode("ascii"), "unknown result")
        except Stop:
            raise Stop("create outcome uncertain; inspect source metadata before any retry") from None
        print("Dedicated source Secret created. No sync or worker activation requested.")
        return 0
    except Stop as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
    except Exception:
        print("Stopped: unexpected input or dependency failure; details withheld.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.exit(main())
