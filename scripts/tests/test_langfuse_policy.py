import copy
import datetime as dt
import importlib.util
import io
import json
from pathlib import Path
import unittest
import tempfile
import subprocess
import sys
from unittest.mock import patch
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts/langfuse-preflight'/(name+'.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


policy, prepare, snapshot = module('policy'), module('prepare'), module('snapshot')
NOW = dt.datetime(2026, 11, 29, 20, 45, tzinfo=dt.timezone.utc)


def baseline():
    return {'end_utc': (NOW-dt.timedelta(minutes=5)).isoformat(),
            'postmaster_start': 'stable-server', 'max_connections': 200,
            'limits': {'baseline_valid_seconds': 900, 'memory_margin_GiB': 8,
                       'connections_immediate': 170, 'connections_sustained': 150,
                       'local_select1_ms': 50, 'local_connection_ms': 149,
                       'memory_full_psi_pct': 1, 'io_full_psi_pct': 5,
                       'cpu_some_psi_pct': 50, 'cpu_busy_pct': 85,
                       'disk_await_ms': 25, 'sustained_samples': 3,
                       'one_diagnostic_peak_MiB': 128, 'additional_backup_peak_MiB': 512,
                       'new_application_peak_MiB': 2560}}


def sample(seconds=0):
    return {'ok': True, 'recorded_at_utc': (NOW-dt.timedelta(seconds=seconds)).isoformat(),
            'host': {'memory_bytes': {'MemAvailable': 20*policy.GIB, 'MemTotal': 24*policy.GIB}, 'cpu_pct': {'idle': 95},
                     'pressure': {k: {c: {'avg10': 0}} for k, c in [('memory', 'full'), ('io', 'full'), ('cpu', 'some')]},
                     'disks': [{'device': 'sda', 'await_ms': 1}]},
            'postgresql': {'postmaster_start': 'stable-server', 'read_only_verified': True,
                           'rollback_completed': True, 'select1_ms': 2, 'connection_ms': 9,
                           'ungranted_locks': 0,
                           'activity': {'connections': 90, 'active_lock_waiters': 0}}}


class OperationalGuardTests(unittest.TestCase):
    def test_delayed_observer_sample_does_not_trigger_a_catch_up_burst(self):
        observer = module('observe_jaguar')
        elapsed = 0.0
        durations = iter([0.05, 6.23, 0.08, 0.05])

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        def observe(previous):
            sleep(next(durations))
            row = sample(-elapsed)
            return row, previous

        output = io.StringIO()
        with patch.object(observer.os, 'geteuid', return_value=0), \
             patch.object(sys, 'argv', ['observe', '--samples', '4']), \
             patch.object(observer, 'host', return_value={}), \
             patch.object(observer, 'sample', side_effect=observe), \
             patch.object(observer.time, 'monotonic', side_effect=lambda: elapsed), \
             patch.object(observer.time, 'sleep', side_effect=sleep), \
             patch.object(sys, 'stdout', output):
            self.assertEqual(observer.main(), 0)

        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        first_three = [dt.datetime.fromisoformat(row['recorded_at_utc']) for row in rows[:3]]
        self.assertAlmostEqual((first_three[1] - first_three[0]).total_seconds(), 16.18)
        self.assertAlmostEqual((first_three[2] - first_three[1]).total_seconds(), 6.08)
        self.assertEqual(policy.evaluate(rows[2], baseline(), rows[:2], now=first_three[2]), [])
        self.assertTrue(rows[-1]['baseline_completed'])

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

    def test_nonfinite_connections_and_disk_latency_cannot_pass(self):
        for location in ('connections', 'disk'):
            row = sample()
            if location == 'connections':row['postgresql']['activity']['connections'] = float('nan')
            else:row['host']['disks'][0]['await_ms'] = float('nan')
            self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['required_metric_invalid'])

    def test_impossible_memory_or_latency_is_rejected(self):
        row = sample(); row['host']['memory_bytes']['MemAvailable'] = 30*policy.GIB
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['required_metric_invalid'])
        row = sample(); row['postgresql']['select1_ms'] = 1e100
        self.assertEqual(policy.evaluate(row, baseline(), now=NOW), ['required_metric_invalid'])

    def test_invalid_middle_history_sample_cannot_pass(self):
        for fault in ('failed', 'server', 'nan'):
            middle = sample(10)
            if fault == 'failed':middle['ok'] = False
            elif fault == 'server':middle['postgresql']['postmaster_start'] = 'other-server'
            else:middle['postgresql']['select1_ms'] = float('nan')
            self.assertTrue(policy.evaluate(sample(), baseline(), [sample(20), middle], now=NOW))

    def test_valid_idle_disk_is_distinct_from_missing_measurement(self):
        rows = [sample(20), sample(10), sample()]
        for row in rows:row['host']['disks'] = [{'device': 'sda', 'await_ms': None, 'read_MiB_s': 0, 'write_MiB_s': 0}]
        self.assertEqual(policy.evaluate(rows[-1], baseline(), rows[:-1], now=NOW), [])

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


