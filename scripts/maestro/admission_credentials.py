#!/usr/bin/env python3
"""Create one admission Secret from existing pass custody, never rotate it.

Default mode is a metadata-only plan. Apply is a separate operator operation:
both consumers must be held, idle and observed at the preflight Git revision.
Database recovery and retirement/quiescence of old executors are additional
operator preflight gates, not waived by this helper. No dispatch key is read.
"""
import argparse
import base64
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ENTRY = 'rbx/maestro/flightdeck-key'
NAMESPACE = 'rbx-ia-br'
SECRET = 'maestro-flightdeck-key'


class CredentialError(Exception):
    """Only safe operation labels may cross the process boundary."""


def command(argv, payload=None, allow_failure=False):
    result = subprocess.run(argv, input=payload, capture_output=True, timeout=30)
    if len(result.stdout) > 1024 * 1024 or (result.returncode and not allow_failure):
        raise CredentialError('Controlled operation failed; upstream output withheld')
    return result


class Cluster:
    def __init__(self, kubeconfig):
        self.argv = ['kubectl', '--kubeconfig', str(kubeconfig), '--request-timeout=20s']

    def get(self, kind, name, namespace):
        raw = command(self.argv + ['get', kind, name, '-n', namespace,
                                   '--ignore-not-found', '-o', 'json']).stdout
        return json.loads(raw) if raw.strip() else None

    def create_source(self, value):
        document = {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque',
                    'metadata': {'name': SECRET, 'namespace': NAMESPACE},
                    'data': {'key': base64.b64encode(value).decode()}}
        # Create is exclusive. Never patch/replace an existing credential,
        # even if it appeared after the preflight read or a reply was lost.
        command(self.argv + ['create', '-f', '-', '-o', 'name'],
                json.dumps(document).encode(), allow_failure=True)

    def source_exists(self):
        # Plan requires presence only, never the Secret object's data payload.
        raw = command(self.argv + ['get', 'secret', SECRET, '-n', NAMESPACE,
                                   '--ignore-not-found', '-o', 'name']).stdout
        return bool(raw.strip())


def source_matches(source, expected):
    metadata = source.get('metadata', {})
    if metadata.get('name') != SECRET or metadata.get('namespace') != NAMESPACE:
        raise CredentialError('Source identity differs')
    if source.get('type') != 'Opaque' or set(source.get('data', {})) != {'key'}:
        raise CredentialError('Unexpected source shape; coordinate before changing custody')
    try:
        actual = base64.b64decode(source['data']['key'], validate=True)
    except (ValueError, TypeError):
        raise CredentialError('Invalid source encoding') from None
    if not hmac.compare_digest(actual, expected):
        raise CredentialError('Source differs from custody; coordinated rotation required')


