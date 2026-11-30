#!/usr/bin/env python3
"""Client-only dependency check. Fixed reads; never starts Langfuse or a worker."""
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

EMPTY_HASH = hashlib.sha256(b'').hexdigest()
FIXTURE_KEY = '_rbx-infra-preflight/readonly-empty-v1'


class ProbeError(Exception):
    """Only fixed safe categories may be returned; never exception messages."""


class DeadlineExpired(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def required(env, key):
    value = env.get(key)
    if not value or len(value) > 8192 or '\x00' in value:
        raise ProbeError('missing_or_invalid_configuration')
    return value


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                      urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def postgres(env):
    # No URL containing a password is placed in argv. psql does not read rc files.
    child = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp', 'PGPASSFILE': '/dev/null',
             'PGHOST': '161.97.147.76', 'PGPORT': '5432', 'PGDATABASE': 'langfuse',
             'PGUSER': 'langfuse', 'PGPASSWORD': required(env, 'POSTGRES_PASSWORD'),
             'PGSSLMODE': 'require', 'PGCONNECT_TIMEOUT': '3',
             'PGOPTIONS': '-c default_transaction_read_only=on -c statement_timeout=1000 '
                          '-c lock_timeout=200 -c idle_in_transaction_session_timeout=2000 '
                          '-c search_path=pg_catalog -c application_name=rbx-langfuse-preflight'}
    sql = ("BEGIN READ ONLY;\nSELECT 'readonly='||current_setting('transaction_read_only');\n"
           "SELECT 'tls='||ssl::text FROM pg_stat_ssl WHERE pid=pg_backend_pid();\n"
           "SELECT 'probe=1';\nROLLBACK;\n")
    result = subprocess.run(['/usr/lib/postgresql/16/bin/psql', '-X', '-q', '-A', '-t', '-w', '-v', 'ON_ERROR_STOP=1'],
                            input=sql, capture_output=True, text=True, env=child, timeout=8)
    if result.returncode or result.stdout.splitlines() != ['readonly=on', 'tls=true', 'probe=1']:
        raise ProbeError('postgres_auth_read_or_tls_failed')
    return {'read_only': True, 'rollback_completed': True, 'tls': 'required',
            'certificate_hostname_verification': False}


def clickhouse(env):
    auth = base64.b64encode(('default:'+required(env, 'CLICKHOUSE_PASSWORD')).encode()).decode()
    # GET sets ClickHouse's read-only mode. Explicit settings on that request
    # can be refused in read-only mode. Check the effective mode with a constant
    # query that reads no tables and sends no URL settings.
    query = urllib.parse.urlencode({
        'query': "SELECT toUInt8(getSetting('readonly') IN (1, 2)) FORMAT TabSeparated",
    })
    request = urllib.request.Request('http://langfuse-clickhouse.langfuse.svc.cluster.local:8123/?'+query,
                                     headers={'Authorization': 'Basic '+auth}, method='GET')
    with opener().open(request, timeout=3) as response:
        if response.status != 200 or response.read(32) != b'1\n':
            raise ProbeError('clickhouse_read_failed')
    return {'read_only': True, 'transport': 'existing_cluster_http'}


def redis(env):
    password = required(env, 'REDIS_PASSWORD').encode()

    def encode(parts):
        return b'*'+str(len(parts)).encode()+b'\r\n'+b''.join(
            b'$'+str(len(part)).encode()+b'\r\n'+part+b'\r\n' for part in parts)

    with socket.create_connection(('langfuse-redis-primary.langfuse.svc.cluster.local', 6379), timeout=3) as sock:
        with sock.makefile('rb') as reader:
            sock.sendall(encode([b'AUTH', password]))
            if reader.readline(128) != b'+OK\r\n':
                raise ProbeError('redis_auth_failed')
            sock.sendall(encode([b'PING']))
            if reader.readline(128) != b'+PONG\r\n':
                raise ProbeError('redis_ping_failed')
    return {'commands': ['AUTH', 'PING'], 'queue_consumed': False,
            'transport': 'existing_cluster_tcp'}


