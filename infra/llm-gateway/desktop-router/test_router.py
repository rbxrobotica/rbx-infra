import json
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from router import AUTO, DEEPSEEK, LUNA, MISTRAL, RouteState, classify, route_request, semantic_classify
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
                        return 'dispatch',lambda: (429,'application/json',b'') if metadata['model']==LUNA else (
                            200,'application/json',json.dumps({'id':'r','output':[], 'usage':{'total_tokens':12}}).encode())
                    return 'release',None
                ns['check_phase']=phase
                result=ns['mediate']('/responses',json.dumps({'model':AUTO,'input':'Classifique registros'}).encode(),'t')
                self.assertEqual(result[0],200)
                self.assertEqual([v[0]['model'] for v in seen],[MISTRAL,MISTRAL,LUNA,LUNA,LUNA,LUNA,DEEPSEEK,DEEPSEEK])
                self.assertEqual([v[0]['phase'] for v in seen],['dispatch','release'] * 4)
                self.assertEqual(len({v[0]['route_id'] for v in seen}),1)
                self.assertEqual(seen[1][1]['classifier_result'],'failed')
                self.assertEqual(seen[3][1]['provider_status'],429)
                self.assertEqual(seen[4][0]['classifier_source'],'rules')
                self.assertEqual(seen[7][1]['tokens'],12)


if __name__=='__main__': unittest.main()