def require_consumers(cluster, revision):
    if not re.fullmatch(r'[0-9a-f]{40}', revision or ''):
        raise CredentialError('Apply requires the reviewed full Git revision')
    for name, namespace, variable, dispatch in (
        ('rbx-maestro', 'rbx-maestro', 'AGENT_LOOP_FLIGHTDECK_KEY',
         'AGENT_LOOP_FLIGHTDECK_DISPATCH_KEY'),
        ('rbx-flightdeck', 'rbx-flightdeck', 'MAESTRO_ADMIT_KEY', 'MAESTRO_DISPATCH_KEY'),
    ):
        app = cluster.get('application', name, 'argocd') or {}
        if (app.get('spec', {}).get('syncPolicy', {}).get('automated') is not None
                or app.get('operation')):
            raise CredentialError('Both applications require an idle controlled hold')
        if app.get('status', {}).get('sync', {}).get('revision') != revision:
            raise CredentialError('Consumer source revision changed since preflight')
        deployment = cluster.get('deployment', name, namespace) or {}
        spec = deployment.get('spec', {})
        status = deployment.get('status', {})
        desired = spec.get('replicas', 1)
        generation = deployment.get('metadata', {}).get('generation')
        if (not isinstance(desired, int) or desired < 1 or generation is None
                or status.get('observedGeneration') != generation
                or any(status.get(field) != desired for field in
                       ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'))):
            raise CredentialError('Both reviewed consumer rollouts must be complete before custody creation')
        pod = spec.get('template', {}).get('spec', {})
        containers = [container for field in ('containers', 'initContainers', 'ephemeralContainers')
                      for container in pod.get(field, [])]
        if any(c.get('envFrom') for c in containers):
            raise CredentialError('Uninspectable environment imports are outside this operation')
        environments = [c.get('env', []) for c in containers]
        if any(e.get('name') == dispatch for env in environments for e in env):
            raise CredentialError('Dispatch configuration is outside this admission-only operation')
        if namespace == 'rbx-maestro' and any(e.get('name') == 'AGENT_LOOP_RUNNER_KEY'
                                             for env in environments for e in env):
            raise CredentialError('The retired global runner must be disabled before custody creation')
        references = [e.get('valueFrom', {}).get('secretKeyRef') for env in environments
                      for e in env if e.get('name') == variable]
        # The optional projection and disabled legacy runner must be deployed
        # FIRST. Creating the missing source while an old required-key Pod
        # waits on ESO could otherwise awaken that Pod and its retired runner.
        allowed = [{'name': SECRET, 'key': 'key', 'optional': True}]
        if len(references) != 1 or references[0] not in allowed:
            raise CredentialError('Consumer credential reference differs from the reviewed scope')


def materialize(cluster, expected_uid, apply, revision, credential_exists, read_credential):
    if str(uuid.UUID(expected_uid)) != expected_uid:
        raise CredentialError('Expected cluster identity must be canonical')
    identity = cluster.get('namespace', 'kube-system', 'default') or {}
    if identity.get('metadata', {}).get('uid') != expected_uid:
        raise CredentialError('Cluster identity differs')
    if not apply:
        return {'state': 'PLAN', 'namespace': NAMESPACE, 'secret': SECRET,
                'canonical_reference': ENTRY, 'canonical_entry_present': credential_exists,
                'source_present': cluster.source_exists(), 'creates_only_when_absent': True,
                'dispatch_provisioned': False, 'target_secrets_managed_by_gitops': True}
    require_consumers(cluster, revision)
    if not credential_exists:
        raise CredentialError('Canonical admission credential is missing; no value generated')
    source = cluster.get('secret', SECRET, NAMESPACE)
    value = read_credential()
    if not isinstance(value, bytes) or not re.fullmatch(rb'[A-Za-z0-9_-]{32,256}', value):
        raise CredentialError('Canonical admission credential has an invalid format')
    if source is not None:
        source_matches(source, value)
        return {'state': 'ALREADY_MATERIALIZED', 'namespace': NAMESPACE, 'secret': SECRET}
    cluster.create_source(value)
    after = cluster.get('secret', SECRET, NAMESPACE)
    if after is None:
        raise CredentialError('Source creation could not be verified')
    source_matches(after, value)
    return {'state': 'MATERIALIZED', 'namespace': NAMESPACE, 'secret': SECRET,
            'dispatch_provisioned': False, 'existing_values_overwritten': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kubeconfig', type=Path, required=True)
    parser.add_argument('--expected-cluster-uid', required=True)
    parser.add_argument('--expected-revision')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if (args.kubeconfig.is_symlink() or not args.kubeconfig.is_file()
            or args.kubeconfig.stat().st_mode & 0o077):
        raise CredentialError('Operational access file must be private')
    store = Path(os.environ.get('PASSWORD_STORE_DIR', str(Path.home() / '.password-store')))
    result = materialize(Cluster(args.kubeconfig), args.expected_cluster_uid, args.apply,
                         args.expected_revision, (store / (ENTRY + '.gpg')).is_file(),
                         lambda: command(['pass', 'show', ENTRY]).stdout.strip())
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (CredentialError, OSError, ValueError, KeyError, subprocess.SubprocessError):
        print('Scoped admission operation stopped; no upstream or credential output emitted',
              file=sys.stderr)
        sys.exit(1)