def s3_request(env, now=None):
    # Same SigV4 canonicalization used by the existing backup client, HEAD only.
    access = required(env, 'S3_ACCESS_KEY_ID')
    secret = required(env, 'S3_SECRET_ACCESS_KEY')
    if env.get('S3_FIXTURE_KEY') != FIXTURE_KEY:
        raise ProbeError('approved_fixture_required')
    now = now or dt.datetime.now(dt.timezone.utc)
    stamp, day = now.strftime('%Y%m%dT%H%M%SZ'), now.strftime('%Y%m%d')
    host = 'eu2.contabostorage.com'
    path = urllib.parse.quote('/rbx-langfuse/'+FIXTURE_KEY, safe='/-_.~')
    headers = {'host': host, 'x-amz-date': stamp, 'x-amz-content-sha256': EMPTY_HASH}
    names = ';'.join(sorted(headers))
    canonical_headers = ''.join(k+':'+headers[k]+'\n' for k in sorted(headers))
    canonical = '\n'.join(('HEAD', path, '', canonical_headers, names, EMPTY_HASH))
    scope = day+'/eu2/s3/aws4_request'
    to_sign = '\n'.join(('AWS4-HMAC-SHA256', stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
    key = ('AWS4'+secret).encode()
    for part in (day, 'eu2', 's3', 'aws4_request'):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers['Authorization'] = f'AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={names}, Signature={signature}'
    return urllib.request.Request('https://'+host+path, headers=headers, method='HEAD')


def object_storage(env):
    with opener().open(s3_request(env), timeout=3) as response:
        if response.status != 200 or response.headers.get('Content-Length') != '0':
            raise ProbeError('approved_empty_fixture_not_verified')
    return {'method': 'HEAD', 'fixture_empty': True, 'content_downloaded': False,
            'transport': 'https_with_certificate_verification'}


def run(env=None):
    env = dict(os.environ if env is None else env)
    if env.get('PREFLIGHT_PROFILE') not in ('web', 'worker'):
        return {'passed': False, 'error_class': 'invalid_profile'}
    results = []
    for name, function in [('postgresql', postgres), ('clickhouse', clickhouse),
                           ('redis', redis), ('object_storage', object_storage)]:
        started = time.monotonic()
        try:
            details = function(env)
            row = {'dependency': name, 'passed': True, 'details': details}
        except ProbeError as error:
            row = {'dependency': name, 'passed': False, 'error_class': error.args[0]}
        except urllib.error.HTTPError as error:
            row = {'dependency': name, 'passed': False, 'error_class': 'http_error', 'http_status': error.code}
            error.close()
        except (OSError, ValueError, urllib.error.URLError, subprocess.SubprocessError) as error:
            row = {'dependency': name, 'passed': False, 'error_class': type(error).__name__}
        row['elapsed_ms'] = round((time.monotonic()-started)*1000, 3)
        results.append(row)
        if not row['passed']:
            break
    return {'schema_version': 1, 'profile': env.get('PREFLIGHT_PROFILE', 'unknown'),
            'passed': all(r['passed'] for r in results), 'results': results,
            'application_started': False, 'queue_consumed': False,
            'object_written_or_deleted': False, 'customer_content_read': False}


def main():
    if sys.argv[1:] != ['--client-only']:
        print(json.dumps({'passed': False, 'error_class': 'invalid_invocation'}))
        return 78
    def deadline(signum, frame):
        raise DeadlineExpired()
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(45)
    try:
        receipt = run()
    except DeadlineExpired:
        receipt = {'passed': False, 'error_class': 'total_deadline_exceeded'}
    finally:
        signal.alarm(0)
    print(json.dumps(receipt), flush=True)
    return 0 if receipt['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
