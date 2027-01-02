"""Isolation, exclusive creation and no-disclosure checks; no live credentials."""
import base64
import copy
import importlib.util
import json
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[1] / 'maestro' / 'admission_credentials.py'
SPEC = importlib.util.spec_from_file_location('admission_credentials', PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
UID = '11111111-1111-4111-8111-111111111111'
REVISION = 'a' * 40
VALUE = b'publictestfixtureadmissionvalue' * 2


def source(value=VALUE):
    return {'metadata': {'name': module.SECRET, 'namespace': module.NAMESPACE},
            'type': 'Opaque', 'data': {'key': base64.b64encode(value).decode()}}


class Cluster:
    def __init__(self, existing=None):
        self.source = existing
        self.creates = []
        self.reads = []
        self.apps = {name: {'spec': {'syncPolicy': {}},
                            'status': {'sync': {'revision': REVISION}}}
                     for name in ('rbx-maestro', 'rbx-flightdeck')}
        self.env = {
            'rbx-maestro': [{'name': 'AGENT_LOOP_FLIGHTDECK_KEY', 'valueFrom': {
                'secretKeyRef': {'name': module.SECRET, 'key': 'key', 'optional': True}}}],
            'rbx-flightdeck': [{'name': 'MAESTRO_ADMIT_KEY', 'valueFrom': {
                'secretKeyRef': {'name': module.SECRET, 'key': 'key', 'optional': True}}}],
        }
        self.pods = {name: {'containers': [{'env': env}]} for name, env in self.env.items()}
        self.status = {name: {'observedGeneration': 1, 'replicas': 1, 'updatedReplicas': 1,
                             'readyReplicas': 1, 'availableReplicas': 1} for name in self.env}

    def get(self, kind, name, namespace):
        self.reads.append((kind, name, namespace))
        if kind == 'namespace':
            return {'metadata': {'uid': UID}}
        if kind == 'secret':
            assert (name, namespace) == (module.SECRET, module.NAMESPACE)
            return self.source
        if kind == 'application':
            return self.apps[name]
        if kind == 'deployment':
            return {'metadata': {'generation': 1}, 'status': self.status[name],
                    'spec': {'replicas': 1, 'template': {'spec': self.pods[name]}}}
        raise AssertionError('Unexpected resource')

    def create_source(self, value):
        self.creates.append(value)
        self.source = source(value)

    def source_exists(self):
        self.reads.append(('source-presence-only', module.SECRET, module.NAMESPACE))
        return self.source is not None


class AdmissionCredentialTests(unittest.TestCase):
    def run_apply(self, cluster, exists=True, value=VALUE):
        return module.materialize(cluster, UID, True, REVISION, exists, lambda: value)

    def test_plan_reads_no_credential_and_writes_no_source(self):
        cluster = Cluster()
        def forbidden():
            self.fail('Plan must not decrypt custody')
        result = module.materialize(cluster, UID, False, None, False, forbidden)
        self.assertEqual(result['state'], 'PLAN')
        self.assertFalse(result['canonical_entry_present'])
        self.assertEqual(cluster.creates, [])
        self.assertFalse(any(kind == 'secret' for kind, _, _ in cluster.reads))

    def test_other_cluster_stops_before_reading_secret(self):
        cluster = Cluster()
        with self.assertRaisesRegex(module.CredentialError, 'identity differs'):
            module.materialize(cluster, '22222222-2222-4222-8222-222222222222',
                               True, REVISION, True, lambda: VALUE)
        self.assertEqual(len(cluster.reads), 1)
        self.assertFalse(cluster.creates)

    def test_existing_source_plan_reports_only_presence_without_decryption(self):
        cluster = Cluster(source())
        def forbidden():
            self.fail('Plan must not decrypt custody')
        result = module.materialize(cluster, UID, False, None, True, forbidden)
        self.assertTrue(result['canonical_entry_present'])
        self.assertTrue(result['source_present'])
        self.assertNotIn(VALUE.decode(), json.dumps(result))
        self.assertFalse(cluster.creates)
        self.assertFalse(any(kind == 'secret' for kind, _, _ in cluster.reads))

    def test_missing_custody_never_generates_or_creates_value(self):
        cluster = Cluster()
        with self.assertRaisesRegex(module.CredentialError, 'missing'):
            self.run_apply(cluster, exists=False)
        self.assertFalse(cluster.creates)

    def test_active_sync_or_automatic_application_blocks_apply(self):
        for change in ('automatic', 'operation'):
            with self.subTest(change=change):
                cluster = Cluster()
                if change == 'automatic':
                    cluster.apps['rbx-maestro']['spec']['syncPolicy']['automated'] = {}
                else:
                    cluster.apps['rbx-flightdeck']['operation'] = {'sync': {}}
                with self.assertRaisesRegex(module.CredentialError, 'controlled hold'):
                    self.run_apply(cluster)
                self.assertFalse(cluster.creates)

    def test_source_revision_drift_blocks_apply(self):
        cluster = Cluster()
        cluster.apps['rbx-flightdeck']['status']['sync']['revision'] = 'b' * 40
        with self.assertRaisesRegex(module.CredentialError, 'revision changed'):
            self.run_apply(cluster)
        self.assertFalse(cluster.creates)

    def test_dispatch_is_never_materialized_by_admission_operation(self):
        cluster = Cluster()
        cluster.env['rbx-maestro'].append({'name': 'AGENT_LOOP_FLIGHTDECK_DISPATCH_KEY',
                                         'value': 'fixture-only'})
        with self.assertRaisesRegex(module.CredentialError, 'Dispatch'):
            self.run_apply(cluster)
        self.assertFalse(cluster.creates)

    def test_unreviewed_consumer_reference_blocks_apply(self):
        cluster = Cluster()
        cluster.env['rbx-flightdeck'][0]['valueFrom']['secretKeyRef']['name'] = 'other-secret'
        with self.assertRaisesRegex(module.CredentialError, 'reviewed scope'):
            self.run_apply(cluster)
        self.assertFalse(cluster.creates)

    def test_old_required_reference_cannot_be_awakened_by_source_creation(self):
        cluster = Cluster()
        del cluster.env['rbx-maestro'][0]['valueFrom']['secretKeyRef']['optional']
        with self.assertRaisesRegex(module.CredentialError, 'reviewed scope'):
            self.run_apply(cluster)
        self.assertFalse(cluster.creates)

    def test_incomplete_rollout_blocks_source_creation(self):
        for field in ('observedGeneration', 'replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'):
            with self.subTest(field=field):
                cluster = Cluster()
                cluster.status['rbx-maestro'][field] = 0
                with self.assertRaisesRegex(module.CredentialError, 'rollouts must be complete'):
                    self.run_apply(cluster)
                self.assertFalse(cluster.creates)

    def test_environment_import_or_other_container_cannot_hide_execution_keys(self):
        for field in ('containers', 'initContainers', 'ephemeralContainers'):
            for variable in ('AGENT_LOOP_FLIGHTDECK_DISPATCH_KEY', 'AGENT_LOOP_RUNNER_KEY', 'envFrom'):
                with self.subTest(field=field, variable=variable):
                    cluster = Cluster()
                    container = ({'envFrom': [{'secretRef': {'name': 'uninspectable'}}]}
                                 if variable == 'envFrom' else {'env': [{'name': variable, 'value': 'fixture'}]})
                    cluster.pods['rbx-maestro'].setdefault(field, []).append(container)
                    with self.assertRaises(module.CredentialError):
                        self.run_apply(cluster)
                    self.assertFalse(cluster.creates)

    def test_existing_matching_source_is_idempotent(self):
        cluster = Cluster(source())
        self.assertEqual(self.run_apply(cluster)['state'], 'ALREADY_MATERIALIZED')
        self.assertFalse(cluster.creates)

    def test_existing_different_source_is_never_rotated(self):
        cluster = Cluster(source(b'otherpublicfixture' * 3))
        original = copy.deepcopy(cluster.source)
        with self.assertRaisesRegex(module.CredentialError, 'rotation required'):
            self.run_apply(cluster)
        self.assertEqual(cluster.source, original)
        self.assertFalse(cluster.creates)

    def test_unexpected_source_identity_or_fields_is_rejected(self):
        for change in ('namespace', 'extra'):
            with self.subTest(change=change):
                value = source()
                if change == 'namespace':
                    value['metadata']['namespace'] = 'other-namespace'
                else:
                    value['data']['unrelated'] = 'Zml4dHVyZQ=='
                cluster = Cluster(value)
                with self.assertRaises(module.CredentialError):
                    self.run_apply(cluster)
                self.assertFalse(cluster.creates)

    def test_exclusive_creation_verifies_value_without_disclosure(self):
        cluster = Cluster()
        result = self.run_apply(cluster)
        self.assertEqual(result['state'], 'MATERIALIZED')
        self.assertEqual(cluster.creates, [VALUE])
        self.assertNotIn(VALUE.decode(), json.dumps(result))
        self.assertNotIn(base64.b64encode(VALUE).decode(), json.dumps(result))
        self.assertFalse(result['dispatch_provisioned'])

    def test_concurrent_different_value_is_not_overwritten(self):
        cluster = Cluster()
        def raced_create(value):
            cluster.creates.append(value)
            cluster.source = source(b'concurrentpublicfixture' * 2)
        cluster.create_source = raced_create
        with self.assertRaisesRegex(module.CredentialError, 'rotation required'):
            self.run_apply(cluster)
        self.assertEqual(len(cluster.creates), 1)
        self.assertNotEqual(cluster.source, source())

    def test_ambiguous_create_without_readback_is_not_retried(self):
        cluster = Cluster()
        cluster.create_source = lambda value: cluster.creates.append(value)
        with self.assertRaisesRegex(module.CredentialError, 'verified'):
            self.run_apply(cluster)
        self.assertEqual(len(cluster.creates), 1)

    def test_malformed_custody_stops_before_creation(self):
        for value in (b'', b'too-short', VALUE + b'\nother-line', VALUE + b'='):
            with self.subTest(value_size=len(value)):
                cluster = Cluster()
                with self.assertRaisesRegex(module.CredentialError, 'invalid format'):
                    self.run_apply(cluster, value=value)
                self.assertFalse(cluster.creates)


if __name__ == '__main__':
    unittest.main()
