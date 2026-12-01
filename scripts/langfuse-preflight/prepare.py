#!/usr/bin/env python3
"""Prepare concrete diagnostic resources locally. Never calls Kubernetes."""
import argparse
import hashlib
import datetime as dt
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


def selector_matches(selector, labels):
    if not all(labels.get(k) == v for k, v in selector.get('matchLabels', {}).items()):
        return False
    for expression in selector.get('matchExpressions', []):
        key, operator, values = expression['key'], expression['operator'], expression.get('values', [])
        checks = {'In': key in labels and labels[key] in values,
                  'NotIn': key not in labels or labels[key] not in values,
                  'Exists': key in labels, 'DoesNotExist': key not in labels}
        if operator not in checks:
            raise ValueError('unsupported_label_selector')
        if not checks[operator]:
            return False
    return True


def policy_selectors(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == 'podSelector':
                yield child
            else:
                yield from policy_selectors(child)
    elif isinstance(value, list):
        for child in value:
            yield from policy_selectors(child)


def validate_contract(contract, expected_namespace_uid, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    if contract['namespace'] != {'name': 'langfuse', 'uid': expected_namespace_uid} or not expected_namespace_uid:
        raise ValueError('namespace_identity_mismatch')
    age = (now-dt.datetime.fromisoformat(contract['observed_at_utc'])).total_seconds()
    if not 0 <= age <= 900:
        raise ValueError('namespace_inventory_stale')
    for name in ('services', 'networkpolicies', 'serviceaccounts', 'deployments', 'replicasets', 'pods', 'configmaps'):
        meta = contract['inventories'][name]
        if meta.get('complete') is not True or not meta.get('resourceVersion'):
            raise ValueError('namespace_inventory_incomplete')
    if not all(isinstance(contract.get(k), list) for k in ('serviceaccounts', 'services', 'networkpolicies')):
        raise ValueError('live_contract_incomplete')
    if not any(x['name'] == 'langfuse' for x in contract['serviceaccounts']):
        raise ValueError('expected_service_account_missing')
    matched = {}
    expected_refs = {('langfuse-postgresql-auth', 'password'), ('langfuse-clickhouse-auth', 'password'),
                     ('langfuse-redis-auth', 'password'), ('langfuse-s3-auth', 'accessKeyId'),
                     ('langfuse-s3-auth', 'secretAccessKey')}
    if not any(s['name'] == 'langfuse-web' for s in contract['services']):
        raise ValueError('expected_web_service_missing')
    if any(x.get('namespace') != 'langfuse' for k in ('services', 'networkpolicies', 'serviceaccounts') for x in contract[k]):
        raise ValueError('mixed_namespace_inventory')
    for job in resources()[1:]:
        labels = job['spec']['template']['metadata']['labels']
        profile = labels['app']
        current = contract['workloads'][profile]
        if any(current['labels'].get(k) != v for k, v in labels.items() if k != 'rbx.systems/purpose'):
            raise ValueError('workload_labels_changed')
        if (current['namespace'] != 'langfuse' or current['name'] != 'langfuse-'+profile
                or current['serviceAccountName'] != 'langfuse' or not current['uid']
                or not selector_matches(current['selector'], labels)):
            raise ValueError('workload_identity_changed')
        if (not current.get('owner_chains') or len(current.get('config_identity_sha256', '')) != 64
                or any(c.get('deployment_uid') != current['uid'] or not c.get('replicaset_uid')
                       or not c.get('pod_uid') for c in current['owner_chains'])):
            raise ValueError('live_controller_chain_not_verified')
        if not expected_refs.issubset({(r['name'], r['key']) for r in current['dependency_refs']}):
            raise ValueError('dependency_identity_changed')
        routes = current['routes']
        pg = routes['postgresql']
        if (pg['host'] != '161.97.147.76' or pg['port'] != 5432 or pg['database'] != 'langfuse'
                or pg['user'] != 'langfuse' or pg['sslmode'] in ('verify-ca', 'verify-full')):
            raise ValueError('postgres_route_or_tls_policy_changed')
        if (routes['clickhouse'] != {'scheme': 'http', 'host': 'langfuse-clickhouse', 'port': 8123}
                or routes['clickhouse_user'] != 'default'
                or routes['redis'] != {'scheme': 'redis', 'host': 'langfuse-redis-primary', 'port': 6379}
                or routes['redis_tls'] != 'false'
                or routes['s3_endpoint'] != 'https://eu2.contabostorage.com'
                or routes['s3_bucket'] != 'rbx-langfuse' or routes['s3_region'] != 'eu2'
                or routes['s3_path_style'] != 'true'):
            raise ValueError('dependency_route_or_transport_changed')
        for policy in contract['networkpolicies']:
            for selector in policy_selectors(policy['spec']):
                if selector_matches(selector, current['labels']) != selector_matches(selector, labels):
                    raise ValueError('diagnostic_network_policy_identity_differs')
        services = [s for s in contract['services'] if s.get('selector')
                    and all(labels.get(k) == v for k, v in s['selector'].items())]
        if any(s.get('publishNotReadyAddresses', False) for s in services):
            raise ValueError('diagnostic_could_receive_service_traffic')
        matched[labels['app']] = [s['name'] for s in services]
        if profile == 'web' and 'langfuse-web' not in matched[profile]:
            raise ValueError('web_service_selector_changed')
    return {'matching_services': matched, 'service_account_verified': True,
            'network_policy_count': len(contract['networkpolicies']),
            'connectivity_and_authentication_not_yet_tested': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--live-contract', type=Path)
    mode.add_argument('--schema-only', action='store_true')
    parser.add_argument('--expected-namespace-uid')
    args = parser.parse_args()
    if args.live_contract:
        validate_contract(json.loads(args.live_contract.read_text()), args.expected_namespace_uid)
    args.output_dir.mkdir(parents=True, exist_ok=False)
    docs = resources()
    for doc in docs:
        doc['metadata'].setdefault('annotations', {})['rbx.systems/preparation-mode'] = 'schema-only' if args.schema_only else 'execution-candidate'
        if args.schema_only and doc['kind'] == 'Job':
            doc['spec']['suspend'] = True
        if not args.schema_only:
            doc['metadata']['annotations']['rbx.systems/expected-namespace-uid'] = args.expected_namespace_uid
    # Separate files enforce a reviewable sequential execution plan.
    for name, doc in zip(('client-config.yml', 'web-job.yml', 'worker-job.yml'), docs):
        target = args.output_dir/name
        with target.open('x') as handle:
            yaml.safe_dump(doc, handle, sort_keys=False, width=150)
    print('Prepared files only; image/fixture/live admission and explicit execution authorization remain required')


if __name__ == '__main__':
    main()
