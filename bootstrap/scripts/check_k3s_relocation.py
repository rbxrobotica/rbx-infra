"""Offline check of declared K3s guest addresses against a trusted operator copy."""

import argparse
from ipaddress import IPv4Address
import json
from pathlib import Path
import sys

import yaml


ANSIBLE = Path(__file__).resolve().parents[1] / "ansible"
VOTERS = {"tiger", "altaica", "sumatrae"}


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError("duplicate field")
        return mapping


def unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def compare(hosts, defaults, reference):
    if not all(isinstance(x, dict) for x in (hosts, defaults, reference)):
        return "input"
    if set(reference) != VOTERS or set(hosts) != VOTERS:
        return "membership"
    if not all(isinstance(ip, str) and str(IPv4Address(ip)) == ip
               for ip in reference.values()) or len(set(reference.values())) != 3:
        return "addresses"
    if defaults.get("k3s_init_host") != "tiger":
        return "init_host"
    for name, host in hosts.items():
        if not isinstance(host, dict) or host.get("k3s_cluster_init") is not (name == "tiger"):
            return "init_role"
        if host.get("ansible_host") != reference[name]:
            return "guest_address"
    if defaults.get("k3s_server_ip") != reference["tiger"]:
        return "join_address"
    return "match"


def check(reference_path, root=ANSIBLE):
    try:
        archive = json.loads(reference_path.read_text(), object_pairs_hook=unique_pairs)
        inventory = yaml.load((root / "inventory/hosts.yml").read_text(), Loader=UniqueLoader)
        defaults = yaml.load((root / "group_vars/all/main.yml").read_text(), Loader=UniqueLoader)
        hosts = inventory["all"]["children"]["k3s_server"]["hosts"]
        return compare(hosts, defaults, archive)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, yaml.YAMLError):
        # Parser exceptions can include source lines, paths and private values.
        return "input"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voters", type=Path, required=True,
                        help="Trusted pre-move voters.json from the protected profile")
    reason = check(parser.parse_args().voters)
    print(json.dumps({"static_inventory": reason, "live_checks_required": True}))
    return 0 if reason == "match" else 1


if __name__ == "__main__":
    sys.exit(main())
