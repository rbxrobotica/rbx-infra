import contextlib
import http.client
import http.server
import json
import os
import threading
import time
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from router import (AUTO, DEEPSEEK, LUNA, MISTRAL, CIRCUIT_OPEN, UNKNOWN_OUTCOME,
                    CircuitBreaker, GatewayDenied, ProviderResponse, RouteState,
                    classify, cost_observation, error_body, policy_denied,
                    route_request, semantic_classify)
from render import render


def ok(model):
    return 200, 'application/json', json.dumps({'id': 'resp_' + model, 'output': [{'id':'msg_' + model}]}).encode()


class RouterTests(unittest.TestCase):
    def test_error_messages_are_actionable_and_keep_machine_fields(self):
        cases = {
            'local_admission_queue_full': ('retry', 'no provider request was sent'),
            'budget_denied': ('budget', 'no provider request was sent'),
            'institutional_quota_denied': ('quota', 'operator'),
            'provider_quota_exhausted': ('quota', 'operator'),
            'provider_rate_limited': ('retry', 'retry-after'),
            'provider_outcome_unknown': ('do not resend', 'correlation_id'),
            'circuit_open': ('retry later', 'no provider request was sent'),
            'idempotency_request_in_progress': ('same request', 'no duplicate'),
            'idempotency_response_unavailable': ('new request', 'expired'),
            'idempotency_key_conflict': ('new idempotency key', 'different payload'),
            'auth_required': ('token', 'thalamus-client-doctor'),
            'gateway_unavailable': ('retry later', 'no provider request was sent'),
        }
        for reason, required in cases.items():
            with self.subTest(reason=reason):
                payload = json.loads(error_body(
                    429 if reason.startswith('local_admission') else 409,
                    reason, source='local', phase='admission',
                    retryable=True, correlation_id='corr-12345678'))
                error = payload['error']
                self.assertEqual(error['reason'], reason)
                self.assertEqual(error['code'], reason)
                self.assertEqual(error['correlation_id'], 'corr-12345678')
                message = error['message'].lower()
                for fragment in required:
                    self.assertIn(fragment, message)

    def test_classification(self):
        self.assertEqual(classify('Classifique estes registros'), 'bounded')
        self.assertEqual(classify('Resuma este bug de Kubernetes'), 'engineering')
        self.assertEqual(classify('Bom dia'), 'general')
        self.assertEqual(classify('Investigue a inflação e o PIB'), 'economics')
        self.assertEqual(classify('Faça pesquisa de mercado dos concorrentes'), 'market_research')
        self.assertEqual(classify('Otimize a logística e estoques'), 'logistics')

    def test_quota_fallback_and_affinity(self):
        state = RouteState()
        seen = []
        def execute(model, req, meta):
            seen.append((model, req, meta))
            return (429, 'application/json', b'') if model == LUNA else ok(model)
        req = {'model':AUTO, 'input':'Classifique estes registros', 'reasoning':{'effort':'max'}}
        self.assertEqual(route_request(req, 'thread-1', {DEEPSEEK,LUNA}, state, execute)[0], 200)
        self.assertEqual([x[0] for x in seen], [LUNA,DEEPSEEK])
        self.assertEqual(seen[0][2]['route_id'], seen[1][2]['route_id'])
        self.assertEqual(seen[1][2]['attempt'], 2)
        self.assertEqual(seen[1][1]['reasoning']['effort'], 'high')
        seen.clear()
        req['previous_response_id'] = 'resp_' + DEEPSEEK
        self.assertEqual(route_request(req, 'thread-1', {DEEPSEEK,LUNA}, state, execute)[0], 200)
        self.assertEqual([x[0] for x in seen], [DEEPSEEK])

    def test_pinned_error_never_replays_foreign_state(self):
        state = RouteState()
        route_request({'model':AUTO,'input':'Corrija bug'}, 'thread-2', {DEEPSEEK,LUNA}, state, lambda m, *_: ok(m))
        seen=[]
        def limited(model,*_):
            seen.append(model)
            return 429,'application/json',b''
        self.assertEqual(route_request({'model':AUTO,'previous_response_id':'resp_'+DEEPSEEK}, 'thread-2', {DEEPSEEK,LUNA}, state, limited)[0],429)
        self.assertEqual(seen,[DEEPSEEK])
        with self.assertRaises(PermissionError):
            route_request({'model':AUTO,'previous_response_id':'foreign'}, None, {DEEPSEEK,LUNA}, RouteState(), limited)

    def test_mistral_usage_uses_official_tariff_snapshot(self):
        data = json.dumps({
            'choices': [{'message': {'content': 'bounded'}}],
            'usage': {
                'prompt_tokens': 1000000,
                'completion_tokens': 100000,
                'prompt_tokens_details': {'cached_tokens': 200000},
            },
        }).encode()
        observed = cost_observation(data, 'application/json', MISTRAL)
        self.assertEqual(observed['input_tokens'], 1000000)
        self.assertEqual(observed['cached_input_tokens'], 200000)
        self.assertEqual(observed['output_tokens'], 100000)
        self.assertEqual(observed['cost_basis'], 'mistral-standard-2026-12-31')
        self.assertEqual(observed['monitored_cost_micros'], 116500)
        self.assertEqual(observed['monitored_cost_tariff'], 'mistral-standard-2026-12-31')
        responses_data = json.dumps({
            'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'general'}]}],
            'usage': {'input_tokens': 1000, 'output_tokens': 200,
                      'input_tokens_details': {'cached_tokens': 100}},
        }).encode()
        responses_observed = cost_observation(
            responses_data, 'application/json', MISTRAL)
        self.assertEqual(responses_observed['input_tokens'], 1000)
        self.assertEqual(responses_observed['cached_input_tokens'], 100)
        self.assertEqual(responses_observed['output_tokens'], 200)
        self.assertEqual(responses_observed['monitored_cost_micros'], 156)

    def test_automatic_effort_for_complex_tasks(self):
        from router import normalized
        self.assertEqual(normalized({'input':'Analise incidente de produção','reasoning':{'effort':'low'}}, LUNA)['reasoning']['effort'],'high')
        self.assertEqual(normalized({'input':'Responda OK','reasoning':{'effort':'low'}}, DEEPSEEK)['reasoning']['effort'],'low')

    def test_desktop_correlation_variants(self):
        from router import desktop_thread
        self.assertEqual(desktop_thread({'session-id':'thread-1'}),'thread-1')
        self.assertEqual(desktop_thread({'thread-id':'thread-2'}),'thread-2')
        self.assertEqual(desktop_thread({'x-codex-turn-metadata':'{"thread_id":"thread-3"}'}),'thread-3')
        self.assertEqual(desktop_thread({'x-opencode-session-id':'ses_opencode_1'}),'ses_opencode_1')
        self.assertIsNone(desktop_thread({'x-codex-turn-metadata':'{"turn_id":"turn-4"}'}))
        # Parent and child can share the session header while having distinct
        # thread metadata. They must reserve independent conversations.
        parent = {'session-id':'parent', 'x-codex-turn-metadata':'{"thread_id":"parent"}'}
        child = {'session-id':'parent', 'x-codex-turn-metadata':'{"thread_id":"child"}'}
        self.assertEqual(desktop_thread(parent), 'parent')
        self.assertEqual(desktop_thread(child), 'child')
        self.assertEqual(desktop_thread({'session-id':'parent', 'x-codex-turn-metadata':'invalid'}), 'parent')
        # Multiple children of one parent remain isolated by their own thread_id.
        children = [
            {'session-id':'parent', 'x-codex-turn-metadata':json.dumps({'thread_id':f'child-{n}'})}
            for n in range(3)
        ]
        self.assertEqual([desktop_thread(item) for item in children],
                         ['child-0', 'child-1', 'child-2'])
        # OpenCode session affinity is also a supported conversation header.
        self.assertEqual(desktop_thread({'x-session-affinity':'ses_affinity_1'}), 'ses_affinity_1')
        # Metadata up to the ledger limit is accepted (was silently truncated at 4096).
        padded = {'thread_id': 'thread-long-meta', 'padding': 'x' * 5000}
        self.assertEqual(desktop_thread({'x-codex-turn-metadata': json.dumps(padded)}),
                         'thread-long-meta')


    def test_codex_app_receipts_do_not_create_false_continuation(self):
        receipt = {'type':'function_call_output','namespace':'codex_app','name':'create_thread',
                   'id':'fco_receipt','output':'<codex_delegation><source_thread_id>source-1</source_thread_id><input>Contexto isolado</input></codex_delegation>'}
        user = {'type':'message','role':'user','content':'Responda OK'}
        req = {'model':AUTO,'input':[receipt,user]}
        seen = []
        code, *_ = route_request(req, None, {DEEPSEEK,LUNA}, RouteState(),
                                 lambda model,payload,_: seen.append(payload) or ok(model))
        self.assertEqual(code,200)
        self.assertEqual(seen[0]['input'],[{'type':'message','role':'user','content':[{'type':'input_text','text':'Contexto isolado'}]},user])
        for foreign in (dict(receipt, call_id='call_actual'), dict(receipt, namespace='other'), dict(receipt, output='malformed')):
            with self.assertRaises(PermissionError):
                route_request(dict(req, input=[foreign,user]), None, {DEEPSEEK,LUNA}, RouteState(),
                              lambda *_: self.fail('provider state must not be replayed'))

    def test_missing_key_no_call_or_cost(self):
        seen=[]
        self.assertEqual(route_request({'model':AUTO,'input':'Classifique'},'thread-3',{DEEPSEEK},RouteState(),lambda m,*_:seen.append(m) or ok(m))[0],200)
        self.assertEqual(seen,[DEEPSEEK])
        self.assertEqual(route_request({'model':AUTO,'input':'x'},None,set(),RouteState(),lambda *_:self.fail('upstream called'))[0],503)

    def test_denial_and_nonretryable(self):
        for error in (400,401,403):
            seen=[]
            code,*_=route_request({'model':AUTO,'input':'x'},'thread-4',{DEEPSEEK,LUNA},RouteState(),lambda m,*_:seen.append(m) or (error,'application/json',b''))
            self.assertEqual(code,error)
            self.assertEqual(seen,[DEEPSEEK])
        with self.assertRaises(PermissionError):
            route_request({'model':'deepseek-v4-pro'},None,{DEEPSEEK,LUNA},RouteState(),lambda *_:self.fail('upstream called'))

    def test_durable_affinity_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'affinity.sqlite')
            initial = RouteState(database)
            req = {'model': AUTO, 'input': 'Classifique registros'}
            self.assertEqual(route_request(req, 'thread', {DEEPSEEK,LUNA}, initial, lambda m,*_: ok(m))[0], 200)
            restored = RouteState(database)
            continuation = {'model': AUTO, 'previous_response_id': 'resp_' + LUNA, 'input': 'Continue'}
            seen = []
            self.assertEqual(route_request(continuation, 'thread', {DEEPSEEK,LUNA}, restored, lambda m,*_: seen.append(m) or ok(m), lambda *_: self.fail('classifier reran'))[0], 200)
            self.assertEqual(seen, [LUNA])
            with self.assertRaises(PermissionError):
                restored.remember(['thread:thread'], DEEPSEEK, {})

    def test_completed_text_fallback_and_durable_retirement(self):
        def message(role, text, ident=None):
            item = {'type': 'message', 'role': role, 'content': text}
            if ident:
                item['id'] = ident
            return item
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'affinity.sqlite')
            origin = RouteState(database)
            route_request({'model': AUTO, 'input': 'Classifique'}, 'thread', {DEEPSEEK,LUNA}, origin, lambda m,*_: ok(m))
            reasoning = {'type':'reasoning','id':'reason-old','encrypted_content':'opaque'}
            origin.remember(['item:reason-old'], LUNA, {})
            history = [message('user','Classifique'), reasoning, message('assistant','Resposta','msg_'+LUNA), message('user','Continue')]
            seen = []
            def execute(model, payload, details):
                seen.append((model,payload,details))
                return (429,'application/json',b'') if model == LUNA else ok(model)
            request = {'model':AUTO,'input':history}
            self.assertEqual(route_request(request,'thread',{DEEPSEEK,LUNA},origin,execute)[0],200)
            self.assertEqual([v[0] for v in seen],[LUNA,DEEPSEEK])
            self.assertEqual(seen[1][2]['route_class'],'affinity_fallback')
            self.assertEqual(seen[1][2]['fallback_from'],LUNA)
            self.assertEqual(seen[1][2]['fallback_status'],429)
            self.assertEqual(seen[0][2]['route_id'],seen[1][2]['route_id'])
            self.assertNotIn('opaque',json.dumps(seen[1][1]))
            self.assertNotIn('msg_'+LUNA,json.dumps(seen[1][1]))
            restarted = RouteState(database)
            self.assertEqual(restarted.lookup(['thread:thread']),{DEEPSEEK})
            self.assertEqual(restarted.lookup(['item:reason-old']),{LUNA})
            new_reason = {'type':'reasoning','id':'reason-new','encrypted_content':'new-provider-state'}
            restarted.remember(['item:reason-new'],DEEPSEEK,{})
            continued = dict(request,input=history+[new_reason,message('assistant','Nova resposta','msg_'+DEEPSEEK),message('user','Outra')])
            seen.clear()
            self.assertEqual(route_request(continued,'thread',{DEEPSEEK,LUNA},restarted,execute)[0],200)
            self.assertEqual([v[0] for v in seen],[DEEPSEEK])
            self.assertIn('new-provider-state',json.dumps(seen[0][1]))
            self.assertNotIn('reason-old',json.dumps(seen[0][1]))
            changed = dict(reasoning,encrypted_content='changed')
            with self.assertRaises(PermissionError):
                route_request(dict(request,input=[history[0],changed,*history[2:]]),'thread',{DEEPSEEK,LUNA},restarted,execute)

    def test_fallback_refuses_pending_tools_and_foreign_reference(self):
        state = RouteState()
        route_request({'model':AUTO,'input':'Classifique'},'thread',{DEEPSEEK,LUNA},state,lambda m,*_:ok(m))
        user = {'type':'message','role':'user','content':'Continue'}
        assistant = {'type':'message','role':'assistant','content':'OK'}
        for req in ({'input':[assistant,{'type':'function_call','call_id':'x'},user]},
                    {'input':[assistant,user],'previous_response_id':'resp_'+LUNA},
                    {'input':[assistant,{'type':'reasoning','id':'pending'},user]},
                    {'input':[assistant,user],'unknown_provider_state':'opaque'}):
            seen=[]
            self.assertEqual(route_request(dict(req,model=AUTO),'thread',{DEEPSEEK,LUNA},state,
                             lambda m,*_:seen.append(m) or (429,'application/json',b''))[0],429)
            self.assertEqual(seen,[LUNA])

    def test_cross_instance_callback_and_route_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory)/'db.sqlite')
            a,b = RouteState(database),RouteState(database)
            metadata = {'model': LUNA,'phase':'dispatch','request':'nonce'}
            expected = a.callback_register(metadata,None)
            with self.assertRaises(PermissionError):
                b.callback_consume(dict(metadata,model=DEEPSEEK),'audit')
            self.assertEqual(b.callback_consume(metadata,'audit'),expected)
            with self.assertRaises(PermissionError):
                b.callback_consume(metadata,'second')
            self.assertFalse(a.callback_verified('nonce','wrong',expected))
            self.assertTrue(a.callback_verified('nonce','audit',expected))
            a.callback_forget('nonce')
            self.assertFalse(b.callback_verified('nonce','audit',expected))
            with a.reserve(['thread:x']) as reserved:
                self.assertTrue(reserved)
                with b.reserve(['thread:x']) as other:
                    self.assertFalse(other)
            with b.reserve(['thread:x']) as other:
                self.assertTrue(other)

    def test_cross_replica_immediate_busy_does_not_self_deadlock_waiter(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'db.sqlite')
            holder, waiter = RouteState(database), RouteState(database)
            held = holder.reserve_scope('thread:shared', tenant='rbx', timeout=0,
                                        deadline=time.monotonic() + 5, immediate=True)
            self.assertTrue(held.__enter__())
            try:
                with contextlib.ExitStack() as stack:
                    first = stack.enter_context(waiter.reserve_scope(
                        'thread:shared', tenant='rbx', timeout=0,
                        deadline=time.monotonic() + 5, immediate=True))
                    self.assertFalse(first)
                    self.assertEqual(first.reason, 'busy')
                    # The failed immediate acquisition must not leave the
                    # waiter's local active set held while its context stays
                    # on the caller's ExitStack. Release the remote holder and
                    # verify the queued acquisition proceeds promptly.
                    held.__exit__(None, None, None)
                    started = time.monotonic()
                    second = stack.enter_context(waiter.reserve_scope(
                        'thread:shared', tenant='rbx', timeout=2,
                        deadline=time.monotonic() + 2))
                    self.assertTrue(second)
                    self.assertLess(time.monotonic() - started, 0.5)
            finally:
                try:
                    held.__exit__(None, None, None)
                except Exception:
                    pass

    def test_classifier_priority_and_fallback(self):
        for failing, expected in ((set(), MISTRAL), ({MISTRAL}, LUNA), ({MISTRAL,LUNA}, 'rules')):
            seen = []
            def execute(model, payload, details):
                seen.append(model)
                self.assertEqual(details['route_id'], 'route')
                if model in failing:
                    return 429, 'application/json', b''
                message = json.dumps({'class': 'bounded'})
                doc = {'choices': [{'message': {'content': message}}]} if model == MISTRAL else {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': message}]}]}
                return 200, 'application/json', json.dumps(doc).encode()
            self.assertEqual(semantic_classify('Classifique', {MISTRAL,LUNA}, execute, 'route'), ('bounded', expected))
            self.assertEqual(seen, [MISTRAL] if expected == MISTRAL else [MISTRAL,LUNA])

    def test_classifier_never_runs_for_affinity(self):
        state = RouteState()
        req = {'model': AUTO, 'input': 'hello'}
        route_request(req, 'thread', {DEEPSEEK,LUNA}, state, lambda m,*_: ok(m), lambda *_: ('general', MISTRAL))
        route_request(req, 'thread', {DEEPSEEK,LUNA}, state, lambda m,*_: ok(m), lambda *_: self.fail('classifier reran'))

    def test_rendered_cross_instance_dispatch_and_release(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'THALAMUS_AFFINITY_DB': str(Path(tmp) / 'routes.sqlite')}):
                    primary, sibling = {'__name__': 'test_gateway'}, {'__name__': 'test_gateway'}
                    for ns in (primary, sibling):
                        exec(compile(render(profile), profile, 'exec'), ns)
                phases = []
                def policy(call):
                    metadata = json.loads(call['prompt'])
                    phases.append(metadata['phase'])
                    audit = 'audit-' + metadata['phase']
                    req = {'model': metadata['model'], 'messages': [{'role': 'user', 'content': call['prompt']}]}
                    result = sibling['backend'](req, audit)
                    with self.assertRaises(PermissionError):
                        sibling['backend'](req, audit)
                    return audit, json.loads(result['choices'][0]['message']['content'])
                primary['policy_call'] = policy
                primary['forward'] = lambda path, body: (200, 'application/json',
                    json.dumps({'id': 'r', 'output': [], 'usage': {'total_tokens': 12}}).encode())
                self.assertEqual(primary['mediate']('/responses', json.dumps({'model': DEEPSEEK, 'input': 'x'}).encode())[0], 200)
                self.assertEqual(phases, ['dispatch', 'release'])

    def test_rendered_gateways_audit_each_attempt(self):
        for profile in ('mint','caue'):
            ns={'__name__':'test_gateway'}
            exec(compile(render(profile),profile,'exec'),ns)
            with patch.object(Path,'is_file',return_value=True):
                with self.assertRaises(PermissionError):
                    ns['mediate']('/responses',json.dumps({'model':MISTRAL,'input':'x'}).encode(),'t')
                seen=[]
                # Verify exact real mediate_fixed path, not just pure ranking.
                def phase(metadata, payload=None, result=None):
                    seen.append((metadata, result))
                    if payload is not None:
                        return 'dispatch',lambda: (429,'application/json',b'') if metadata['model'] in (MISTRAL,LUNA) else (
                            200,'application/json',json.dumps({'id':'r','output':[], 'usage':{'total_tokens':12}}).encode())
                    return 'release',None
                ns['check_phase']=phase
                result=ns['mediate']('/responses',json.dumps({'model':AUTO,'input':'Classifique registros'}).encode(),'t')
                self.assertEqual(result[0],200)
                self.assertEqual([v[0]['model'] for v in seen],[MISTRAL,MISTRAL,LUNA,LUNA,DEEPSEEK,DEEPSEEK])
                self.assertEqual([v[0]['phase'] for v in seen],['dispatch','release'] * 3)
                self.assertEqual(len({v[0]['route_id'] for v in seen}),1)
                self.assertEqual(seen[1][1]['classifier_result'],'failed')
                self.assertEqual(seen[3][1]['provider_status'],429)
                self.assertEqual(seen[4][0]['classifier_source'],'rules')
                self.assertEqual(seen[5][1]['tokens'],12)

    def test_circuit_is_shared_and_has_single_half_open_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = str(Path(tmp) / 'circuit.sqlite')
            now = [1000]
            first = CircuitBreaker(database, lambda: now[0])
            other = CircuitBreaker(database, lambda: now[0])
            first.finish(LUNA, first.acquire(LUNA), 429, '120')
            snapshot = {item['model']: item for item in first.snapshot(now[0])}
            self.assertEqual(snapshot[LUNA]['state'], 'open')
            self.assertEqual(snapshot[LUNA]['failures'], 1)
            self.assertEqual(snapshot[LUNA]['retry_after_seconds'], 120)
            self.assertIsNone(other.acquire(LUNA))
            self.assertIsNotNone(other.acquire(DEEPSEEK))
            now[0] += 119
            self.assertIsNone(other.acquire(LUNA))
            now[0] += 1
            probe = other.acquire(LUNA)
            self.assertIsNotNone(probe)
            self.assertIsNone(first.acquire(LUNA))
            other.finish(LUNA, probe, 200)
            self.assertIsNotNone(first.acquire(LUNA))
            closed = {item['model']: item for item in first.snapshot(now[0])}
            self.assertEqual(closed[LUNA]['state'], 'closed')
            self.assertEqual(closed[LUNA]['failures'], 0)

    def test_circuit_transient_failure_window_and_stale_completion(self):
        now = [1000]
        breaker = CircuitBreaker(None, lambda: now[0])
        breaker.finish(LUNA, breaker.acquire(LUNA), UNKNOWN_OUTCOME)
        now[0] += 121
        breaker.finish(LUNA, breaker.acquire(LUNA), UNKNOWN_OUTCOME)
        stale = breaker.acquire(LUNA)
        self.assertIsNotNone(stale)
        breaker.finish(LUNA, breaker.acquire(LUNA), UNKNOWN_OUTCOME)
        breaker.finish(LUNA, stale, 200)
        self.assertIsNone(breaker.acquire(LUNA))

    def test_unknown_inference_does_not_dispatch_another_provider(self):
        for status in (UNKNOWN_OUTCOME, 500, 502, 503, 504):
            calls = []
            result = route_request({'model': AUTO, 'input': 'Corrija bug'}, 'thread',
                {DEEPSEEK,LUNA}, RouteState(), lambda m,*_: calls.append(m) or (status,'application/json',b''))
            self.assertEqual(result[0], status)
            self.assertEqual(calls,[DEEPSEEK])

    def test_rendered_truncated_stream_audits_unknown_and_avoids_fallback(self):
        for profile in ('mint','caue'):
            ns={'__name__':'test_gateway'}
            exec(compile(render(profile),profile,'exec'),ns)
            phases=[]
            def phase(metadata, payload=None, result=None):
                phases.append((metadata, result))
                if metadata['phase']=='dispatch':
                    return 'dispatch', lambda: (200,'text/event-stream',b'data: {"type":"response.created"}\n\n')
                return 'release', None
            ns['check_phase']=phase
            result=ns['mediate']('/responses',json.dumps({'model':DEEPSEEK,'input':'x'}).encode())
            self.assertEqual(result[0],UNKNOWN_OUTCOME)
            self.assertEqual(len(phases),2)
            self.assertEqual(phases[1][1]['provider_status'],200)
            self.assertEqual(phases[1][1]['attempt_outcome'],'unknown')
            self.assertIsNone(phases[1][1]['monitored_cost_micros'])



