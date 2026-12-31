import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from render import render
from rollout_check import PROFILES, analyze_audit, assess_snapshot, main


def policy_configmap(profile, *, models=('deepseek-flash', 'gpt-6-luna', 'mistral-5-nano')):
    spec = PROFILES[profile]
    document = {
        'listen': '0.0.0.0:8080',
        'policies': [{
            'id': 'desktop',
            'tenant': 'rbx',
            'permitted_backends': [
                {'id': model, 'backend_type': 'Model'} for model in models
            ],
        }],
    }
    return {
        'metadata': {'name': spec['policy_prefix'] + '-test'},
        'data': {'policy.json': json.dumps(document)},
    }


def snapshot(profile, live_code):
    spec = PROFILES[profile]
    container = {
        'name': spec['container'],
        'env': [{'name': 'THALAMUS_AFFINITY_DB',
                 'value': '/var/lib/thalamus-affinity/routes.sqlite'}],
        'volumeMounts': [
            {'name': 'code', 'mountPath': '/opt/mint' if profile == 'mint' else '/app',
             'readOnly': True},
            {'name': 'private', 'mountPath': '/run/mint', 'readOnly': True},
            {'name': 'route-affinity', 'mountPath': '/var/lib/thalamus-affinity'},
        ],
    }
    if profile == 'mint':
        container['readinessProbe'] = {
            'exec': {'command': ['python3', '-c', 'urlopen("http://x/readyz")']},
        }
    deployment = {
        'metadata': {'name': spec['deployment']},
        'spec': {
            'replicas': 2 if profile == 'mint' else 1,
            'strategy': ({'type': 'RollingUpdate',
                          'rollingUpdate': {'maxSurge': 1, 'maxUnavailable': 0}}
                         if profile == 'mint' else {'type': 'Recreate'}),
            'template': {'spec': {
                'containers': [container],
                'volumes': [
                    {'name': 'code', 'configMap': {'name': spec['deployment'] + '-code'}},
                    {'name': 'private', 'secret': {'secretName': 'private'}},
                    {'name': 'route-affinity',
                     'persistentVolumeClaim': {'claimName': spec['pvc']}},
                ],
                'terminationGracePeriodSeconds': 630,
            }},
        },
    }
    return {
        'deployment': deployment,
        'code_configmap': {
            'metadata': {'name': spec['deployment'] + '-code'},
            'data': {'gateway.py': live_code},
        },
        'pvc': {
            'metadata': {'name': spec['pvc']},
            'spec': {'storageClassName': 'local-path'},
            'status': {'phase': 'Bound'},
        },
        'pv': {
            'spec': {'nodeAffinity': {'required': {'nodeSelectorTerms': [
                {'matchExpressions': [{
                    'key': 'kubernetes.io/hostname',
                    'operator': 'In', 'values': ['tiger'],
                }]},
            ]}}},
        },
        'policy_configmaps': [policy_configmap(profile)],
    }


