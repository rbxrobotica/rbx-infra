import http.client
import http.server
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from render import render
from request_ledger import (
    LedgerDenied, RequestLedger, ResponseVault, estimate_exposure,
    identify_request, request_fingerprint,
)
from router import RouteResult


class FakeClock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def body(model='deepseek-flash', text='hello', **extra):
    return json.dumps({'model': model, 'input': text, **extra}).encode()


def codex_headers(thread='thread-1', turn='turn-1', request_kind='turn'):
    metadata = {
        'installation_id': 'install-1', 'session_id': thread, 'thread_id': thread,
        'turn_id': turn, 'root_turn_id': turn, 'request_kind': request_kind,
    }
    return {'x-codex-turn-metadata': json.dumps(metadata), 'x-client-request-id': thread}


class RequestIdentityTests(unittest.TestCase):
    def test_explicit_key_validation_and_fingerprint_binding(self):
        first = identify_request({'Idempotency-Key': 'request-0001'}, '/responses',
                                 body(text='a'))
        second = identify_request({'idempotency-key': 'request-0001'}, '/responses',
                                  body(text='b'))
        self.assertEqual(first['source'], 'header')
        self.assertEqual(first['key'], second['key'])
        self.assertNotEqual(first['fingerprint'], second['fingerprint'])
        for invalid in ('short', 'bad space value', 'x' * 201):
            with self.assertRaises(LedgerDenied) as caught:
                identify_request({'Idempotency-Key': invalid}, '/responses', body())
            self.assertEqual(caught.exception.reason_code, 'invalid_idempotency_key')
            self.assertEqual(caught.exception.status, 400)

    def test_opencode_session_retry_is_stable_and_new_turn_distinct(self):
        headers = {
            'x-opencode-session-id': 'ses_opencode_1',
            'x-opencode-session': 'ses_opencode_1',
            'x-session-affinity': 'ses_opencode_1',
        }
        first = identify_request(headers, '/responses', body(text='a'))
        retry = identify_request(headers, '/responses', body(text='a'))
        next_turn = identify_request(headers, '/responses', body(text='b'))
        self.assertEqual(first['source'], 'opencode_session')
        self.assertEqual(first, retry)
        self.assertNotEqual(first['key'], next_turn['key'])
        self.assertNotEqual(first['fingerprint'], next_turn['fingerprint'])
        for conflicting in ({**headers, 'x-opencode-session-id': 'ses_opencode_2'},
                             {**headers, 'x-session-id': 'ses_opencode_2'}):
            with self.assertRaises(LedgerDenied) as caught:
                identify_request(conflicting, '/responses', body())
            self.assertEqual(caught.exception.reason_code, 'invalid_request')
        self.assertIsNone(identify_request({'x-other-session': 'x'}, '/responses', body()))
        # Trace headers may rotate on retry; they are not part of the key.
        retry = identify_request({**headers, 'traceparent': '00-' + '1' * 32 + '-' + '2' * 16 + '-01',
                                  'b3': 'rotated'}, '/responses', body(text='a'))
        self.assertEqual(first['key'], retry['key'])

    def test_codex_retry_is_stable_but_tool_calls_are_distinct(self):
        headers = codex_headers()
        first = identify_request(headers, '/responses', body(text='run tool'))
        retry = identify_request(headers, '/responses', body(text='run tool'))
        tool_result = identify_request(headers, '/responses', body(text='tool output'))
        next_turn = identify_request(codex_headers(turn='turn-2'), '/responses',
                                     body(text='run tool'))
        self.assertEqual(first['source'], 'codex_turn_metadata')
        self.assertEqual(first['key'], retry['key'])
        self.assertNotEqual(first['key'], tool_result['key'])
        self.assertNotEqual(first['key'], next_turn['key'])
        self.assertEqual(first['fingerprint'], retry['fingerprint'])
        # Codex compaction changes the payload while keeping thread/turn
        # headers; the compacted request is a distinct logical request, and an
        # identical retry of that compacted request remains idempotent.
        compacted = identify_request(headers, '/responses', body(text='compact summary'))
        compacted_retry = identify_request(headers, '/responses', body(text='compact summary'))
        self.assertNotEqual(first['key'], compacted['key'])
        self.assertEqual(compacted['key'], compacted_retry['key'])
        self.assertIsNone(identify_request({}, '/responses', body()))

    def test_response_vault_rotation_decrypts_old_and_encrypts_with_active_key(self):
        old_key = '11' * 32
        new_key = '22' * 32
        old_vault = ResponseVault(old_key)
        blob = old_vault.encrypt(b'old response', 'request-rotation')
        rotated = ResponseVault(new_key, previous_keys=[old_key])
        self.assertEqual(rotated.decrypt(blob, 'request-rotation'), b'old response')
        new_blob = rotated.encrypt(b'new response', 'request-rotation')
        self.assertEqual(rotated.decrypt(new_blob, 'request-rotation'), b'new response')
        with self.assertRaises(ValueError):
            old_vault.decrypt(new_blob, 'request-rotation')
        with self.assertRaises(ValueError):
            ResponseVault('33' * 32).decrypt(blob, 'request-rotation')

    def test_response_vault_gzip_compression_and_v2_compatibility(self):
        import os as _os
        plain = json.dumps({"id": "resp", "output": [{"text": "repeated " * 40}] * 400}).encode()
        legacy = ResponseVault("22" * 32)
        legacy_blob = legacy.encrypt(plain, "req-comp")
        compressed = ResponseVault("22" * 32, compress=True)
        blob = compressed.encrypt(plain, "req-comp")
        self.assertTrue(blob.startswith(b"v3"))
        self.assertLess(len(blob), len(plain) // 4)
        self.assertEqual(compressed.decrypt(blob, "req-comp"), plain)
        self.assertEqual(compressed.decrypt(legacy_blob, "req-comp"), plain)
        random_blob = compressed.encrypt(_os.urandom(4096), "req-random")
        self.assertTrue(random_blob.startswith(b"v2"))
        rotated = ResponseVault("33" * 32, previous_keys=["22" * 32], compress=True)
        self.assertEqual(rotated.decrypt(blob, "req-comp"), plain)
        with self.assertRaises(ValueError):
            ResponseVault("44" * 32, compress=True).decrypt(blob, "req-comp")

    def test_response_vault_authenticates_ciphertext_and_request_id(self):
        vault = ResponseVault('ab' * 32)
        blob = vault.encrypt(b'secret response', 'request-a')
        self.assertNotIn(b'secret response', blob)
        self.assertEqual(vault.decrypt(blob, 'request-a'), b'secret response')
        with self.assertRaises(ValueError):
            vault.decrypt(blob, 'request-b')
        tampered = bytearray(blob)
        tampered[-1] ^= 1
        with self.assertRaises(ValueError):
            vault.decrypt(bytes(tampered), 'request-a')
        self.assertTrue(blob.startswith(b'v2'))
        self.assertEqual(len(blob), 2 + 12 + 16 + len(b'secret response'))
        self.assertEqual(vault.decrypt(vault.encrypt(b'', 'empty'), 'empty'), b'')
        self.assertNotEqual(vault.encrypt(b'x', 'a')[:14],
                            vault.encrypt(b'x', 'a')[:14])


class RequestLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / 'ledger.sqlite')
        self.clock = FakeClock()
        self.fp = lambda text='hello': request_fingerprint(
            '/responses', json.loads(body(text=text)))

    def ledger(self, **kwargs):
        defaults = dict(clock=self.clock)
        defaults.update(kwargs)
        return RequestLedger(self.db, **defaults)

    def admit(self, ledger, key='request-0001', text='hello', fingerprint=None):
        return ledger.begin('rbx', 'mint', 'explicit:' + key,
                            fingerprint or self.fp(text), key_source='header')

    def test_in_progress_retry_waits_for_completion_and_cancel_reuse(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True)
        first = self.admit(ledger)
        result = {}

        def retry_replay():
            result['admission'] = ledger.begin(
                'rbx', 'mint', 'explicit:request-0001', self.fp(),
                key_source='header', wait_seconds=2)

        worker = threading.Thread(target=retry_replay)
        worker.start()
        time.sleep(0.1)
        ledger.reserve_attempt(first.request_id, first.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(first.request_id, 'attempt-1', first.owner)
        ledger.settle_attempt(first.request_id, 'attempt-1', first.owner, 200,
                              {'monitored_cost_micros': 11}, provider_status=200)
        response = b'{"id":"resp_wait"}'
        ledger.finish_result(first.request_id, first.owner,
                             RouteResult(200, 'application/json', response))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result['admission'].outcome, 'replay')
        self.assertEqual(result['admission'].response_body, response)

        canceled = self.admit(ledger, key='request-0002', text='canceled')
        outcome = {}

        def retry_after_cancel():
            outcome['admission'] = ledger.begin(
                'rbx', 'mint', 'explicit:request-0002', self.fp(text='canceled'),
                key_source='header', wait_seconds=2)

        worker = threading.Thread(target=retry_after_cancel)
        worker.start()
        time.sleep(0.1)
        ledger.finish_result(canceled.request_id, canceled.owner,
                             RouteResult(499, 'application/json', b''))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome['admission'].outcome, 'new')
        self.assertEqual(outcome['admission'].request_id, canceled.request_id)
        # With a zero/short wait the original conflict semantics remain intact.
        waiting = self.admit(ledger, key='request-0003', text='still active')
        started = time.monotonic()
        timed_out = ledger.begin('rbx', 'mint', 'explicit:request-0003',
                                 self.fp(text='still active'), key_source='header',
                                 wait_seconds=0.1)
        self.assertEqual(timed_out.outcome, 'in_progress')
        self.assertGreaterEqual(time.monotonic() - started, 0.08)
        self.assertEqual(ledger.lookup(waiting.request_id)['state'], 'active')

    def test_conflict_in_progress_encrypted_replay_and_expiry(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True,
                             response_retention_seconds=60)
        first = self.admit(ledger)
        self.assertEqual(first.outcome, 'new')
        self.assertEqual(self.admit(ledger).outcome, 'in_progress')
        with self.assertRaises(LedgerDenied) as caught:
            self.admit(ledger, text='different')
        self.assertEqual(caught.exception.reason_code, 'idempotency_key_conflict')
        self.assertEqual(caught.exception.status, 409)
        ledger.reserve_attempt(first.request_id, first.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(first.request_id, 'attempt-1', first.owner)
        ledger.settle_attempt(first.request_id, 'attempt-1', first.owner, 200,
                              {'monitored_cost_micros': 321, 'cost_basis': 'test'},
                              provider_status=200)
        response = b'{"id":"resp_1","output":[{"type":"message"}]}'
        state = ledger.finish_result(first.request_id, first.owner,
                                     RouteResult(200, 'application/json', response))
        self.assertEqual(state, 'completed')
        raw = Path(self.db).read_bytes()
        self.assertNotIn(b'resp_1', raw)
        replay = self.admit(ledger)
        self.assertEqual(replay.outcome, 'replay')
        self.assertEqual(replay.response_body, response)
        self.assertEqual(replay.response_kind, 'application/json')
        self.assertEqual(replay.request_id, first.request_id)
        # Another authenticated tenant/client has an independent key scope.
        self.assertEqual(ledger.begin('other', 'mint', 'explicit:request-0001',
                                      self.fp(), key_source='header').outcome, 'new')
        self.clock.advance(61)
        expired = self.admit(ledger)
        self.assertEqual(expired.outcome, 'replay_unavailable')
        # Expiry is enforced on read; background maintenance performs purge.
        self.assertEqual(ledger.lookup(first.request_id)['response_stored'], 1)
        self.assertGreaterEqual(ledger.maintenance()['purged_responses'], 1)
        self.assertEqual(ledger.lookup(first.request_id)['response_stored'], 0)
        self.assertEqual(ledger.lookup(first.request_id)['state'], 'completed_no_replay')

    def test_delivery_state_is_separate_from_provider_completion_and_migrates(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'attempt-1', admission.owner, 200,
                              {'monitored_cost_micros': 12}, provider_status=200)
        ledger.finish_result(admission.request_id, admission.owner,
                             RouteResult(200, 'application/json', b'{"id":"resp_delivery"}'))
        row = ledger.lookup(admission.request_id)
        self.assertEqual(row['state'], 'completed')
        self.assertEqual(row['delivery_state'], 'not_delivered')
        self.assertIsNone(row['delivered_at'])
        self.assertEqual(ledger.snapshot()['delivery_states'].get('not_delivered'), 1)
        ledger.record_delivery(admission.request_id, True)
        row = ledger.lookup(admission.request_id)
        self.assertEqual(row['delivery_state'], 'delivered')
        self.assertIsNotNone(row['delivered_at'])
        self.assertEqual(row['delivery_attempts'], 1)
        # A failed replay attempt must not erase an earlier successful delivery.
        ledger.record_delivery(admission.request_id, False, replayed=True)
        row = ledger.lookup(admission.request_id)
        self.assertEqual(row['delivery_state'], 'delivered')
        self.assertEqual(row['delivery_attempts'], 2)
        # Existing databases receive the delivery columns via ALTER TABLE.
        with sqlite3.connect(self.db) as conn:
            for column in ('delivery_attempts', 'delivery_state', 'delivered_at'):
                conn.execute(f'ALTER TABLE request_ledger DROP COLUMN {column}')
        migrated = self.ledger()
        migrated_row = migrated.lookup(admission.request_id)
        self.assertEqual(migrated_row['delivery_state'], 'unknown')
        self.assertEqual(migrated_row['delivery_attempts'], 0)
        self.assertIsNone(migrated_row['delivered_at'])
        with self.assertRaises(ValueError):
            self.ledger(response_key='ab' * 32, replay_enabled=True,
                        response_retention_seconds=901)

    def test_user_session_task_attribution_and_migration(self):
        ledger = self.ledger()
        session_hash = 'f' * 64
        admission = ledger.begin('rbx', 'mint', 'explicit:attribution-0001',
                                 self.fp(), key_source='header', user='user-a',
                                 session_hash=session_hash, now=1000)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'att-1',
                               'deepseek-flash', body(), 'route-1',
                               route_class='general', classifier_source='mistral',
                               attempt_index=1, now=1001)
        row = ledger.lookup(admission.request_id)
        self.assertEqual(row['user_label'], 'user-a')
        self.assertEqual(row['session_hash'], session_hash)
        self.assertEqual(row['attempts'][0]['route_class'], 'general')
        self.assertEqual(row['attempts'][0]['classifier_source'], 'mistral')
        self.assertEqual(row['attempts'][0]['attempt_index'], 1)
        with self.assertRaises(LedgerDenied):
            ledger.begin('rbx', 'mint', 'explicit:bad-session-0001', self.fp(),
                         key_source='header', session_hash='not-a-hash', now=1002)
        with self.assertRaises(LedgerDenied):
            ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                                   'att-2', 'deepseek-flash', body(), 'route-1',
                                   attempt_index=0, now=1003)
        with sqlite3.connect(self.db) as conn:
            conn.execute('ALTER TABLE request_ledger DROP COLUMN user_label')
            conn.execute('ALTER TABLE request_ledger DROP COLUMN session_hash')
            conn.execute('ALTER TABLE request_attempts DROP COLUMN route_class')
            conn.execute('ALTER TABLE request_attempts DROP COLUMN classifier_source')
            conn.execute('ALTER TABLE request_attempts DROP COLUMN attempt_index')
        migrated = self.ledger()
        row = migrated.lookup(admission.request_id)
        self.assertIsNone(row['user_label'])
        self.assertIsNone(row['session_hash'])
        self.assertIsNone(row['attempts'][0]['route_class'])
        self.assertIsNone(row['attempts'][0]['attempt_index'])

    def test_maintenance_purges_expired_responses_and_reports_metrics(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True,
                             response_retention_seconds=1)
        ids = []
        for index in range(6):
            admission = self.admit(ledger, key=f'maint-{index:04d}')
            ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                                   f'att-{index}', 'deepseek-flash', body(), 'route')
            ledger.mark_dispatch_started(admission.request_id, f'att-{index}',
                                         admission.owner)
            ledger.settle_attempt(admission.request_id, f'att-{index}', admission.owner,
                                  200, {'monitored_cost_micros': 5}, provider_status=200)
            ledger.finish_result(admission.request_id, admission.owner,
                                 RouteResult(200, 'application/json',
                                             f'{{"id":"resp_{index}"}}'.encode()))
            ids.append(admission.request_id)
        self.clock.advance(5)
        expired = ledger.snapshot()['expired_responses']
        self.assertEqual(expired['count'], 6)
        self.assertGreater(expired['ciphertext_bytes'], 0)
        first = ledger.maintenance(purge_limit=4)
        self.assertEqual(first['purged_responses'], 4)
        self.assertEqual(ledger.snapshot()['expired_responses']['count'], 2)
        second = ledger.maintenance(purge_limit=4)
        self.assertEqual(second['purged_responses'], 2)
        self.assertEqual(ledger.snapshot()['expired_responses']['count'], 0)
        for request_id in ids:
            self.assertEqual(ledger.lookup(request_id)['response_stored'], 0)
        self.assertIsInstance(ledger.checkpoint('TRUNCATE'), tuple)

    def test_expired_response_purge_is_bounded_and_non_blocking(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True,
                             response_retention_seconds=1)
        expired_ids = []
        for index in range(6):
            admission = self.admit(ledger, key=f'expired-{index:04d}')
            ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                                   f'att-{index}', 'deepseek-flash', body(), 'route')
            ledger.mark_dispatch_started(admission.request_id, f'att-{index}',
                                         admission.owner)
            ledger.settle_attempt(admission.request_id, f'att-{index}', admission.owner,
                                  200, {'monitored_cost_micros': 5}, provider_status=200)
            ledger.finish_result(admission.request_id, admission.owner,
                                 RouteResult(200, 'application/json',
                                             f'{{"id":"resp_{index}"}}'.encode()))
            expired_ids.append(admission.request_id)
        self.clock.advance(5)
        fresh = self.admit(ledger, key='fresh-request-0001')
        self.assertEqual(fresh.outcome, 'new')
        # Request paths no longer purge large ciphertext BLOBs; maintenance
        # owns bounded purge so hot requests do not hold the writer lock for
        # blob rewrites. Expired rows remain non-replayable immediately.
        self.assertTrue(all(ledger.lookup(request_id)['response_stored'] == 1
                            for request_id in expired_ids))
        remaining = expired_ids[4]
        reused = ledger.begin('rbx', 'mint', 'explicit:expired-0004',
                              self.fp(), key_source='header')
        self.assertEqual(reused.outcome, 'replay_unavailable')
        first_maintenance = ledger.maintenance(purge_limit=4)
        self.assertEqual(first_maintenance['purged_responses'], 4)
        self.assertTrue(all(ledger.lookup(request_id)['response_stored'] == 0
                            for request_id in expired_ids[:4]))
        with patch.object(ledger, '_transaction',
                          side_effect=sqlite3.OperationalError('simulated disk I/O error')):
            self.assertEqual(ledger._purge_expired_responses(self.clock()), 0)
        # The failed purge leaves remaining expired rows intact but never
        # replayable; the next healthy cycle drains them.
        self.assertEqual(ledger.lookup(remaining)['response_stored'], 1)
        self.assertGreaterEqual(ledger.maintenance(purge_limit=4)['purged_responses'], 2)

    def test_replay_and_read_metrics_do_not_need_sqlite_writer_lock(self):
        import sqlite3 as _sqlite3
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                               'attempt-lock-1', 'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-lock-1',
                                     admission.owner)
        ledger.settle_attempt(admission.request_id, 'attempt-lock-1', admission.owner,
                              200, {'monitored_cost_micros': 9}, provider_status=200)
        response = b'{"id":"resp_locked_replay"}'
        self.assertEqual(ledger.finish_result(
            admission.request_id, admission.owner,
            RouteResult(200, 'application/json', response)), 'completed')
        # Another process holds the SQLite writer lock for longer than the old
        # 5s busy timeout. WAL readers must still serve replay and metrics.
        holder = _sqlite3.connect(ledger.database, timeout=0.1, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        try:
            started = time.monotonic()
            replay = ledger.begin('rbx', 'mint', 'explicit:request-0001',
                                  self.fp(), key_source='header')
            self.assertEqual(replay.outcome, 'replay')
            self.assertEqual(replay.response_body, response)
            snapshot = ledger.snapshot()
            self.assertGreaterEqual(snapshot['requests'].get('completed', 0), 1)
            self.assertEqual(ledger.lookup(admission.request_id)['state'], 'completed')
            self.assertTrue(ledger.storage_stats()['available'])
            self.assertEqual(ledger.estimated_avoided_micros(admission.request_id), 9)
            self.assertEqual(ledger._purge_expired_responses(self.clock()), 0)
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            holder.execute('ROLLBACK')

    def test_response_encryption_runs_outside_writer_transaction(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True)
        real_vault = ledger.vault
        started = threading.Event()
        release = threading.Event()

        class SlowVault:
            def encrypt(self, plaintext, associated):
                started.set()
                release.wait(3)
                return real_vault.encrypt(plaintext, associated)

            def decrypt(self, blob, associated):
                return real_vault.decrypt(blob, associated)

        ledger.vault = SlowVault()
        first = self.admit(ledger, key='slow-encrypt-0001')
        ledger.reserve_attempt(first.request_id, first.owner, 'rbx', 'attempt-slow-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(first.request_id, 'attempt-slow-1', first.owner)
        ledger.settle_attempt(first.request_id, 'attempt-slow-1', first.owner, 200,
                              {'monitored_cost_micros': 13}, provider_status=200)
        result = {}
        worker = threading.Thread(target=lambda: result.setdefault(
            'state', ledger.finish_result(
                first.request_id, first.owner,
                RouteResult(200, 'application/json', b'{"id":"resp_slow"}'))))
        worker.start()
        self.assertTrue(started.wait(2))
        # While encryption blocks, another writer must be able to complete a
        # short ledger transaction (no writer lock is held during encryption).
        t0 = time.monotonic()
        second = self.admit(ledger, key='slow-encrypt-0002')
        elapsed = time.monotonic() - t0
        self.assertEqual(second.outcome, 'new')
        self.assertLess(elapsed, 0.5)
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result.get('state'), 'completed')
        self.assertEqual(ledger.lookup(first.request_id)['response_stored'], 1)

    def test_abrupt_replica_loss_recovers_deferred_finalization_without_duplicate(self):
        first = self.ledger(response_key='ab' * 32, replay_enabled=True,
                            lease_seconds=1)
        admission = self.admit(first, key='abrupt-deferred-0001')
        first.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                              'attempt-abrupt-1', 'gpt-6-luna', body(), 'route-1')
        with patch.object(first, '_transaction',
                          side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):
                first.finish_exception(admission.request_id, admission.owner,
                                       ValueError('simulated'))
        first.defer_finish_exception(admission.request_id, admission.owner,
                                     ValueError('simulated'))
        # Abrupt replica loss discards the in-memory deferred queue; another
        # replica must still recover safely after lease expiry/ownership check.
        self.assertEqual(len(first._deferred_exceptions), 1)
        self.clock.advance(2)
        second = self.ledger(response_key='ab' * 32, replay_enabled=True,
                             lease_seconds=1)
        maintenance = second.maintenance()
        self.assertEqual(maintenance['deferred_finalized'], 0)
        self.assertEqual(maintenance['recovered'], 1)
        row = second.lookup(admission.request_id)
        self.assertEqual(row['state'], 'not_executed')
        self.assertEqual(row['attempts'][0]['state'], 'not_dispatched')
        self.assertEqual(row['attempts'][0]['settlement_state'], 'released')
        self.assertEqual(row['attempts'][0]['actual_micros'], 0)
        self.assertEqual(second.snapshot()['exposure_micros'], 0)
        # Old owner cannot revive or dispatch after fencing/ownership changed.
        claimed = second.begin('rbx', 'mint', 'explicit:abrupt-deferred-0001',
                               self.fp(), key_source='header')
        self.assertEqual(claimed.outcome, 'new')
        self.assertTrue(claimed.recovered)
        self.assertNotEqual(claimed.owner, admission.owner)
        with self.assertRaises(OSError):
            second.mark_dispatch_started(admission.request_id, 'attempt-abrupt-1',
                                         admission.owner)
        with self.assertRaises(LedgerDenied):
            second.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                                   'attempt-old', 'gpt-6-luna', body(), 'route-old')
        second.reserve_attempt(claimed.request_id, claimed.owner, 'rbx',
                               'attempt-new', 'gpt-6-luna', body(), 'route-new')
        second.mark_dispatch_started(claimed.request_id, 'attempt-new', claimed.owner)
        second.settle_attempt(claimed.request_id, 'attempt-new', claimed.owner, 200,
                              {'monitored_cost_micros': 4}, provider_status=200)
        second.finish_result(claimed.request_id, claimed.owner,
                             RouteResult(200, 'application/json', b'{"id":"new"}'))
        final = second.lookup(claimed.request_id)
        self.assertEqual(final['state'], 'completed')
        old_attempt = [a for a in final['attempts'] if a['attempt_id'] == 'attempt-abrupt-1'][0]
        new_attempt = [a for a in final['attempts'] if a['attempt_id'] == 'attempt-new'][0]
        self.assertEqual(old_attempt['dispatch_started'], 0)
        self.assertEqual(new_attempt['dispatch_started'], 1)

    def test_deferred_finish_exception_retries_without_waiting_full_lease(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                               'attempt-defer-1', 'gpt-6-luna', body(), 'route-1')
        # No dispatch marker: if finalization is deferred, retry must resolve
        # safely as not_executed, never as outcome_unknown/dispatch.
        with patch.object(ledger, '_transaction',
                          side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):
                ledger.finish_exception(admission.request_id, admission.owner,
                                        ValueError('simulated'))
        ledger.defer_finish_exception(admission.request_id, admission.owner,
                                      ValueError('simulated'))
        self.assertEqual(ledger.lookup(admission.request_id)['state'], 'active')
        maintenance = ledger.maintenance()
        self.assertEqual(maintenance['deferred_finalized'], 1)
        row = ledger.lookup(admission.request_id)
        self.assertEqual(row['state'], 'not_executed')
        self.assertEqual(row['final_reason'], 'ValueError')
        self.assertEqual(row['attempts'][0]['outcome'], 'not_executed')
        self.assertEqual(row['attempts'][0]['dispatch_started'], 0)
        # No 600-second lease wait and no automatic redispatch occurred.
        self.assertEqual(ledger._deferred_exceptions, [])
        self.assertEqual(ledger.snapshot()['exposure_micros'], 0)

    def test_response_store_limit_fails_closed_without_redispatch(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True,
                             response_store_limit_bytes=32)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'attempt-1', admission.owner, 200,
                              {'monitored_cost_micros': 7}, provider_status=200)
        state = ledger.finish_result(
            admission.request_id, admission.owner,
            RouteResult(200, 'application/json', b'{"id":"resp_too_large_for_store"}'))
        self.assertEqual(state, 'completed_no_replay')
        row = ledger.lookup(admission.request_id)
        self.assertEqual(row['response_stored'], 0)
        self.assertEqual(row['delivery_state'], 'not_delivered')
        self.assertEqual(self.admit(ledger).outcome, 'replay_unavailable')

    def test_ledger_gzip_compression_replay_and_legacy_v2(self):
        plain = json.dumps({"id": "resp_gzip",
                            "output": [{"text": "compressible " * 30}] * 200}).encode()
        # A response stored by the legacy/current v2 vault.
        legacy = self.ledger(response_key="ab" * 32, replay_enabled=True)
        first = self.admit(legacy, key="compress-legacy-0001")
        legacy.reserve_attempt(first.request_id, first.owner, "rbx", "att-1",
                               "deepseek-flash", body(), "route-1")
        legacy.mark_dispatch_started(first.request_id, "att-1", first.owner)
        legacy.settle_attempt(first.request_id, "att-1", first.owner, 200,
                              {"monitored_cost_micros": 3}, provider_status=200)
        legacy.finish_result(first.request_id, first.owner,
                             RouteResult(200, "application/json", plain))
        # New ledger with gzip enabled reads v2 and stores new response as v3.
        compressed = self.ledger(response_key="ab" * 32, replay_enabled=True,
                                 response_compression="gzip")
        self.assertEqual(compressed.response_compression, "gzip")
        replay_old = compressed.begin("rbx", "mint", "explicit:compress-legacy-0001",
                                      self.fp(), key_source="header")
        self.assertEqual(replay_old.outcome, "replay")
        self.assertEqual(replay_old.response_body, plain)
        second = self.admit(compressed, key="compress-gzip-0002")
        compressed.reserve_attempt(second.request_id, second.owner, "rbx", "att-2",
                                   "deepseek-flash", body(), "route-2")
        compressed.mark_dispatch_started(second.request_id, "att-2", second.owner)
        compressed.settle_attempt(second.request_id, "att-2", second.owner, 200,
                                  {"monitored_cost_micros": 3}, provider_status=200)
        compressed.finish_result(second.request_id, second.owner,
                                 RouteResult(200, "application/json", plain))
        with sqlite3.connect(self.db) as raw:
            enc = raw.execute("SELECT response_enc FROM request_ledger WHERE request_id=?",
                              (second.request_id,)).fetchone()[0]
        self.assertTrue(bytes(enc).startswith(b"v3"))
        self.assertLess(len(enc), len(plain) // 4)
        replay_new = compressed.begin("rbx", "mint", "explicit:compress-gzip-0002",
                                      self.fp(), key_source="header")
        self.assertEqual(replay_new.outcome, "replay")
        self.assertEqual(replay_new.response_body, plain)

    def test_replay_requires_enabled_ledger_and_survives_process_restart(self):
        writer = self.ledger(response_key='ab' * 32, replay_enabled=True)
        admission = self.admit(writer)
        writer.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        writer.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        writer.settle_attempt(admission.request_id, 'attempt-1', admission.owner, 200,
                              {'monitored_cost_micros': 7}, provider_status=200)
        response = b'{"id":"resp_restart"}'
        writer.finish_result(admission.request_id, admission.owner,
                             RouteResult(200, 'application/json', response))
        restarted = self.ledger(response_key='ab' * 32, replay_enabled=True)
        replay = self.admit(restarted)
        self.assertEqual(replay.outcome, 'replay')
        self.assertEqual(replay.response_body, response)
        disabled = self.ledger(response_key='ab' * 32, replay_enabled=False)
        self.assertEqual(self.admit(disabled).outcome, 'replay_unavailable')

    def test_corrupted_encrypted_response_is_never_delivered(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'attempt-1', admission.owner, 200,
                              {'monitored_cost_micros': 7}, provider_status=200)
        ledger.finish_result(admission.request_id, admission.owner,
                             RouteResult(200, 'application/json', b'{"id":"resp_1"}'))
        with sqlite3.connect(self.db) as conn:
            blob = conn.execute('SELECT response_enc FROM request_ledger WHERE request_id=?',
                                (admission.request_id,)).fetchone()[0]
            corrupted = bytearray(blob)
            corrupted[-1] ^= 0xFF
            conn.execute('UPDATE request_ledger SET response_enc=? WHERE request_id=?',
                         (bytes(corrupted), admission.request_id))
        replay = self.admit(ledger)
        self.assertEqual(replay.outcome, 'replay_unavailable')
        self.assertEqual(replay.state, 'completed_no_replay')
        self.assertIsNone(replay.response_body)
        self.assertEqual(ledger.lookup(admission.request_id)['response_stored'], 0)

    def test_dispatch_is_refused_after_lease_loss(self):
        ledger = self.ledger(lease_seconds=10)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        self.clock.advance(11)
        with self.assertRaises(OSError):
            ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        recovered = ledger.recover_expired()
        self.assertEqual(recovered, [(admission.request_id, 'not_executed')])
        self.assertEqual(ledger.snapshot()['exposure_micros'], 0)

    def test_lease_loss_fences_settle_release_and_finish_from_stale_owner(self):
        ledger = self.ledger(response_key='ab' * 32, replay_enabled=True,
                             lease_seconds=10)
        admission = self.admit(ledger)
        self.assertEqual(admission.outcome, 'new')
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        # Wrong owner is refused even while the lease is live.
        self.assertIsNone(ledger.settle_attempt(
            admission.request_id, 'attempt-1', 'other-owner', 200,
            {'monitored_cost_micros': 5}, provider_status=200))
        self.assertFalse(ledger.release_attempt(
            admission.request_id, 'attempt-1', 'other-owner', 'wrong-owner'))
        self.assertIsNone(ledger.finish_result(
            admission.request_id, 'other-owner',
            RouteResult(200, 'application/json', b'{"id":"stale"}')))
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        self.clock.advance(11)
        # After lease expiry the stale instance cannot settle, release or
        # finish; recovery keeps the dispatched outcome unknown.
        self.assertIsNone(ledger.settle_attempt(
            admission.request_id, 'attempt-1', admission.owner, 200,
            {'monitored_cost_micros': 5}, provider_status=200))
        self.assertFalse(ledger.release_attempt(
            admission.request_id, 'attempt-1', admission.owner, 'stale-release'))
        self.assertIsNone(ledger.finish_result(
            admission.request_id, admission.owner,
            RouteResult(200, 'application/json', b'{"id":"late"}')))
        self.assertEqual(ledger.lookup(admission.request_id)['state'], 'active')
        self.assertEqual(ledger.recover_expired(),
                         [(admission.request_id, 'outcome_unknown')])
        self.assertIsNone(ledger.settle_attempt(
            admission.request_id, 'attempt-1', admission.owner, 200,
            {'monitored_cost_micros': 5}, provider_status=200))
        self.assertIsNone(ledger.finish_exception(
            admission.request_id, admission.owner, RuntimeError('late failure')))
        attempts = ledger.lookup(admission.request_id)['attempts']
        self.assertEqual(attempts[0]['state'], 'outcome_unknown')
        self.assertEqual(attempts[0]['settlement_state'], 'unknown')
        self.assertEqual(ledger.lookup(admission.request_id)['response_stored'], 0)
        self.assertEqual(self.admit(ledger).outcome, 'outcome_unknown')

    def test_lease_loss_before_dispatch_blocks_mark_and_is_recoverable(self):
        ledger = self.ledger(lease_seconds=10)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        self.clock.advance(11)
        with self.assertRaises(OSError):
            ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        self.assertIsNone(ledger.settle_attempt(
            admission.request_id, 'attempt-1', admission.owner, 598, error=True))
        self.assertFalse(ledger.release_attempt(
            admission.request_id, 'attempt-1', admission.owner, 'stale'))
        self.assertEqual(ledger.recover_expired(),
                         [(admission.request_id, 'not_executed')])
        self.assertEqual(ledger.snapshot()['exposure_micros'], 0)

    def test_completed_without_replay_key_never_redispatches(self):
        ledger = self.ledger()
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'attempt-1', admission.owner, 200,
                              {'monitored_cost_micros': 10}, provider_status=200)
        self.assertEqual(ledger.finish_result(
            admission.request_id, admission.owner,
            RouteResult(200, 'application/json', b'{}')), 'completed_no_replay')
        duplicate = self.admit(ledger)
        self.assertEqual(duplicate.outcome, 'replay_unavailable')
        self.assertEqual(duplicate.state, 'completed_no_replay')

    def test_crash_before_dispatch_is_recovered_as_safe_retry(self):
        ledger = self.ledger(lease_seconds=10)
        admission = self.admit(ledger)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route-1')
        self.clock.advance(11)
        retried = self.admit(ledger)
        self.assertEqual(retried.outcome, 'new')
        self.assertTrue(retried.recovered)
        self.assertNotEqual(retried.owner, admission.owner)
        attempts = ledger.lookup(retried.request_id)['attempts']
        self.assertEqual(attempts[0]['state'], 'not_dispatched')
        self.assertEqual(attempts[0]['settlement_state'], 'released')
        self.assertEqual(ledger.snapshot()['exposure_micros'], 0)

    def test_crash_after_dispatch_is_unknown_and_blocks_redispatch(self):
        ledger = self.ledger()
        admission = self.admit(ledger)
        reservation = ledger.reserve_attempt(
            admission.request_id, admission.owner, 'rbx', 'attempt-1',
            'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        self.clock.advance(601)
        duplicate = self.admit(ledger)
        self.assertEqual(duplicate.outcome, 'outcome_unknown')
        self.assertEqual(duplicate.state, 'outcome_unknown')
        attempts = ledger.lookup(admission.request_id)['attempts']
        self.assertEqual(attempts[0]['state'], 'outcome_unknown')
        self.assertEqual(attempts[0]['settlement_state'], 'unknown')
        snapshot = ledger.snapshot()
        self.assertEqual(snapshot['requests'].get('outcome_unknown'), 1)
        self.assertEqual(snapshot['exposure_micros'], reservation['reserved_micros'])
        self.assertEqual(self.admit(ledger).outcome, 'outcome_unknown')

    def test_reconciliation_releases_or_records_billed_exposure(self):
        ledger = self.ledger()
        admission = self.admit(ledger, key='request-0001')
        reservation = ledger.reserve_attempt(
            admission.request_id, admission.owner, 'rbx', 'attempt-1',
            'deepseek-flash', body(), 'route-1')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        self.clock.advance(601)
        self.assertEqual(self.admit(ledger, key='request-0001').outcome, 'outcome_unknown')
        self.assertEqual(ledger.reconcile(admission.request_id, 'not_executed',
                                          reason='provider log confirms no request'), 'reconciled_not_executed')
        self.assertEqual(ledger.snapshot()['exposure_micros'], 0)
        self.assertEqual(self.admit(ledger, key='request-0001').outcome, 'not_executed')

        second = self.admit(ledger, key='request-0002', text='second')
        ledger.reserve_attempt(second.request_id, second.owner, 'rbx', 'attempt-2',
                               'deepseek-flash', body(text='second'), 'route-2')
        ledger.mark_dispatch_started(second.request_id, 'attempt-2', second.owner)
        self.clock.advance(601)
        self.assertEqual(self.admit(ledger, key='request-0002',
                                    text='second').outcome, 'outcome_unknown')
        self.assertEqual(ledger.reconcile(second.request_id, 'billed',
                                          billed_micros=777), 'reconciled_unavailable')
        self.assertEqual(ledger.snapshot()['exposure_micros'], 777)
        self.assertEqual(self.admit(ledger, key='request-0002',
                                    text='second').outcome, 'reconciled_unavailable')

    def test_reconcile_not_executed_refuses_to_erase_settled_attempt(self):
        ledger = self.ledger()
        admission = self.admit(ledger, key='request-mixed-1')
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'classifier-1',
                               'deepseek-flash', body(), 'route-classifier')
        ledger.mark_dispatch_started(admission.request_id, 'classifier-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'classifier-1', admission.owner, 200,
                              {'monitored_cost_micros': 50}, provider_status=200)
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'main-1',
                               'deepseek-flash', body(), 'route-main')
        ledger.mark_dispatch_started(admission.request_id, 'main-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'main-1', admission.owner, 500,
                              provider_status=500)
        self.assertEqual(ledger.finish_result(
            admission.request_id, admission.owner,
            RouteResult(500, 'application/json', b'', reason='provider_outcome_unknown',
                        provider_status=500)), 'outcome_unknown')
        with self.assertRaises(LedgerDenied) as caught:
            ledger.reconcile(admission.request_id, 'not_executed', reason='misread logs')
        self.assertEqual(caught.exception.reason_code, 'idempotency_reconciliation_conflict')
        lookup = ledger.lookup(admission.request_id)
        classifier = next(a for a in lookup['attempts'] if a['attempt_id'] == 'classifier-1')
        self.assertEqual(classifier['state'], 'completed')
        self.assertEqual(classifier['settlement_state'], 'settled')
        self.assertEqual(classifier['actual_micros'], 50)
        # The paid attempt remains in exposure accounting alongside the unknown.
        self.assertGreaterEqual(ledger.snapshot()['exposure_micros'], 50)

    def test_unknown_outcomes_and_known_rejections_have_distinct_accounting(self):
        for status in (408, 500, 502, 503, 504, 598):
            with self.subTest(status=status):
                ledger = RequestLedger(clock=self.clock)
                admission = ledger.begin('rbx', 'mint', 'k-' + str(status), self.fp(),
                                         key_source='test')
                ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx',
                                       'attempt-1', 'deepseek-flash', body(), 'route')
                ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
                ledger.settle_attempt(admission.request_id, 'attempt-1', admission.owner,
                                      status, provider_status=status)
                state = ledger.finish_result(
                    admission.request_id, admission.owner,
                    RouteResult(status, 'application/json', b'', reason='provider_outcome_unknown',
                                provider_status=status))
                self.assertEqual(state, 'outcome_unknown')
                self.assertGreater(ledger.snapshot()['exposure_micros'], 0)
                self.assertEqual(ledger.begin('rbx', 'mint', 'k-' + str(status), self.fp(),
                                              key_source='test').outcome, 'outcome_unknown')
        ledger = RequestLedger(clock=self.clock)
        admission = ledger.begin('rbx', 'mint', 'rejected-1', self.fp(), key_source='test')
        ledger.reserve_attempt(admission.request_id, admission.owner, 'rbx', 'attempt-1',
                               'deepseek-flash', body(), 'route')
        ledger.mark_dispatch_started(admission.request_id, 'attempt-1', admission.owner)
        ledger.settle_attempt(admission.request_id, 'attempt-1', admission.owner, 429,
                              provider_status=429)
        self.assertEqual(ledger.finish_result(
            admission.request_id, admission.owner,
            RouteResult(429, 'application/json', b'', reason='provider_rate_limited',
                        provider_status=429)), 'rejected')
        self.assertEqual(ledger.snapshot()['exposure_micros'], 0)
        self.assertEqual(ledger.begin('rbx', 'mint', 'rejected-1', self.fp(),
                                      key_source='test').outcome, 'rejected')

    def test_exposure_cap_is_shared_atomic_and_updated_on_settlement(self):
        sample = body()
        estimate = estimate_exposure('deepseek-flash', sample)['reserved_micros']
        cap = estimate + 100
        first_ledger = self.ledger(limits={'*': {'limit_micros': cap, 'period': 'total'}})
        second_ledger = self.ledger()
        first = self.admit(first_ledger, key='request-0001')
        second = self.admit(second_ledger, key='request-0002', text='second')
        reservation = first_ledger.reserve_attempt(
            first.request_id, first.owner, 'rbx', 'attempt-1', 'deepseek-flash', sample, 'r1')
        with self.assertRaises(LedgerDenied) as caught:
            second_ledger.reserve_attempt(
                second.request_id, second.owner, 'rbx', 'attempt-2', 'deepseek-flash',
                body(text='second'), 'r2')
        self.assertEqual(caught.exception.reason_code, 'exposure_budget_denied')
        self.assertEqual(caught.exception.status, 403)
        first_ledger.mark_dispatch_started(first.request_id, 'attempt-1', first.owner)
        first_ledger.settle_attempt(first.request_id, 'attempt-1', first.owner, 200,
                                    {'monitored_cost_micros': 50}, provider_status=200)
        accepted = second_ledger.reserve_attempt(
            second.request_id, second.owner, 'rbx', 'attempt-2', 'deepseek-flash',
            body(text='second'), 'r2')
        self.assertEqual(accepted['reserved_micros'], estimate)
        self.assertEqual(reservation['reserved_micros'], estimate)

        # An unpriced model cannot pass a hard cap.
        unpriced = self.admit(first_ledger, key='request-0003', text='third')
        with self.assertRaises(LedgerDenied) as caught:
            first_ledger.reserve_attempt(
                unpriced.request_id, unpriced.owner, 'rbx', 'attempt-3', 'unpriced-model',
                json.dumps({'model': 'unpriced-model', 'messages': []}).encode(), 'r3')
        self.assertEqual(caught.exception.reason_code, 'exposure_pricing_unavailable')

    def test_mistral_official_tariff_is_priced_but_not_billing(self):
        estimate = estimate_exposure(
            'mistral-5-nano',
            json.dumps({'model': 'mistral-5-nano', 'messages': []}).encode())
        self.assertEqual(estimate['pricing_basis'], 'mistral-standard-2026-12-31')
        self.assertIsNotNone(estimate['reserved_micros'])
        self.assertGreater(estimate['reserved_micros'], 0)
        self.assertEqual(estimate['currency'], 'USD')

    def test_concurrent_reservations_cannot_overcommit_cap(self):
        sample = body()
        estimate = estimate_exposure('deepseek-flash', sample)['reserved_micros']
        cap = estimate + max(1, estimate // 10)
        setup = self.ledger(limits={'*': {'limit_micros': cap, 'period': 'total'}})
        admissions = [setup.begin('rbx', 'mint', f'concurrent-{index}', self.fp(),
                                  key_source='test') for index in range(2)]
        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def worker(index):
            ledger = self.ledger()
            barrier.wait(3)
            try:
                ledger.reserve_attempt(admissions[index].request_id,
                                       admissions[index].owner, 'rbx', f'attempt-{index}',
                                       'deepseek-flash', sample, f'route-{index}')
                result = 'ok'
            except LedgerDenied as exc:
                result = exc.reason_code
            with lock:
                results.append(result)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(sorted(results), ['exposure_budget_denied', 'ok'])
        self.assertEqual(setup.snapshot()['exposure_micros'], estimate)


class RenderedP1Tests(unittest.TestCase):
    def _gateway(self, profile, **extra_env):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        keys = Path(tmp.name) / 'keys'
        keys.mkdir()
        for name, value in (('deepseek', 'sk-test'), ('openai', 'sk-test'),
                            ('mistral', 'test')):
            (keys / name).write_text(value)
        env = {
            'THALAMUS_AFFINITY_DB': str(Path(tmp.name) / 'routes.sqlite'),
            'THALAMUS_RESPONSE_KEY': 'cd' * 32,
            'THALAMUS_RESPONSE_REPLAY': '1',
            'THALAMUS_RESPONSE_RETENTION_SECONDS': '120',
        }
        env.update(extra_env)
        namespace = {'__name__': 'test_gateway'}
        with patch.dict(os.environ, env, clear=False):
            exec(compile(render(profile), profile, 'exec'), namespace)
        namespace['KEYS'] = keys
        if profile == 'caue':
            namespace['verify_bearer'] = lambda _auth: (200, '')

        calls = []
        state = {'count': 0, 'mode': 'ok'}
        lock = threading.Lock()

        def provider(path, request_body):
            with lock:
                calls.append({'path': path, 'body': json.loads(request_body)})
                state['count'] += 1
                mode = state['mode']
                number = state['count']
            if mode == 'loss':
                raise OSError('simulated transport loss')
            if mode == 'rate_limit':
                return 429, 'application/json', b'{"error":{"message":"rate limited"}}'
            payload = {
                'id': f'resp_{number}',
                'output': [{'type': 'message', 'id': f'msg_{number}', 'role': 'assistant',
                            'content': [{'type': 'output_text', 'text': 'ok'}]}],
                'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
                          'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}},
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
        return namespace, server, calls, state

    def _post(self, server, payload, headers):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
        try:
            values = {'Authorization': 'Bearer test', 'Content-Type': 'application/json'}
            values.update(headers)
            connection.request('POST', '/responses', json.dumps(payload), values)
            response = connection.getresponse()
            raw = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, raw
        finally:
            connection.close()

    def test_rendered_duplicate_codex_and_unknown_never_redispatch(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                namespace, server, calls, state = self._gateway(profile)
                payload = {'model': 'deepseek-flash', 'input': 'hello'}
                headers = {'Idempotency-Key': 'request-0001',
                           'x-session-id': 'session-explicit-1'}
                status, response_headers, first_body = self._post(server, payload, headers)
                self.assertEqual(status, 200)
                self.assertEqual(response_headers.get('x-idempotency-replayed'), 'false')
                request_id = response_headers.get('x-idempotency-request-id')
                self.assertTrue(request_id)
                self.assertEqual(len(calls), 1)
                status, response_headers, replay_body = self._post(server, payload, headers)
                self.assertEqual(status, 200)
                self.assertEqual(replay_body, first_body)
                self.assertEqual(response_headers.get('x-idempotency-replayed'), 'true')
                self.assertEqual(response_headers.get('x-idempotency-request-id'), request_id)
                self.assertEqual(len(calls), 1)

                conflict = {'model': 'deepseek-flash', 'input': 'different'}
                status, _, raw = self._post(server, conflict, headers)
                self.assertEqual(status, 409)
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'idempotency_key_conflict')
                self.assertFalse(error['dispatch_occurred'])
                self.assertEqual(len(calls), 1)

                codex = codex_headers(thread='thread-codex-1', turn='turn-codex-1')
                codex['x-session-id'] = 'thread-codex-1'
                turn_payload = {'model': 'deepseek-flash', 'input': 'run tool'}
                status, _, _ = self._post(server, turn_payload, codex)
                self.assertEqual(status, 200)
                self.assertEqual(len(calls), 2)
                status, codex_headers_replay, _ = self._post(server, turn_payload, codex)
                self.assertEqual(status, 200)
                self.assertEqual(codex_headers_replay.get('x-idempotency-replayed'), 'true')
                self.assertEqual(len(calls), 2)
                tool_payload = {'model': 'deepseek-flash', 'input': 'tool output'}
                status, tool_headers, _ = self._post(server, tool_payload, codex)
                self.assertEqual(status, 200)
                self.assertEqual(tool_headers.get('x-idempotency-replayed'), 'false')
                self.assertEqual(len(calls), 3)

                state['mode'] = 'loss'
                unknown_key = {'Idempotency-Key': 'request-unknown-1',
                               'x-session-id': 'session-unknown-1'}
                unknown_payload = {'model': 'deepseek-flash', 'input': 'ambiguous'}
                status, _, raw = self._post(server, unknown_payload, unknown_key)
                self.assertEqual(status, 502)
                self.assertEqual(json.loads(raw)['error']['reason'], 'provider_outcome_unknown')
                self.assertEqual(len(calls), 4)
                status, _, raw = self._post(server, unknown_payload, unknown_key)
                self.assertEqual(status, 502)
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'idempotency_outcome_unknown')
                self.assertFalse(error['dispatch_occurred'])
                self.assertEqual(len(calls), 4)
                snapshot = namespace['IDEMPOTENCY'].snapshot()
                self.assertEqual(snapshot['requests'].get('outcome_unknown'), 1)
                self.assertEqual(snapshot['requests'].get('completed'), 3)

    def test_rendered_cancel_after_policy_authorization_never_dispatches(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                namespace, server, calls, _ = self._gateway(profile)
                original = namespace['policy_call']
                started = threading.Event()
                proceed = threading.Event()

                def policy(call):
                    metadata = json.loads(call['prompt'])
                    if metadata.get('phase') == 'dispatch':
                        started.set()
                        proceed.wait(3)
                    return original(call)

                namespace['policy_call'] = policy
                payload = {'model': 'deepseek-flash', 'input': 'cancel after policy'}
                raw_body = json.dumps(payload).encode()
                identity = identify_request({'Idempotency-Key': 'cancel-request-0001'},
                                            '/responses', raw_body)
                cancelled = [False]
                outcome = {}

                def run():
                    try:
                        outcome['value'] = namespace['mediate'](
                            '/responses', raw_body, thread='cancel-thread',
                            correlation_id='cancel-corr-0001', tenant='rbx',
                            user='cancel-user', cancel_check=lambda: cancelled[0],
                            idempotency=identity)
                    except BaseException as exc:
                        outcome['error'] = exc

                worker = threading.Thread(target=run)
                worker.start()
                self.assertTrue(started.wait(2))
                cancelled[0] = True
                proceed.set()
                worker.join(3)
                self.assertFalse(worker.is_alive())
                error = outcome.get('error')
                self.assertIsInstance(error, PermissionError)
                self.assertEqual(getattr(error, 'reason_code', None), 'client_cancelled')
                self.assertEqual(getattr(error, 'status', None), 499)
                self.assertEqual(calls, [])
                snapshot = namespace['IDEMPOTENCY'].snapshot()
                self.assertEqual(snapshot['requests'].get('not_executed'), 1)
                self.assertEqual(snapshot['exposure_micros'], 0)

    def test_rendered_in_progress_retry_waits_and_replays(self):
        namespace, server, calls, _ = self._gateway(
            'mint', THALAMUS_IDEMPOTENCY_WAIT_SECONDS='2')
        original_forward = namespace['forward']
        dispatched = threading.Event()
        release = threading.Event()

        def blocking(path, request_body):
            dispatched.set()
            release.wait(3)
            return original_forward(path, request_body)

        namespace['forward'] = blocking
        payload = {'model': 'deepseek-flash', 'input': 'wait for replay'}
        headers = {'Idempotency-Key': 'waiting-request-0001',
                   'x-session-id': 'waiting-session'}
        first = {}
        second = {}

        def first_call():
            first['result'] = self._post(server, payload, headers)

        def retry_call():
            second['result'] = self._post(server, payload, headers)

        one = threading.Thread(target=first_call)
        one.start()
        self.assertTrue(dispatched.wait(2))
        two = threading.Thread(target=retry_call)
        two.start()
        time.sleep(0.15)
        release.set()
        one.join(3)
        two.join(3)
        self.assertFalse(one.is_alive())
        self.assertFalse(two.is_alive())
        self.assertEqual(first['result'][0], 200)
        self.assertEqual(second['result'][0], 200)
        self.assertEqual(second['result'][1].get('x-idempotency-replayed'), 'true')
        self.assertEqual(len(calls), 1)
        self.assertEqual(first['result'][1].get('x-idempotency-request-id'),
                         second['result'][1].get('x-idempotency-request-id'))

    def test_rendered_disconnect_after_dispatch_replays_without_second_dispatch(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                namespace, server, calls, state = self._gateway(profile)
                original_forward = namespace['forward']
                dispatched = threading.Event()
                release = threading.Event()

                def blocking(path, request_body):
                    dispatched.set()
                    release.wait(3)
                    return original_forward(path, request_body)

                namespace['forward'] = blocking
                payload = {'model': 'deepseek-flash', 'input': 'disconnect after dispatch'}
                headers = {'Idempotency-Key': 'disconnect-request-0001',
                           'x-session-id': 'disconnect-session'}
                values = {'Authorization': 'Bearer test', 'Content-Type': 'application/json',
                          **headers}
                connection = http.client.HTTPConnection(
                    '127.0.0.1', server.server_port, timeout=10)
                connection.request('POST', '/responses', json.dumps(payload), values)
                self.assertTrue(dispatched.wait(2))
                connection.close()
                release.set()
                deadline = time.time() + 3
                while time.time() < deadline:
                    if namespace['IDEMPOTENCY'].snapshot()['requests'].get('completed') == 1:
                        break
                    time.sleep(0.02)
                self.assertEqual(len(calls), 1)
                # The provider completed once and stored the encrypted result;
                # the client reconnect gets the identical replay with no new
                # provider or classifier dispatch.
                status, response_headers, body = self._post(server, payload, headers)
                self.assertEqual(status, 200)
                self.assertEqual(response_headers.get('x-idempotency-replayed'), 'true')
                self.assertEqual(len(calls), 1)
                self.assertTrue(body)
                deadline = time.time() + 2
                while time.time() < deadline:
                    if (namespace['IDEMPOTENCY'].snapshot()['delivery_states']
                            .get('delivered', 0) >= 1):
                        break
                    time.sleep(0.01)
                self.assertGreaterEqual(
                    namespace['IDEMPOTENCY'].snapshot()['delivery_states'].get('delivered', 0), 1)

    def test_rendered_storage_probe_degrades_and_fast_fails_admission(self):
        namespace, server, calls, _ = self._gateway(
            'mint', THALAMUS_STORAGE_PROBE_TIMEOUT_MS='80')
        database = namespace['ROUTER'].database
        holder = sqlite3.connect(database, timeout=0.1, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        first_probe = namespace['IDEMPOTENCY'].probe_storage(timeout_ms=60)
        self.assertFalse(first_probe['probe_ok'])
        self.assertFalse(first_probe['degraded'])
        self.assertEqual(first_probe['consecutive_failures'], 1)
        second_probe = namespace['IDEMPOTENCY'].probe_storage(timeout_ms=60)
        self.assertFalse(second_probe['probe_ok'])
        self.assertTrue(second_probe['degraded'])
        headers = {'Idempotency-Key': 'probe-degraded-0001',
                   'x-session-id': 'probe-session'}
        status, _, raw = self._post(
            server, {'model': 'deepseek-flash', 'input': 'degraded'}, headers)
        self.assertEqual(status, 503)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'local_storage_unavailable')
        self.assertFalse(error['dispatch_occurred'])
        self.assertTrue(error['retryable'])
        self.assertEqual(calls, [])
        metrics = namespace['prometheus_metrics_text']()
        self.assertIn('thalamus_storage_degraded 1', metrics)
        self.assertIn('thalamus_storage_probe_consecutive_failures 2', metrics)
        holder.execute('ROLLBACK')
        recovered = namespace['IDEMPOTENCY'].probe_storage(timeout_ms=500)
        self.assertTrue(recovered['probe_ok'])
        self.assertFalse(recovered['degraded'])
        self.assertEqual(recovered['consecutive_failures'], 0)
        status, _, _ = self._post(
            server, {'model': 'deepseek-flash', 'input': 'degraded'}, headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)

    def test_rendered_sqlite_lock_fails_closed_without_dispatch_and_recovers(self):
        namespace, server, calls, _ = self._gateway(
            'mint', THALAMUS_SQLITE_BUSY_TIMEOUT_MS='150')
        database = namespace['ROUTER'].database
        holder = sqlite3.connect(database, timeout=0.1, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        payload = {'model': 'deepseek-flash', 'input': 'lock regression'}
        headers = {'Idempotency-Key': 'lock-request-0001',
                   'x-session-id': 'lock-session'}
        status, _, raw = self._post(server, payload, headers)
        self.assertEqual(status, 503)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'gateway_unavailable')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(calls, [])
        holder.execute('ROLLBACK')
        # After the writer lock clears, the same logical request executes once.
        status, response_headers, _ = self._post(server, payload, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response_headers.get('x-idempotency-replayed'), 'false')
        self.assertEqual(len(calls), 1)
        status, response_headers, _ = self._post(server, payload, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response_headers.get('x-idempotency-replayed'), 'true')
        self.assertEqual(len(calls), 1)

    def test_rendered_replay_survives_gateway_restart_and_expires_without_dispatch(self):
        first_ns, first_server, first_calls, _ = self._gateway(
            'mint', THALAMUS_RESPONSE_RETENTION_SECONDS='1')
        database = first_ns['ROUTER'].database
        payload = {'model': 'deepseek-flash', 'input': 'restart replay'}
        headers = {'Idempotency-Key': 'restart-request-0001',
                   'x-session-id': 'restart-session'}
        status, _, first_body = self._post(first_server, payload, headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(first_calls), 1)
        second_ns, second_server, second_calls, _ = self._gateway(
            'mint', THALAMUS_AFFINITY_DB=database,
            THALAMUS_RESPONSE_RETENTION_SECONDS='1')
        status, response_headers, replay_body = self._post(second_server, payload, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response_headers.get('x-idempotency-replayed'), 'true')
        self.assertEqual(replay_body, first_body)
        self.assertEqual(second_calls, [])
        time.sleep(1.1)
        status, _, raw = self._post(second_server, payload, headers)
        self.assertEqual(status, 409)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'idempotency_response_unavailable')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(second_calls, [])

    def test_rendered_caue_multi_tenant_concurrent_identity_isolation(self):
        import base64
        namespace, server, calls, _ = self._gateway('caue')
        original_forward = namespace['forward']
        barrier = threading.Barrier(2)

        def concurrent_forward(path, body):
            barrier.wait(2)
            return original_forward(path, body)

        namespace['forward'] = concurrent_forward

        def token(subject, tenant):
            claims = {'sub': subject, 'urn:zitadel:iam:org:id': tenant}
            payload = base64.urlsafe_b64encode(
                json.dumps(claims, separators=(',', ':')).encode()).decode().rstrip('=')
            return 'header.' + payload + '.signature'

        payload = {'model': 'deepseek-flash', 'input': 'tenant isolation'}
        base_headers = {'Idempotency-Key': 'tenant-shared-key-0001',
                        'x-session-id': 'shared-session'}
        results = {}

        def worker(name, subject, tenant):
            results[name] = self._post(
                server, payload,
                {**base_headers, 'Authorization': 'Bearer ' + token(subject, tenant)})

        threads = [
            threading.Thread(target=worker, args=('a', 'user-a', 'tenant-a')),
            threading.Thread(target=worker, args=('b', 'user-b', 'tenant-b')),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(set(results), {'a', 'b'})
        ids = {}
        for name, tenant, subject in (('a', 'tenant-a', 'user-a'), ('b', 'tenant-b', 'user-b')):
            status, headers, _ = results[name]
            self.assertEqual(status, 200)
            request_id = headers.get('x-idempotency-request-id')
            self.assertTrue(request_id)
            ids[name] = request_id
            row = namespace['IDEMPOTENCY'].lookup(request_id)
            self.assertEqual(row['tenant'], tenant)
            self.assertEqual(row['user_label'], 'caue:' + subject)
            self.assertEqual(len(row['session_hash']), 64)
            self.assertEqual(row['state'], 'completed')
        self.assertNotEqual(ids['a'], ids['b'])
        self.assertEqual(len(calls), 2)
        self.assertEqual(namespace['IDEMPOTENCY'].snapshot()['requests'].get('completed'), 2)

    def _get(self, server, path):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
        finally:
            connection.close()

    def test_rendered_metrics_expose_ledger_storage_and_replay_gauges(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                namespace, server, calls, _ = self._gateway(profile)
                namespace['IDEMPOTENCY'].snapshot()
                storage = namespace['IDEMPOTENCY'].storage_stats()
                self.assertTrue(storage['available'])
                self.assertGreater(storage['page_count'], 0)
                self.assertEqual(storage['journal_mode'], 'wal')
                text = namespace['prometheus_metrics_text']()
                self.assertIn('thalamus_ready 1', text)
                self.assertIn('thalamus_storage_page_count', text)
                self.assertIn('thalamus_storage_freelist_count', text)
                self.assertIn('thalamus_response_replay_enabled 1', text)
                self.assertIn('thalamus_response_replay_key_present 1', text)
                self.assertIn('thalamus_exposure_micros 0', text)
                self.assertIn('thalamus_monitored_cost_micros 0', text)
                self.assertIn('thalamus_admission_active 0', text)
                self.assertIn('thalamus_circuit_open', text)
                self.assertIn('thalamus_storage_probe_ok', text)
                self.assertIn('thalamus_storage_degraded', text)
                self.assertNotIn('cd' * 32, text)
                if profile == 'mint':
                    status, headers, raw = self._get(server, '/metrics')
                    self.assertEqual(status, 200)
                    self.assertIn('text/plain', headers['content-type'])
                    self.assertIn(b'thalamus_request_states', raw)
                else:
                    self.assertTrue(namespace['METRICS_BACKEND'])
                    status, _, _ = self._get(server, '/metrics')
                    self.assertEqual(status, 404)

    def test_rendered_metrics_track_completion_delivery_replay_and_admission(self):
        namespace, server, calls, _ = self._gateway('mint')
        storage = namespace['IDEMPOTENCY'].storage_stats()
        self.assertTrue(storage['available'])
        payload = {'model': 'deepseek-flash', 'input': 'metrics roundtrip'}
        headers = {'Idempotency-Key': 'metrics-request-0001',
                   'x-session-id': 'metrics-session'}
        status, _, _ = self._post(server, payload, headers)
        self.assertEqual(status, 200)
        status, response_headers, _ = self._post(server, payload, headers)
        self.assertEqual(status, 200)
        self.assertEqual(response_headers.get('x-idempotency-replayed'), 'true')
        self.assertEqual(len(calls), 1)
        text = namespace['prometheus_metrics_text']()
        self.assertIn('thalamus_responses_total{outcome="success",status="200"} 1', text)
        self.assertIn('thalamus_responses_total{outcome="replay",status="200"} 1', text)
        self.assertIn('thalamus_inference_completed_total 1', text)
        self.assertIn('thalamus_response_delivery_total{delivered="true",replayed="false"} 1', text)
        self.assertIn('thalamus_response_delivery_total{delivered="true",replayed="true"} 1', text)
        self.assertIn('thalamus_replay_served_total 1', text)
        self.assertIn('thalamus_replay_estimated_avoided_micros_total', text)
        self.assertIn('thalamus_request_duration_seconds_bucket{outcome="success",le="+Inf"} 1', text)
        self.assertIn('thalamus_request_duration_seconds_count{outcome="replay"} 1', text)
        self.assertIn('thalamus_admission_active 0', text)
        self.assertIn('thalamus_admission_admitted_total 1', text)
        self.assertIn('thalamus_admission_rejected_total{reason="queue_full"} 0', text)
        self.assertIn('thalamus_monitored_cost_micros', text)
        self.assertIn('thalamus_attempts_by_model{model="deepseek-flash",settlement_state="settled"} 1', text)
        self.assertIn('thalamus_circuit_failures{model="deepseek-flash"} 0', text)
        self.assertIn('thalamus_circuit_open{model="deepseek-flash"} 0', text)
        self.assertNotIn('metrics roundtrip', text)

    def test_rendered_readyz_reports_replay_configuration_without_key_material(self):
        namespace, server, calls, _ = self._gateway('mint')
        ready, payload = namespace['readiness_state']()
        self.assertTrue(ready)
        replay = payload['response_replay']
        self.assertTrue(replay['enabled'])
        self.assertTrue(replay['key_present'])
        self.assertEqual(replay['retention_seconds'], 120.0)
        self.assertEqual(replay['store_limit_bytes'], 134217728)
        self.assertIn('expired_responses', payload)
        self.assertEqual(namespace['periodic_maintenance']()['purged_responses'], 0)
        self.assertNotIn('cd' * 32, json.dumps(payload))

    def test_rendered_denial_and_rejection_release_or_block_without_dispatch(self):
        namespace, server, calls, state = self._gateway('mint')
        original_policy = namespace['policy_call']
        denials = {'remaining': 1}

        def deny_once(call):
            if json.loads(call['prompt']).get('phase') == 'dispatch' and denials['remaining']:
                denials['remaining'] -= 1
                raise PermissionError('simulated policy denial')
            return original_policy(call)

        namespace['policy_call'] = deny_once
        payload = {'model': 'deepseek-flash', 'input': 'policy test'}
        headers = {'Idempotency-Key': 'request-policy-1', 'x-session-id': 'policy-session'}
        status, _, raw = self._post(server, payload, headers)
        self.assertEqual(status, 403)
        self.assertEqual(len(calls), 0)
        self.assertEqual(namespace['IDEMPOTENCY'].snapshot()['requests'].get('not_executed'), 1)
        self.assertEqual(namespace['IDEMPOTENCY'].snapshot()['exposure_micros'], 0)

        # A policy denial before dispatch is safe to retry with the same key.
        status, response_headers, _ = self._post(server, payload, headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(response_headers.get('x-idempotency-replayed'), 'false')

        # A known provider rejection is recorded and never redispatched.
        state['mode'] = 'rate_limit'
        rejected_payload = {'model': 'deepseek-flash', 'input': 'rejected'}
        rejected_headers = {'Idempotency-Key': 'request-reject-1',
                            'x-session-id': 'reject-session'}
        status, _, raw = self._post(server, rejected_payload, rejected_headers)
        self.assertEqual(status, 429)
        self.assertEqual(len(calls), 2)
        status, _, raw = self._post(server, rejected_payload, rejected_headers)
        self.assertEqual(status, 409)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'idempotency_request_rejected')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(len(calls), 2)

    def test_rendered_ephemeral_request_without_identity_is_not_ledgered(self):
        namespace, server, calls, _ = self._gateway('caue')
        status, response_headers, _ = self._post(
            server, {'model': 'deepseek-flash', 'input': 'ephemeral'},
            {'x-session-id': 'ephemeral-session'})
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        self.assertNotIn('x-idempotency-request-id', response_headers)
        snapshot = namespace['IDEMPOTENCY'].snapshot()
        self.assertEqual(snapshot['requests'], {})
        self.assertEqual(snapshot['exposure_micros'], 0)

    def test_rendered_opencode_session_is_ledgered_and_retry_safe(self):
        namespace, server, calls, _ = self._gateway('mint')
        headers = {
            'x-opencode-session-id': 'ses_opencode_rendered',
            'x-opencode-session': 'ses_opencode_rendered',
            'x-session-affinity': 'ses_opencode_rendered',
            'x-session-id': 'ses_opencode_rendered',
        }
        status, response_headers, _ = self._post(
            server, {'model': 'deepseek-flash', 'input': 'opencode governed'}, headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        self.assertIn('x-idempotency-request-id', response_headers)
        snapshot = namespace['IDEMPOTENCY'].snapshot()
        self.assertEqual(snapshot['requests'].get('completed'), 1)
        self.assertGreater(snapshot['exposure_micros'], 0)
        request_id = response_headers.get('x-idempotency-request-id')
        stored = namespace['IDEMPOTENCY'].lookup(request_id)
        self.assertEqual(stored['user_label'], 'mint-desktop')
        self.assertEqual(len(stored['session_hash']), 64)
        self.assertEqual(stored['attempts'][0]['route_class'], 'explicit')
        self.assertEqual(stored['attempts'][0]['attempt_index'], 1)
        # Byte-identical retry replays/refuses and must not dispatch again.
        retry_status, _, _ = self._post(
            server, {'model': 'deepseek-flash', 'input': 'opencode governed'}, headers)
        self.assertIn(retry_status, (200, 409))
        self.assertEqual(len(calls), 1)

    def test_rendered_policy_connection_refused_is_pre_dispatch_503_and_no_circuit_poison(self):
        namespace, server, calls, _ = self._gateway('mint')

        def refused(_call):
            raise ConnectionRefusedError(111, 'Connection refused')

        namespace['policy_call'] = refused
        headers = codex_headers(thread='thread-policy-refused', turn='turn-policy-refused')
        headers['x-session-id'] = 'thread-policy-refused'
        status, _, raw = self._post(
            server, {'model': 'deepseek-flash', 'input': 'must not dispatch'}, headers)
        self.assertEqual(status, 503)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'gateway_unavailable')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(calls, [])
        snapshot = namespace['IDEMPOTENCY'].snapshot()
        self.assertEqual(snapshot['requests'].get('not_executed'), 1)
        self.assertEqual(snapshot['exposure_micros'], 0)
        connection = sqlite3.connect(namespace['ROUTER'].database)
        try:
            state, failures = connection.execute(
                "SELECT state, failures FROM circuits WHERE model='deepseek-flash'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual((state, failures), ('closed', 0))

    def test_rendered_policy_call_retries_only_connection_refused(self):
        import uuid
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                namespace = {'__name__': 'test_gateway'}
                exec(compile(render(profile), profile, 'exec'), namespace)
                namespace['POLICY_RETRY_DELAYS'] = (0, 0)
                audit_id = str(uuid.uuid4())
                attempts = {'count': 0}

                class Reply:
                    status = 200

                    def read(self, _limit):
                        return json.dumps({
                            'decision': 'Allow',
                            'backend_content': json.dumps({'ok': True}),
                            'post_call': {
                                'status': 'Valid',
                                'executable_by_agent': True,
                                'schema_valid': True,
                                'audit_id': audit_id,
                            },
                        }).encode()

                class FakeConnection:
                    def __init__(self, *_args, **_kwargs):
                        pass

                    def request(self, *_args, **_kwargs):
                        attempts['count'] += 1
                        if attempts['count'] == 1:
                            raise ConnectionRefusedError(111, 'refused')

                    def getresponse(self):
                        return Reply()

                    def close(self):
                        pass

                with patch.object(namespace['http'].client, 'HTTPConnection', FakeConnection):
                    audit, outcome = namespace['policy_call']({'probe': True})
                self.assertEqual(audit, audit_id)
                self.assertEqual(outcome, {'ok': True})
                self.assertEqual(attempts['count'], 2)

                failing = {'count': 0}

                class AlwaysRefused(FakeConnection):
                    def request(self, *_args, **_kwargs):
                        failing['count'] += 1
                        raise ConnectionRefusedError(111, 'refused')

                with patch.object(namespace['http'].client, 'HTTPConnection', AlwaysRefused):
                    with self.assertRaises(ConnectionRefusedError):
                        namespace['policy_call']({'probe': True})
                self.assertEqual(failing['count'], namespace['POLICY_CONNECT_ATTEMPTS'])

                reset = {'count': 0}

                class ResetOnce(FakeConnection):
                    def request(self, *_args, **_kwargs):
                        reset['count'] += 1
                        raise ConnectionResetError(104, 'reset')

                with patch.object(namespace['http'].client, 'HTTPConnection', ResetOnce):
                    with self.assertRaises(ConnectionResetError):
                        namespace['policy_call']({'probe': True})
                self.assertEqual(reset['count'], 1)

    def test_rendered_exposure_cap_denies_before_dispatch(self):
        namespace, server, calls, _ = self._gateway(
            'mint', THALAMUS_EXPOSURE_CAP_MICROS='1',
            THALAMUS_EXPOSURE_CAP_PERIOD='total')
        status, _, raw = self._post(
            server, {'model': 'deepseek-flash', 'input': 'expensive'},
            {'Idempotency-Key': 'request-cap-0001', 'x-session-id': 'cap-session'})
        self.assertEqual(status, 403)
        error = json.loads(raw)['error']
        self.assertEqual(error['reason'], 'exposure_budget_denied')
        self.assertEqual(error['category'], 'quota')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(len(calls), 0)
        self.assertEqual(namespace['IDEMPOTENCY'].snapshot()['requests'].get('not_executed'), 1)
        # Local pre-dispatch budget failure did not dispatch; the key is free to retry.
        status, _, raw = self._post(
            server, {'model': 'deepseek-flash', 'input': 'expensive'},
            {'Idempotency-Key': 'request-cap-0001', 'x-session-id': 'cap-session'})
        self.assertEqual(status, 403)
        self.assertEqual(len(calls), 0)


if __name__ == '__main__':
    unittest.main()