if __name__=='__main__': unittest.main()


class DrainTests(unittest.TestCase):
    def test_admission_and_deadline(self):
        from lifecycle import GracefulDrain
        drain = GracefulDrain(1)
        self.assertTrue(drain.ready())
        self.assertEqual(drain.admit(), 200)
        self.assertEqual(drain.admit(), 429)
        drain.begin()
        self.assertFalse(drain.ready())
        self.assertEqual(drain.admit(), 503)
        self.assertFalse(drain.wait(0))
        drain.release()
        self.assertTrue(drain.wait(0))
        self.assertEqual(drain.admit(), 503)

    def test_both_bridges_keep_inflight_and_callbacks(self):
        import http.client
        import http.server
        import threading
        import uuid

        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                namespace = {'__name__': 'gateway_test'}
                with patch.dict(os.environ, {'THALAMUS_AFFINITY_DB': ''}):
                    exec(render(profile), namespace)
                entered, finish = threading.Event(), threading.Event()
                calls = []

                def mediate_fixed(path, body, details=None):
                    calls.append((path, body, details))
                    entered.set()
                    if not finish.wait(5):
                        raise RuntimeError('test deadline')
                    return 200, 'application/json', b'{}'

                namespace.update(mediate_fixed=mediate_fixed,
                                 verify_bearer=lambda _: (200, ''),
                                 backend=lambda *_: {'ok': True})
                servers = [http.server.ThreadingHTTPServer(('127.0.0.1', 0), namespace['Request']) for _ in range(2)]
                front, back = servers
                front.backend, back.backend = False, True
                front.client_token = b'test'
                for server in servers:
                    threading.Thread(target=server.serve_forever, daemon=True).start()

                def request(server, method, path, body=None):
                    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                    try:
                        conn.request(method, path, body, {'Authorization': 'Bearer test', 'Content-Type': 'application/json', 'x-audit-id': str(uuid.uuid4())})
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()

                inference_body = json.dumps({'model': 'deepseek-flash', 'input': 'x'})
                result = []
                worker = threading.Thread(target=lambda: result.append(request(front, 'POST', '/responses', inference_body)))
                try:
                    self.assertEqual(request(front, 'GET', '/readyz')[0], 200)
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    drain = namespace['DRAIN']
                    drain.begin()
                    self.assertEqual(request(front, 'GET', '/readyz')[0], 503)
                    self.assertEqual(request(front, 'POST', '/responses', inference_body)[0], 503)
                    self.assertEqual(request(back, 'POST', '/v1/chat/completions', '{}')[0], 200)
                    self.assertFalse(drain.wait(0))
                    finish.set()
                    worker.join(3)
                    self.assertEqual(result, [(200, b'{}')])
                    self.assertTrue(drain.wait(1))
                    self.assertEqual(len(calls), 1)
                finally:
                    finish.set()
                    worker.join(5) if worker.ident else None
                    for server in servers:
                        server.shutdown()
                        server.server_close()