class HbaPreviewTests(unittest.TestCase):
    def test_candidate_preserves_current_rules_and_refuses_earlier_overlapping_rule(self):
        hba = module('preview_hba')
        rule_file = ROOT/'bootstrap/ansible/roles/langfuse-database/files/jaguar-pod-hba.conf'
        rule = rule_file.read_text().strip()
        existing = b'host all all 127.0.0.1/32 scram-sha-256\n'
        other_network = {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'],
                         'address': '127.0.0.1', 'netmask': '255.255.255.255', 'error': None}
        config = {'ssl': 'on', 'version': '160015', 'rules': [other_network]}

        result = hba.preview(existing, config, rule, '10.42.1.0/24')
        self.assertTrue(result['ready_for_review'])
        self.assertTrue(result['existing_bytes_preserved'])
        self.assertEqual(result['candidate_bytes_added'], len(rule_file.read_bytes()))

        config['rules'].append({**other_network, 'rule_number': 2, 'address': '10.42.1.72'})
        result = hba.preview(existing, config, rule, '10.42.1.0/24')
        self.assertFalse(result['ready_for_review'])
        self.assertEqual(result['preceding_rule_numbers_that_may_match'], [2])
        with self.assertRaisesRegex(ValueError, 'candidate_or_node_cidr_changed'):
            hba.preview(existing, config, rule, '10.42.2.0/24')


class DiagnosticManifestTests(unittest.TestCase):
    def test_unready_service_publication_blocks_preparation(self):
        contract = live_contract(); contract['services'][0]['publishNotReadyAddresses'] = True
        with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)

    def test_service_account_must_exist(self):
        contract = live_contract(); contract['serviceaccounts'] = []
        with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)

    def test_empty_service_inventory_is_not_verified(self):
        contract = live_contract(); contract['services'] = []
        with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)

    def test_fresh_complete_contract_is_bound_to_namespace_and_workloads(self):
        self.assertEqual(prepare.validate_contract(live_contract(), 'test-ns', now=NOW)['matching_services']['web'], ['langfuse-web'])

    def test_stale_or_incomplete_namespace_inventory_is_rejected(self):
        for fault in ('stale', 'incomplete', 'uid'):
            contract = live_contract()
            if fault == 'stale':contract['observed_at_utc'] = (NOW-dt.timedelta(hours=1)).isoformat()
            elif fault == 'incomplete':contract['inventories']['services']['complete'] = False
            else:contract['namespace']['uid'] = 'other'
            with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)

    def test_changed_network_policy_identity_is_rejected(self):
        contract = live_contract()
        contract['networkpolicies'] = [{'name': 'deny-diagnostic', 'namespace': 'langfuse',
            'spec': {'podSelector': {'matchExpressions': [{'key': 'rbx.systems/purpose', 'operator': 'DoesNotExist'}]}}}]
        with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)

    def test_current_component_labels_cannot_be_omitted(self):
        contract = live_contract(); del contract['workloads']['web']['labels']['app.kubernetes.io/name']
        with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)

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