class PreflightAssessmentTests(unittest.TestCase):
    def test_pending_then_rolled_out_on_both_profiles(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                rendered = render(profile)
                pending = assess_snapshot(
                    profile, snapshot(profile, 'legacy gateway without P0'),
                    rendered, expect_rendered=False,
                )
                self.assertEqual(pending['status'], 'pending-rollout')
                self.assertEqual(pending['errors'], 0)
                self.assertFalse(all(pending['live_gateway']['features'].values()))
                self.assertFalse(all(pending['live_gateway']['p1p2_features'].values()))
                missing = [c for c in pending['checks']
                           if c['name'] == 'live_gateway_p1p2']
                self.assertEqual(len(missing), 1)
                self.assertFalse(missing[0]['ok'])
                self.assertEqual(missing[0]['severity'], 'warning')

                rolled_out = assess_snapshot(
                    profile, snapshot(profile, rendered), rendered,
                    expect_rendered=True,
                )
                self.assertEqual(rolled_out['status'], 'rolled-out')
                self.assertEqual(rolled_out['errors'], 0)
                self.assertTrue(all(rolled_out['live_gateway']['p1p2_features'].values()))
                self.assertEqual(rolled_out['live_gateway']['sha256'],
                                 rolled_out['rendered_gateway']['sha256'])

                strict_pending = assess_snapshot(
                    profile, snapshot(profile, 'legacy gateway without P0'),
                    rendered, expect_rendered=True,
                )
                self.assertEqual(strict_pending['status'], 'blocked')
                self.assertTrue(any(c['name'] == 'expected_rendered_gateway'
                                    and not c['ok'] for c in strict_pending['checks']))

    def test_preflight_checks_storage_mount_and_policy(self):
        rendered = render('mint')
        data = snapshot('mint', rendered)
        container = data['deployment']['spec']['template']['spec']['containers'][0]
        container['volumeMounts'][2]['mountPath'] = '/tmp/wrong'
        container['env'] = []
        data['pvc']['status']['phase'] = 'Pending'
        data['policy_configmaps'] = [policy_configmap('mint', models=('deepseek-flash',))]
        report = assess_snapshot('mint', data, rendered)
        self.assertEqual(report['status'], 'blocked')
        failed = {c['name'] for c in report['checks'] if not c['ok']}
        self.assertIn('affinity_mount', failed)
        self.assertIn('affinity_db_env', failed)
        self.assertIn('pvc_bound', failed)
        self.assertIn('policy_models', failed)
        self.assertIn('gpt-6-luna', next(c['detail'] for c in report['checks']
                                         if c['name'] == 'policy_models'))

    def test_preflight_warns_on_single_node_and_caue_missing_probe(self):
        rendered = render('caue')
        report = assess_snapshot('caue', snapshot('caue', rendered), rendered)
        self.assertEqual(report['status'], 'rolled-out')
        self.assertEqual(report['pvc_nodes'], ['tiger'])
        warnings = {c['name'] for c in report['checks']
                    if not c['ok'] and c['severity'] == 'warning'}
        self.assertIn('pvc_node_scope', warnings)
        self.assertIn('readiness_probe', warnings)
        local_path = next(c for c in report['checks'] if c['name'] == 'pvc_local_path')
        self.assertTrue(local_path['ok'])
        self.assertIn('does not provide HA', local_path['detail'])

    def test_backup_commands_are_read_only_except_operator_copy(self):
        rendered = render('mint')
        report = assess_snapshot('mint', snapshot('mint', rendered), rendered)
        commands = report['backup']['commands']
        self.assertTrue(any('mint-deepseek-code' in c and 'get configmap' in c
                            for c in commands))
        self.assertTrue(any('mint-desktop-policy' in c and 'get configmap' in c
                            for c in commands))
        self.assertTrue(any('routes.pre-rollout.sqlite' in c for c in commands))


class AuditAnalysisTests(unittest.TestCase):
    def test_clean_prefixed_events_and_receipts(self):
        lines = [
            '[pod/mint-deepseek-a] audit_event {"event":"desktop_ingress",'
            '"correlation_id":"corr-1","path":"/responses","client":"mint"}',
            '[pod/mint-deepseek-a] audit_event {"event":"admission_queued",'
            '"correlation_id":"corr-1","state":"slot"}',
            '[pod/mint-deepseek-a] audit_event {"event":"admission_admitted",'
            '"correlation_id":"corr-1","queue_wait_ms":12.5}',
            '[pod/mint-deepseek-a] audit_event {"event":"inference_response",'
            '"correlation_id":"corr-1","status":200,"dispatch_occurred":true}',
            '[pod/mint-deepseek-a] audit aaaa1111 dispatch bbbb2222 client codex '
            'model deepseek-flash status 200',
            'plain unrelated line',
        ]
        report = analyze_audit(lines, 'mint')
        self.assertEqual(report['violations'], [])
        self.assertEqual(report['events']['desktop_ingress'], 1)
        self.assertEqual(report['ingress'], 1)
        self.assertEqual(report['responses'], 1)
        self.assertEqual(report['max_queue_wait_ms'], 12.5)
        self.assertEqual(report['provider_attempts'], 1)
        self.assertEqual(report['unique_dispatch_receipts'], 1)
        self.assertEqual(report['provider_models'], {'deepseek-flash': 1})
        self.assertEqual(report['provider_statuses'], {'200': 1})

    def test_interrupted_delivery_does_not_look_like_unmatched_ingress(self):
        lines = [
            'audit_event {"event":"desktop_ingress","correlation_id":"c1"}',
            'audit_event {"event":"delivery_interrupted","correlation_id":"c1",'
            '"dispatch_occurred":true}',
            'audit_event {"event":"desktop_ingress","correlation_id":"c2"}',
            'audit_event {"event":"admission_rejected","correlation_id":"c2",'
            '"reason":"local_service_draining","source":"local",'
            '"dispatch_occurred":false}',
        ]
        report = analyze_audit(lines, 'mint')
        self.assertEqual(report['unmatched_ingress'], [])
        self.assertEqual(report['violations'], [])

    def test_caue_receipt_without_client_and_rejected_admission(self):
        lines = [
            'audit_event {"event":"admission_rejected","correlation_id":"c1",'
            '"reason":"client_cancelled","source":"local","status":499,'
            '"dispatch_occurred":false}',
            'audit cccc3333 dispatch dddd4444 user caue model gpt-6-luna status 429',
        ]
        report = analyze_audit(lines, 'caue')
        self.assertEqual(report['violations'], [])
        self.assertEqual(report['admission_rejected_reasons'],
                         {'client_cancelled': 1})
        self.assertEqual(report['provider_models'], {'gpt-6-luna': 1})
        self.assertEqual(report['provider_statuses'], {'429': 1})

    def test_detects_contradictions_missing_metadata_and_duplicate_receipts(self):
        lines = [
            'audit_event {"event":"desktop_ingress","correlation_id":"c1"}',
            'audit_event {"event":"admission_rejected","correlation_id":"c1",'
            '"reason":"local_admission_deadline_exceeded","source":"provider",'
            '"dispatch_occurred":true}',
            'audit_event {"event":"admission_rejected","correlation_id":"c2",'
            '"reason":"invented_reason","source":"local"}',
            'audit_event {"event":"inference_response","status":200,'
            '"dispatch_occurred":true}',
            'audit_event {"event":"route_rejected","correlation_id":"c3",'
            '"dispatch_occurred":true}',
            'audit_event {"event":"provider_skipped","correlation_id":"c4",'
            '"dispatch_occurred":true}',
            'audit eeee5555 dispatch ffff6666 model deepseek-flash status 200',
            'audit eeee5555 dispatch ffff6666 model gpt-6-luna status 500',
            'audit abcd1234 dispatch abcd1234 model gpt-6-luna status 200',
            'audit_event {not-json',
        ]
        report = analyze_audit(lines, 'mint')
        violations = '\n'.join(report['violations'])
        self.assertEqual(report['parse_errors'], 1)
        self.assertIn('admission_rejected missing dispatch_occurred=false', violations)
        self.assertIn('admission_rejected source=provider', violations)
        self.assertIn('admission_rejected unknown reason=invented_reason', violations)
        self.assertIn('inference_response missing correlation_id', violations)
        self.assertIn('route_rejected claims dispatch', violations)
        self.assertIn('provider_skipped claims dispatch', violations)
        self.assertIn('both local admission_rejected and dispatch_occurred=true', violations)
        self.assertIn('duplicate dispatch receipt id', violations)
        self.assertIn('duplicate release receipt id', violations)
        self.assertIn('reuse the same id', violations)

    def test_cli_audit_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'audit.jsonl'
            path.write_text(
                'audit_event {"event":"desktop_ingress","correlation_id":"c1"}\n'
                'audit_event {"event":"inference_response","correlation_id":"c1",'
                '"status":200,"dispatch_occurred":true}\n'
                'audit aaaa1111 dispatch bbbb2222 model deepseek-flash status 200\n'
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(['audit', 'mint', '--input', str(path)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())['violations'], [])

            path.write_text(
                'audit_event {"event":"admission_rejected","correlation_id":"c1",'
                '"reason":"local_admission_queue_full","source":"local",'
                '"dispatch_occurred":true}\n'
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(['audit', 'mint', '--input', str(path)])
            self.assertEqual(code, 1)
            self.assertTrue(json.loads(output.getvalue())['violations'])


if __name__ == '__main__':
    unittest.main()
