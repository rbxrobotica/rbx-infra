import copy
import datetime as dt
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts/langfuse-preflight'/(name+'.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


policy, prepare = module('policy'), module('prepare')
NOW = dt.datetime(2026, 11, 29, 20, 45, tzinfo=dt.timezone.utc)


def baseline():
    return {'end_utc': (NOW-dt.timedelta(minutes=5)).isoformat(),
            'postmaster_start': 'stable-server',
            'limits': {'baseline_valid_seconds': 900, 'memory_margin_GiB': 8,
                       'connections_immediate': 170, 'connections_sustained': 150,
                       'local_select1_ms': 50, 'local_connection_ms': 149,
                       'memory_full_psi_pct': 1, 'io_full_psi_pct': 5,
                       'cpu_some_psi_pct': 50, 'cpu_busy_pct': 85,
                       'disk_await_ms': 25, 'sustained_samples': 3}}


def sample(seconds=0):
    return {'ok': True, 'recorded_at_utc': (NOW-dt.timedelta(seconds=seconds)).isoformat(),
            'host': {'memory_bytes': {'MemAvailable': 20*policy.GIB}, 'cpu_pct': {'idle': 95},
                     'pressure': {k: {c: {'avg10': 0}} for k, c in [('memory', 'full'), ('io', 'full'), ('cpu', 'some')]},
                     'disks': [{'device': 'sda', 'await_ms': 1}]},
            'postgresql': {'postmaster_start': 'stable-server', 'read_only_verified': True,
                           'rollback_completed': True, 'select1_ms': 2, 'connection_ms': 9,
                           'ungranted_locks': 0,
                           'activity': {'connections': 90, 'active_lock_waiters': 0}}}


class OperationalGuardTests(unittest.TestCase):
    def test_healthy_cadenced_samples_allow_next_step(self):
        self.assertEqual(policy.evaluate(sample(), baseline(), [sample(20), sample(10)], now=NOW), [])

    def test_lost_memory_margin_stops_immediately(self):
        row = sample(); row['host']['memory_bytes']['MemAvailable'] = 7*policy.GIB
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['database_memory_margin_lost'])

    def test_connection_hard_limit_stops_before_exhaustion(self):
        row = sample(); row['postgresql']['activity']['connections'] = 170
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['database_connections_immediate_limit'])

    def test_stale_baseline_is_not_reused(self):
        b = baseline(); b['end_utc'] = (NOW-dt.timedelta(hours=1)).isoformat()
        self.assertEqual(policy.evaluate(sample(), b, now=NOW), ['baseline_stale_or_clock_invalid'])

    def test_missing_pressure_metric_is_not_healthy(self):
        row = sample(); del row['host']['pressure']['memory']
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['required_metric_missing'])

    def test_duplicate_timestamp_does_not_prove_duration(self):
        self.assertEqual(policy.evaluate(sample(), baseline(), [sample(), sample()], now=NOW), ['sample_cadence_invalid'])

    def test_nonfinite_latency_cannot_pass(self):
        row = sample(); row['postgresql']['select1_ms'] = float('nan')
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['required_metric_invalid'])

    def test_database_restart_invalidates_baseline(self):
        row = sample(); row['postgresql']['postmaster_start'] = 'changed'
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['database_restarted'])

    def test_sustained_latency_stops_but_one_spike_does_not(self):
        rows = [sample(20), sample(10), sample()]
        rows[-1]['postgresql']['select1_ms'] = 100
        self.assertEqual(policy.evaluate(rows[-1], baseline(), rows[:-1], now=NOW), [])
        for row in rows:row['postgresql']['select1_ms'] = 100
        self.assertIn('local_read_latency', policy.evaluate(rows[-1], baseline(), rows[:-1], now=NOW))

    def test_incomplete_baseline_is_rejected(self):
        with self.assertRaises(ValueError):policy.summarize([{'baseline_completed': True, 'elapsed_seconds': 300}])


class DiagnosticManifestTests(unittest.TestCase):
    def test_unready_service_publication_blocks_preparation(self):
        contract = {'serviceaccounts': [{'name': 'langfuse'}], 'networkpolicies': [],
                    'services': [{'name': 'web', 'selector': {'app': 'web'}, 'publishNotReadyAddresses': True}]}
        with self.assertRaises(ValueError):prepare.validate_contract(contract)

    def test_service_account_must_exist(self):
        with self.assertRaises(ValueError):
            prepare.validate_contract({'serviceaccounts': [], 'networkpolicies': [], 'services': []})

    def test_diagnostic_jobs_cannot_start_app_or_accept_web_traffic(self):
        config, *jobs = prepare.resources()
        self.assertTrue(config['immutable'])
        self.assertEqual(len(jobs), 2)
        for job in jobs:
            pod = job['spec']['template']['spec']; container, = pod['containers']
            self.assertEqual(container['command'], ['/usr/bin/python3', '-I', '-B', '/preflight/client.py'])
            self.assertEqual(container['args'], ['--client-only'])
            self.assertIn('@sha256:', container['image'])
            self.assertEqual(pod['readinessGates'], [{'conditionType': prepare.GATE}])
            self.assertFalse(pod['automountServiceAccountToken'])
            self.assertFalse(any('persistentVolumeClaim' in v for v in pod['volumes']))
            self.assertEqual(job['spec']['activeDeadlineSeconds'], 120)
            self.assertEqual(job['spec']['backoffLimit'], 0)

    def test_only_dependency_keys_are_referenced(self):
        for job in prepare.resources()[1:]:
            env = job['spec']['template']['spec']['containers'][0]['env']
            names = {x['valueFrom']['secretKeyRef']['name'] for x in env if 'valueFrom' in x}
            self.assertEqual(names, {'langfuse-postgresql-auth', 'langfuse-clickhouse-auth',
                                     'langfuse-redis-auth', 'langfuse-s3-auth'})


if __name__ == '__main__':
    unittest.main()