def live_contract():
    result = {'namespace': {'name': 'langfuse', 'uid': 'test-ns'}, 'observed_at_utc': NOW.isoformat(),
              'inventories': {k: {'complete': True, 'resourceVersion': '1'}
                              for k in ('services', 'networkpolicies', 'serviceaccounts', 'deployments', 'replicasets', 'pods', 'configmaps')},
              'services': [{'name': 'langfuse-web', 'namespace': 'langfuse',
                            'selector': {'app': 'web'}, 'publishNotReadyAddresses': False}],
              'serviceaccounts': [{'name': 'langfuse', 'namespace': 'langfuse'}],
              'networkpolicies': [], 'workloads': {}}
    for profile in ('web', 'worker'):
        result['workloads'][profile] = {
            'name': 'langfuse-'+profile, 'namespace': 'langfuse', 'uid': 'workload-'+profile,
            'owner_chains': [{'deployment_uid': 'workload-'+profile, 'replicaset_uid': 'rs-'+profile, 'pod_uid': 'pod-'+profile}],
            'config_identity_sha256': 'a'*64,
            'serviceAccountName': 'langfuse', 'labels': {'app': profile,
                'app.kubernetes.io/name': 'langfuse', 'app.kubernetes.io/instance': 'langfuse',
                'app.kubernetes.io/component': profile},
            'selector': {'matchLabels': {'app': profile}},
            'dependency_refs': [{'name': x[1], 'key': x[2]} for x in [
                ('', 'langfuse-postgresql-auth', 'password'), ('', 'langfuse-clickhouse-auth', 'password'),
                ('', 'langfuse-redis-auth', 'password'), ('', 'langfuse-s3-auth', 'accessKeyId'),
                ('', 'langfuse-s3-auth', 'secretAccessKey')]],
            'routes': {'postgresql': {'host': '161.97.147.76', 'port': 5432, 'user': 'langfuse',
                                     'database': 'langfuse', 'sslmode': None},
                       'clickhouse': {'scheme': 'http', 'host': 'langfuse-clickhouse', 'port': 8123},
                       'clickhouse_user': 'default', 'redis_tls': 'false',
                       'redis': {'scheme': 'redis', 'host': 'langfuse-redis-primary', 'port': 6379},
                       's3_endpoint': 'https://eu2.contabostorage.com', 's3_bucket': 'rbx-langfuse',
                       's3_region': 'eu2', 's3_path_style': 'true'}}
    return result


