import hashlib
import http.client
import http.server
import json
import os
import sqlite3
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from coordination import SharedCoordination
from request_ledger import RequestLedger
from render import render


class FakeClock:
    def __init__(self, value=1000.0):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


def request_body(model='deepseek-flash', text='hello'):
    return json.dumps({'model': model, 'input': text}).encode()


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = str(Path(directory.name) / 'routes.sqlite')
        self.clock = FakeClock()

    def coordinator(self, **kwargs):
        options = {'clock': self.clock, 'auto_renew': False, 'lease_seconds': 30}
        options.update(kwargs)
        return SharedCoordination(self.database, **options)

    def test_shared_capacity_is_bounded_and_expires_after_failure(self):
        first = self.coordinator()
        second = self.coordinator()
        one = first.acquire_slot('rbx', 'mint-desktop', 2)
        two = first.acquire_slot('rbx', 'mint-desktop', 2)
        self.assertTrue(one)
        self.assertTrue(two)
        self.assertIsNone(second.acquire_slot('rbx', 'mint-desktop', 2))
        self.assertTrue(first.release_slot(one))
        replacement = second.acquire_slot('rbx', 'mint-desktop', 2)
        self.assertTrue(replacement)
        self.assertIsNone(first.acquire_slot('rbx', 'mint-desktop', 2))
        # The crashed replica stops renewing; its remaining lease expires.
        self.clock.advance(31)
        recovered = second.acquire_slot('rbx', 'mint-desktop', 2)
        self.assertTrue(recovered)
        self.assertEqual(second.stats()['active_slots'], 1)
        self.assertTrue(second.release_slot(recovered))
        # A replica cannot release another replica's lease, and expired leases
        # are already purged so their old token is no longer valid.
        self.assertFalse(second.release_slot(two))
        self.assertEqual(second.stats()['active_slots'], 0)

    def test_heartbeat_renew_extends_lease_without_creating_new_ones(self):
        first = self.coordinator()
        second = self.coordinator()
        token = first.acquire_slot('rbx', 'mint-desktop', 1)
        self.assertTrue(token)
        self.clock.advance(20)
        self.assertEqual(first.renew(), 1)
        self.clock.advance(20)
        # Original expiry (30) has passed, but the renewed expiry (50) has not.
        self.assertIsNone(second.acquire_slot('rbx', 'mint-desktop', 1))
        self.clock.advance(11)
        after = second.acquire_slot('rbx', 'mint-desktop', 1)
        self.assertTrue(after)
        self.assertFalse(first.release_slot(token))
        self.assertTrue(second.release_slot(after))

    def test_heartbeat_does_not_renew_untracked_orphan_leases(self):
        first = self.coordinator()
        second = self.coordinator()
        scope = 'rbx\0thread:orphan'
        now = self.clock.value
        with sqlite3.connect(self.database) as conn:
            conn.execute(
                'INSERT INTO shared_conversations(scope,owner,acquired_at,expires) '
                'VALUES (?,?,?,?)',
                (scope, first._prefix + 'leaked', now, now + 30))
            conn.execute(
                'INSERT INTO shared_slots(token,owner,tenant,user,acquired_at,expires) '
                'VALUES (?,?,?,?,?,?)',
                ('leaked-slot', first._prefix + 'slot', 'rbx', 'u', now, now + 30))
        self.clock.advance(10)
        self.assertEqual(first.renew(), 0)
        self.clock.advance(21)
        # The orphan rows expired instead of being kept alive by the heartbeat.
        self.assertTrue(second.try_acquire_conversation(scope))
        self.assertTrue(second.acquire_slot('rbx', 'u', 1))

    def test_shared_conversation_lease_serializes_replicas_and_expires(self):
        first = self.coordinator()
        second = self.coordinator()
        scope = 'tenant-a\0thread:parent'
        token = first.try_acquire_conversation(scope)
        self.assertTrue(token)
        self.assertIsNone(second.try_acquire_conversation(scope))
        other_tenant = second.try_acquire_conversation('tenant-b\0thread:parent')
        self.assertTrue(other_tenant)
        self.assertTrue(second.release_conversation('tenant-b\0thread:parent', other_tenant))
        self.assertTrue(first.release_conversation(scope, token))
        replacement = second.try_acquire_conversation(scope)
        self.assertTrue(replacement)
        # A crashed owner's conversation lock expires after the lease TTL.
        self.clock.advance(31)
        third = self.coordinator()
        recovered = third.try_acquire_conversation(scope)
        self.assertTrue(recovered)
        self.assertTrue(third.release_conversation(scope, recovered))
        # The crashed owner's expired token is no longer valid after takeover.
        self.assertFalse(second.release_conversation(scope, replacement))

    def test_duplicate_instance_label_does_not_share_lease_ownership(self):
        with patch.dict(os.environ, {'THALAMUS_INSTANCE_ID': 'same-label'}):
            first = self.coordinator()
            second = self.coordinator()
        self.assertEqual(first.instance_id, second.instance_id)
        token = first.acquire_slot('rbx', 'mint-desktop', 1)
        self.assertTrue(token)
        self.assertEqual(second.renew(), 0)
        self.assertFalse(second.release_slot(token))
        conversation = first.try_acquire_conversation('rbx\0thread:dup-label')
        self.assertTrue(conversation)
        self.assertFalse(second.release_conversation('rbx\0thread:dup-label', conversation))
        self.assertTrue(first.owns_conversation('rbx\0thread:dup-label', conversation))
        self.assertTrue(first.release_conversation('rbx\0thread:dup-label', conversation))
        self.assertTrue(first.release_slot(token))

    def test_expired_lease_is_not_renewed_and_fencing_check_rejects_old_token(self):
        first = self.coordinator()
        second = self.coordinator()
        scope = 'rbx\0conversation:fence'
        token = first.try_acquire_conversation(scope)
        self.assertTrue(token)
        self.assertTrue(first.owns_conversation(scope, token))
        self.clock.advance(20)
        self.assertEqual(first.renew(), 1)
        self.assertTrue(first.owns_conversation(scope, token))
        # A pause longer than the TTL lapses the lease; renewal must not
        # resurrect it, and a successor's token is the only valid one.
        self.clock.advance(31)
        self.assertEqual(first.renew(), 0)
        self.assertFalse(first.owns_conversation(scope, token))
        replacement = second.try_acquire_conversation(scope)
        self.assertTrue(replacement)
        self.assertFalse(first.owns_conversation(scope, token))
        self.assertTrue(second.owns_conversation(scope, replacement))
        first.database = str(Path(self.database).parent / 'missing' / 'routes.sqlite')
        first._memory = None
        self.assertFalse(first.owns_conversation(scope, replacement))

    def test_ledger_health_probe_reports_storage_failure(self):
        ledger = RequestLedger(self.database, clock=self.clock)
        self.assertTrue(ledger.health())
        ledger.database = str(Path(self.database).parent / 'missing' / 'routes.sqlite')
        ledger._memory = None
        with self.assertRaises(sqlite3.Error):
            ledger.health()


