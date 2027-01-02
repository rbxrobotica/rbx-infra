#!/usr/bin/env python3
"""Extract Thalamus PrometheusRule groups (apps/prod) for promtool checks.

Usage: python3 extract-thalamus-prometheus-rules.py <repo-root> <out-dir>
"""
from pathlib import Path
import sys
import yaml


def main():
    root, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    sources = (
        ("apps/prod/llm-gateway/desktop-router/thalamus-desktop-metrics-prometheusrule.yml",
         "thalamus-desktop"),
        ("apps/prod/thalamus/thalamus-observability-prometheusrule.yml",
         "thalamus-observability"),
        ("apps/staging/thalamus-coordination-api/prometheusrule.yml",
         "thalamus-coordination-staging"),
    )
    for source, name in sources:
        doc = yaml.safe_load((root / source).read_text())
        groups = doc["spec"]["groups"]
        alerts = sum(1 for group in groups for rule in group["rules"] if "alert" in rule)
        (out / f"{name}.yml").write_text(
            yaml.safe_dump({"groups": groups}, sort_keys=False, width=1000))
        print(f"{name}: groups {[group['name'] for group in groups]}, {alerts} alerts")


if __name__ == "__main__":
    main()
