import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "export-thalamus-operational-cost.py"
spec = importlib.util.spec_from_file_location("thalamus_operational_cost", SCRIPT)
thalamus_cost = importlib.util.module_from_spec(spec)
spec.loader.exec_module(thalamus_cost)

ROUTER_DIR = Path(__file__).resolve().parents[2] / "infra" / "llm-gateway" / "desktop-router"
sys.path.insert(0, str(ROUTER_DIR))
from request_ledger import RequestLedger, request_fingerprint  # noqa: E402
from router import RouteResult  # noqa: E402


def make_db(path):
    ledger = RequestLedger(path)

    def body(text):
        return json.dumps({'model': 'deepseek-flash', 'input': text}).encode()

    def started(key, tenant, client, now, text, user=None, session_hash=None):
        req = json.loads(body(text))
        admission = ledger.begin(tenant, client, 'explicit:' + key,
                                 request_fingerprint('/responses', req),
                                 key_source='header', user=user,
                                 session_hash=session_hash, now=now)
        return admission

    # 1. completed + delivered
    a = started('request-0001', 'rbx', 'mint', 1000, 'delivered',
                user='user-a', session_hash='a' * 64)
    ledger.reserve_attempt(a.request_id, a.owner, 'rbx', 'att-1', 'deepseek-flash',
                           body('delivered'), 'route-1', route_class='general',
                           classifier_source='rules', attempt_index=1, now=1001)
    ledger.mark_dispatch_started(a.request_id, 'att-1', a.owner, now=1002)
    ledger.settle_attempt(a.request_id, 'att-1', a.owner, 200,
                          {'monitored_cost_micros': 500, 'monitored_cost_currency': 'USD',
                           'cost_basis': 'test-tariff'}, provider_status=200, now=1003)
    ledger.finish_result(a.request_id, a.owner,
                         RouteResult(200, 'application/json', b'{"ok":true}'), now=1004)
    ledger.record_delivery(a.request_id, True, now=1005)
    ledger.record_delivery(a.request_id, True, replayed=True, now=1006)

    # 2. completed but client never received it
    b = started('request-0002', 'rbx', 'mint', 1100, 'not delivered',
                user='user-b', session_hash='b' * 64)
    ledger.reserve_attempt(b.request_id, b.owner, 'rbx', 'att-2', 'gpt-6-luna',
                           body('not delivered'), 'route-2', route_class='affinity',
                           classifier_source='rules', attempt_index=1, now=1101)
    ledger.mark_dispatch_started(b.request_id, 'att-2', b.owner, now=1102)
    ledger.settle_attempt(b.request_id, 'att-2', b.owner, 200,
                          {'monitored_cost_micros': 300, 'monitored_cost_currency': 'USD'},
                          provider_status=200, now=1103)
    ledger.finish_result(b.request_id, b.owner,
                         RouteResult(200, 'application/json', b'{"ok":true}'), now=1104)

    # 3. dispatched outcome unknown
    c = started('request-0003', 'rbx', 'caue', 1200, 'unknown outcome')
    ledger.reserve_attempt(c.request_id, c.owner, 'rbx', 'att-3', 'deepseek-flash',
                           body('unknown outcome'), 'route-3', now=1201)
    ledger.mark_dispatch_started(c.request_id, 'att-3', c.owner, now=1202)
    ledger.settle_attempt(c.request_id, 'att-3', c.owner, 502, error=True,
                          provider_status=502, now=1203)
    ledger.finish_result(c.request_id, c.owner,
                         RouteResult(502, 'application/json', b''), now=1204)

    # 4. rejected attempt followed by successful fallback; delivered
    d = started('request-0004', 'rbx', 'mint', 1300, 'fallback')
    ledger.reserve_attempt(d.request_id, d.owner, 'rbx', 'att-4a', 'gpt-6-luna',
                           body('fallback'), 'route-4', route_class='general',
                           classifier_source='rules', attempt_index=1, now=1301)
    ledger.mark_dispatch_started(d.request_id, 'att-4a', d.owner, now=1302)
    ledger.settle_attempt(d.request_id, 'att-4a', d.owner, 429, error=False,
                          provider_status=429, now=1303)
    ledger.reserve_attempt(d.request_id, d.owner, 'rbx', 'att-4b', 'deepseek-flash',
                           body('fallback'), 'route-4', route_class='affinity_fallback',
                           classifier_source='mistral', attempt_index=2, now=1304)
    ledger.mark_dispatch_started(d.request_id, 'att-4b', d.owner, now=1305)
    ledger.settle_attempt(d.request_id, 'att-4b', d.owner, 200,
                          {'monitored_cost_micros': 100, 'monitored_cost_currency': 'USD'},
                          provider_status=200, now=1306)
    ledger.finish_result(d.request_id, d.owner,
                         RouteResult(200, 'application/json', b'{"ok":true}'), now=1307)
    ledger.record_delivery(d.request_id, True, now=1308)
    ledger.set_limits({'*': {'limit_micros': 10_000_000, 'period': 'month'}})


