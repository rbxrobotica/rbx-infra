import http.server
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _load_doctor():
    spec = importlib.util.spec_from_file_location(
        'thalamus_client_doctor', ROOT / 'thalamus-client-doctor.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProbeServer:
    def __init__(self, status=200, readyz_status=None, readyz_doc=None):
        self.status = status
        self.readyz_status = readyz_status
        self.readyz_doc = readyz_doc
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/models':
                    body = json.dumps({'object': 'list', 'data': [{'id': 'thalamus-auto'}]}).encode()
                    self.send_response(outer.status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == '/readyz':
                    code = outer.readyz_status if outer.readyz_status is not None else outer.status
                    doc = outer.readyz_doc or {
                        'ready': code == 200, 'draining': False,
                        'storage': 'ok' if code == 200 else 'unavailable',
                        'expired_responses': {'count': 0, 'ciphertext_bytes': 0},
                        'response_replay': {'enabled': True, 'key_present': True},
                    }
                    body = json.dumps(doc).encode()
                    self.send_response(code)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self.server.server_port

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class ClientDoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _codex(self, port=9, retries=1, wire_api='responses'):
        path = self.dir / 'config.toml'
        path.write_text(
            'model_provider = "thalamus"\nmodel = "thalamus-auto"\n'
            '[model_providers.thalamus]\n'
            f'base_url = "http://127.0.0.1:{port}/"\n'
            f'wire_api = "{wire_api}"\n'
            'requires_openai_auth = false\n'
            f'request_max_retries = {retries}\n'
            f'stream_max_retries = {retries}\n'
            '[model_providers.thalamus.auth]\n'
            'command = "/bin/cat"\nargs = ["/secret/token"]\n')
        return path

    def _opencode(self, port=9, token_ref=None, legacy=False):
        path = self.dir / 'opencode.json'
        provider = {
            'name': 'Thalamus',
            'options': {
                'baseURL': f'http://127.0.0.1:{port}',
                'apiKey': token_ref or '{file:client.token}',
            },
            'models': {'thalamus-auto': {'name': 'Thalamus Auto'}},
        }
        doc = {'provider' if not legacy else 'providers': {'thalamus': provider}}
        path.write_text(json.dumps(doc))
        return path

    def test_valid_configs_probe_and_no_secret_leak(self):
        doctor = _load_doctor()
        with ProbeServer(200) as port:
            token = self.dir / 'client.token'
            token.write_text('super-secret-token-value')
            token.chmod(0o600)
            codex = self._codex(port)
            opencode = self._opencode(port)
            args = doctor.argparse.Namespace(
                codex_config=str(codex), opencode_config=str(opencode),
                token_file=str(token), base_url=None, timeout=2,
                no_probe=False, json=True)
            result = doctor.diagnose(args)
            self.assertTrue(result['ok'])
            self.assertEqual(result['probe']['status'], 200)
            self.assertEqual(result['probe']['model_count'], 1)
            self.assertTrue(result['probe']['auth_sent'])
            self.assertTrue(result['readyz_probe']['ok'])
            self.assertTrue(result['readyz_probe']['ready'])
            self.assertEqual(result['readyz_probe']['storage'], 'ok')
            self.assertTrue(result['readyz_probe']['auth_sent'])
            rendered = json.dumps(result)
            self.assertNotIn('super-secret-token-value', rendered)
            self.assertNotIn('/secret/token', rendered)
            self.assertEqual(result['codex']['request_max_retries'], 1)

    def test_readyz_not_ready_or_draining_is_actionable(self):
        doctor = _load_doctor()
        with ProbeServer(200, readyz_status=503, readyz_doc={
                'ready': False, 'draining': False, 'storage': 'unavailable',
                'reason': 'storage_unavailable', 'storage_error': 'OperationalError',
                'expired_responses': {'count': 2, 'ciphertext_bytes': 1024},
                'response_replay': {'enabled': True, 'key_present': True}}) as port:
            args = doctor.argparse.Namespace(
                codex_config=str(self._codex(port)),
                opencode_config=str(self.dir / 'missing.json'),
                token_file=None, base_url=None, timeout=2, no_probe=False, json=True)
            result = doctor.diagnose(args)
            self.assertFalse(result['ok'])
            self.assertEqual(result['readyz_probe']['status'], 503)
            self.assertEqual(result['readyz_probe']['storage'], 'unavailable')
            codes = {item['code'] for item in result['issues']}
            self.assertIn('readyz_storage_unavailable', codes)
        with ProbeServer(200, readyz_status=200, readyz_doc={
                'ready': False, 'draining': True, 'storage': 'ok'}) as port:
            args = doctor.argparse.Namespace(
                codex_config=str(self._codex(port)),
                opencode_config=str(self.dir / 'missing.json'),
                token_file=None, base_url=None, timeout=2, no_probe=False, json=True)
            result = doctor.diagnose(args)
            self.assertEqual(result['readyz_probe']['category'], 'draining')
            self.assertTrue(result['readyz_probe']['ok'] is False)
            self.assertTrue(result['ok'])

    def test_retry_disabled_and_insecure_token_warn(self):
        doctor = _load_doctor()
        codex = self._codex(retries=0)
        opencode = self._opencode()
        token = self.dir / 'client.token'
        token.write_text('secret')
        token.chmod(0o644)
        args = doctor.argparse.Namespace(
            codex_config=str(codex), opencode_config=str(opencode),
            token_file=str(token), base_url=None, timeout=2,
            no_probe=True, json=True)
        result = doctor.diagnose(args)
        codes = {item['code'] for item in result['issues']}
        self.assertIn('codex_stream_retries_disabled', codes)
        self.assertIn('codex_request_retries_disabled', codes)
        self.assertIn('token_file_permissions', codes)
        self.assertTrue(result['ok'])

    def test_malformed_configs_and_missing_token_file_are_critical(self):
        doctor = _load_doctor()
        codex = self.dir / 'config.toml'
        codex.write_text('not = [toml')
        opencode = self._opencode(token_ref='{file:missing.token}')
        args = doctor.argparse.Namespace(
            codex_config=str(codex), opencode_config=str(opencode),
            token_file=None, base_url=None, timeout=2, no_probe=True, json=True)
        result = doctor.diagnose(args)
        codes = {item['code'] for item in result['issues']}
        self.assertIn('codex_config_invalid', codes)
        self.assertIn('opencode_token_file_missing', codes)
        self.assertFalse(result['ok'])

    def test_probe_classifies_auth_and_connection_failure(self):
        doctor = _load_doctor()
        with ProbeServer(401) as port:
            token = self.dir / 'token'
            token.write_text('bad-token')
            token.chmod(0o600)
            args = doctor.argparse.Namespace(
                codex_config=str(self._codex(port)),
                opencode_config=str(self.dir / 'missing.json'),
                token_file=str(token), base_url=None, timeout=2,
                no_probe=False, json=True)
            result = doctor.diagnose(args)
            self.assertEqual(result['probe']['category'], 'auth_rejected')
            self.assertFalse(result['probe']['ok'])
            self.assertFalse(result['ok'])
        # Unused loopback port should classify connection_refused.
        args = doctor.argparse.Namespace(
            codex_config=str(self._codex(1)),
            opencode_config=str(self.dir / 'missing.json'),
            token_file=None, base_url=None, timeout=1, no_probe=False, json=True)
        result = doctor.diagnose(args)
        self.assertIn(result['probe'].get('category'),
                      ('connection_refused', 'connectivity_error', 'timeout'))

    def test_both_provider_and_providers_sections_are_searched(self):
        doctor = _load_doctor()
        path = self.dir / 'opencode.json'
        path.write_text(json.dumps({
            'provider': {'deepseek': {'options': {'baseURL': 'https://api.deepseek.com/v1'}}},
            'providers': {'thalamus': {
                'settings': {'baseURL': 'http://127.0.0.1:18192',
                             'apiKey': '{file:client.token}'},
                'models': {'thalamus-auto': {'name': 'Thalamus Auto'}}}}}))
        result = doctor.inspect_opencode(path)
        self.assertEqual(result['provider_name'], 'thalamus')
        self.assertEqual(result['base_url'], 'http://127.0.0.1:18192')
        self.assertEqual(result['models'], ['thalamus-auto'])

    def test_legacy_opencode_shape_and_inline_key_warning(self):
        doctor = _load_doctor()
        opencode = self._opencode(token_ref='sk-inline', legacy=True)
        result = doctor.inspect_opencode(opencode)
        self.assertEqual(result['base_url'], 'http://127.0.0.1:9')
        self.assertEqual(result['models'], ['thalamus-auto'])
        codes = {item['code'] for item in result['issues']}
        self.assertIn('opencode_inline_api_key', codes)
        self.assertNotIn('sk-inline', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
