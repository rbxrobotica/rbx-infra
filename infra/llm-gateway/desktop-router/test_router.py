import json
import os
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from router import AUTO, DEEPSEEK, LUNA, MISTRAL, CIRCUIT_OPEN, UNKNOWN_OUTCOME, CircuitBreaker, RouteState, classify, route_request, semantic_classify
from render import render


def ok(model):
    return 200, 'application/json', json.dumps({'id': 'resp_' + model, 'output': [{'id':'msg_' + model}]}).encode()


class RouterTests(unittest.TestCase):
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

    def test_automatic_effort_for_complex_tasks(self):
        from router import normalized
        self.assertEqual(normalized({'input':'Analise incidente de produção','reasoning':{'effort':'low'}}, LUNA)['reasoning']['effort'],'high')
        self.assertEqual(normalized({'input':'Responda OK','reasoning':{'effort':'low'}}, DEEPSEEK)['reasoning']['effort'],'low')

    def test_desktop_correlation_variants(self):
        from router import desktop_thread
        self.assertEqual(desktop_thread({'session-id':'thread-1'}),'thread-1')
        self.assertEqual(desktop_thread({'thread-id':'thread-2'}),'thread-2')
        self.assertEqual(desktop_thread({'x-codex-turn-metadata':'{"thread_id":"thread-3"}'}),'thread-3')
        self.assertIsNone(desktop_thread({'x-codex-turn-metadata':'{"turn_id":"turn-4"}'}))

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

                def mediate(*args):
                    calls.append(args)
                    entered.set()
                    if not finish.wait(5):
                        raise RuntimeError('test deadline')
                    return 200, 'application/json', b'{}'

                namespace.update(mediate=mediate, verify_bearer=lambda _: (200, ''),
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

                result = []
                worker = threading.Thread(target=lambda: result.append(request(front, 'POST', '/responses', '{}')))
                try:
                    self.assertEqual(request(front, 'GET', '/readyz')[0], 200)
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    drain = namespace['DRAIN']
                    drain.begin()
                    self.assertEqual(request(front, 'GET', '/readyz')[0], 503)
                    self.assertEqual(request(front, 'POST', '/responses', '{}')[0], 503)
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
