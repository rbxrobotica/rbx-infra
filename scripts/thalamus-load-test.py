#!/usr/bin/env python3
"""Simulated progressive load test for the Thalamus desktop gateways.

Runs the real rendered Mint/Cauê gateway code in-process against a fake
provider, policy callback and classifier. No paid inference, credentials or
production traffic are used. The test measures admission/queue behaviour,
latency, idempotent retry replay and zero duplicate provider dispatch, and
reports the ledger/storage snapshot after the run.

Examples (from rbx-infra root):
  python3 -B scripts/thalamus-load-test.py --requests 200 --concurrency 16 \
      --duplicate-ratio 0.25 --provider-delay-ms 20 --json-out /tmp/opencode/load-normal.json
  python3 -B scripts/thalamus-load-test.py --requests 100 --concurrency 32 \
      --provider-delay-ms 150 --max-active 3 --max-queue 8 \
      --max-per-tenant 8 --max-per-user 4 --json-out /tmp/opencode/load-pressure.json
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
import concurrent.futures
import http.client
import http.server
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import statistics
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'infra' / 'llm-gateway' / 'desktop-router'
SCHEMA = 'rbx.thalamus.simulated-load.v1'


def _load_render():
    spec = importlib.util.spec_from_file_location('thalamus_render', ROOT / 'render.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.render


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil((pct / 100.0) * len(ordered)) - 1)
    return round(ordered[index], 3)


def build_gateway(args, profile):
    render = _load_render()
    tmp = tempfile.TemporaryDirectory()
    keys = Path(tmp.name) / 'keys'
    keys.mkdir()
    for name, value in (('deepseek', 'sk-test'), ('openai', 'sk-test'),
                        ('mistral', 'test')):
        (keys / name).write_text(value)
    env = {
        'THALAMUS_AFFINITY_DB': str(Path(tmp.name) / 'routes.sqlite'),
        'THALAMUS_RESPONSE_KEY': 'cd' * 32,
        'THALAMUS_RESPONSE_REPLAY': '1',
        'THALAMUS_RESPONSE_RETENTION_SECONDS': str(args.retention_seconds),
        'THALAMUS_MAX_ACTIVE': str(args.max_active),
        'THALAMUS_MAX_QUEUE': str(args.max_queue),
        'THALAMUS_MAX_QUEUED_PER_TENANT': str(args.max_per_tenant),
        'THALAMUS_MAX_QUEUED_PER_USER': str(args.max_per_user),
        'THALAMUS_ADMISSION_DEADLINE_SECONDS': str(args.admission_deadline),
        'THALAMUS_IDEMPOTENCY_WAIT_SECONDS': str(args.idempotency_wait),
    }
    namespace = {'__name__': 'load_gateway'}
    with patch.dict(os.environ, env, clear=False):
        exec(compile(render(profile), profile, 'exec'), namespace)
    namespace['KEYS'] = keys
    if profile == 'caue':
        namespace['verify_bearer'] = lambda _auth: (200, '')

    calls = []
    lock = threading.Lock()
    counter = {'n': 0}

    def provider(path, request_body):
        body = json.loads(request_body)
        inputs = body.get('input')
        marker = inputs if isinstance(inputs, str) else json.dumps(inputs)
        if args.provider_delay_ms:
            time.sleep(args.provider_delay_ms / 1000.0)
        with lock:
            calls.append(marker)
            counter['n'] += 1
            number = counter['n']
        text = 'ok'
        if args.reply_bytes > 2:
            text = 'x' * (args.reply_bytes - 2)
        payload = {
            'id': f'resp_load_{number}',
            'output': [{'type': 'message', 'id': f'msg_load_{number}',
                        'role': 'assistant',
                        'content': [{'type': 'output_text', 'text': text}]}],
            'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
                      'input_tokens_details': {'cached_tokens': 0,
                                               'cache_write_tokens': 0}},
        }
        return 200, 'application/json', json.dumps(payload).encode()

    def policy(call):
        metadata = json.loads(call['prompt'])
        audit = 'audit-load-' + str(metadata['request'])
        request = {'model': metadata['model'],
                   'messages': [{'role': 'user', 'content': call['prompt']}]}
        response = namespace['backend'](request, audit)
        return audit, json.loads(response['choices'][0]['message']['content'])

    namespace['forward'] = provider
    namespace['policy_call'] = policy
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), namespace['Request'])
    server.daemon_threads = True
    server.backend = False
    server.client_token = b'test'
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return namespace, server, tmp, calls, lock


def send(port, payload, headers, timeout):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    values = {'Authorization': 'Bearer test', 'Content-Type': 'application/json'}
    values.update(headers)
    started = time.monotonic()
    try:
        connection.request('POST', '/responses', json.dumps(payload), values)
        response = connection.getresponse()
        response.read()
        elapsed = (time.monotonic() - started) * 1000.0
        return {
            'status': response.status,
            'latency_ms': elapsed,
            'replayed': response.getheader('X-Idempotency-Replayed') == 'true',
            'request_id': response.getheader('X-Idempotency-Request-Id'),
            'retry_after': response.getheader('Retry-After'),
        }
    except Exception as exc:
        elapsed = (time.monotonic() - started) * 1000.0
        return {'status': 0, 'error': type(exc).__name__, 'latency_ms': elapsed,
                'retry_after': None, 'replayed': False, 'request_id': None}
    finally:
        connection.close()


def run(args):
    namespace, server, tmp, calls, lock = build_gateway(args, args.profile)
    rng = random.Random(args.seed)
    logical = []
    for index in range(args.requests):
        marker = f'load-{args.run_id}-{index:05d}'
        payload = {'model': 'deepseek-flash', 'input': marker}
        headers = {'Idempotency-Key': f'{marker}-key',
                   'x-session-id': f'{marker}-session'}
        if args.multi_tenant_users > 0:
            tenant = f'tenant-{index % max(1, args.tenants)}'
            subject = f'user-{index % args.multi_tenant_users}'
            claims = {'sub': subject, 'urn:zitadel:iam:org:id': tenant}
            encoded = base64.urlsafe_b64encode(json.dumps(
                claims, separators=(',', ':')).encode()).decode().rstrip('=')
            headers['Authorization'] = 'Bearer header.' + encoded + '.signature'
            headers['x-session-id'] = f'{marker}-session-{tenant}-{subject}'
        logical.append((marker, payload, headers))
    attempts = []
    for index, item in enumerate(logical):
        attempts.append(item)
        if index < int(args.requests * args.duplicate_ratio):
            attempts.append(item)  # simultaneous identical retry
        elif rng.random() < args.retry_noise:
            attempts.append(item)
    rng.shuffle(attempts)
    started = time.monotonic()
    results = []
    port = server.server_port
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(send, port, payload, headers, args.timeout)
                   for _, payload, headers in attempts]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    elapsed = time.monotonic() - started
    time.sleep(0.2)
    snapshot = namespace['IDEMPOTENCY'].snapshot()
    storage = namespace['IDEMPOTENCY'].storage_stats()
    server.shutdown()
    server.server_close()
    tmp.cleanup()

    status_counts = Counter(str(item['status']) for item in results)
    latency = [item['latency_ms'] for item in results]
    dispatch_counts = Counter(calls)
    duplicate_dispatch = {key: count for key, count in dispatch_counts.items()
                          if count > 1}
    report = {
        'schema': SCHEMA,
        'run_id': args.run_id,
        'profile': args.profile,
        'config': {
            'logical_requests': args.requests,
            'attempts': len(attempts),
            'duplicate_ratio': args.duplicate_ratio,
            'retry_noise': args.retry_noise,
            'concurrency': args.concurrency,
            'provider_delay_ms': args.provider_delay_ms,
            'reply_bytes': args.reply_bytes,
            'multi_tenant_users': args.multi_tenant_users,
            'tenants': args.tenants,
            'max_active': args.max_active,
            'max_queue': args.max_queue,
            'max_per_tenant': args.max_per_tenant,
            'max_per_user': args.max_per_user,
            'admission_deadline': args.admission_deadline,
        },
        'elapsed_seconds': round(elapsed, 3),
        'status_counts': dict(sorted(status_counts.items())),
        'latency_ms': {
            'p50': _percentile(latency, 50),
            'p95': _percentile(latency, 95),
            'p99': _percentile(latency, 99),
            'max': round(max(latency), 3) if latency else None,
            'mean': round(statistics.mean(latency), 3) if latency else None,
        },
        'attempts_replayed': sum(1 for item in results if item['replayed']),
        'attempt_errors': [item for item in results if item.get('error')][:5],
        'provider_dispatches': len(calls),
        'provider_duplicate_dispatches': duplicate_dispatch,
        'idempotency_request_ids': len({item['request_id'] for item in results
                                       if item['request_id']}),
        'ledger_snapshot': {
            'requests': snapshot['requests'],
            'delivery_states': snapshot['delivery_states'],
            'expired_responses': snapshot['expired_responses'],
            'exposure_micros': snapshot['exposure_micros'],
        },
        'storage': storage,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2, sort_keys=True))
    print(json.dumps(report, indent=2, sort_keys=True))
    if duplicate_dispatch:
        raise SystemExit('duplicate provider dispatch detected')
    if args.expect_success and status_counts.get('200', 0) != len(attempts):
        raise SystemExit('expected every attempt to return 200')
    if args.expect_no_5xx and any(status.startswith('5') for status in status_counts):
        raise SystemExit('unexpected 5xx response under load')
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('mint', 'caue'), default='mint')
    parser.add_argument('--requests', type=int, default=100)
    parser.add_argument('--concurrency', type=int, default=8)
    parser.add_argument('--duplicate-ratio', type=float, default=0.0)
    parser.add_argument('--retry-noise', type=float, default=0.0)
    parser.add_argument('--provider-delay-ms', type=int, default=25)
    parser.add_argument('--reply-bytes', type=int, default=0,
                        help='pad simulated provider response text to this many bytes (0=small)')
    parser.add_argument('--multi-tenant-users', type=int, default=0,
                        help='for caue: derive JWT tenant/user claims per request (0=default token)')
    parser.add_argument('--tenants', type=int, default=1)
    parser.add_argument('--timeout', type=float, default=60.0)
    parser.add_argument('--run-id', default='local')
    parser.add_argument('--seed', type=int, default=7)
    parser.add_argument('--retention-seconds', type=int, default=900)
    parser.add_argument('--max-active', type=int, default=16)
    parser.add_argument('--max-queue', type=int, default=256)
    parser.add_argument('--max-per-tenant', type=int, default=256)
    parser.add_argument('--max-per-user', type=int, default=128)
    parser.add_argument('--admission-deadline', type=float, default=30.0)
    parser.add_argument('--idempotency-wait', type=float, default=30.0)
    parser.add_argument('--expect-success', action='store_true')
    parser.add_argument('--expect-no-5xx', action='store_true')
    parser.add_argument('--json-out')
    args = parser.parse_args()
    if not 0 <= args.duplicate_ratio <= 1:
        parser.error('duplicate-ratio must be between 0 and 1')
    if not 0 <= args.retry_noise <= 1:
        parser.error('retry-noise must be between 0 and 1')
    run(args)


if __name__ == '__main__':
    main()
