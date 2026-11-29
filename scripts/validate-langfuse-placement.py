#!/usr/bin/env python3
"""Render the pinned Langfuse chart and protect stateful dependency placement."""
import argparse
from pathlib import Path
import subprocess
import tempfile

import yaml


def validate(docs):
    objects = {(d['kind'], d['metadata']['name']): d for d in docs}
    expected = {'langfuse-web': ('768Mi', '1536Mi'),
                'langfuse-worker': ('640Mi', '1Gi')}
    for name, (request, limit) in expected.items():
        deployment = objects[('Deployment', name)]
        pod = deployment['spec']['template']['spec']
        assert pod['nodeSelector'] == {'kubernetes.io/hostname': 'jaguar'}, name
        assert pod['tolerations'] == [{'key': 'robson.io/dedicated', 'operator': 'Equal',
                                      'value': 'analytics', 'effect': 'NoSchedule'}], name
        assert deployment['spec']['replicas'] == 1, name
        assert not any('persistentVolumeClaim' in v for v in pod.get('volumes', [])), name
        container, = pod['containers']
        repository = 'langfuse/langfuse' if name == 'langfuse-web' else 'langfuse/langfuse-worker'
        assert container['image'] == repository + ':3.174.1', name
        assert container['resources'] == {
            'requests': {'cpu': '200m', 'memory': request},
            'limits': {'cpu': '1', 'memory': limit}}, name
    claims = {'langfuse-clickhouse-shard0': '50Gi',
              'langfuse-zookeeper': '8Gi', 'langfuse-redis-primary': '8Gi'}
    for name, size in claims.items():
        stateful = objects[('StatefulSet', name)]
        pod = stateful['spec']['template']['spec']
        assert not pod.get('nodeSelector'), f'{name}: stateful dependency was relocated'
        assert not any(t.get('key') == 'robson.io/dedicated' for t in pod.get('tolerations', [])), name
        assert stateful['spec']['volumeClaimTemplates'][0]['spec']['resources']['requests']['storage'] == size, name
    assert not any(d['kind'] == 'StatefulSet' and 'postgresql' in d['metadata']['name'] for d in docs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--helm', default='helm')
    parser.add_argument('--chart', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    app = yaml.safe_load((root/'gitops/app-of-apps/langfuse.yml').read_text())
    source = app['spec']['source']
    assert source['targetRevision'] == '1.5.31', 'Requalify chart upgrades separately'
    assert 'automated' not in app['spec']['syncPolicy'], 'Langfuse must remain manual-sync'
    values = yaml.safe_load(source['helm']['values'])
    assert not values['langfuse'].get('nodeSelector'), 'Do not relocate the whole stack'
    assert not values['langfuse'].get('tolerations'), 'Do not grant a stack-wide taint bypass'
    with tempfile.TemporaryDirectory(prefix='rbx-langfuse-contract-') as temp:
        directory = Path(temp)
        (directory/'values.yml').write_text(source['helm']['values'])
        if args.chart:
            chart = args.chart.resolve()
        else:
            subprocess.run([args.helm, 'pull', source['chart'], '--repo', source['repoURL'],
                            '--version', source['targetRevision'], '--destination', temp],
                           check=True, timeout=90)
            chart = directory/'langfuse-1.5.31.tgz'
        result = subprocess.run([args.helm, 'template', 'langfuse', str(chart),
                                 '--namespace', 'langfuse', '--kube-version', '1.36.2',
                                 '-f', str(directory/'values.yml')],
                                check=True, capture_output=True, text=True, timeout=60)
        docs = [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]
        validate(docs)
    print('Langfuse: pinned images, two stateless placements and existing PVC contracts passed')


if __name__ == '__main__':
    main()
