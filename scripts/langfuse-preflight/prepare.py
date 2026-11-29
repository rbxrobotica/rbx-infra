#!/usr/bin/env python3
"""Prepare concrete diagnostic resources locally. Never calls Kubernetes."""
import argparse
import hashlib
import json
from pathlib import Path

import yaml

IMAGE = ('ghcr.io/rbxrobotica/comms-backup@sha256:'
         '3f5ddf6636672be688670d9fe9361697cd73a24775c264f02a30e51f96297248')
FIXTURE = '_rbx-infra-preflight/readonly-empty-v1'
GATE = 'rbx.systems/diagnostic-not-serving'


def resources():
    script = Path(__file__).with_name('client.py').read_text()
    digest = hashlib.sha256(script.encode()).hexdigest()
    config_name = 'rbx-langfuse-preflight-'+digest[:12]
    docs = [{'apiVersion': 'v1', 'kind': 'ConfigMap',
             'metadata': {'name': config_name, 'namespace': 'langfuse',
                          'labels': {'rbx.systems/purpose': 'dependency-preflight'}},
             'immutable': True, 'data': {'client.py': script}}]
    for profile in ('web', 'worker'):
        refs = [('POSTGRES_PASSWORD', 'langfuse-postgresql-auth', 'password'),
                ('CLICKHOUSE_PASSWORD', 'langfuse-clickhouse-auth', 'password'),
                ('REDIS_PASSWORD', 'langfuse-redis-auth', 'password'),
                ('S3_ACCESS_KEY_ID', 'langfuse-s3-auth', 'accessKeyId'),
                ('S3_SECRET_ACCESS_KEY', 'langfuse-s3-auth', 'secretAccessKey')]
        env = [{'name': key, 'valueFrom': {'secretKeyRef': {'name': name, 'key': field}}}
               for key, name, field in refs]
        env += [{'name': 'PREFLIGHT_PROFILE', 'value': profile},
                {'name': 'S3_FIXTURE_KEY', 'value': FIXTURE}]
        pod = {'serviceAccountName': 'langfuse', 'automountServiceAccountToken': False,
               'enableServiceLinks': False, 'restartPolicy': 'Never',
               'terminationGracePeriodSeconds': 10,
               'nodeSelector': {'kubernetes.io/hostname': 'jaguar'},
               'tolerations': [{'key': 'robson.io/dedicated', 'operator': 'Equal',
                                'value': 'analytics', 'effect': 'NoSchedule'}],
               'readinessGates': [{'conditionType': GATE}],
               'securityContext': {'runAsNonRoot': True, 'runAsUser': 10001,
                                   'runAsGroup': 10001,
                                   'seccompProfile': {'type': 'RuntimeDefault'}},
               'containers': [{'name': 'client', 'image': IMAGE,
                               'imagePullPolicy': 'IfNotPresent',
                               'command': ['/usr/bin/python3', '-I', '-B', '/preflight/client.py'],
                               'args': ['--client-only'],
                               'env': env,
                               'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'},
                                             'limits': {'cpu': '200m', 'memory': '128Mi'}},
                               'securityContext': {'readOnlyRootFilesystem': True,
                                                   'allowPrivilegeEscalation': False,
                                                   'capabilities': {'drop': ['ALL']}},
                               'volumeMounts': [{'name': 'script', 'mountPath': '/preflight', 'readOnly': True},
                                                {'name': 'scratch', 'mountPath': '/tmp'}]}],
               'volumes': [{'name': 'script', 'configMap': {'name': config_name, 'defaultMode': 292}},
                           {'name': 'scratch', 'emptyDir': {'sizeLimit': '16Mi'}}]}
        labels = {'app.kubernetes.io/name': 'langfuse', 'app.kubernetes.io/instance': 'langfuse',
                  'app.kubernetes.io/component': profile, 'app': profile,
                  'rbx.systems/purpose': 'dependency-preflight'}
        docs.append({'apiVersion': 'batch/v1', 'kind': 'Job',
                     'metadata': {'name': 'rbx-langfuse-preflight-'+profile+'-'+digest[:8],
                                  'namespace': 'langfuse',
                                  'labels': {'rbx.systems/purpose': 'dependency-preflight'},
                                  'annotations': {'rbx.systems/client-sha256': digest}},
                     'spec': {'activeDeadlineSeconds': 120, 'backoffLimit': 0,
                              'template': {'metadata': {'labels': labels}, 'spec': pod}}})
    return docs


def validate_contract(contract):
    if not all(isinstance(contract.get(k), list) for k in ('serviceaccounts', 'services', 'networkpolicies')):
        raise ValueError('live_contract_incomplete')
    if not any(x['name'] == 'langfuse' for x in contract['serviceaccounts']):
        raise ValueError('expected_service_account_missing')
    matched = {}
    for job in resources()[1:]:
        labels = job['spec']['template']['metadata']['labels']
        services = [s for s in contract['services'] if s.get('selector')
                    and all(labels.get(k) == v for k, v in s['selector'].items())]
        if any(s.get('publishNotReadyAddresses', False) for s in services):
            raise ValueError('diagnostic_could_receive_service_traffic')
        matched[labels['app']] = [s['name'] for s in services]
    return {'matching_services': matched, 'service_account_verified': True,
            'network_policy_count': len(contract['networkpolicies']),
            'connectivity_and_authentication_not_yet_tested': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--live-contract', type=Path)
    args = parser.parse_args()
    if args.live_contract:
        validate_contract(json.loads(args.live_contract.read_text()))
    args.output_dir.mkdir(parents=True, exist_ok=False)
    docs = resources()
    # Separate files enforce a reviewable sequential execution plan.
    for name, doc in zip(('client-config.yml', 'web-job.yml', 'worker-job.yml'), docs):
        target = args.output_dir/name
        with target.open('x') as handle:
            yaml.safe_dump(doc, handle, sort_keys=False, width=150)
    print('Prepared files only; image/fixture/live admission and explicit execution authorization remain required')


if __name__ == '__main__':
    main()