class P0Tests(unittest.TestCase):
    def _env(self, profile='mint', **env):
        config = {'THALAMUS_AFFINITY_DB': ''}
        config.update(env)
        namespace = {'__name__': 'test_gateway'}
        with patch.dict(os.environ, config, clear=False):
            exec(compile(render(profile), profile, 'exec'), namespace)
        return namespace

    def test_caue_signature_verification_handles_unavailable_temp(self):
        import base64
        import subprocess
        namespace = self._env('caue')
        def segment(obj):
            return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')
        token = '.'.join((segment({'alg': 'RS256', 'kid': 'test'}),
                          segment({'iss': namespace['ISSUER'], 'exp': time.time() + 60,
                                   'aud': namespace['PROJECT_ID'], 'sub': namespace['ALLOWED_SUB']}),
                          'c2ln'))
        namespace['get_jwk_pem'] = lambda *_args, **_kwargs: b'public-key'
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired('openssl', 5)):
            with patch.object(namespace['tempfile'], 'TemporaryDirectory', side_effect=failure):
                self.assertEqual(namespace['verify_bearer']('Bearer ' + token)[0], 503)
        self.assertEqual(namespace['AUTH_CACHE'], {})

    def _start(self, namespace, profile):
        if profile == 'caue':
            namespace['verify_bearer'] = lambda _auth: (200, 'ok')
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), namespace['Request'])
        server.backend = False
        server.client_token = b'test'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _post(self, server, body, headers=None, timeout=5):
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=timeout)
        try:
            values = {'Authorization': 'Bearer test', 'Content-Type': 'application/json'}
            values.update(headers or {})
            payload = body if isinstance(body, (str, bytes)) else json.dumps(body)
            conn.request('POST', '/responses', payload, values)
            response = conn.getresponse()
            raw = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, raw
        finally:
            conn.close()

    def _wait_until(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def _assert_scope_released(self, namespace, scope, timeout=2.0):
        deadline = time.monotonic() + timeout
        while True:
            with namespace['ROUTER'].reserve_scope(
                    scope, tenant='rbx', timeout=0,
                    deadline=time.monotonic() + 1, immediate=True) as lock:
                if lock:
                    return
            if time.monotonic() >= deadline:
                self.fail(f'scope {scope} remained busy after release')
            time.sleep(0.01)

    def _install_simulated_provider(self, namespace, delay=0.2):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name in ('deepseek', 'openai', 'mistral'):
            (root / name).write_text('sk-test' if name != 'mistral' else 'test')
        namespace['KEYS'] = root
        state = {'counter': 0}
        lock = threading.Lock()
        local = threading.local()
        calls = []

        def fake_forward(path, body):
            model = json.loads(body)['model']
            if path == namespace['CLASSIFIER_PATH']:
                if model == MISTRAL:
                    data = {
                        'id': 'chatcmpl-test',
                        'choices': [{'index': 0, 'message': {'role': 'assistant',
                                    'content': json.dumps({'class': 'general'})}}],
                        'usage': {'prompt_tokens': 10, 'completion_tokens': 2,
                                  'total_tokens': 12, 'input_tokens': 10, 'output_tokens': 2},
                    }
                else:
                    data = {
                        'id': 'resp-classifier',
                        'output': [{'type': 'message', 'role': 'assistant', 'content': [
                            {'type': 'output_text', 'text': json.dumps({'class': 'general'})}]}],
                        'usage': {'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12},
                    }
                status = 200
                kind = 'application/json'
                with lock:
                    calls.append({'model': model, 'path': path,
                                  'correlation_id': getattr(local, 'correlation_id', None)})
            else:
                time.sleep(delay)
                with lock:
                    state['counter'] += 1
                    number = state['counter']
                    calls.append({'model': model, 'path': path,
                                  'correlation_id': getattr(local, 'correlation_id', None)})
                status = 200
                kind = 'application/json'
                data = {
                    'id': f'resp_{number}',
                    'output': [{'type': 'message', 'id': f'msg_{number}', 'role': 'assistant',
                                'content': [{'type': 'output_text', 'text': 'ok'}]}],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
                              'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}},
                }
            return status, kind, json.dumps(data).encode()

        policy_calls = []

        def fake_policy(call):
            metadata = json.loads(call['prompt'])
            local.correlation_id = metadata.get('correlation_id')
            audit = 'audit-' + metadata['request']
            with lock:
                policy_calls.append(dict(metadata))
            request = {'model': metadata['model'],
                       'messages': [{'role': 'user', 'content': call['prompt']}]}
            response = namespace['backend'](request, audit)
            return audit, json.loads(response['choices'][0]['message']['content'])

        namespace['forward'] = fake_forward
        namespace['policy_call'] = fake_policy
        return calls, policy_calls

    def test_p0_1_local_provider_circuit_policy_and_invalid_errors_distinct(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile, case='queue_full_and_correlation'):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='0',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='1')
                server = self._start(ns, profile)
                entered = [threading.Event() for _ in range(3)]
                release = threading.Event()
                calls = []

                def blocking(path, body, details=None):
                    with threading.Lock():
                        index = len(calls)
                        calls.append(json.loads(body)['input'])
                    if index < 3:
                        entered[index].set()
                        release.wait(3)
                    return 200, 'application/json', b'{"id":"r","output":[],"usage":{"total_tokens":1}}'

                ns['mediate_fixed'] = blocking
                workers = []
                try:
                    for i in range(3):
                        body = {'model': DEEPSEEK, 'input': f'hold-{i}'}
                        worker = threading.Thread(target=self._post, args=(
                            server, body, {'X-Correlation-Id': f'hold-corr-{i}',
                                           'x-session-id': f'hold-session-{i}'}))
                        worker.start()
                        workers.append(worker)
                        self.assertTrue(entered[i].wait(2))
                    status, headers, raw = self._post(
                        server, {'model': DEEPSEEK, 'input': 'fourth'},
                        {'X-Correlation-Id': 'queue-full-corr-1234', 'x-session-id': 'fourth'})
                    self.assertEqual(status, 429)
                    self.assertNotIn('retry-after', headers)
                    self.assertEqual(headers.get('x-correlation-id'), 'queue-full-corr-1234')
                    error = json.loads(raw)['error']
                    self.assertEqual(error['reason'], 'local_admission_queue_full')
                    self.assertEqual(error['category'], 'capacity')
                    self.assertEqual(error['source'], 'local')
                    self.assertEqual(error['phase'], 'admission')
                    self.assertEqual(error['status'], 429)
                    self.assertTrue(error['retryable'])
                    self.assertFalse(error['dispatch_occurred'])
                    self.assertEqual(error['correlation_id'], 'queue-full-corr-1234')
                    self.assertEqual(len(calls), 3)
                finally:
                    release.set()
                    for worker in workers:
                        worker.join(3)
                self.assertEqual(ns['DRAIN'].snapshot()['active'], 0)

            with self.subTest(profile=profile, case='reservation_conflict'):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='4',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='0.2')
                server = self._start(ns, profile)
                entered = [threading.Event() for _ in range(3)]
                release = threading.Event()
                calls = []

                def blocking(path, body, details=None):
                    with threading.Lock():
                        index = len(calls)
                        calls.append(json.loads(body)['input'])
                    if index < 3:
                        entered[index].set()
                        release.wait(3)
                    return 200, 'application/json', b'{"id":"r","output":[],"usage":{"total_tokens":1}}'

                ns['mediate_fixed'] = blocking
                workers = []
                try:
                    for i in range(3):
                        worker = threading.Thread(target=self._post, args=(
                            server, {'model': DEEPSEEK, 'input': f'hold-{i}'},
                            {'X-Correlation-Id': f'conf-hold-{i}',
                             'x-session-id': 'shared-conversation' if i == 0 else f'other-{i}'}))
                        worker.start()
                        workers.append(worker)
                        self.assertTrue(entered[i].wait(2))
                    status, headers, raw = self._post(
                        server, {'model': DEEPSEEK, 'input': 'overlap'},
                        {'X-Correlation-Id': 'reservation-conflict-1234',
                         'x-session-id': 'shared-conversation'})
                    self.assertEqual(status, 429)
                    self.assertNotIn('retry-after', headers)
                    error = json.loads(raw)['error']
                    self.assertEqual(error['reason'], 'session_reservation_conflict')
                    self.assertEqual(error['category'], 'session_conflict')
                    self.assertEqual(error['source'], 'local')
                    self.assertEqual(error['phase'], 'reservation')
                    self.assertFalse(error['dispatch_occurred'])
                    self.assertEqual(error['correlation_id'], 'reservation-conflict-1234')
                    self.assertEqual(len(calls), 3)
                finally:
                    release.set()
                    for worker in workers:
                        worker.join(3)

            with self.subTest(profile=profile, case='provider_429_then_circuit'):
                ns = self._env(profile)
                server = self._start(ns, profile)
                calls = []

                def provider_429(path, body, details=None):
                    calls.append(json.loads(body)['input'])
                    return ProviderResponse(429, 'application/json', b'', '7')

                ns['mediate_fixed'] = provider_429
                status, headers, raw = self._post(
                    server, {'model': DEEPSEEK, 'input': 'rate-limit'},
                    {'X-Correlation-Id': 'provider-429-corr-1234', 'x-session-id': 'provider-429'})
                self.assertEqual(status, 429)
                self.assertEqual(headers.get('retry-after'), '7')
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'provider_rate_limited')
                self.assertEqual(error['category'], 'rate_limit')
                self.assertEqual(error['source'], 'provider')
                self.assertEqual(error['phase'], 'dispatch')
                self.assertTrue(error['retryable'])
                self.assertTrue(error['dispatch_occurred'])
                self.assertEqual(error['provider_status'], 429)
                self.assertEqual(error['retry_after'], '7')
                self.assertGreater(error['next_eligible_at'], time.time())
                self.assertEqual(len(calls), 1)

                status, headers, raw = self._post(
                    server, {'model': DEEPSEEK, 'input': 'circuit-open'},
                    {'X-Correlation-Id': 'circuit-open-corr-1234', 'x-session-id': 'circuit-open'})
                self.assertEqual(status, 503)
                self.assertIn('retry-after', headers)
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'circuit_open')
                self.assertEqual(error['category'], 'circuit')
                self.assertEqual(error['source'], 'circuit')
                self.assertEqual(error['phase'], 'pre_dispatch')
                self.assertTrue(error['retryable'])
                self.assertFalse(error['dispatch_occurred'])
                self.assertGreater(error['next_eligible_at'], time.time())
                self.assertEqual(len(calls), 1)

            with self.subTest(profile=profile, case='policy_budget_quota_and_invalid_request'):
                ns = self._env(profile)
                server = self._start(ns, profile)
                def policy_error(path, body, details=None):
                    raise current_error[0]

                current_error = [GatewayDenied('budget_denied', 'budget limit',
                                               source='policy', phase='policy')]
                ns['mediate_fixed'] = policy_error
                for reason in ('budget_denied', 'institutional_quota_denied'):
                    current_error[0] = GatewayDenied(reason, reason, source='policy', phase='policy')
                    status, headers, raw = self._post(
                        server, {'model': DEEPSEEK, 'input': reason},
                        {'X-Correlation-Id': f'{reason}-corr-1234', 'x-session-id': reason})
                    self.assertEqual(status, 403)
                    error = json.loads(raw)['error']
                    self.assertEqual(error['reason'], reason)
                    self.assertEqual(error['source'], 'policy')
                    self.assertEqual(error['phase'], 'policy')
                    self.assertFalse(error['dispatch_occurred'])
                    self.assertEqual(headers.get('x-correlation-id'), f'{reason}-corr-1234')

                status, headers, raw = self._post(
                    server, {'model': 'gpt-6-luna', 'input': 'invalid'},
                    {'X-Correlation-Id': 'invalid-model-corr', 'x-session-id': 'invalid-model'})
                self.assertEqual(status, 400)
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'invalid_request')
                self.assertEqual(error['phase'], 'validation')
                self.assertFalse(error['dispatch_occurred'])

                status, headers, raw = self._post(
                    server, '{not-json', {'X-Correlation-Id': 'bad', 'x-session-id': 'bad-json'})
                self.assertEqual(status, 400)
                error = json.loads(raw)['error']
                self.assertEqual(error['reason'], 'invalid_request')
                self.assertFalse(error['dispatch_occurred'])
                self.assertEqual(headers.get('x-correlation-id'), error['correlation_id'])
                self.assertNotEqual(headers.get('x-correlation-id'), 'bad')
                self.assertGreaterEqual(len(headers.get('x-correlation-id')), 8)

    def test_p0_1_policy_denial_classification(self):
        self.assertEqual(policy_denied({'decision': 'Deny', 'reason': 'budget_limit'}).reason_code,
                         'budget_denied')
        self.assertEqual(policy_denied({'decision': 'Deny', 'post_call': {
            'reason': 'institutional quota exhausted'}}).reason_code,
            'institutional_quota_denied')
        self.assertEqual(policy_denied({'decision': 'Deny', 'reason': 'policy'}).reason_code,
                         'policy_denied')

    def test_p0_legacy_durable_affinity_migrates_with_tenant_ownership(self):
        import hashlib
        import sqlite3
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'routes.sqlite')
            state = RouteState(database)
            legacy_thread = hashlib.sha256(b'thread:legacy-thread').hexdigest()
            legacy_item = hashlib.sha256(b'item:legacy-item').hexdigest()
            legacy_replay = hashlib.sha256(b'legacy-thread').hexdigest()
            with sqlite3.connect(database) as conn:
                conn.execute('INSERT INTO affinity (key, model) VALUES (?, ?)',
                             (legacy_thread, DEEPSEEK))
                conn.execute('INSERT INTO affinity (key, model) VALUES (?, ?)',
                             (legacy_item, DEEPSEEK))
                conn.execute('INSERT INTO replays (thread, retired) VALUES (?, ?)',
                             (legacy_replay, json.dumps({'reason-hash': 'digest'})))
            self.assertEqual(state.lookup(['thread:legacy-thread', 'item:legacy-item'],
                                          tenant='rbx'), {DEEPSEEK})
            self.assertEqual(state.replay_record('legacy-thread', tenant='rbx'),
                             {'reason-hash': 'digest'})
            with self.assertRaises(GatewayDenied) as denied:
                state.lookup(['item:legacy-item'], tenant='other-tenant')
            self.assertEqual(denied.exception.reason_code, 'cross_tenant_access_denied')
            with sqlite3.connect(database) as conn:
                remaining = conn.execute('SELECT COUNT(*) FROM affinity WHERE key IN (?, ?)',
                                         (legacy_thread, legacy_item)).fetchone()[0]
                owners = conn.execute('SELECT tenant FROM key_owners WHERE key = ?',
                                      (legacy_item,)).fetchone()
            self.assertEqual(remaining, 0)
            self.assertEqual(owners, ('rbx',))
            # A migrated thread can still rebind under the tenant-scoped schema.
            state.rebind('legacy-thread', DEEPSEEK, LUNA, {}, {'id': 'resp_new'}, tenant='rbx')
            self.assertEqual(state.lookup(['thread:legacy-thread', 'response:resp_new'],
                                          tenant='rbx'), {LUNA})

    def test_p0_2_lock_scope_tenant_isolation_and_collision_safe_files(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'routes.sqlite')
            first, second = RouteState(database), RouteState(database)
            with first.reserve_scope('thread:parent', tenant='tenant-a', timeout=0) as lock:
                self.assertTrue(lock)
                with second.reserve_scope('thread:child', tenant='tenant-a', timeout=0) as child:
                    self.assertTrue(child)
                    with second.reserve_scope('thread:parent', tenant='tenant-a', timeout=0) as same:
                        self.assertFalse(same)
                        self.assertEqual(same.reason, 'busy')
                    with second.reserve_scope('thread:parent', tenant='tenant-b', timeout=0) as other_tenant:
                        self.assertTrue(other_tenant)
                self.assertEqual(
                    [len(path.name) for path in first.lock_dir.iterdir() if path.name], [64, 64]
                ) if len(list(first.lock_dir.iterdir())) == 2 else None
                for path in first.lock_dir.iterdir():
                    self.assertEqual(len(path.name), 64)
            with second.reserve_scope('thread:parent', tenant='tenant-a', timeout=0) as released:
                self.assertTrue(released)
            self.assertEqual(first.pins, {})

    def test_p0_2_shared_history_subagents_progress_and_same_conversation_serializes(self):
        state = RouteState()
        seed = route_request(
            {'model': AUTO, 'input': 'Responda OK'}, 'parent', {DEEPSEEK, LUNA}, state,
            lambda model, payload, details: (
                200, 'application/json',
                json.dumps({'id': 'resp_seed', 'output': [{'type': 'message', 'id': 'msg_shared'}]}).encode()),
            lambda *_: ('general', MISTRAL), tenant='tenant-a')
        self.assertEqual(seed[0], 200)
        barrier = threading.Barrier(2)
        results = {}

        def execute_concurrent(model, payload, details):
            barrier.wait(2)
            return 200, 'application/json', json.dumps({
                'id': f'resp_{details["attempt_id"]}', 'output': [
                    {'type': 'message', 'id': f'msg_{details["attempt_id"]}'}]}).encode()

        parent_request = {'model': AUTO, 'previous_response_id': 'resp_seed', 'input': 'Continue'}
        child_request = {'model': AUTO, 'input': [
            {'type': 'message', 'role': 'assistant', 'content': 'ok', 'id': 'msg_shared'},
            {'type': 'message', 'role': 'user', 'content': 'Continue child'}]}

        def worker(name, request, thread):
            try:
                results[name] = route_request(request, thread, {DEEPSEEK, LUNA}, state,
                                              execute_concurrent, lock_timeout=3,
                                              tenant='tenant-a').status
            except Exception as exc:
                results[name] = exc

        threads = [threading.Thread(target=worker, args=('parent', parent_request, 'parent')),
                   threading.Thread(target=worker, args=('child', child_request, 'child'))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(results, {'parent': 200, 'child': 200})

        with self.assertRaises(PermissionError) as denied:
            route_request(parent_request, 'parent', {DEEPSEEK, LUNA}, state,
                          lambda *_: (_ for _ in ()).throw(self.fail('must not replay')),
                          tenant='tenant-b')
        self.assertEqual(denied.exception.reason_code, 'cross_tenant_access_denied')
        self.assertEqual(state.lookup(['item:msg_shared'], tenant='tenant-a'), {DEEPSEEK})

        active = 0
        max_active = 0
        first_entered = threading.Event()
        release_first = threading.Event()
        guard = threading.Lock()

        def serialize(model, payload, details):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
                first = active == 1
            if first:
                first_entered.set()
                release_first.wait(2)
            with guard:
                active -= 1
            return 200, 'application/json', json.dumps({
                'id': f'resp_{details["attempt_id"]}', 'output': []}).encode()

        serial_state = RouteState()
        outcomes = []

        def runner():
            outcomes.append(route_request({'model': AUTO, 'input': 'Responda OK'}, 'same',
                                           {DEEPSEEK}, serial_state, serialize,
                                           lambda *_: ('general', MISTRAL)))

        one = threading.Thread(target=runner)
        two = threading.Thread(target=runner)
        one.start()
        self.assertTrue(first_entered.wait(2))
        two.start()
        time.sleep(0.15)
        self.assertEqual(max_active, 1)
        release_first.set()
        one.join(3)
        two.join(3)
        self.assertEqual([result[0] for result in outcomes], [200, 200])
        self.assertEqual(max_active, 1)

    def test_p0_2_no_execution_slot_while_waiting_conversation_lock(self):
        ns = self._env('mint', THALAMUS_ADMISSION_DEADLINE_SECONDS='0.35',
                       THALAMUS_MAX_QUEUE='4')
        ns['DRAIN'].capacity = 2
        server = self._start(ns, 'mint')
        first_entered = threading.Event()
        release_first = threading.Event()
        calls = []

        def blocking(path, body, details=None):
            correlation = details.get('correlation_id')
            calls.append(correlation)
            if correlation == 'hold-first-corr':
                first_entered.set()
                release_first.wait(3)
            return 200, 'application/json', b'{"id":"r","output":[],"usage":{"total_tokens":1}}'

        ns['mediate_fixed'] = blocking
        outputs = {}

        def send(name, correlation, session):
            outputs[name] = self._post(
                server, {'model': DEEPSEEK, 'input': name},
                {'X-Correlation-Id': correlation, 'x-session-id': session})

        first = threading.Thread(target=send, args=('first', 'hold-first-corr', 'same-conv'))
        first.start()
        self.assertTrue(first_entered.wait(2))
        second = threading.Thread(target=send, args=('second', 'wait-lock-corr', 'same-conv'))
        second.start()
        time.sleep(0.08)
        third_status, _, _ = self._post(
            server, {'model': DEEPSEEK, 'input': 'third'},
            {'X-Correlation-Id': 'other-conv-corr', 'x-session-id': 'other-conv'})
        self.assertEqual(third_status, 200)
        second.join(2)
        self.assertIn('second', outputs)
        self.assertEqual(outputs['second'][0], 429)
        error = json.loads(outputs['second'][2])['error']
        self.assertEqual(error['reason'], 'session_reservation_conflict')
        self.assertFalse(error['dispatch_occurred'])
        self.assertEqual(calls, ['hold-first-corr', 'other-conv-corr'])
        release_first.set()
        first.join(3)
        self.assertEqual(outputs['first'][0], 200)
        self.assertLessEqual(ns['DRAIN'].snapshot()['max_active'], 2)

    def test_p0_3_bounded_queue_fairness_cancel_queue_full_and_limits(self):
        from lifecycle import GracefulDrain
        drain = GracefulDrain(2, max_queue=4, admission_deadline=5,
                              max_per_tenant=4, max_per_user=4)
        held = [drain.acquire(tenant='t', user=f'holder-{i}', timeout=1) for i in range(2)]
        self.assertTrue(all(outcome.admitted for outcome in held))
        gates = [threading.Event() for _ in range(4)]
        outcomes = [None] * 4
        order = []

        def waiter(index):
            outcome = drain.acquire(tenant='t', user=f'waiter-{index}', timeout=3,
                                    correlation_id=f'queued-{index}')
            outcomes[index] = outcome
            if outcome.admitted:
                order.append(index)
                gates[index].wait(2)
                outcome.ticket.release()

        threads = []
        for index in range(4):
            thread = threading.Thread(target=waiter, args=(index,))
            thread.start()
            threads.append(thread)
            self.assertTrue(self._wait_until(lambda index=index: drain.snapshot()['queued'] == index + 1))
        held[0].ticket.release()
        self.assertTrue(self._wait_until(lambda: order == [0]))
        self.assertEqual(drain.snapshot()['queued'], 3)
        gates[0].set()
        self.assertTrue(self._wait_until(lambda: order == [0, 1]))
        gates[1].set()
        self.assertTrue(self._wait_until(lambda: order == [0, 1, 2]))
        gates[2].set()
        self.assertTrue(self._wait_until(lambda: order == [0, 1, 2, 3]))
        gates[3].set()
        held[1].ticket.release()
        for thread in threads:
            thread.join(3)
        self.assertEqual(order, [0, 1, 2, 3])
        self.assertTrue(all(outcome.admitted for outcome in outcomes))
        snapshot = drain.snapshot()
        self.assertEqual(snapshot['active'], 0)
        self.assertEqual(snapshot['queued'], 0)
        self.assertGreater(snapshot['wait_ms_max'], 0)

        cancel_drain = GracefulDrain(1, max_queue=2, admission_deadline=5)
        holder = cancel_drain.acquire(tenant='t', user='holder', timeout=1)
        cancelled = []
        flag = [False]
        worker = threading.Thread(target=lambda: cancelled.append(cancel_drain.acquire(
            tenant='t', user='cancelled-user', timeout=3,
            cancel_check=lambda: flag[0], correlation_id='cancel-queued-1234')))
        worker.start()
        self.assertTrue(self._wait_until(lambda: cancel_drain.snapshot()['queued'] == 1))
        flag[0] = True
        worker.join(2)
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0].status, 499)
        self.assertEqual(cancelled[0].reason, 'client_cancelled')
        self.assertTrue(cancelled[0].canceled)
        self.assertEqual(cancel_drain.snapshot()['queued'], 0)
        holder.ticket.release()
        fresh = cancel_drain.acquire(tenant='t', user='fresh', timeout=1)
        self.assertTrue(fresh.admitted)
        fresh.ticket.release()

        full_drain = GracefulDrain(1, max_queue=1, admission_deadline=5)
        full_holder = full_drain.acquire(tenant='t', user='holder', timeout=1)
        full_flag = [False]
        full_worker = threading.Thread(target=lambda: full_drain.acquire(
            tenant='t', user='queued', timeout=3, cancel_check=lambda: full_flag[0]))
        full_worker.start()
        self.assertTrue(self._wait_until(lambda: full_drain.snapshot()['queued'] == 1))
        rejected = full_drain.acquire(tenant='t', user='other', timeout=5)
        self.assertFalse(rejected.admitted)
        self.assertEqual(rejected.status, 429)
        self.assertEqual(rejected.reason, 'local_admission_queue_full')
        self.assertEqual(full_drain.snapshot()['queued'], 1)
        full_flag[0] = True
        full_worker.join(2)
        full_holder.ticket.release()

        limited = GracefulDrain(1, max_queue=4, admission_deadline=5,
                                max_per_tenant=1, max_per_user=1)
        limited_holder = limited.acquire(tenant='t', user='holder', timeout=1)
        limited_flag = [False]
        limited_worker = threading.Thread(target=lambda: limited.acquire(
            tenant='t', user='u1', timeout=3, cancel_check=lambda: limited_flag[0]))
        limited_worker.start()
        self.assertTrue(self._wait_until(lambda: limited.snapshot()['queued'] == 1))
        same_user = limited.acquire(tenant='t', user='u1', timeout=5)
        self.assertEqual(same_user.reason, 'local_admission_user_limit')
        tenant_full = limited.acquire(tenant='t', user='u2', timeout=5)
        self.assertEqual(tenant_full.reason, 'local_admission_tenant_limit')
        limited_flag[0] = True
        limited_worker.join(2)
        limited_holder.ticket.release()

    def test_p0_3_rendered_cancelled_queued_and_admitted_never_dispatch(self):
        ns = self._env('mint', THALAMUS_ADMISSION_DEADLINE_SECONDS='5',
                       THALAMUS_MAX_QUEUE='4')
        entered = [threading.Event() for _ in range(3)]
        release = threading.Event()
        calls = []
        guard = threading.Lock()

        def blocking(path, body, details=None):
            correlation = details.get('correlation_id')
            with guard:
                index = len(calls)
                calls.append(correlation)
            if index < 3:
                entered[index].set()
                release.wait(3)
            return 200, 'application/json', b'{"id":"r","output":[],"usage":{"total_tokens":1}}'

        ns['mediate_fixed'] = blocking
        holders = []
        body = json.dumps({'model': DEEPSEEK, 'input': 'hold'}).encode()
        try:
            for index in range(3):
                thread = threading.Thread(target=ns['mediate'], args=(
                    '/responses', body, f'hold-thread-{index}', f'hold-corr-{index}'),
                    kwargs={'cancel_check': lambda: False})
                thread.start()
                holders.append(thread)
                self.assertTrue(entered[index].wait(2))
            flag = [False]
            result = []
            queued = threading.Thread(target=lambda: result.append(ns['mediate'](
                '/responses', body, 'cancel-thread', 'cancel-queue-corr-1234',
                cancel_check=lambda: flag[0])))
            queued.start()
            self.assertTrue(self._wait_until(lambda: ns['DRAIN'].snapshot()['queued'] == 1))
            flag[0] = True
            queued.join(2)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0][0], 499)
            self.assertEqual(result[0].reason, 'client_cancelled')
            self.assertFalse(result[0].dispatch_occurred)
            self.assertEqual(len(calls), 3)
            self.assertNotIn('cancel-queue-corr-1234', calls)

            immediate = ns['mediate']('/responses', body, 'cancel-immediate',
                                      'cancel-immediate-corr', cancel_check=lambda: True)
            self.assertEqual(immediate[0], 499)
            self.assertEqual(immediate.reason, 'client_cancelled')
            self.assertFalse(immediate.dispatch_occurred)
            self.assertEqual(len(calls), 3)
        finally:
            release.set()
            for thread in holders:
                thread.join(3)
        self.assertEqual(ns['DRAIN'].snapshot()['active'], 0)
        self.assertEqual(ns['DRAIN'].snapshot()['queued'], 0)

    def test_p0_4_multi_client_load_bounded_fair_no_duplicate_dispatch(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='32',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='5',
                               THALAMUS_MAX_QUEUED_PER_TENANT='32',
                               THALAMUS_MAX_QUEUED_PER_USER='16')
                forward_calls, policy_calls = self._install_simulated_provider(ns, delay=0.2)
                server = self._start(ns, profile)
                status, headers, raw = self._post(
                    server, {'model': AUTO, 'input': 'Responda OK', 'stream': False},
                    {'X-Correlation-Id': 'seed-parent-corr-1234', 'x-session-id': 'codex-parent'})
                self.assertEqual(status, 200)
                seed_doc = json.loads(raw)
                seed_response = seed_doc['id']
                seed_item = seed_doc['output'][0]['id']
                before_policy = len(policy_calls)
                before_forward = len(forward_calls)

                requests = [
                    ('parent-cont', {'model': AUTO, 'previous_response_id': seed_response,
                                     'input': 'Continue'}, 'load-parent-corr-0', 'codex-parent'),
                    ('child', {'model': AUTO, 'input': [
                        {'type': 'message', 'role': 'assistant', 'content': 'ok', 'id': seed_item},
                        {'type': 'message', 'role': 'user', 'content': 'Continue child'}]},
                     'load-child-corr-1', 'codex-child'),
                ]
                for index in range(5):
                    requests.append((f'independent-{index}', {'model': DEEPSEEK, 'input': 'Responda OK'},
                                     f'load-independent-corr-{index + 2}', f'codex-independent-{index}'))
                for index in range(2):
                    requests.append((f'opencode-{index}', {'model': AUTO, 'input': 'Responda OK'},
                                     f'load-opencode-corr-{index + 7}', f'opencode-session-{index}'))
                self.assertEqual(len(requests), 9)
                barrier = threading.Barrier(len(requests))
                results = {}
                guard = threading.Lock()

                def send(name, body, correlation, session):
                    try:
                        barrier.wait(5)
                        status, headers, raw = self._post(
                            server, body, {'X-Correlation-Id': correlation, 'x-session-id': session})
                        with guard:
                            results[name] = (status, headers, raw)
                    except Exception as exc:
                        with guard:
                            results[name] = exc

                threads = [threading.Thread(target=send, args=request) for request in requests]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
                for name, _body, correlation, _session in requests:
                    outcome = results.get(name)
                    self.assertIsNotNone(outcome, name)
                    self.assertNotIsInstance(outcome, Exception, f'{name}: {outcome}')
                    status, headers, _raw = outcome
                    self.assertEqual(status, 200, f'{name}: {outcome}')
                    self.assertEqual(headers.get('x-correlation-id'), correlation)
                load_correlations = {request[2] for request in requests}
                load_policy = policy_calls[before_policy:]
                inference_dispatches = [call for call in load_policy
                                        if call.get('phase') == 'dispatch'
                                        and call.get('model') == DEEPSEEK]
                inference_releases = [call for call in load_policy
                                      if call.get('phase') == 'release'
                                      and call.get('model') == DEEPSEEK]
                self.assertEqual(len(inference_dispatches), len(requests))
                self.assertEqual(len(inference_releases), len(requests))
                self.assertEqual({call.get('correlation_id') for call in inference_dispatches},
                                 load_correlations)
                self.assertEqual({call.get('correlation_id') for call in inference_releases},
                                 load_correlations)
                load_forwards = [call for call in forward_calls[before_forward:]
                                 if call['model'] == DEEPSEEK]
                self.assertEqual(len(load_forwards), len(requests))
                self.assertEqual({call['correlation_id'] for call in load_forwards}, load_correlations)
                classifier_forwards = [call for call in forward_calls[before_forward:]
                                       if call['model'] == MISTRAL]
                self.assertEqual(len(classifier_forwards), 2)
                snapshot = ns['DRAIN'].snapshot()
                self.assertEqual(snapshot['max_active'], 3)
                self.assertEqual(snapshot['queue_full'], 0)
                self.assertEqual(snapshot['deadline'], 0)
                self.assertEqual(snapshot['canceled'], 0)
                self.assertGreater(snapshot['max_queued'], 0)
                waits = [float(call.get('queue_wait_ms') or 0) for call in inference_dispatches]
                self.assertGreater(max(waits), 100)
                self.assertLess(max(waits), 1500)
                print(
                    f'p0_load_regression profile={profile} accepted={len(requests)} '
                    f'dispatch={len(inference_dispatches)} max_active={snapshot["max_active"]} '
                    f'max_queue_wait_ms={round(max(waits), 3)} statuses=200'
                )

    def test_p0_5_reservation_waiters_count_in_global_tenant_user_limits(self):
        from lifecycle import GracefulDrain
        deadline = time.monotonic() + 5
        global_drain = GracefulDrain(3, max_queue=1, admission_deadline=5)
        accepted = global_drain.register_pending(
            't1', 'u1', deadline=deadline, correlation_id='res-global-1',
            state='reservation', phase='reservation')
        self.assertTrue(accepted)
        snapshot = global_drain.snapshot()
        self.assertEqual(snapshot['active'], 0)
        self.assertEqual(snapshot['queued'], 1)
        self.assertEqual(snapshot['reservation_queued'], 1)
        self.assertEqual(snapshot['capacity_queued'], 0)
        rejected = global_drain.register_pending(
            't1', 'u2', deadline=deadline, correlation_id='res-global-2',
            state='reservation', phase='reservation')
        self.assertFalse(rejected)
        self.assertEqual(rejected.outcome.reason, 'local_admission_queue_full')
        self.assertEqual(global_drain.snapshot()['queued'], 1)
        accepted.lease.release()
        self.assertEqual(global_drain.snapshot()['queued'], 0)

        tenant_drain = GracefulDrain(3, max_queue=4, admission_deadline=5,
                                     max_per_tenant=1, max_per_user=4)
        a = tenant_drain.register_pending('t1', 'u1', deadline=deadline)
        self.assertTrue(a)
        b = tenant_drain.register_pending('t1', 'u2', deadline=deadline)
        self.assertEqual(b.outcome.reason, 'local_admission_tenant_limit')
        c = tenant_drain.register_pending('t2', 'u1', deadline=deadline)
        self.assertTrue(c)
        self.assertEqual(tenant_drain.snapshot()['active'], 0)
        a.lease.release()
        c.lease.release()
        self.assertEqual(tenant_drain.snapshot()['queued'], 0)

        user_drain = GracefulDrain(3, max_queue=4, admission_deadline=5,
                                   max_per_tenant=4, max_per_user=1)
        d = user_drain.register_pending('t1', 'u1', deadline=deadline)
        self.assertTrue(d)
        e = user_drain.register_pending('t1', 'u1', deadline=deadline)
        self.assertEqual(e.outcome.reason, 'local_admission_user_limit')
        f = user_drain.register_pending('t1', 'u2', deadline=deadline)
        self.assertTrue(f)
        g = user_drain.register_pending('t2', 'u1', deadline=deadline)
        self.assertTrue(g)
        for lease in (d.lease, f.lease, g.lease):
            lease.release()
        self.assertEqual(user_drain.snapshot()['queued'], 0)

        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='1',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='3',
                               THALAMUS_MAX_QUEUED_PER_TENANT='8',
                               THALAMUS_MAX_QUEUED_PER_USER='4')
                server = self._start(ns, profile)
                entered = threading.Event()
                release = threading.Event()
                calls = []
                guard = threading.Lock()
                hold_corr = f'{profile}-conv-hold'
                wait_corr = f'{profile}-conv-wait'
                reject_corr = f'{profile}-conv-reject'
                session = f'{profile}-saturated-conv'

                def blocking(path, body, details=None):
                    correlation = details.get('correlation_id')
                    with guard:
                        calls.append(correlation)
                    if correlation == hold_corr:
                        entered.set()
                        release.wait(3)
                    return (200, 'application/json',
                            b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

                ns['mediate_fixed'] = blocking
                outputs = {}

                def send(name, correlation):
                    outputs[name] = self._post(
                        server, {'model': DEEPSEEK, 'input': name},
                        {'X-Correlation-Id': correlation, 'x-session-id': session})

                first = threading.Thread(target=send, args=('first', hold_corr))
                first.start()
                self.assertTrue(entered.wait(2))
                second = threading.Thread(target=send, args=('second', wait_corr))
                second.start()
                try:
                    self.assertTrue(self._wait_until(
                        lambda: ns['DRAIN'].snapshot()['reservation_queued'] == 1))
                    waiting = ns['DRAIN'].snapshot()
                    self.assertEqual(waiting['active'], 1)
                    self.assertEqual(waiting['capacity_queued'], 0)
                    self.assertEqual(waiting['max_active'], 1)
                    self.assertEqual(calls, [hold_corr])
                    status, headers, raw = self._post(
                        server, {'model': DEEPSEEK, 'input': 'third'},
                        {'X-Correlation-Id': reject_corr, 'x-session-id': session})
                    self.assertEqual(status, 429)
                    self.assertEqual(headers.get('x-correlation-id'), reject_corr)
                    self.assertNotIn('retry-after', headers)
                    error = json.loads(raw)['error']
                    self.assertEqual(error['reason'], 'local_admission_queue_full')
                    self.assertEqual(error['phase'], 'reservation')
                    self.assertEqual(error['source'], 'local')
                    self.assertFalse(error['dispatch_occurred'])
                    self.assertEqual(calls, [hold_corr])
                finally:
                    release.set()
                    first.join(3)
                    second.join(3)
                self.assertEqual(outputs['first'][0], 200)
                self.assertEqual(outputs['second'][0], 200)
                self.assertEqual(calls, [hold_corr, wait_corr])
                final = ns['DRAIN'].snapshot()
                self.assertEqual(final['active'], 0)
                self.assertEqual(final['queued'], 0)
                self.assertEqual(final['max_active'], 1)
                self.assertEqual(final['queue_full'], 1)
                print(
                    f'p0_5_reservation_queue profile={profile} max_queue=1 '
                    f'pending_reservation=1 rejected=1 dispatch=2 max_active=1'
                )

    def test_p0_5_monotonic_deadline_rejects_expired_even_with_free_slot(self):
        from lifecycle import GracefulDrain
        drain = GracefulDrain(2, admission_deadline=5)
        expired = drain.acquire(timeout=0, correlation_id='zero-timeout-deadline')
        self.assertFalse(expired.admitted)
        self.assertEqual(expired.status, 429)
        self.assertEqual(expired.reason, 'local_admission_deadline_exceeded')
        self.assertTrue(expired.retryable)
        self.assertEqual(drain.snapshot()['active'], 0)
        self.assertEqual(drain.snapshot()['queued'], 0)
        self.assertEqual(drain.snapshot()['deadline'], 1)

        explicit = drain.acquire(deadline=time.monotonic() - 0.01,
                                 correlation_id='explicit-expired-deadline')
        self.assertFalse(explicit.admitted)
        self.assertEqual(explicit.reason, 'local_admission_deadline_exceeded')
        self.assertEqual(drain.snapshot()['active'], 0)
        valid = drain.acquire(deadline=time.monotonic() + 1,
                              correlation_id='explicit-valid-deadline')
        self.assertTrue(valid.admitted)
        valid.ticket.release()

        now = [100.0]
        clocked = GracefulDrain(1, clock=lambda: now[0])
        boundary = clocked.acquire(deadline=100.0, started=100.0)
        self.assertFalse(boundary.admitted)
        self.assertEqual(boundary.reason, 'local_admission_deadline_exceeded')
        now[0] = 99.999
        fresh = clocked.acquire(deadline=100.0, started=99.0)
        self.assertTrue(fresh.admitted)
        fresh.ticket.release()
        self.assertEqual(clocked.snapshot()['active'], 0)

    def test_p0_5_deadline_expiry_during_reservation_and_capacity_no_dispatch(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile, phase='reservation'):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='4',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='0.16')
                server = self._start(ns, profile)
                entered = threading.Event()
                release = threading.Event()
                calls = []
                hold_corr = f'{profile}-res-hold'
                expire_corr = f'{profile}-res-expire'
                session = f'{profile}-res-session'

                def blocking(path, body, details=None):
                    correlation = details.get('correlation_id')
                    calls.append(correlation)
                    if correlation == hold_corr:
                        entered.set()
                        release.wait(3)
                    return (200, 'application/json',
                            b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

                ns['mediate_fixed'] = blocking
                outputs = {}

                def hold():
                    outputs['hold'] = self._post(
                        server, {'model': DEEPSEEK, 'input': 'hold'},
                        {'X-Correlation-Id': hold_corr, 'x-session-id': session})

                first = threading.Thread(target=hold)
                first.start()
                self.assertTrue(entered.wait(2))
                try:
                    status, headers, raw = self._post(
                        server, {'model': DEEPSEEK, 'input': 'expire'},
                        {'X-Correlation-Id': expire_corr, 'x-session-id': session})
                    self.assertEqual(status, 429)
                    self.assertNotIn('retry-after', headers)
                    self.assertEqual(headers.get('x-correlation-id'), expire_corr)
                    error = json.loads(raw)['error']
                    self.assertEqual(error['reason'], 'session_reservation_conflict')
                    self.assertEqual(error['phase'], 'reservation')
                    self.assertEqual(error['source'], 'local')
                    self.assertFalse(error['dispatch_occurred'])
                    self.assertEqual(error['correlation_id'], expire_corr)
                    self.assertEqual(calls, [hold_corr])
                    pending = ns['DRAIN'].snapshot()
                    self.assertEqual(pending['active'], 1)
                    self.assertEqual(pending['queued'], 0)
                    self.assertEqual(pending['reservation_queued'], 0)
                finally:
                    release.set()
                    first.join(3)
                self.assertEqual(outputs['hold'][0], 200)
                self.assertEqual(ns['DRAIN'].snapshot()['active'], 0)
                after = threading.Event()

                def after_release(path, body, details=None):
                    calls.append(details.get('correlation_id'))
                    after.set()
                    return (200, 'application/json',
                            b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

                ns['mediate_fixed'] = after_release
                status, _, _ = self._post(
                    server, {'model': DEEPSEEK, 'input': 'after'},
                    {'X-Correlation-Id': f'{profile}-res-after',
                     'x-session-id': session})
                self.assertEqual(status, 200)
                self.assertTrue(after.is_set())
                self.assertEqual(calls, [hold_corr, f'{profile}-res-after'])
                final = ns['DRAIN'].snapshot()
                self.assertEqual(final['active'], 0)
                self.assertEqual(final['queued'], 0)

            with self.subTest(profile=profile, phase='capacity'):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='2',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='0.16')
                entered = [threading.Event() for _ in range(3)]
                release = threading.Event()
                calls = []
                guard = threading.Lock()

                def fill(path, body, details=None):
                    correlation = details.get('correlation_id')
                    with guard:
                        calls.append((path, correlation))
                    if correlation.startswith(f'{profile}-cap-hold-'):
                        entered[int(correlation.rsplit('-', 1)[1])].set()
                        release.wait(3)
                    return (200, 'application/json',
                            b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

                ns['mediate_fixed'] = fill
                body = json.dumps({'model': DEEPSEEK, 'input': 'hold'}).encode()
                holders = []
                holder_results = []

                def run_holder(index):
                    holder_results.append(ns['mediate'](
                        '/responses', body, f'{profile}-hold-thread-{index}',
                        f'{profile}-cap-hold-{index}', cancel_check=lambda: False)[0])

                for index in range(3):
                    thread = threading.Thread(target=run_holder, args=(index,))
                    thread.start()
                    holders.append(thread)
                try:
                    for event in entered:
                        self.assertTrue(event.wait(2))
                    expire_corr = f'{profile}-cap-expire'
                    expire_body = json.dumps({'model': AUTO, 'input': 'Responda OK'}).encode()
                    outcome = ns['mediate'](
                        '/responses', expire_body, f'{profile}-expire-cap-thread',
                        expire_corr, cancel_check=lambda: False)
                    self.assertEqual(outcome[0], 429)
                    self.assertEqual(outcome.reason, 'local_admission_deadline_exceeded')
                    self.assertEqual(outcome.phase, 'admission')
                    self.assertEqual(outcome.category, 'capacity')
                    self.assertEqual(outcome.source, 'local')
                    self.assertFalse(outcome.dispatch_occurred)
                    self.assertEqual(outcome.correlation_id, expire_corr)
                    with guard:
                        self.assertEqual(
                            sorted(calls),
                            sorted(('/responses', f'{profile}-cap-hold-{i}') for i in range(3)))
                    snapshot = ns['DRAIN'].snapshot()
                    self.assertEqual(snapshot['active'], 3)
                    self.assertEqual(snapshot['queued'], 0)
                    self.assertEqual(snapshot['capacity_queued'], 0)
                    self.assertGreaterEqual(snapshot['deadline'], 1)
                    self._assert_scope_released(
                        ns, f'thread:{profile}-expire-cap-thread')
                finally:
                    release.set()
                    for thread in holders:
                        thread.join(3)
                self.assertEqual(holder_results, [200, 200, 200])
                final = ns['DRAIN'].snapshot()
                self.assertEqual(final['active'], 0)
                self.assertEqual(final['queued'], 0)
                self.assertEqual(final['max_active'], 3)
                print(
                    f'p0_5_deadline_regression profile={profile} '
                    f'reservation_expired=1 capacity_expired=1 rejected_dispatch=0'
                )

    def test_p0_5_cancellation_during_reservation_and_capacity_releases_all(self):
        ns = self._env('mint', THALAMUS_MAX_QUEUE='4',
                       THALAMUS_ADMISSION_DEADLINE_SECONDS='5')
        entered = threading.Event()
        release = threading.Event()
        calls = []
        guard = threading.Lock()

        def blocking(path, body, details=None):
            correlation = details.get('correlation_id')
            with guard:
                calls.append(correlation)
            if correlation == 'cancel-res-hold':
                entered.set()
                release.wait(3)
            return (200, 'application/json',
                    b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

        ns['mediate_fixed'] = blocking
        body = json.dumps({'model': DEEPSEEK, 'input': 'hold'}).encode()
        holder_results = []
        holder = threading.Thread(target=lambda: holder_results.append(ns['mediate'](
            '/responses', body, 'cancel-same-thread', 'cancel-res-hold',
            cancel_check=lambda: False)[0]))
        holder.start()
        self.assertTrue(entered.wait(2))
        try:
            flag = [False]
            outcome = []
            waiter = threading.Thread(target=lambda: outcome.append(ns['mediate'](
                '/responses', body, 'cancel-same-thread', 'cancel-res-wait',
                cancel_check=lambda: flag[0])))
            waiter.start()
            self.assertTrue(self._wait_until(
                lambda: ns['DRAIN'].snapshot()['reservation_queued'] == 1))
            flag[0] = True
            waiter.join(2)
            self.assertEqual(len(outcome), 1)
            self.assertEqual(outcome[0][0], 499)
            self.assertEqual(outcome[0].reason, 'client_cancelled')
            self.assertEqual(outcome[0].phase, 'reservation')
            self.assertFalse(outcome[0].dispatch_occurred)
            self.assertEqual(calls, ['cancel-res-hold'])
            pending = ns['DRAIN'].snapshot()
            self.assertEqual(pending['active'], 1)
            self.assertEqual(pending['queued'], 0)
        finally:
            release.set()
            holder.join(3)
        self.assertEqual(holder_results, [200])
        with ns['ROUTER'].reserve_scope('thread:cancel-same-thread', tenant='rbx',
                                        timeout=0, deadline=time.monotonic() + 1,
                                        immediate=True) as lock:
            self.assertTrue(lock)

        cap_ns = self._env('mint', THALAMUS_MAX_QUEUE='4',
                           THALAMUS_ADMISSION_DEADLINE_SECONDS='5')
        events = [threading.Event() for _ in range(3)]
        cap_release = threading.Event()
        cap_calls = []
        cap_guard = threading.Lock()

        def cap_blocking(path, body, details=None):
            correlation = details.get('correlation_id')
            with cap_guard:
                cap_calls.append(correlation)
            if correlation.startswith('cancel-cap-hold-'):
                events[int(correlation.rsplit('-', 1)[1])].set()
                cap_release.wait(3)
            return (200, 'application/json',
                    b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

        cap_ns['mediate_fixed'] = cap_blocking
        cap_holders = []
        cap_results = []
        for index in range(3):
            thread = threading.Thread(target=lambda i=index: cap_results.append(
                cap_ns['mediate']('/responses', body, f'cancel-cap-holder-{i}',
                                  f'cancel-cap-hold-{i}',
                                  cancel_check=lambda: False)[0]))
            thread.start()
            cap_holders.append(thread)
        try:
            for event in events:
                self.assertTrue(event.wait(2))
            flag = [False]
            outcome = []
            waiter = threading.Thread(target=lambda: outcome.append(cap_ns['mediate'](
                '/responses', body, 'cancel-cap-wait-thread', 'cancel-cap-wait',
                cancel_check=lambda: flag[0])))
            waiter.start()
            self.assertTrue(self._wait_until(
                lambda: cap_ns['DRAIN'].snapshot()['capacity_queued'] == 1))
            flag[0] = True
            waiter.join(2)
            self.assertEqual(len(outcome), 1)
            self.assertEqual(outcome[0][0], 499)
            self.assertEqual(outcome[0].reason, 'client_cancelled')
            self.assertEqual(outcome[0].phase, 'admission')
            self.assertFalse(outcome[0].dispatch_occurred)
            with cap_guard:
                self.assertEqual(sorted(cap_calls),
                                 [f'cancel-cap-hold-{i}' for i in range(3)])
            snapshot = cap_ns['DRAIN'].snapshot()
            self.assertEqual(snapshot['active'], 3)
            self.assertEqual(snapshot['queued'], 0)
            with cap_ns['ROUTER'].reserve_scope(
                    'thread:cancel-cap-wait-thread', tenant='rbx', timeout=0,
                    deadline=time.monotonic() + 1, immediate=True) as lock:
                self.assertTrue(lock)
        finally:
            cap_release.set()
            for thread in cap_holders:
                thread.join(3)
        self.assertEqual(cap_results, [200, 200, 200])
        final = cap_ns['DRAIN'].snapshot()
        self.assertEqual(final['active'], 0)
        self.assertEqual(final['queued'], 0)
        self.assertEqual(final['canceled'], 1)

    def test_p0_5_failures_release_slots_locks_and_allow_recovery(self):
        ns = self._env('mint', THALAMUS_MAX_QUEUE='4',
                       THALAMUS_ADMISSION_DEADLINE_SECONDS='2')
        self._install_simulated_provider(ns, delay=0.01)
        server = self._start(ns, 'mint')
        calls = []
        guard = threading.Lock()

        def failing(path, body, details=None):
            correlation = details.get('correlation_id')
            with guard:
                calls.append((path, correlation))
            if correlation == 'fail-provider':
                raise RuntimeError('simulated provider failure')
            if correlation == 'fail-classifier' and path == ns['CLASSIFIER_PATH']:
                raise RuntimeError('simulated classifier failure')
            if correlation == 'deny-policy':
                raise GatewayDenied('policy_denied', 'denied', source='policy', phase='policy')
            return (200, 'application/json',
                    b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

        ns['mediate_fixed'] = failing
        def post(correlation, session, model=DEEPSEEK):
            return self._post(
                server, {'model': model, 'input': 'test'},
                {'X-Correlation-Id': correlation, 'x-session-id': session})

        status, _, _ = post('fail-provider', 'failure-session')
        self.assertIn(status, (502, 503))
        snapshot = ns['DRAIN'].snapshot()
        self.assertEqual(snapshot['active'], 0)
        self.assertEqual(snapshot['queued'], 0)
        with ns['ROUTER'].reserve_scope('thread:failure-session', tenant='rbx',
                                        timeout=0, deadline=time.monotonic() + 1,
                                        immediate=True) as lock:
            self.assertTrue(lock)
        status, _, _ = post('recover-after-provider', 'failure-session')
        self.assertEqual(status, 200)
        self.assertEqual(ns['DRAIN'].snapshot()['active'], 0)

        status, _, _ = post('deny-policy', 'deny-session')
        self.assertEqual(status, 403)
        self.assertEqual(ns['DRAIN'].snapshot()['active'], 0)
        with ns['ROUTER'].reserve_scope('thread:deny-session', tenant='rbx',
                                        timeout=0, deadline=time.monotonic() + 1,
                                        immediate=True) as lock:
            self.assertTrue(lock)
        status, _, _ = post('recover-after-policy', 'deny-session')
        self.assertEqual(status, 200)

        status, _, _ = post('fail-classifier', 'classifier-session', model=AUTO)
        self.assertIn(status, (502, 503))
        snapshot = ns['DRAIN'].snapshot()
        self.assertEqual(snapshot['active'], 0)
        self.assertEqual(snapshot['queued'], 0)
        self.assertIn((ns['CLASSIFIER_PATH'], 'fail-classifier'), calls)
        with ns['ROUTER'].reserve_scope('thread:classifier-session', tenant='rbx',
                                        timeout=0, deadline=time.monotonic() + 1,
                                        immediate=True) as lock:
            self.assertTrue(lock)
        status, _, _ = post('recover-after-classifier', 'classifier-session')
        self.assertEqual(status, 200)
        final = ns['DRAIN'].snapshot()
        self.assertEqual(final['active'], 0)
        self.assertEqual(final['queued'], 0)

    def test_p0_5_independent_and_shared_history_subagents_progress_on_both_profiles(self):
        for profile in ('mint', 'caue'):
            with self.subTest(profile=profile):
                ns = self._env(profile, THALAMUS_MAX_QUEUE='8',
                               THALAMUS_ADMISSION_DEADLINE_SECONDS='3')
                barrier = threading.Barrier(2)
                calls = []
                guard = threading.Lock()
                outcome = {}

                def concurrent(path, body, details=None):
                    correlation = details.get('correlation_id')
                    with guard:
                        calls.append(correlation)
                    barrier.wait(2)
                    return (200, 'application/json', json.dumps({
                        'id': 'resp_' + correlation,
                        'output': [{'type': 'message', 'id': 'msg_' + correlation}],
                        'usage': {'total_tokens': 1},
                    }).encode())

                ns['mediate_fixed'] = concurrent
                shared_item = {'type': 'message', 'role': 'assistant',
                               'content': 'shared history', 'id': 'msg_shared_history'}

                def request(thread_name, correlation, history_item):
                    payload = json.dumps({'model': DEEPSEEK, 'input': [
                        history_item,
                        {'type': 'message', 'role': 'user', 'content': correlation},
                    ]}).encode()
                    outcome[correlation] = ns['mediate'](
                        '/responses', payload, thread_name, correlation,
                        cancel_check=lambda: False)[0]

                pair_one = [
                    (f'{profile}-parent-thread', f'{profile}-parent-corr', shared_item),
                    (f'{profile}-child-thread', f'{profile}-child-corr', shared_item),
                ]
                threads = [threading.Thread(target=request, args=item) for item in pair_one]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(3)
                self.assertEqual(outcome[f'{profile}-parent-corr'], 200)
                self.assertEqual(outcome[f'{profile}-child-corr'], 200)

                other = {'type': 'message', 'role': 'user', 'content': 'independent'}
                pair_two = [
                    (f'{profile}-independent-a', f'{profile}-ind-a-corr', shared_item),
                    (f'{profile}-independent-b', f'{profile}-ind-b-corr', other),
                ]
                threads = [threading.Thread(target=request, args=item) for item in pair_two]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(3)
                self.assertEqual(outcome[f'{profile}-ind-a-corr'], 200)
                self.assertEqual(outcome[f'{profile}-ind-b-corr'], 200)
                self.assertEqual(set(calls), {
                    f'{profile}-parent-corr', f'{profile}-child-corr',
                    f'{profile}-ind-a-corr', f'{profile}-ind-b-corr'})
                snapshot = ns['DRAIN'].snapshot()
                self.assertEqual(snapshot['active'], 0)
                self.assertEqual(snapshot['queued'], 0)
                self.assertEqual(snapshot['max_active'], 2)
                print(
                    f'p0_5_concurrency_regression profile={profile} '
                    f'parent_child=2 independent=2 max_active=2'
                )

    def test_p0_5_http_disconnect_while_queued_releases_resources(self):
        import socket
        ns = self._env('mint', THALAMUS_MAX_QUEUE='4',
                       THALAMUS_ADMISSION_DEADLINE_SECONDS='5')
        server = self._start(ns, 'mint')
        events = [threading.Event() for _ in range(3)]
        release = threading.Event()
        calls = []
        guard = threading.Lock()

        def blocking(path, body, details=None):
            correlation = details.get('correlation_id')
            with guard:
                calls.append(correlation)
            if correlation.startswith('disconnect-hold-'):
                events[int(correlation.rsplit('-', 1)[1])].set()
                release.wait(3)
            return (200, 'application/json',
                    b'{"id":"r","output":[],"usage":{"total_tokens":1}}')

        ns['mediate_fixed'] = blocking
        body = json.dumps({'model': DEEPSEEK, 'input': 'hold'}).encode()
        holders = []
        results = []
        for index in range(3):
            thread = threading.Thread(target=lambda i=index: results.append(ns['mediate'](
                '/responses', body, f'disconnect-holder-{i}',
                f'disconnect-hold-{i}', cancel_check=lambda: False)[0]))
            thread.start()
            holders.append(thread)
        sock = None
        try:
            for event in events:
                self.assertTrue(event.wait(2))
            payload = json.dumps({'model': DEEPSEEK, 'input': 'disconnect'}).encode()
            raw = (
                b'POST /responses HTTP/1.1\r\n'
                b'Host: 127.0.0.1\r\n'
                b'Authorization: Bearer test\r\n'
                b'Content-Type: application/json\r\n'
                b'X-Correlation-Id: disconnect-wait-corr\r\n'
                b'x-session-id: disconnect-wait-thread\r\n'
                + f'Content-Length: {len(payload)}\r\n'.encode()
                + b'Connection: close\r\n\r\n' + payload
            )
            sock = socket.create_connection(('127.0.0.1', server.server_port), timeout=2)
            sock.sendall(raw)
            self.assertTrue(self._wait_until(
                lambda: ns['DRAIN'].snapshot()['capacity_queued'] == 1))
            with guard:
                self.assertEqual(sorted(calls),
                                 [f'disconnect-hold-{i}' for i in range(3)])
            sock.close()
            self._assert_scope_released(ns, 'thread:disconnect-wait-thread')
            self.assertTrue(self._wait_until(
                lambda: ns['DRAIN'].snapshot()['capacity_queued'] == 0))
            with guard:
                self.assertEqual(sorted(calls),
                                 [f'disconnect-hold-{i}' for i in range(3)])
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            release.set()
            for thread in holders:
                thread.join(3)
        self.assertEqual(results, [200, 200, 200])
        snapshot = ns['DRAIN'].snapshot()
        self.assertEqual(snapshot['active'], 0)
        self.assertEqual(snapshot['queued'], 0)
        self.assertEqual(snapshot['canceled'], 1)
        with guard:
            self.assertNotIn('disconnect-wait-corr', calls)