class GuardCommandTests(unittest.TestCase):
    def test_collector_stalled_input_has_bounded_deadline(self):
        import os
        import time
        collector = module('collect'); r, w = os.pipe()
        try:
            with os.fdopen(r, 'rb') as handle:
                with self.assertRaises(collector.CollectorDeadline):
                    next(collector.records(handle, time.monotonic()+1, idle_seconds=.001))
        finally:
            os.close(w)

    def test_partial_bytes_do_not_extend_complete_record_deadline(self):
        import os
        import threading
        import time
        collector = module('collect')
        for reader in ('guard', 'collector'):
            r, w = os.pipe(); done = threading.Event()

            def partial_writer():
                try:
                    for _ in range(20):
                        if done.wait(.015):break
                        os.write(w, b' ')
                except BrokenPipeError:
                    pass
                finally:os.close(w)

            writer = threading.Thread(target=partial_writer); writer.start()
            try:
                with os.fdopen(r, 'rb') as handle:
                    if reader == 'guard':
                        self.assertEqual(next(policy.stream_records(handle.fileno(), timeout=.06))['error_type'], 'TelemetryTimeout')
                    else:
                        with self.assertRaises(collector.CollectorDeadline):
                            next(collector.records(handle, time.monotonic()+1, idle_seconds=.06))
            finally:
                done.set(); writer.join(timeout=1)

    def test_collector_terminates_then_kills_an_unresponsive_owned_process(self):
        collector = module('collect'); process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired('owned-ssh', 3), 0]
        collector.terminate_owned(process)
        process.terminate.assert_called_once(); process.kill.assert_called_once()

    def test_collector_does_not_certify_nonzero_ssh_exit(self):
        import os
        collector = module('collect')
        for exit_code in (0, 1):
            r, w = os.pipe()
            rows = [{'ok': True, 'sample_index': i} for i in range(4)]
            rows.append({'baseline_completed': True, 'samples': 4})
            os.write(w, ('\n'.join(json.dumps(row) for row in rows)+'\n').encode()); os.close(w)
            with os.fdopen(r, 'rb') as handle, tempfile.TemporaryDirectory() as directory:
                process = Mock(stdout=handle); process.wait.return_value = exit_code; process.poll.return_value = exit_code
                output = Path(directory)/'capture'; console = io.StringIO()
                with patch.object(sys, 'argv', ['collect', '--samples', '4', '--output', str(output)]), \
                     patch.object(collector.subprocess, 'Popen', return_value=process), patch.object(sys, 'stdout', console):
                    result = collector.main()
                recorded = [json.loads(line) for line in output.read_text().splitlines()]
                self.assertEqual(result, 0 if exit_code == 0 else 78)
                self.assertEqual(recorded[-1].get('collector_completed', False), exit_code == 0)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_existing_capture_file_cannot_start_remote_collection(self):
        collector = module('collect')
        with tempfile.TemporaryDirectory() as directory:
            existing = Path(directory)/'existing'; existing.write_text('preserve')
            with patch.object(sys, 'argv', ['collect', '--output', str(existing)]), \
                 patch.object(collector.subprocess, 'Popen') as launch:
                with self.assertRaises(FileExistsError):collector.main()
            launch.assert_not_called(); self.assertEqual(existing.read_text(), 'preserve')

    def test_projected_budget_blocks_8_point_1_gib_for_full_stage(self):
        row = sample(); row['host']['memory_bytes']['MemAvailable'] = 8.1*policy.GIB
        self.assertIn('projected_database_memory_margin_lost', policy.projected_reasons(row, baseline(), 'deployment', 1))

    def test_declared_peak_connections_are_required_and_budgeted(self):
        self.assertTrue(policy.projected_reasons(sample(), baseline(), 'diagnostic', None))
        self.assertIn('projected_database_connection_limit', policy.projected_reasons(sample(), baseline(), 'deployment', 60))

    def test_stream_stop_is_latched_and_cannot_become_healthy(self):
        rows = [sample(20), sample(10), sample()]
        for i, row in enumerate(rows):row['sample_index'] = i
        rows[1]['ok'] = False
        with tempfile.TemporaryDirectory() as directory:
            latch = Path(directory)/'stop.json'; output = []
            code = policy.supervise(rows, baseline(), 'diagnostic', 1, latch, output.append, now=lambda: NOW, expected_samples=3)
            self.assertEqual(code, 78); self.assertTrue(latch.exists())
            self.assertEqual(output[-1]['state'], 'stop')
            self.assertEqual(policy.supervise([], baseline(), 'diagnostic', 1, latch, output.append), 78)

    def test_live_healthy_stream_requires_valid_completion(self):
        rows = [sample(20), sample(10), sample()]
        for i, row in enumerate(rows):row['sample_index'] = i
        with tempfile.TemporaryDirectory() as directory:
            output = []; latch = Path(directory)/'stop.json'
            code = policy.supervise([*rows, {'baseline_completed': True, 'collector_completed': True, 'samples': 3}], baseline(),
                                    'diagnostic', 1, latch, output.append, now=lambda: NOW, expected_samples=3)
            self.assertEqual(code, 0); self.assertFalse(latch.exists())
            self.assertIn('ready', [r['state'] for r in output])

    def test_completion_without_collector_proof_or_with_trailing_failure_stops(self):
        rows = [sample(20), sample(10), sample()]
        for i, row in enumerate(rows):row['sample_index'] = i
        for ending in ([{'baseline_completed': True, 'samples': 3}],
                       [{'baseline_completed': True, 'collector_completed': True, 'samples': 3}, {'ok': False}]):
            with tempfile.TemporaryDirectory() as directory:
                self.assertEqual(policy.supervise([*rows, *ending], baseline(), 'diagnostic', 1,
                    Path(directory)/'stop', lambda row: None, now=lambda: NOW, expected_samples=3), 78)

    def test_missing_producer_completion_is_a_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(policy.supervise([], baseline(), 'diagnostic', 1, Path(directory)/'stop',
                                              lambda row: None, now=lambda: NOW), 78)

    def test_stalled_pipe_produces_explicit_failure(self):
        import os
        r, w = os.pipe()
        try:self.assertFalse(next(policy.stream_records(r, timeout=.001))['ok'])
        finally:os.close(r); os.close(w)

    def test_check_cli_uses_real_reader_and_returns_ready_without_mutation(self):
        actual = dt.datetime.now(dt.timezone.utc); b = baseline(); b['end_utc'] = (actual-dt.timedelta(minutes=5)).isoformat()
        rows = [sample(20), sample(10), sample()]
        for i, row in enumerate(rows):
            row['sample_index'] = i; row['recorded_at_utc'] = (actual-dt.timedelta(seconds=20-i*10)).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            rows.append({'baseline_completed': True, 'collector_completed': True, 'samples': 3})
            p = Path(directory); (p/'baseline').write_text(json.dumps(b)); (p/'rows').write_text('\n'.join(json.dumps(r) for r in rows))
            result = subprocess.run([sys.executable, '-I', '-B', str(ROOT/'scripts/langfuse-preflight/policy.py'),
                'check', '--baseline', str(p/'baseline'), '--input', str(p/'rows'), '--stage', 'diagnostic',
                '--additional-connections', '1', '--stop-file', str(p/'stop')], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stdout); self.assertEqual(json.loads(result.stdout)['state'], 'ready')

    def test_check_cli_rejects_failed_truncated_or_invalid_earlier_capture(self):
        actual = dt.datetime.now(dt.timezone.utc); b = baseline(); b['end_utc'] = actual.isoformat()
        good = [sample() for _ in range(4)]
        for i, row in enumerate(good):
            row['sample_index'] = i; row['recorded_at_utc'] = (actual-dt.timedelta(seconds=30-i*10)).isoformat()
        ending = {'baseline_completed': True, 'collector_completed': True, 'samples': 4}
        for fault in ('unindexed-failure', 'missing-completion', 'invalid-earlier', 'sequence'):
            rows = copy.deepcopy(good)
            if fault == 'unindexed-failure':rows.append({'ok': False, 'error_type': 'AdministrativeRouteUnavailable'})
            elif fault == 'invalid-earlier':rows[0]['postgresql']['select1_ms'] = float('nan'); rows.append(ending)
            elif fault == 'sequence':rows[0]['sample_index'] = 7; rows.append(ending)
            with tempfile.TemporaryDirectory() as directory:
                p = Path(directory); (p/'baseline').write_text(json.dumps(b)); (p/'rows').write_text('\n'.join(json.dumps(r) for r in rows))
                result = subprocess.run([sys.executable, '-I', '-B', str(ROOT/'scripts/langfuse-preflight/policy.py'),
                    'check', '--baseline', str(p/'baseline'), '--input', str(p/'rows'), '--stage', 'diagnostic',
                    '--additional-connections', '1', '--stop-file', str(p/'stop')], capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 78, (fault, result.stdout))
                self.assertTrue((p/'stop').exists())

    def test_watch_cli_real_pipe_completion_and_failure_paths(self):
        actual = dt.datetime.now(dt.timezone.utc); b = baseline(); b['end_utc'] = actual.isoformat()
        for healthy in (True, False):
            rows = [sample() for _ in range(4)]
            for i, row in enumerate(rows):
                row['sample_index'] = i; row['recorded_at_utc'] = (actual-dt.timedelta(seconds=15-i*5)).isoformat()
            rows.append({'baseline_completed': True, 'collector_completed': True, 'samples': 4})
            if not healthy:rows[1]['postgresql']['postmaster_start'] = 'restarted'
            with tempfile.TemporaryDirectory() as directory:
                p = Path(directory); (p/'baseline').write_text(json.dumps(b))
                result = subprocess.run([sys.executable, '-I', '-B', str(ROOT/'scripts/langfuse-preflight/policy.py'),
                    'watch', '--baseline', str(p/'baseline'), '--stage', 'diagnostic', '--expected-samples', '4',
                    '--additional-connections', '1', '--stop-file', str(p/'stop')],
                    input='\n'.join(json.dumps(r) for r in rows)+'\n', capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0 if healthy else 78, result.stdout)
                self.assertEqual(json.loads(result.stdout.splitlines()[-1])['state'], 'complete' if healthy else 'stop')
                self.assertEqual((p/'stop').exists(), not healthy)