class ThalamusOperationalCostExportTests(unittest.TestCase):
    def test_exports_costs_delivery_and_audit_with_canonical_vocabulary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'routes.sqlite'
            make_db(db)
            doc = thalamus_cost.export(db, now='2027-01-02T00:00:00Z')
        self.assertEqual(doc['schema'], 'rbx.finops.thalamus-operational-ledger.v1')
        summary = doc['summary']
        self.assertEqual(summary['requests'], 4)
        self.assertEqual(summary['attempts'], 5)
        self.assertEqual(summary['monitored_cost_micros_total'], 900)
        self.assertGreater(summary['reserved_exposure_micros_total'], 0)
        self.assertEqual(summary['fallback_requests'], 1)
        self.assertEqual(summary['retry_requests'], 1)
        self.assertEqual(summary['unknown_outcome_requests'], 1)
        self.assertEqual(summary['completed_not_delivered_requests'], 1)
        self.assertIsNone(summary['billed_cost_micros_total'])
        self.assertIsNone(summary['reconciled_cost_micros_total'])
        self.assertIsNone(summary['billing_variance_micros_total'])
        self.assertIsNone(summary['paid_amount_micros_total'])
        self.assertEqual(doc['measures']['reconciliation_status'], 'unreconciled')
        self.assertIsNone(doc['measures']['budget_limit_micros'])
        self.assertIsNone(doc['measures']['billed_cost_micros'])
        self.assertIsNone(doc['measures']['reconciled_cost_micros'])
        self.assertIsNone(doc['measures']['paid_amount_micros'])
        self.assertEqual(doc['measures']['exposure_caps'][0]['kind'],
                         'exposure_cap_not_budget_authorization')
        by_model = {(item['client'], item['model']): item
                    for item in doc['by_tenant_client_model']}
        self.assertEqual(by_model[('mint', 'deepseek-flash')]['monitored_cost_micros'], 600)
        self.assertEqual(by_model[('mint', 'gpt-6-luna')]['monitored_cost_micros'], 300)
        self.assertEqual(by_model[('caue', 'deepseek-flash')]['unknown_attempts'], 1)
        kinds = {item['kind'] for item in doc['anomalies']}
        self.assertIn('unknown_outcome', kinds)
        self.assertIn('completed_not_delivered', kinds)
        self.assertIn('unresolved_exposure', kinds)
        first = doc['records'][0]
        self.assertEqual(first['user_label'], 'user-a')
        self.assertEqual(first['session_hash'], 'a' * 64)
        self.assertEqual(first['attempts'][0]['route_class'], 'general')
        self.assertEqual(first['attempts'][0]['classifier_source'], 'rules')
        self.assertEqual(first['attempts'][0]['attempt_index'], 1)
        fallback = [r for r in doc['records'] if r['fallback']][0]
        self.assertEqual([a['route_class'] for a in fallback['attempts']],
                         ['general', 'affinity_fallback'])
        self.assertEqual({a['attempt_index'] for a in fallback['attempts']}, {1, 2})
        users = {(item['client'], item['user_label']): item
                 for item in doc['by_tenant_user']}
        self.assertEqual(users[('mint', 'user-a')]['monitored_cost_micros'], 500)
        self.assertEqual(users[('mint', 'user-b')]['completed_not_delivered'], 1)
        tasks = {(item['user_label'], item['session_hash'], item['route_class']): item
                 for item in doc['by_session_task']}
        self.assertEqual(tasks[('user-a', 'a' * 64, 'general')]['monitored_cost_micros'], 500)
        self.assertEqual(tasks[('user-b', 'b' * 64, 'affinity')]['monitored_cost_micros'], 300)
        self.assertNotIn('input', json.dumps(doc))
        self.assertIn('session_hash', doc['source']['session_attribution'])
        self.assertEqual(by_model[('mint', 'deepseek-flash')]['provider'], 'deepseek')
        self.assertEqual(by_model[('mint', 'gpt-6-luna')]['provider'], 'openai')
        providers = {(item['provider'], item['model']): item
                     for item in doc['by_tenant_provider_model']}
        self.assertEqual(providers[('deepseek', 'deepseek-flash')]['monitored_cost_micros'], 600)
        self.assertEqual(providers[('openai', 'gpt-6-luna')]['monitored_cost_micros'], 300)
        self.assertEqual(providers[('deepseek', 'deepseek-flash')]['attempts'], 3)
        self.assertEqual(doc['summary']['delivery_attempts_total'], 3)
        self.assertEqual(doc['summary']['estimated_replay_requests'], 1)
        self.assertEqual(doc['summary']['estimated_replay_deliveries'], 1)
        self.assertEqual(doc['summary']['estimated_replay_avoided_monitored_cost_micros'], 500)
        self.assertIsNone(doc['summary']['billed_cost_micros_total'])
        self.assertIsNone(doc['summary']['reconciled_cost_micros_total'])

    def test_provider_classifier_exposure_cap_and_replay_estimates(self):
        import datetime as dt
        t0 = dt.datetime(2027, 1, 2, 12, tzinfo=dt.timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'routes.sqlite'
            ledger = RequestLedger(db)
            ledger.set_limits({'*': {'limit_micros': 100_000_000, 'period': 'month'},
                               'rbx': {'limit_micros': 100_000_000, 'period': 'month'}})

            def start(key, model, text):
                req = {'model': model, 'input': text}
                raw = json.dumps(req).encode()
                adm = ledger.begin('rbx', 'mint', 'explicit:' + key,
                                   request_fingerprint('/responses', req),
                                   key_source='header', user='user-x',
                                   session_hash='c' * 64, now=t0)
                return adm, raw

            # Request with a classifier attempt and an execution attempt.
            b, raw_b = start('req-b', 'thalamus-auto', 'classify and execute')
            ledger.reserve_attempt(b.request_id, b.owner, 'rbx', 'cls-1',
                                   'mistral-5-nano', raw_b, 'route-b',
                                   route_class='classifier', attempt_index=1, now=t0 + 1)
            ledger.mark_dispatch_started(b.request_id, 'cls-1', b.owner, now=t0 + 2)
            ledger.settle_attempt(b.request_id, 'cls-1', b.owner, 200,
                                  {'monitored_cost_micros': 100}, provider_status=200,
                                  now=t0 + 3)
            ledger.reserve_attempt(b.request_id, b.owner, 'rbx', 'exec-1',
                                   'gpt-6-luna', raw_b, 'route-b',
                                   route_class='affinity', classifier_source='mistral',
                                   attempt_index=1, now=t0 + 4)
            ledger.mark_dispatch_started(b.request_id, 'exec-1', b.owner, now=t0 + 5)
            ledger.settle_attempt(b.request_id, 'exec-1', b.owner, 200,
                                  {'monitored_cost_micros': 700,
                                   'input_tokens': 1000, 'output_tokens': 50,
                                   'cached_input_tokens': 800, 'cache_write_tokens': 200,
                                   'total_tokens': 1050,
                                   'cost_basis': 'openai-standard-2026-12-29',
                                   'monitored_cost_tariff': 'openai-standard-2026-12-29'}, provider_status=200,
                                  now=t0 + 6)
            ledger.finish_result(b.request_id, b.owner,
                                 RouteResult(200, 'application/json', b'{"ok":true}'),
                                 now=t0 + 7)
            ledger.record_delivery(b.request_id, True, now=t0 + 8)
            ledger.record_delivery(b.request_id, True, replayed=True, now=t0 + 9)
            doc = thalamus_cost.export(db, until='2027-01-02T23:59:59Z')
        summary = doc['summary']
        self.assertEqual(summary['monitored_cost_micros_total'], 800)
        self.assertEqual(summary['classifier_attempts'], 1)
        self.assertEqual(summary['classifier_monitored_cost_micros'], 100)
        self.assertEqual(summary['classifier_cost_share_of_monitored'], 0.125)
        self.assertEqual(summary['classifier_attempts_by_model'],
                         [{'model': 'mistral-5-nano', 'attempts': 1,
                           'monitored_cost_micros': 100}])
        self.assertEqual(summary['execution_attempts_by_classifier_source'],
                         {'mistral': 1})
        self.assertEqual(summary['execution_cost_by_classifier_source_micros'],
                         {'mistral': 700})
        providers = {item['model']: item['provider']
                     for item in doc['by_tenant_provider_model']}
        self.assertEqual(providers['mistral-5-nano'], 'mistral')
        self.assertEqual(providers['gpt-6-luna'], 'openai')
        self.assertEqual(summary['estimated_replay_requests'], 1)
        self.assertEqual(summary['estimated_replay_avoided_monitored_cost_micros'], 800)
        caps = {item['scope']: item for item in doc['measures']['exposure_caps']}
        self.assertEqual(caps['*']['used_micros'], 800)
        self.assertEqual(caps['rbx']['used_micros'], 800)
        self.assertAlmostEqual(caps['*']['utilization_ratio'], 800 / 100_000_000)
        self.assertEqual(caps['*']['kind'], 'exposure_cap_not_budget_authorization')
        execution = [a for r in doc['records'] for a in r['attempts']
                     if a['attempt_id'] == 'exec-1'][0]
        self.assertEqual(execution['observed_usage'], {
            'input_tokens': 1000, 'output_tokens': 50,
            'cached_input_tokens': 800, 'cache_write_tokens': 200,
            'cost_basis': 'openai-standard-2026-12-29',
            'monitored_cost_tariff': 'openai-standard-2026-12-29',
        })

    def test_time_window_filter_and_invalid_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'routes.sqlite'
            make_db(db)
            doc = thalamus_cost.export(
                db, since='1970-01-01T00:17:00Z', until='1970-01-01T00:21:00Z')
            self.assertEqual(doc['summary']['requests'], 2)
            with self.assertRaises(ValueError):
                thalamus_cost.export(db, since='not-a-time')
            with sqlite3.connect(db) as conn:
                conn.execute('DROP TABLE request_attempts')
            with self.assertRaises(ValueError):
                thalamus_cost.export(db)


if __name__ == '__main__':
    unittest.main()
