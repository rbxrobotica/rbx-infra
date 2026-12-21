#!/usr/bin/env python3
"""Preview an append-only Langfuse HBA change using PostgreSQL's parsed rules."""
import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import subprocess

SQL = """
BEGIN READ ONLY;
SELECT json_build_object(
    'path', current_setting('hba_file'),
    'ssl', current_setting('ssl'),
    'version', current_setting('server_version_num'),
    'rules', (SELECT json_agg(row) FROM pg_catalog.pg_hba_file_rules AS row)
);
ROLLBACK;
"""


def may_match(rule, network):
    if rule['type'] not in ('host', 'hostssl', 'hostnogssenc'):
        return False
    if not any(value in ('langfuse', 'all', 'sameuser', 'samerole', 'samegroup')
               or value.startswith(('/', '@', '+')) for value in rule['database']):
        return False
    if not any(value in ('langfuse', 'all') or value.startswith(('/', '@', '+'))
               for value in rule['user_name']):
        return False
    try:
        address = ipaddress.ip_address(rule['address'])
        netmask = ipaddress.ip_address(rule['netmask'])
        bits = f'{int(netmask):0{netmask.max_prefixlen}b}'
        if '01' in bits or address.version != netmask.version:
            return True
        candidate = ipaddress.ip_network((address, bits.count('1')), strict=False)
        return candidate.version == network.version and candidate.overlaps(network)
    except (TypeError, ValueError):
        # Includes DNS names and special address tokens. Treat them as possible matches.
        return True


def preview(current, config, rule, pod_cidr):
    network = ipaddress.ip_network(pod_cidr)
    expected = f'hostssl langfuse langfuse {network} scram-sha-256'
    if network.version != 4 or network.prefixlen != 24 or rule != expected:
        raise ValueError('candidate_or_node_cidr_changed')
    if config['ssl'] != 'on' or int(config['version']) // 10000 != 16:
        raise ValueError('postgresql_tls_or_version_changed')
    if not config['rules'] or any(row['error'] is not None for row in config['rules']):
        raise ValueError('hba_rules_missing_or_invalid')
    conflicts = [row['rule_number'] for row in config['rules'] if may_match(row, network)]
    if conflicts:
        return {'ready_for_review': False, 'preceding_rule_numbers_that_may_match': sorted(conflicts)}
    if current.rstrip(b'\r\n').endswith(b'\\'):
        raise ValueError('hba_ends_in_continuation')
    proposed = current + (b'' if current.endswith(b'\n') else b'\n') + rule.encode('ascii') + b'\n'
    return {'ready_for_review': True, 'rule': rule, 'rule_count_before': len(config['rules']),
            'current_sha256': hashlib.sha256(current).hexdigest(),
            'candidate_sha256': hashlib.sha256(proposed).hexdigest(),
            'candidate_bytes_added': len(proposed) - len(current),
            'existing_bytes_preserved': proposed.startswith(current),
            'preceding_rule_numbers_that_may_match': []}


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--rule', required=True)
    args.add_argument('--observed-pod-cidr', required=True)
    values = args.parse_args()
    # Read the on-disk file twice, bracketing the server catalog read.
    path = Path('/etc/postgresql/16/main/pg_hba.conf')
    try:
        current = path.read_bytes()
        command = ['/usr/sbin/runuser', '-u', 'postgres', '--', '/usr/bin/psql',
                   '-XqAt', '-h', '/var/run/postgresql', '-p', '5432', '-d', 'postgres',
                   '-v', 'ON_ERROR_STOP=1']
        env = {'PATH': '/usr/bin:/bin', 'PGCONNECT_TIMEOUT': '3',
               'PGOPTIONS': '-c default_transaction_read_only=on -c statement_timeout=1000 '
                            '-c lock_timeout=200 -c search_path=pg_catalog'}
        config = json.loads(subprocess.run(command, input=SQL, text=True, capture_output=True,
                                           check=True, timeout=8, env=env).stdout)
        if config['path'] != str(path) or current != path.read_bytes():
            raise ValueError('hba_path_or_bytes_changed_during_read')
        result = preview(current, config, values.rule, values.observed_pod_cidr)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        result = {'ready_for_review': False, 'error_class': type(error).__name__}
    print(json.dumps({**result, 'hba_modified': False, 'reload_requested': False}))
    return 0 if result['ready_for_review'] else 78


if __name__ == '__main__':
    raise SystemExit(main())
