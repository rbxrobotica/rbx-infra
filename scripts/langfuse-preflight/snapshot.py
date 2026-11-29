#!/usr/bin/env python3
"""Read a complete namespace-bound contract; never fetches Secret values."""
import argparse
import concurrent.futures
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.parse


def workload(deployment, pods, configmaps):
    pod = deployment['spec']['template']['spec']
    labels = deployment['spec']['template']['metadata']['labels']
    selected = [p for p in pods if all(p['metadata'].get('labels', {}).get(k) == v
                                      for k, v in deployment['spec']['selector']['matchLabels'].items())
                and any(o.get('kind') == 'ReplicaSet' for o in p['metadata'].get('ownerReferences', []))]
    if not selected:
        raise ValueError('current_workload_pod_missing')
    labels = selected[0]['metadata']['labels']
    container = next(c for c in pod['containers'] if c['name'] == deployment['metadata']['name'])
    env = {}
    for source in container.get('envFrom', []):
        if 'configMapRef' in source:
            cm = configmaps[source['configMapRef']['name']]
            env.update({source.get('prefix', '')+key: {'value': value} for key, value in cm.get('data', {}).items()})
    for entry in container.get('env', []):
        if 'configMapKeyRef' in entry.get('valueFrom', {}):
            ref = entry['valueFrom']['configMapKeyRef']
            env[entry['name']] = {'value': configmaps[ref['name']]['data'][ref['key']]}
        else:
            env[entry['name']] = entry

    def literal(key):
        return env.get(key, {}).get('value')

    def route(key, scheme, default_port):
        value = literal(key)
        if not value:
            if key == 'DATABASE_URL' and key not in env:
                return {'scheme': 'postgresql', 'host': literal('DATABASE_HOST'),
                        'port': int(literal('DATABASE_PORT') or '5432'),
                        'database': literal('DATABASE_NAME'), 'user': literal('DATABASE_USERNAME'),
                        'sslmode': literal('DATABASE_SSL_MODE')}
            return None
        # Resolve only non-secret connection identifiers. Never persist a DSN.
        value = re.sub(r'\$\(([^)]+)\)', lambda m: literal(m[1]) or 'REDACTED'
                       if m[1] in ('DATABASE_USERNAME', 'DATABASE_HOST', 'DATABASE_NAME') else 'REDACTED', value)
        url = urllib.parse.urlsplit(value)
        result = {'scheme': url.scheme, 'host': url.hostname, 'port': url.port or default_port}
        if scheme == 'postgresql':
            result.update(database=url.path.lstrip('/'), user=url.username,
                          sslmode=urllib.parse.parse_qs(url.query).get('sslmode', [None])[0])
        return result

    return {'name': deployment['metadata']['name'], 'namespace': deployment['metadata']['namespace'],
            'uid': deployment['metadata']['uid'], 'labels': labels,
            'selector': deployment['spec']['selector'],
            'serviceAccountName': pod.get('serviceAccountName', 'default'),
            'dependency_refs': [e['valueFrom']['secretKeyRef'] for e in env.values()
                                if 'secretKeyRef' in e.get('valueFrom', {})],
            'routes': {'postgresql': route('DATABASE_URL', 'postgresql', 5432),
                       'redis': route('REDIS_CONNECTION_STRING', 'redis', 6379),
                       'clickhouse': route('CLICKHOUSE_URL', 'http', 8123),
                       'clickhouse_user': literal('CLICKHOUSE_USER'),
                       'redis_tls': literal('REDIS_TLS_ENABLED'),
                       's3_endpoint': literal('LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT'),
                       's3_bucket': literal('LANGFUSE_S3_EVENT_UPLOAD_BUCKET'),
                       's3_region': literal('LANGFUSE_S3_EVENT_UPLOAD_REGION'),
                       's3_path_style': literal('LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE')}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kubeconfig', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    base = ['kubectl', '--kubeconfig', args.kubeconfig, '--request-timeout=12s']

    def read(kind):
        core = '/api/v1/namespaces/langfuse'
        path = {'namespace': core, 'networkpolicies': '/apis/networking.k8s.io/v1/namespaces/langfuse/networkpolicies',
                'deployments': '/apis/apps/v1/namespaces/langfuse/deployments'}.get(kind, core+'/'+kind)
        p = subprocess.run(base+['get', '--raw', path], capture_output=True, text=True, check=True, timeout=17)
        return kind, json.loads(p.stdout)

    kinds = ('namespace', 'services', 'networkpolicies', 'serviceaccounts', 'deployments', 'pods', 'configmaps')
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        raw = dict(pool.map(read, kinds))
    result = {'observed_at_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
              'namespace': {k: raw['namespace']['metadata'][k] for k in ('name', 'uid')},
              'inventories': {k: {'resourceVersion': raw[k]['metadata']['resourceVersion'],
                                  'complete': not raw[k]['metadata'].get('continue')}
                              for k in kinds if k != 'namespace'},
              'services': [{'name': x['metadata']['name'], 'namespace': x['metadata']['namespace'],
                            'selector': x['spec'].get('selector', {}),
                            'publishNotReadyAddresses': x['spec'].get('publishNotReadyAddresses', False)}
                           for x in raw['services']['items']],
              'networkpolicies': [{'name': x['metadata']['name'], 'namespace': x['metadata']['namespace'], 'spec': x['spec']}
                                  for x in raw['networkpolicies']['items']],
              'serviceaccounts': [{'name': x['metadata']['name'], 'namespace': x['metadata']['namespace']}
                                  for x in raw['serviceaccounts']['items']],
              'workloads': {}}
    for profile in ('web', 'worker'):
        deployment = next(x for x in raw['deployments']['items'] if x['metadata']['name'] == 'langfuse-'+profile)
        result['workloads'][profile] = workload(deployment, raw['pods']['items'],
                                              {x['metadata']['name']: x for x in raw['configmaps']['items']})
    with os.fdopen(os.open(args.output, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w') as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps({'namespace': result['namespace']['name'], 'uid': result['namespace']['uid'],
                      'output': str(args.output), 'secret_values_fetched': False}))


if __name__ == '__main__':
    main()
