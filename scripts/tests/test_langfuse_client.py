import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT/path)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


client = module('client', 'scripts/langfuse-preflight/client.py')
archive = module('archive', 'scripts/plausible/s3_archive.py')
ENV = {'PREFLIGHT_PROFILE': 'web', 'POSTGRES_PASSWORD': 'never-log-this-pg-secret',
       'CLICKHOUSE_PASSWORD': 'never-log-this-ch-secret', 'REDIS_PASSWORD': 'never-log-this-redis-secret',
       'S3_ACCESS_KEY_ID': 'synthetic-access-id', 'S3_SECRET_ACCESS_KEY': 'synthetic-secret',
       'S3_FIXTURE_KEY': client.FIXTURE_KEY}


class DependencyClientTests(unittest.TestCase):
    def test_postgres_requires_readonly_tls_and_rollback_without_secret_in_argv(self):
        result = SimpleNamespace(returncode=0, stdout='readonly=on\ntls=true\nprobe=1\n')
        with patch.object(client.subprocess, 'run', return_value=result) as run:
            self.assertTrue(client.postgres(ENV)['rollback_completed'])
        args, kwargs = run.call_args
        self.assertNotIn(ENV['POSTGRES_PASSWORD'], repr(args))
        self.assertEqual(kwargs['env']['PGSSLMODE'], 'require')
        self.assertIn('default_transaction_read_only=on', kwargs['env']['PGOPTIONS'])
        self.assertIn('BEGIN READ ONLY', kwargs['input'])
        self.assertTrue(kwargs['input'].endswith('ROLLBACK;\n'))

    def test_postgres_plaintext_or_wrong_readonly_result_fails(self):
        result = SimpleNamespace(returncode=0, stdout='readonly=on\ntls=false\nprobe=1\n')
        with patch.object(client.subprocess, 'run', return_value=result):
            with self.assertRaises(client.ProbeError):
                client.postgres(ENV)

    def test_error_receipt_never_includes_credential_exception_text(self):
        with patch.object(client, 'postgres', side_effect=OSError(ENV['POSTGRES_PASSWORD'])), \
             patch.object(client, 'clickhouse', return_value={}), \
             patch.object(client, 'redis', return_value={}), \
             patch.object(client, 'object_storage', return_value={}):
            receipt = client.run(ENV)
        self.assertFalse(receipt['passed'])
        self.assertNotIn(ENV['POSTGRES_PASSWORD'], json.dumps(receipt))

    def test_clickhouse_is_authenticated_fixed_readonly_select(self):
        response = MagicMock(status=200)
        response.read.return_value = b'1\n'
        context = MagicMock()
        context.__enter__.return_value = response
        open_mock = MagicMock()
        open_mock.open.return_value = context
        with patch.object(client, 'opener', return_value=open_mock):
            self.assertTrue(client.clickhouse(ENV)['read_only'])
        request = open_mock.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(parse_qs(urlsplit(request.full_url).query), {
            'query': ["SELECT toUInt8(getSetting('readonly') IN (1, 2)) FORMAT TabSeparated"],
        })
        self.assertNotIn(ENV['CLICKHOUSE_PASSWORD'], request.full_url)
        self.assertEqual(open_mock.open.call_args.kwargs['timeout'], 3)

    def test_clickhouse_requires_effective_readonly_mode(self):
        response = MagicMock(status=200)
        response.read.return_value = b'0\n'
        context = MagicMock()
        context.__enter__.return_value = response
        with patch.object(client, 'opener') as opener:
            opener.return_value.open.return_value = context
            with self.assertRaises(client.ProbeError):
                client.clickhouse(ENV)

    def test_redis_auth_and_ping_do_not_consume_queue(self):
        sock, reader = MagicMock(), MagicMock()
        sock.__enter__.return_value = sock
        sock.makefile.return_value.__enter__.return_value = reader
        reader.readline.side_effect = [b'+OK\r\n', b'+PONG\r\n']
        with patch.object(client.socket, 'create_connection', return_value=sock):
            self.assertFalse(client.redis(ENV)['queue_consumed'])
        commands = [c.args[0] for c in sock.sendall.call_args_list]
        self.assertEqual(len(commands), 2)
        self.assertIn(b'AUTH', commands[0])
        self.assertIn(b'PING', commands[1])

    def test_signed_head_matches_existing_backup_signer(self):
        now = dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc)
        config = SimpleNamespace(endpoint='https://eu2.contabostorage.com', region='eu2',
                                 bucket='rbx-langfuse', scope='plausible', session_token=None,
                                 access_key=ENV['S3_ACCESS_KEY_ID'], secret_key=ENV['S3_SECRET_ACCESS_KEY'])
        with patch.object(archive, 'validate_key', side_effect=lambda key, **kw: key), \
             patch.object(archive.dt, 'datetime', SimpleNamespace(now=lambda tz: now)):
            expected = archive.ArchiveClient(config)._signed_request('HEAD', client.FIXTURE_KEY, {}, {}, client.EMPTY_HASH, None)
            actual = client.s3_request(ENV, now=now)
        self.assertEqual(actual.full_url, expected.full_url)
        self.assertEqual(actual.get_header('Authorization'), expected.get_header('Authorization'))
        self.assertEqual(actual.get_method(), 'HEAD')
        self.assertIsNone(actual.data)

    def test_unapproved_fixture_is_rejected_before_request(self):
        with self.assertRaises(client.ProbeError):
            client.s3_request({**ENV, 'S3_FIXTURE_KEY': 'customer-private-file'})

    def test_redirect_never_forwards_signed_headers(self):
        self.assertIsNone(client.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.invalid'))

    def test_global_deadline_is_not_swallowed_as_dependency_failure(self):
        with patch.object(client, 'postgres', side_effect=client.DeadlineExpired):
            with self.assertRaises(client.DeadlineExpired):
                client.run(ENV)

    def test_unknown_profile_is_rejected_without_echoing_it(self):
        receipt = client.run({**ENV, 'PREFLIGHT_PROFILE': ENV['POSTGRES_PASSWORD']})
        self.assertFalse(receipt['passed'])
        self.assertNotIn(ENV['POSTGRES_PASSWORD'], json.dumps(receipt))

    @unittest.skipUnless(os.environ.get('RBX_EXACT_IMAGE_TEST') == '1', 'Exact image consumer runs in CI')
    def test_exact_image_has_pg16_client_at_reviewed_path(self):
        result = subprocess.run(['/usr/lib/postgresql/16/bin/psql', '--version'],
                                capture_output=True, text=True, check=True, timeout=3)
        self.assertIn(' 16.', result.stdout)


if __name__ == '__main__':
    unittest.main()
