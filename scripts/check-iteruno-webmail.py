"""Read-only checks for the single-service SOGo refresh. Run on the mail host."""

import argparse
import hashlib
import json
import plistlib
import subprocess
import sys
from pathlib import Path

ROOT = Path("/opt/mailcow-dockerized")
TARGET = "iteruno.com"
CONTROL = "rbxsystems.ch"
SERVICE = "sogo-mailcow"
PLIST = "/var/lib/sogo/GNUstep/Defaults/sogod.plist"
QUERY = """
set -eu
MYSQL_PWD="$DBPASS" mysql --protocol=SOCKET --socket=/var/run/mysqld/mysqld.sock \
    -u "$DBUSER" -D "$DBNAME" -N -B -e "SELECT domain, active FROM domain"
"""


def read(*cmd):
    # The generated plist includes credentials. Never log command output on failure.
    return subprocess.run(
        cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=20, check=True,
    ).stdout


def check(phase, rows, domains):
    source = {name for name, active in rows if active == "1"}
    if len(source) != len(rows) or not {TARGET, CONTROL} <= source:
        raise ValueError("unexpected source inventory")
    expected = source - {TARGET} if phase == "before" else source
    return {
        "phase": phase,
        "source_count": len(source),
        "configured_count": len(domains),
        "iteruno_configured": TARGET in domains,
        "domain_set_ok": set(domains) == expected,
        "sources_ok": all(bool(d.get("SOGoUserSources")) for d in domains.values()),
        "inventory_sha256": hashlib.sha256("\n".join(sorted(source)).encode()).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("before", "after"))
    parser.add_argument("--inventory", help="Required after the refresh, from the before check")
    args = parser.parse_args()
    if args.phase == "after" and not args.inventory:
        parser.error("pass --inventory with the previously recorded fingerprint")
    compose = ["docker", "compose", "exec", "-T", SERVICE]
    rows = [s.split("\t") for s in read(*compose, "sh", "-c", QUERY).decode().splitlines()]
    domains = plistlib.loads(read(*compose, "cat", PLIST))["domains"]
    result = check(args.phase, rows, domains)
    result["inventory_ok"] = args.inventory is None or args.inventory == result["inventory_sha256"]
    result["http_ok"] = read(
        "curl", "-q", "--noproxy", "*", "--silent", "--max-time", "10",
        "--output", "/dev/null", "--write-out", "%{http_code}",
        "https://mail.rbxsystems.ch/SOGo/",
    ) == b"200"
    print(json.dumps(result, sort_keys=True))
    return 0 if all(result[k] for k in ("inventory_ok", "domain_set_ok", "sources_ok", "http_ok")) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print("Webmail check incomplete", type(error).__name__, file=sys.stderr)
        sys.exit(2)