class WorkloadBindingTests(unittest.TestCase):
    def fixture(self):
        owner = lambda kind, name, uid: [{'kind': kind, 'name': name, 'uid': uid, 'controller': True}]
        spec = {'serviceAccountName': 'langfuse', 'containers': [{'name': 'langfuse-web', 'image': 'exact-image', 'env': []}]}
        deployment = {'metadata': {'name': 'langfuse-web', 'namespace': 'langfuse', 'uid': 'deploy-uid', 'generation': 1},
                      'status': {'observedGeneration': 1},
                      'spec': {'selector': {'matchLabels': {'app': 'web'}},
                               'template': {'metadata': {'labels': {'app': 'web'}}, 'spec': copy.deepcopy(spec)}}}
        rs = {'metadata': {'name': 'web-rs', 'uid': 'rs-uid', 'namespace': 'langfuse',
                           'ownerReferences': owner('Deployment', 'langfuse-web', 'deploy-uid')},
              'spec': {'template': {'spec': copy.deepcopy(spec)}}}
        pod = {'metadata': {'name': 'web-pod', 'uid': 'pod-uid', 'namespace': 'langfuse', 'labels': {'app': 'web'},
                           'ownerReferences': owner('ReplicaSet', 'web-rs', 'rs-uid')},
               'spec': copy.deepcopy(spec), 'status': {'phase': 'Running'}}
        return deployment, rs, pod

    def test_unhealthy_but_bound_pod_proves_identity_without_readiness(self):
        deployment, rs, pod = self.fixture()
        result = snapshot.workload(deployment, [pod], {}, [rs])
        self.assertEqual(result['owner_chains'], [{'deployment_uid': 'deploy-uid', 'replicaset_uid': 'rs-uid', 'pod_uid': 'pod-uid'}])

    def test_unrelated_replicaset_and_mixed_service_account_are_rejected(self):
        for fault in ('rs-owner', 'pod-owner', 'service-account', 'old-image', 'old-env', 'unobserved'):
            deployment, rs, pod = self.fixture()
            if fault == 'rs-owner':rs['metadata']['ownerReferences'][0]['uid'] = 'unrelated'
            elif fault == 'pod-owner':pod['metadata']['ownerReferences'][0]['uid'] = 'unrelated'
            elif fault == 'service-account':pod['spec']['serviceAccountName'] = 'other'
            elif fault == 'old-image':pod['spec']['containers'][0]['image'] = 'old-image'
            elif fault == 'old-env':rs['spec']['template']['spec']['containers'][0]['env'] = [{'name': 'OLD', 'value': 'yes'}]
            else:deployment['status']['observedGeneration'] = 0
            with self.assertRaises(ValueError, msg=fault):snapshot.workload(deployment, [pod], {}, [rs])

    def test_second_active_generation_cannot_be_mixed(self):
        deployment, rs, pod = self.fixture(); other = copy.deepcopy(pod)
        other['metadata']['uid'] = 'other-pod'; other['spec']['containers'][0]['image'] = 'old-image'
        with self.assertRaises(ValueError):snapshot.workload(deployment, [pod, other], {}, [rs])

    def test_preparation_requires_controller_chain(self):
        contract = live_contract(); contract['workloads']['web']['owner_chains'] = []
        with self.assertRaises(ValueError):prepare.validate_contract(contract, 'test-ns', now=NOW)


if __name__ == '__main__':
    unittest.main()