class RenderedP2Tests(unittest.TestCase):
    def _gateway(self, profile, tmp, instance, *, block_text=None, deadline='5',
                 max_active='1'):
        keys = Path(tmp) / 'keys'
        if not keys.exists():
            keys.mkdir()
            for name, value in (('deepseek', 'sk-test'), ('openai', 'sk-test'),
                                ('mistral', 'test')):
                (keys / name).write_text(value)
        env = {
            'THALAMUS_AFFINITY_DB': str(Path(tmp) / 'routes.sqlite'),
            'THALAMUS_MAX_ACTIVE': max_active,
            'THALAMUS_ADMISSION_DEADLINE_SECONDS': deadline,
            'THALAMUS_INSTANCE_ID': instance,
        }
        namespace = {'__name__': 'test_gateway'}
        with patch.dict(os.environ, env, clear=False):
            exec(compile(render(profile), profile, 'exec'), namespace)
        namespace['KEYS'] = keys
        if profile == 'caue':
            namespace['verify_bearer'] = lambda _auth: (200, 'ok')

        entered = threading.Event()
        release = threading.Event()
        calls = []
        lock = threading.Lock()
        counter = {'value': 0}

        def provider(path, body):
            request = json.loads(body)
            text = request.get('input')
            if not isinstance(text, str):
                text = json.dumps(text)
            with lock:
                calls.append(text)
            if block_text is not None and block_text in text:
                entered.set()
                release.wait(5)
            with lock:
                counter['value'] += 1
                number = counter['value']
            payload = {
                'id': f'resp_{instance}_{number}',
                'output': [{'type': 'message', 'id': f'msg_{instance}_{number}',
                            'role': 'assistant',
                            'content': [{'type': 'output_text', 'text': 'ok'}]}],
                'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
                          'input_tokens_details': {'cached_tokens': 0,
                                                   'cache_write_tokens': 0}},
            }
            return 200, 'application/json', json.dumps(payload).encode()

        def policy(call):
            metadata = json.loads(call['prompt'])
            audit = 'audit-' + metadata['request']
            request = {'model': metadata['model'],
                       'messages': [{'role': 'user', 'content': call['prompt']}]}
            response = namespace['backend'](request, audit)
            return audit, json.loads(response['choices'][0]['message']['content'])

        namespace['forward'] = provider
        namespace['policy_call'] = policy
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), namespace['Request'])
        server.backend = False
        server.client_token = b'test'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(namespace['COORDINATION'].close)
        return namespace, server, calls, entered, release

    def _post(self, server, payload, headers=None, timeout=10):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port,
                                                  timeout=timeout)
        try:
            values = {'Authorization': 'Bearer test', 'Content-Type': 'application/json'}
            values.update(headers or {})
            connection.request('POST', '/responses', json.dumps(payload), values)
            response = connection.getresponse()
            raw = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, raw
        finally:
            connection.close()

    def _get(self, server, path, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        try:
            connection.request('GET', path, None, headers or {})
            response = connection.getresponse()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
        finally:
            connection.close()

    def test_shared_capacity_across_replicas_prevents_overadmission(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = directory.name
        first, first_server, first_calls, entered, release = self._gateway(
            'mint', tmp, 'replica-a', block_text='hold-a', deadline='5', max_active='1')
        second, second_server, second_calls, _, _ = self._gateway(
            'mint', tmp, 'replica-b', deadline='0.25', max_active='1')
        outcome = {}

        def hold():
            outcome['first'] = self._post(
                first_server, {'model': 'deepseek-flash', 'input': 'hold-a'},
                {'x-session-id': 'session-a'})

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            status, _, raw = self._post(
                second_server, {'model': 'deepseek-flash', 'input': 'fast-b'},
                {'x-session-id': 'session-b'})
            self.assertEqual(status, 429)
            error = json.loads(raw)['error']
            self.assertEqual(error['reason'], 'local_admission_deadline_exceeded')
            self.assertEqual(error['phase'], 'admission')
            self.assertFalse(error['dispatch_occurred'])
            self.assertEqual(first_calls, ['hold-a'])
            self.assertEqual(second_calls, [])
            self.assertEqual(second['DRAIN'].snapshot()['active'], 0)
            self.assertEqual(second['DRAIN'].snapshot()['queued'], 0)
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(outcome['first'][0], 200)
        status, _, _ = self._post(
            second_server, {'model': 'deepseek-flash', 'input': 'fast-b'},
            {'x-session-id': 'session-b'})
        self.assertEqual(status, 200)
        self.assertEqual(second_calls, ['fast-b'])
        self.assertEqual(first['COORDINATION'].stats()['active_slots'], 0)
        self.assertEqual(second['COORDINATION'].stats()['active_slots'], 0)

    def test_shared_conversation_lease_blocks_same_thread_but_not_other_thread(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = directory.name
        first, first_server, first_calls, entered, release = self._gateway(
            'mint', tmp, 'conversation-a', block_text='hold-same', max_active='2')
        second, second_server, second_calls, _, _ = self._gateway(
            'caue', tmp, 'conversation-b', deadline='0.3', max_active='2')
        outcome = {}

        def hold():
            outcome['first'] = self._post(
                first_server, {'model': 'deepseek-flash', 'input': 'hold-same'},
                {'x-session-id': 'shared-thread'})

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            status, _, raw = self._post(
                second_server, {'model': 'deepseek-flash', 'input': 'same-b'},
                {'x-session-id': 'shared-thread'})
            self.assertEqual(status, 429)
            error = json.loads(raw)['error']
            self.assertEqual(error['reason'], 'session_reservation_conflict')
            self.assertEqual(error['phase'], 'reservation')
            self.assertFalse(error['dispatch_occurred'])
            status, _, _ = self._post(
                second_server, {'model': 'deepseek-flash', 'input': 'other-b'},
                {'x-session-id': 'other-thread'})
            self.assertEqual(status, 200)
            self.assertEqual(second_calls, ['other-b'])
            self.assertEqual(first_calls, ['hold-same'])
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(outcome['first'][0], 200)
        status, _, _ = self._post(
            second_server, {'model': 'deepseek-flash', 'input': 'same-b'},
            {'x-session-id': 'shared-thread'})
        self.assertEqual(status, 200)
        self.assertEqual(second_calls, ['other-b', 'same-b'])

    def test_authenticated_readiness_storage_failure_and_drain(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                directory = tempfile.TemporaryDirectory()
                self.addCleanup(directory.cleanup)
                namespace, server, calls, _, _ = self._gateway(
                    profile, directory.name, f'ready-{profile}', max_active='1')
                status, headers, raw = self._get(server, '/readyz')
                self.assertEqual(status, 200)
                payload = json.loads(raw)
                self.assertTrue(payload['ready'])
                self.assertFalse(payload['draining'])
                self.assertEqual(payload['storage'], 'ok')
                self.assertEqual(payload['profile'], profile)
                self.assertEqual(payload['unresolved_requests'], 0)
                self.assertEqual(payload['coordination']['active_slots'], 0)
                self.assertTrue(headers.get('x-correlation-id'))

                if profile == 'mint':
                    handler = types.SimpleNamespace(
                        client_address=('203.0.113.7', 40000),
                        headers={},
                        authorized=lambda: False,
                    )
                else:
                    namespace['verify_bearer'] = lambda auth: (
                        (200, 'ok') if auth == 'Bearer good' else (401, 'bad'))
                    handler = types.SimpleNamespace(
                        client_address=('203.0.113.7', 40000), headers={})
                allowed, denied = namespace['readyz_authorized'](handler)
                self.assertFalse(allowed)
                self.assertEqual(denied[0], 401)
                if profile == 'mint':
                    handler.authorized = lambda: True
                    self.assertEqual(namespace['readyz_authorized'](handler), (True, None))
                else:
                    handler.headers = {'Authorization': 'Bearer good'}
                    self.assertEqual(namespace['readyz_authorized'](handler), (True, None))
                    handler.headers = {'Authorization': 'Bearer bad'}
                    allowed, denied = namespace['readyz_authorized'](handler)
                    self.assertFalse(allowed)
                    self.assertEqual(denied, (401, 'readyz:bad'))
                    namespace['verify_bearer'] = lambda _auth: (200, 'ok')
                loopback = types.SimpleNamespace(client_address=('127.0.0.1', 40000),
                                                 headers={}, authorized=lambda: False)
                self.assertEqual(namespace['readyz_authorized'](loopback), (True, None))

                original_health = namespace['IDEMPOTENCY'].probe_storage

                def failing_health():
                    raise sqlite3.OperationalError('simulated storage loss')

                namespace['IDEMPOTENCY'].probe_storage = failing_health
                status, _, raw = self._get(server, '/readyz')
                self.assertEqual(status, 503)
                payload = json.loads(raw)
                self.assertFalse(payload['ready'])
                self.assertEqual(payload['storage'], 'unavailable')
                self.assertEqual(payload['reason'], 'storage_unavailable')
                self.assertEqual(payload['storage_error'], 'OperationalError')
                namespace['IDEMPOTENCY'].probe_storage = original_health

                original_acquire = namespace['COORDINATION'].acquire_slot

                def failing_acquire(*_args, **_kwargs):
                    raise sqlite3.OperationalError('simulated storage loss')

                namespace['COORDINATION'].acquire_slot = failing_acquire
                status, _, raw = self._post(
                    server, {'model': 'deepseek-flash', 'input': 'denied-by-storage'},
                    {'x-session-id': 'storage-failure-thread',
                     'Idempotency-Key': 'storage-failure-0001'})
                self.assertEqual(status, 503)
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'local_storage_unavailable')
                self.assertEqual(error['category'], 'gateway')
                self.assertFalse(error['dispatch_occurred'])
                self.assertEqual(calls, [])
                namespace['COORDINATION'].acquire_slot = original_acquire

                status, _, _ = self._post(
                    server, {'model': 'deepseek-flash', 'input': 'denied-by-storage'},
                    {'x-session-id': 'storage-failure-thread',
                     'Idempotency-Key': 'storage-failure-0001'})
                self.assertEqual(status, 200)
                self.assertEqual(calls, ['denied-by-storage'])

                namespace['DRAIN'].begin()
                status, _, raw = self._get(server, '/readyz')
                self.assertEqual(status, 503)
                payload = json.loads(raw)
                self.assertFalse(payload['ready'])
                self.assertTrue(payload['draining'])
                self.assertEqual(payload['reason'], 'draining')
                status, _, raw = self._post(
                    server, {'model': 'deepseek-flash', 'input': 'after-drain'},
                    {'x-session-id': 'drain-thread'})
                self.assertEqual(status, 503)
                self.assertEqual(len(calls), 1)

    def test_coordination_lease_loss_before_dispatch_blocks_provider_call(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = directory.name
        namespace, server, calls, _, _ = self._gateway(
            'mint', tmp, 'lease-loss-replica', max_active='1')
        original_reserve = namespace['IDEMPOTENCY'].reserve_attempt
        original_owns = namespace['COORDINATION'].owns_conversation
        flags = {'lost': False}

        def reserve_then_lose(*args, **kwargs):
            result = original_reserve(*args, **kwargs)
            flags['lost'] = True
            return result

        def owns(scope, token, now=None):
            if flags['lost']:
                return False
            return original_owns(scope, token, now)

        namespace['IDEMPOTENCY'].reserve_attempt = reserve_then_lose
        namespace['COORDINATION'].owns_conversation = owns
        payload = {'model': 'deepseek-flash', 'input': 'lease-fenced'}
        headers = {'x-session-id': 'lease-fenced-thread',
                   'Idempotency-Key': 'lease-fenced-0001'}
        status, _, raw = self._post(server, payload, headers)
        self.assertEqual(status, 409, raw)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'coordination_lease_lost')
        self.assertEqual(error['phase'], 'pre_dispatch')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(calls, [])
        snapshot = namespace['IDEMPOTENCY'].snapshot()
        self.assertEqual(snapshot['requests'].get('not_executed'), 1)
        self.assertEqual(snapshot['exposure_micros'], 0)

        # Once the same instance owns a live lease again, the pre-dispatch
        # failure with the same key is safely retryable and dispatches once.
        namespace['IDEMPOTENCY'].reserve_attempt = original_reserve
        namespace['COORDINATION'].owns_conversation = original_owns
        status, response_headers, raw = self._post(server, payload, headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(response_headers.get('x-idempotency-replayed'), 'false')
        self.assertEqual(calls, ['lease-fenced'])

    def test_request_lease_loss_during_provider_call_is_not_settled_completed(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = directory.name
        namespace, server, calls, entered, release = self._gateway(
            'mint', tmp, 'lease-during-call', block_text='slow-call', max_active='1')
        namespace['IDEMPOTENCY'].lease_seconds = 0.05
        outcome = {}

        def hold():
            outcome['first'] = self._post(
                server, {'model': 'deepseek-flash', 'input': 'slow-call'},
                {'x-session-id': 'slow-call-thread',
                 'Idempotency-Key': 'slow-call-0001'})

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            time.sleep(0.12)
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(outcome['first'][0], 200)
        self.assertEqual(calls, ['slow-call'])
        # The stale owner could not settle/finish after lease expiry; the
        # ledger releases into outcome_unknown without redispatch.
        status, _, raw = self._post(
            server, {'model': 'deepseek-flash', 'input': 'slow-call'},
            {'x-session-id': 'slow-call-thread',
             'Idempotency-Key': 'slow-call-0001'})
        self.assertEqual(status, 502, raw)
        self.assertEqual(json.loads(raw)['error']['reason'], 'idempotency_outcome_unknown')
        self.assertEqual(calls, ['slow-call'])
        snapshot = namespace['IDEMPOTENCY'].snapshot()
        self.assertEqual(snapshot['requests'].get('outcome_unknown'), 1)
        self.assertGreater(snapshot['exposure_micros'], 0)

    def test_startup_recovery_is_visible_in_readiness(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = Path(directory.name)
        database = str(tmp / 'routes.sqlite')
        now = time.time() - 1000
        ledger = RequestLedger(database, lease_seconds=5, clock=lambda: now)
        body = request_body(text='interrupted')
        fingerprint = hashlib.sha256(b'/responses\0' + body).hexdigest()
        admission = ledger.begin('rbx', 'mint', 'recovery-key-0001', fingerprint,
                                 key_source='explicit', now=now)
        self.assertEqual(admission.outcome, 'new')
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                               'recovery-attempt-0001', 'deepseek-flash', body,
                               'recovery-route', now=now)
        ledger.mark_dispatch_started(admission.request_id, 'recovery-attempt-0001',
                                     admission.owner, now=now)
        namespace, server, calls, _, _ = self._gateway(
            'mint', str(tmp), 'recovery-replica', max_active='1')
        self.assertEqual(namespace['RECOVERY_STATES'], {'outcome_unknown': 1})
        status, _, raw = self._get(server, '/readyz')
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(payload['ready'])
        self.assertEqual(payload['recovered_requests'], {'outcome_unknown': 1})
        self.assertEqual(payload['unresolved_requests'], 1)
        self.assertGreater(payload['exposure_micros'], 0)
        self.assertEqual(namespace['IDEMPOTENCY'].snapshot()['requests'].get('outcome_unknown'), 1)
        self.assertEqual(calls, [])

    def test_crash_failover_report_unresolved_cost_and_time(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = str(Path(directory.name) / 'routes.sqlite')
        clock = FakeClock(1000.0)
        coordination = SharedCoordination(database, lease_seconds=30, clock=clock,
                                          auto_renew=False)
        ledger = RequestLedger(database, lease_seconds=10, clock=clock)
        body = request_body(text='crash-after-dispatch')
        fingerprint = hashlib.sha256(b'/responses\0' + body).hexdigest()
        admission = ledger.begin('rbx', 'mint', 'failover-key-0001', fingerprint,
                                 key_source='explicit')
        token = coordination.acquire_slot('rbx', 'mint-desktop', 1)
        self.assertTrue(token)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                               'failover-attempt-0001', 'deepseek-flash', body,
                               'failover-route')
        ledger.mark_dispatch_started(admission.request_id, 'failover-attempt-0001',
                                     admission.owner)
        crash_at = clock()
        # The replica disappears without releasing its slot or settling the
        # dispatched request. Neither side performs cleanup on its behalf.
        failover_slot_after = 30.0
        clock.advance(failover_slot_after)
        successor = SharedCoordination(database, lease_seconds=30, clock=clock,
                                       auto_renew=False)
        replacement = successor.acquire_slot('rbx', 'mint-desktop', 1)
        self.assertTrue(replacement)
        recovered = ledger.recover_expired()
        self.assertEqual(recovered, [(admission.request_id, 'outcome_unknown')])
        snapshot = ledger.snapshot()
        replay = ledger.begin('rbx', 'mint', 'failover-key-0001', fingerprint,
                              key_source='explicit')
        self.assertEqual(replay.outcome, 'outcome_unknown')
        fresh = ledger.begin('rbx', 'mint', 'failover-key-0002', fingerprint,
                             key_source='explicit')
        self.assertEqual(fresh.outcome, 'new')
        report = {
            'failover_time_seconds': clock() - crash_at,
            'lease_ttl_seconds': 30.0,
            'unresolved_requests': snapshot['requests'].get('outcome_unknown', 0),
            'reserved_exposure_micros': snapshot['exposure_micros'],
            'duplicate_dispatches': 0 if replay.outcome == 'outcome_unknown' else 1,
            'new_requests_accepted_after_failover': 1 if fresh.outcome == 'new' else 0,
        }
        self.assertEqual(report['unresolved_requests'], 1)
        self.assertGreater(report['reserved_exposure_micros'], 0)
        self.assertEqual(report['duplicate_dispatches'], 0)
        self.assertEqual(report['new_requests_accepted_after_failover'], 1)
        print('p2_failover_report', json.dumps(report, sort_keys=True))
        self.assertTrue(successor.release_slot(replacement))


if __name__ == '__main__':
    unittest.main()
