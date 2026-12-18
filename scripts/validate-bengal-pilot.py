"""Check the rendered pilot without contacting the API server."""
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = "md-prec-kulinaryos"
HOST = "kubernetes.io/hostname"
LABEL = "app.kubernetes.io/name"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check(resources):
    deployment, = [r for r in resources if r["kind"] == "Deployment"]
    service, = [r for r in resources if r["kind"] == "Service"]
    spec = deployment["spec"]
    template = spec["template"]
    pod = template["spec"]
    selector = {LABEL: APP}
    require(deployment["metadata"]["name"] == APP and deployment["metadata"]["namespace"] == APP,
            "wrong target")
    require(spec["replicas"] == 2 and spec["minReadySeconds"] >= 30 and spec["strategy"] == {
        "type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}
    }, "unsafe rollout")
    require(template["metadata"]["labels"].get(LABEL) == APP and
            service["spec"]["selector"] == selector and spec["selector"] == {"matchLabels": selector},
            "pod, service and deployment labels must agree")
    require(pod["tolerations"] == [dict(key="rbx.io/os-pilot", operator="Equal",
                                        value="ubuntu-2604", effect="NoSchedule")], "unexpected taint access")
    for key in ("volumes", "initContainers", "hostNetwork", "hostPID", "hostIPC", "nodeName",
                "nodeSelector", "schedulerName", "runtimeClassName"):
        require(key not in pod, f"pilot needs review for {key}")
    node = pod["affinity"]["nodeAffinity"]
    require(set(pod["affinity"]) == {"nodeAffinity"}, "unreviewed pod affinity")
    required = node["requiredDuringSchedulingIgnoredDuringExecution"]
    require(required == {"nodeSelectorTerms": [{"matchExpressions": [
        dict(key=HOST, operator="In", values=["bengal", "altaica"])
    ]}]}, "only the two reviewed hostnames are eligible")
    require(node["preferredDuringSchedulingIgnoredDuringExecution"] == [
        {"weight": 100, "preference": {"matchExpressions": [
            dict(key=HOST, operator="In", values=["bengal"])]}}
    ], "prefer the worker")
    require(pod["topologySpreadConstraints"] == [
        dict(maxSkew=1, topologyKey=HOST, whenUnsatisfiable="DoNotSchedule",
             nodeAffinityPolicy="Honor", nodeTaintsPolicy="Honor",
             matchLabelKeys=["pod-template-hash"], labelSelector={"matchLabels": selector})
    ], "split replicas of the same revision across eligible hosts")
    container, = pod["containers"]
    require(not any(k in container for k in ("envFrom", "volumeMounts", "volumeDevices")) and
            all("valueFrom" not in e for e in container.get("env", [])), "new dependency needs review")
    for probe in ("readinessProbe", "livenessProbe"):
        require(container[probe]["httpGet"] == {"path": "/health", "port": 3000}, "health probe mismatch")
    require(container["resources"] == {"requests": {"cpu": "50m", "memory": "64Mi"},
                                       "limits": {"cpu": "300m", "memory": "256Mi"}},
            "recalculate surge and steady-state capacity")


if __name__ == "__main__":
    rendered = subprocess.check_output(["kubectl", "kustomize", f"apps/prod/{APP}"], cwd=ROOT)
    check(list(yaml.safe_load_all(rendered)))
    print(f"{APP}: placement, probes, resources and rollout checks passed")
