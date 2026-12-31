#!/usr/bin/env python3
"""Read-only preflight and post-rollout audit checks for the desktop bridges.

This helper never mutates the cluster. ``preflight`` uses only ``kubectl get``
to compare live Mint/Cauê objects against the rendered P0 bridge and the
required policy/storage constraints. ``audit`` reads bridge logs (files or
stdin) and verifies that local admission rejections never dispatched inference
and that provider dispatch/release receipts are unique and paired.
"""
import argparse
import collections
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from render import render

PROFILES = {
    'mint': {
        'deployment': 'mint-deepseek',
        'container': 'bridge',
        'namespace': 'llm-gateway',
        'pvc': 'mint-deepseek-route-affinity',
        'policy_prefix': 'mint-desktop-policy',
    },
    'caue': {
        'deployment': 'thalamus-caue',
        'container': 'gateway',
        'namespace': 'llm-gateway',
        'pvc': 'thalamus-caue-route-affinity',
        'policy_prefix': 'caue-desktop-policy',
    },
}
REQUIRED_MODELS = ('deepseek-flash', 'gpt-6-luna', 'mistral-5-nano')
P0_FEATURES = (
    'admission_deadline',
    'session_reservation_conflict',
    'GracefulDrain',
    'callback_register',
    'local_admission_queue_full',
    'legacy',
)
P1_P2_FEATURES = (
    'RequestLedger',
    'ResponseVault',
    'SharedCoordination',
    'estimate_exposure',
    'coordination_lease_lost',
    'idempotency_outcome_unknown',
)
CORRELATED_EVENTS = frozenset((
    'desktop_ingress', 'admission_queued', 'admission_admitted',
    'admission_rejected', 'inference_response', 'provider_skipped',
    'delivery_interrupted', 'route_rejected',
))
LOCAL_REJECTION_REASONS = frozenset((
    'local_service_draining',
    'local_admission_queue_full',
    'local_admission_tenant_limit',
    'local_admission_user_limit',
    'local_admission_deadline_exceeded',
    'session_reservation_conflict',
    'client_cancelled',
))


def sha256_text(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _check(checks, name, ok, detail, *, severity='error'):
    checks.append({
        'name': name,
        'ok': bool(ok),
        'severity': 'info' if ok else severity,
        'detail': detail,
    })


def _models_from_policy(configmap):
    data = configmap.get('data') or {}
    raw = data.get('policy.json')
    if not isinstance(raw, str):
        return set(), 'policy.json missing'
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        return set(), f'policy.json invalid: {exc}'
    models = set()
    for policy in doc.get('policies', []):
        for backend in policy.get('permitted_backends', []):
            if backend.get('backend_type') == 'Model' and isinstance(backend.get('id'), str):
                models.add(backend['id'])
    return models, None


def assess_snapshot(profile, snapshot, rendered, *, expect_rendered=False):
    """Assess read-only Kubernetes snapshots against one rendered profile."""
    spec = PROFILES[profile]
    checks = []
    deployment = snapshot.get('deployment') or {}
    code_cm = snapshot.get('code_configmap') or {}
    pvc = snapshot.get('pvc') or {}
    pv = snapshot.get('pv') or {}
    policy_cms = snapshot.get('policy_configmaps') or []
    template = ((deployment.get('spec') or {}).get('template') or {}).get('spec') or {}
    containers = template.get('containers') or []
    container = next((c for c in containers if c.get('name') == spec['container']), None)
    volumes = {v.get('name'): v for v in template.get('volumes') or []}
    _check(checks, 'deployment_present', bool(deployment.get('metadata', {}).get('name')),
           f"{spec['deployment']} in {spec['namespace']}")
    _check(checks, 'bridge_container_present', container is not None,
           f"container {spec['container']} present")
    live_code = None
    code_name = None
    if container is not None:
        mounts = {m.get('name'): m for m in container.get('volumeMounts') or []}
        mount = mounts.get('route-affinity') or {}
        _check(checks, 'affinity_mount', mount.get('mountPath') == '/var/lib/thalamus-affinity',
               f"route-affinity mounted at {mount.get('mountPath')}")
        affinity_volume = volumes.get('route-affinity') or {}
        claim = (affinity_volume.get('persistentVolumeClaim') or {}).get('claimName')
        _check(checks, 'affinity_pvc_claim', claim == spec['pvc'],
               f"deployment claims {claim}; expected {spec['pvc']}")
        env = {e.get('name'): e.get('value') for e in container.get('env') or []}
        db_path = env.get('THALAMUS_AFFINITY_DB')
        _check(checks, 'affinity_db_env',
               isinstance(db_path, str) and db_path.startswith('/var/lib/thalamus-affinity/'),
               f"THALAMUS_AFFINITY_DB={db_path}")
        code_mount = mounts.get('code') or {}
        _check(checks, 'code_mount_readonly',
               code_mount.get('mountPath') is not None and bool(code_mount.get('readOnly')),
               f"code mounted at {code_mount.get('mountPath')} readOnly={code_mount.get('readOnly')}")
        code_volume = volumes.get('code') or {}
        code_name = (code_volume.get('configMap') or {}).get('name')
        _check(checks, 'code_configmap_binding',
               isinstance(code_name, str) and bool(code_name),
               f"code volume references ConfigMap {code_name}")
        readiness = container.get('readinessProbe')
        if profile == 'mint':
            command = (((readiness or {}).get('exec') or {}).get('command') or [])
            probe_text = ' '.join(str(part) for part in command)
            _check(checks, 'readiness_probe',
                   bool(readiness) and '/readyz' in probe_text,
                   'exec readiness probe checks /readyz')
        else:
            _check(checks, 'readiness_probe', bool(readiness),
                   'Cauê Combined Tailscale/gateway pod has no readiness probe; '
                   'rollout is Recreate and must be verified manually',
                   severity='warning')
        strategy = (deployment.get('spec') or {}).get('strategy') or {}
        replicas = (deployment.get('spec') or {}).get('replicas', 1)
        if profile == 'mint':
            rolling = strategy.get('rollingUpdate') or {}
            _check(checks, 'rollout_strategy',
                   strategy.get('type') == 'RollingUpdate'
                   and rolling.get('maxUnavailable') == 0,
                   f"Mint replicas={replicas} strategy={strategy.get('type')} "
                   f"maxUnavailable={rolling.get('maxUnavailable')}",
                   severity='warning')
        else:
            _check(checks, 'rollout_strategy', strategy.get('type') == 'Recreate',
                   f"Cauê replicas={replicas} strategy={strategy.get('type')}",
                   severity='warning')
        grace = template.get('terminationGracePeriodSeconds')
        _check(checks, 'termination_grace',
               isinstance(grace, int) and grace >= 600,
               f"terminationGracePeriodSeconds={grace}",
               severity='warning' if profile == 'mint' else 'info')

    data = (code_cm.get('data') or {})
    live_code = data.get('gateway.py') if isinstance(data, dict) else None
    _check(checks, 'live_gateway_present', isinstance(live_code, str) and bool(live_code),
           f"ConfigMap {code_cm.get('metadata', {}).get('name')} gateway.py "
           f"{len(live_code) if isinstance(live_code, str) else 'missing'} bytes")
    features = {}
    p1p2_features = {}
    if isinstance(live_code, str):
        features = {token: token in live_code for token in P0_FEATURES}
        _check(checks, 'live_gateway_p0', all(features.values()),
               'missing: ' + ','.join(k for k, v in features.items() if not v)
               if not all(features.values()) else 'all P0 admission/correlation features present',
               severity='info')
        p1p2_features = {token: token in live_code for token in P1_P2_FEATURES}
        _check(checks, 'live_gateway_p1p2', all(p1p2_features.values()),
               'missing: ' + ','.join(k for k, v in p1p2_features.items() if not v)
               if not all(p1p2_features.values())
               else 'all P1/P2 durable identity, replay and coordination features present',
               severity='warning')
        matches = live_code == rendered
        _check(checks, 'live_matches_rendered', matches,
               f"live={sha256_text(live_code)[:16]} rendered={sha256_text(rendered)[:16]}",
               severity='info' if (expect_rendered and all(features.values())) else 'warning')
    if expect_rendered and (not isinstance(live_code, str) or live_code != rendered):
        _check(checks, 'expected_rendered_gateway', False,
               'live ConfigMap does not match the rendered P0 bridge', severity='error')

    _check(checks, 'pvc_present', bool(pvc.get('metadata', {}).get('name')),
           f"PVC {spec['pvc']}")
    pvc_status = (pvc.get('status') or {}).get('phase')
    _check(checks, 'pvc_bound', pvc_status == 'Bound', f"PVC phase={pvc_status}")
    storage_class = (pvc.get('spec') or {}).get('storageClassName')
    _check(checks, 'pvc_local_path', storage_class == 'local-path',
           f"PVC storageClassName={storage_class}; single-node local storage does not provide HA",
           severity='warning')
    node_terms = (((pv.get('spec') or {}).get('nodeAffinity') or {})
                  .get('required', {}).get('nodeSelectorTerms') or [])
    nodes = set()
    for term in node_terms:
        for expr in term.get('matchExpressions') or []:
            if expr.get('key') == 'kubernetes.io/hostname':
                nodes.update(expr.get('values') or [])
    _check(checks, 'pvc_node_scope', len(nodes) > 1,
           f"PV node affinity={sorted(nodes) or 'none'}; single-node storage "
           "survives pod restarts but not node/disk loss",
           severity='warning')

    policy_models = set()
    policy_names = []
    for cm in policy_cms:
        policy_names.append((cm.get('metadata') or {}).get('name'))
        models, error = _models_from_policy(cm)
        if error:
            _check(checks, 'policy_parse', False, error)
        policy_models.update(models)
    _check(checks, 'policy_configmap', bool(policy_cms),
           f"policy ConfigMaps={policy_names}")
    missing_models = [m for m in REQUIRED_MODELS if m not in policy_models]
    _check(checks, 'policy_models', not missing_models,
           f"authorized models={sorted(policy_models)} missing={missing_models}")

    errors = [c for c in checks if not c['ok'] and c['severity'] == 'error']
    warnings = [c for c in checks if not c['ok'] and c['severity'] == 'warning']
    rolled_out = (isinstance(live_code, str) and live_code == rendered
                  and all(features.values()) and all(p1p2_features.values()))
    if errors:
        status = 'blocked'
    elif rolled_out:
        status = 'rolled-out'
    else:
        status = 'pending-rollout'
    backup = {
        'code_configmap': code_name,
        'deployment': spec['deployment'],
        'policy_configmaps': policy_names,
        'commands': [
            f"kubectl -n {spec['namespace']} get deployment {spec['deployment']} -o yaml "
            f"> /tmp/thalamus-{profile}-deployment.pre-rollout.yml",
            f"kubectl -n {spec['namespace']} get configmap {code_name or '<code-cm>'} -o yaml "
            f"> /tmp/thalamus-{profile}-code.pre-rollout.yml",
        ] + [
            f"kubectl -n thalamus get configmap {name} -o yaml "
            f"> /tmp/thalamus-{profile}-policy-pre-rollout.yml"
            for name in policy_names
        ] + [
            f"kubectl -n {spec['namespace']} exec deploy/{spec['deployment']} -- python3 -c "
            "'import sqlite3; s=sqlite3.connect(\"/var/lib/thalamus-affinity/routes.sqlite\"); "
            "d=sqlite3.connect(\"/var/lib/thalamus-affinity/routes.pre-rollout.sqlite\"); s.backup(d); d.close(); s.close()'",
        ],
    }
    return {
        'profile': profile,
        'status': status,
        'checks': checks,
        'errors': len(errors),
        'warnings': len(warnings),
        'live_gateway': {
            'sha256': sha256_text(live_code) if isinstance(live_code, str) else None,
            'bytes': len(live_code) if isinstance(live_code, str) else None,
            'features': features,
            'p1p2_features': p1p2_features,
        },
        'rendered_gateway': {
            'sha256': sha256_text(rendered),
            'bytes': len(rendered),
        },
        'policy_models': sorted(policy_models),
        'pvc_nodes': sorted(nodes),
        'backup': backup,
    }


def load_snapshot(profile, kubectl='kubectl', namespace='llm-gateway',
                  policy_namespace='thalamus'):
    spec = PROFILES[profile]

    def get_json(*args):
        result = subprocess.run(
            [kubectl, *args, '-o', 'json'],
            check=True, capture_output=True, text=True,
        )
        return json.loads(result.stdout)

    deployment = get_json('-n', namespace, 'get', 'deployment', spec['deployment'])
    template = deployment['spec']['template']['spec']
    volumes = {v['name']: v for v in template.get('volumes', [])}
    code_name = volumes['code']['configMap']['name']
    code_configmap = get_json('-n', namespace, 'get', 'configmap', code_name)
    pvc = get_json('-n', namespace, 'get', 'pvc', spec['pvc'])
    volume_name = (pvc.get('spec') or {}).get('volumeName')
    pv = get_json('get', 'pv', volume_name) if volume_name else {}
    cms = get_json('-n', policy_namespace, 'get', 'configmap').get('items', [])
    policy_cms = [cm for cm in cms
                  if (cm.get('metadata', {}).get('name') or '').startswith(spec['policy_prefix'])]
    return {
        'deployment': deployment,
        'code_configmap': code_configmap,
        'pvc': pvc,
        'pv': pv,
        'policy_configmaps': policy_cms,
    }


def analyze_audit(lines, profile='mint'):
    """Parse bridge logs and verify P0 correlation and no-dispatch invariants."""
    events = []
    receipts = []
    parse_errors = 0
    receipt_pattern = re.compile(
        r'\baudit\s+([0-9a-fA-F-]+)\s+dispatch\s+([0-9a-fA-F-]+)\b'
    )
    for line in lines:
        line = line.rstrip('\n')
        marker = line.find('audit_event ')
        if marker >= 0:
            raw = line[marker + len('audit_event '):].strip()
            try:
                event = json.loads(raw)
            except ValueError:
                parse_errors += 1
                continue
            if isinstance(event, dict):
                events.append(event)
            else:
                parse_errors += 1
            continue
        match = receipt_pattern.search(line)
        if match:
            status_match = re.search(r'\bstatus\s+(\d+)\b', line)
            model_match = re.search(r'\bmodel\s+(\S+)', line)
            client_match = re.search(r'\bclient\s+(\S+)', line)
            receipts.append({
                'release': match.group(1),
                'dispatch': match.group(2),
                'status': int(status_match.group(1)) if status_match else None,
                'model': model_match.group(1) if model_match else None,
                'client': client_match.group(1) if client_match else None,
            })

    violations = []
    counts = collections.Counter(e.get('event') for e in events)
    for event in events:
        name = event.get('event')
        if name in CORRELATED_EVENTS and not event.get('correlation_id'):
            violations.append(f'{name} missing correlation_id')
        if name == 'admission_rejected':
            if event.get('dispatch_occurred') is not False:
                violations.append(
                    'admission_rejected missing dispatch_occurred=false: '
                    f"{event.get('reason')} correlation={event.get('correlation_id')}")
            if event.get('source') != 'local':
                violations.append(
                    f"admission_rejected source={event.get('source')} "
                    f"correlation={event.get('correlation_id')}")
            if event.get('reason') not in LOCAL_REJECTION_REASONS:
                violations.append(
                    f"admission_rejected unknown reason={event.get('reason')} "
                    f"correlation={event.get('correlation_id')}")
        if name in ('provider_skipped', 'route_rejected') and event.get('dispatch_occurred') is not False:
            violations.append(
                f"{name} claims dispatch correlation={event.get('correlation_id')}")

    rejected_corr = {e.get('correlation_id') for e in events
                     if e.get('event') == 'admission_rejected' and e.get('correlation_id')}
    dispatched_corr = {e.get('correlation_id') for e in events
                       if e.get('dispatch_occurred') is True and e.get('correlation_id')}
    overlap = sorted(rejected_corr & dispatched_corr)
    if overlap:
        violations.append(
            'correlation has both local admission_rejected and dispatch_occurred=true: '
            + ','.join(overlap[:10]))

    dispatch_ids = [r['dispatch'] for r in receipts]
    release_ids = [r['release'] for r in receipts]
    duplicate_dispatch = sorted(k for k, n in collections.Counter(dispatch_ids).items() if n > 1)
    duplicate_release = sorted(k for k, n in collections.Counter(release_ids).items() if n > 1)
    if duplicate_dispatch:
        violations.append('duplicate dispatch receipt id: ' + ','.join(duplicate_dispatch[:10]))
    if duplicate_release:
        violations.append('duplicate release receipt id: ' + ','.join(duplicate_release[:10]))
    if any(r['dispatch'] == r['release'] for r in receipts):
        violations.append('dispatch and release receipt reuse the same id')

    wait_values = [e.get('queue_wait_ms') for e in events
                   if e.get('event') == 'admission_admitted'
                   and isinstance(e.get('queue_wait_ms'), (int, float))]
    ingress_corr = {e.get('correlation_id') for e in events
                    if e.get('event') == 'desktop_ingress' and e.get('correlation_id')}
    response_corr = {e.get('correlation_id') for e in events
                     if e.get('event') == 'inference_response'
                     and e.get('correlation_id') is not None}
    reason_counts = collections.Counter(
        e.get('reason') for e in events if e.get('event') == 'admission_rejected'
    )
    status_counts = collections.Counter(
        str(e.get('status')) for e in events if e.get('event') == 'inference_response'
    )
    terminal_corr = {
        e.get('correlation_id') for e in events
        if e.get('event') in ('delivery_interrupted', 'route_rejected')
        and e.get('correlation_id')
    }
    rejected_corr = {
        e.get('correlation_id') for e in events
        if e.get('event') == 'admission_rejected' and e.get('correlation_id')
    }
    return {
        'profile': profile,
        'events': dict(sorted(counts.items())),
        'ingress': len(ingress_corr),
        'responses': len(response_corr),
        'unmatched_ingress': sorted(
            ingress_corr - response_corr - terminal_corr - rejected_corr),
        'admission_rejected_reasons': dict(sorted(reason_counts.items())),
        'response_statuses': dict(sorted(status_counts.items())),
        'max_queue_wait_ms': max(wait_values) if wait_values else None,
        'provider_attempts': len(receipts),
        'unique_dispatch_receipts': len(set(dispatch_ids)),
        'unique_release_receipts': len(set(release_ids)),
        'provider_statuses': dict(sorted(collections.Counter(
            str(r['status']) for r in receipts).items())),
        'provider_models': dict(sorted(collections.Counter(
            r['model'] or 'unknown' for r in receipts).items())),
        'parse_errors': parse_errors,
        'violations': violations,
    }


def _print_report(report):
    print(json.dumps(report, indent=2, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    preflight = sub.add_parser('preflight', help='read-only cluster preflight')
    preflight.add_argument('profile', choices=tuple(PROFILES))
    preflight.add_argument('--kubectl', default='kubectl')
    preflight.add_argument('--namespace', default='llm-gateway')
    preflight.add_argument('--policy-namespace', default='thalamus')
    preflight.add_argument('--expect-rendered', action='store_true',
                           help='fail unless live ConfigMap matches current render')

    audit = sub.add_parser('audit', help='validate bridge audit log stream')
    audit.add_argument('profile', choices=tuple(PROFILES))
    audit.add_argument('--input', default='-', help='log file or - for stdin')

    args = parser.parse_args(argv)
    if args.command == 'preflight':
        try:
            snapshot = load_snapshot(
                args.profile, kubectl=args.kubectl, namespace=args.namespace,
                policy_namespace=args.policy_namespace,
            )
        except (subprocess.CalledProcessError, KeyError, OSError) as exc:
            detail = getattr(exc, 'stderr', '') or str(exc)
            print(json.dumps({'profile': args.profile, 'status': 'error',
                              'detail': detail.strip()}, indent=2, sort_keys=True))
            return 2
        report = assess_snapshot(
            args.profile, snapshot, render(args.profile),
            expect_rendered=args.expect_rendered,
        )
        _print_report(report)
        if report['status'] == 'blocked':
            return 1
        if args.expect_rendered and report['status'] != 'rolled-out':
            return 1
        return 0

    if args.input == '-':
        lines = sys.stdin.readlines()
    else:
        lines = Path(args.input).read_text().splitlines()
    report = analyze_audit(lines, args.profile)
    _print_report(report)
    return 1 if report['violations'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
