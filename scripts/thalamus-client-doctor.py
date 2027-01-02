#!/usr/bin/env python3
"""Offline/local diagnostic for Thalamus client configuration (P5).

Inspects Codex and OpenCode configuration files (without printing tokens or
auth command arguments) and optionally performs a read-only `/models` probe
against the configured gateway base URL. It never sends inference requests.

Exit status: 0 when no critical issue is found, 1 when a critical issue is
present, 2 on invalid CLI usage.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

SCHEMA = 'rbx.thalamus.client-doctor.v1'
DEFAULT_BASE = 'http://127.0.0.1:18192'


def _safe_url(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ''
        if parsed.port:
            host += ':' + str(parsed.port)
        return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, '', ''))
    except ValueError:
        return '<invalid-url>'


def _issue(severity, code, message, recommendation=None):
    return {'severity': severity, 'code': code, 'message': message,
            'recommendation': recommendation}


def inspect_codex(path):
    result = {'present': False, 'path': str(path), 'issues': []}
    if not path.is_file():
        result['issues'].append(_issue(
            'warning', 'codex_config_missing', 'Codex config not found',
            'create ~/.codex/config.toml from THALAMUS-CLIENT-ONBOARDING.md'))
        return result
    result['present'] = True
    if tomllib is None:
        result['issues'].append(_issue(
            'critical', 'toml_parser_unavailable', 'tomllib is not available',
            'use Python 3.11+'))
        return result
    try:
        data = tomllib.loads(path.read_text())
    except Exception as exc:
        result['issues'].append(_issue(
            'critical', 'codex_config_invalid',
            'Codex config could not be parsed: ' + type(exc).__name__,
            'fix TOML syntax and re-run doctor'))
        return result
    result['model'] = data.get('model')
    provider_name = data.get('model_provider')
    result['model_provider'] = provider_name
    providers = data.get('model_providers') if isinstance(
        data.get('model_providers'), dict) else {}
    provider = providers.get(provider_name) if isinstance(provider_name, str) else None
    if not isinstance(provider, dict):
        result['issues'].append(_issue(
            'critical', 'codex_provider_missing',
            'model_provider does not reference a [model_providers.*] section',
            'configure model_provider = "thalamus" and [model_providers.thalamus]'))
        return result
    base_url = provider.get('base_url')
    result['base_url'] = _safe_url(base_url)
    result['wire_api'] = provider.get('wire_api')
    result['requires_openai_auth'] = provider.get('requires_openai_auth')
    request_retries = provider.get('request_max_retries', 0)
    stream_retries = provider.get('stream_max_retries', 0)
    result['request_max_retries'] = request_retries
    result['stream_max_retries'] = stream_retries
    auth = provider.get('auth') if isinstance(provider.get('auth'), dict) else {}
    result['auth_command_present'] = bool(auth.get('command'))
    if provider.get('wire_api') != 'responses':
        result['issues'].append(_issue(
            'warning', 'codex_wire_api',
            'wire_api is not "responses"',
            'set wire_api = "responses" for the governed /responses bridge'))
    if not (isinstance(stream_retries, int) and stream_retries >= 1):
        result['issues'].append(_issue(
            'warning', 'codex_stream_retries_disabled',
            'stream_max_retries is 0; Codex will not recover after a stream drop',
            'set stream_max_retries = 1 (validated replay/idempotency limit)'))
    if not (isinstance(request_retries, int) and request_retries >= 1):
        result['issues'].append(_issue(
            'warning', 'codex_request_retries_disabled',
            'request_max_retries is 0; initial transient failures will not retry',
            'set request_max_retries = 1 (validated replay/idempotency limit)'))
    if provider.get('requires_openai_auth') is True and not auth.get('command'):
        result['issues'].append(_issue(
            'critical', 'codex_auth_unconfigured',
            'requires_openai_auth=true without a provider auth command',
            'set requires_openai_auth=false and configure provider auth command'))
    if not base_url:
        result['issues'].append(_issue(
            'critical', 'codex_base_url_missing',
            'provider base_url is missing',
            'set base_url to the private Thalamus gateway URL'))
    if result.get('base_url') is None and base_url:
        result['issues'].append(_issue(
            'critical', 'codex_base_url_invalid',
            'provider base_url is not a valid URL',
            'use an http(s) URL such as ' + DEFAULT_BASE))
    return result


def _expand_file_reference(value, config_dir):
    if not isinstance(value, str):
        return None
    if value.startswith('{file:') and value.endswith('}'):
        raw = value[len('{file:'):-1]
        raw = os.path.expanduser(raw)
        if not os.path.isabs(raw):
            raw = str(config_dir / raw)
        return Path(raw)
    return None


def inspect_opencode(path):
    result = {'present': False, 'path': str(path), 'issues': []}
    if not path.is_file():
        result['issues'].append(_issue(
            'info', 'opencode_config_missing', 'OpenCode config not found',
            'optional: configure thalamus provider per THALAMUS-CLIENT-ONBOARDING.md'))
        return result
    result['present'] = True
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        result['issues'].append(_issue(
            'critical', 'opencode_config_invalid',
            'OpenCode config could not be parsed: ' + type(exc).__name__,
            'fix JSON syntax and re-run doctor'))
        return result
    provider_maps = []
    for key in ('provider', 'providers'):
        if isinstance(data.get(key), dict):
            provider_maps.append(data[key])
    provider = None
    for name in ('thalamus', 'thalamus-auto'):
        for providers_map in provider_maps:
            if isinstance(providers_map.get(name), dict):
                provider = providers_map[name]
                result['provider_name'] = name
                break
        if provider is not None:
            break
    if provider is None:
        result['issues'].append(_issue(
            'info', 'opencode_thalamus_missing',
            'No governed thalamus provider configured in OpenCode',
            'add provider.thalamus with /responses baseURL for governed mode; direct providers remain allowed'))
        return result
    settings = provider.get('options') if isinstance(provider.get('options'), dict) else provider.get('settings')
    if not isinstance(settings, dict):
        settings = {}
    base_url = settings.get('baseURL') or settings.get('base_url')
    result['base_url'] = _safe_url(base_url)
    api_key = settings.get('apiKey') or settings.get('api_key')
    result['api_key_file_reference'] = isinstance(api_key, str) and api_key.startswith('{file:')
    key_path = _expand_file_reference(api_key, path.parent)
    if key_path is not None:
        result['api_key_file_exists'] = key_path.is_file()
        if not key_path.is_file():
            result['issues'].append(_issue(
                'critical', 'opencode_token_file_missing',
                'OpenCode apiKey file reference does not exist',
                'create the private token file with mode 0600'))
        else:
            try:
                mode = key_path.stat().st_mode
                if mode & (stat.S_IRWXG | stat.S_IRWXO):
                    result['issues'].append(_issue(
                        'warning', 'opencode_token_permissions',
                        'OpenCode token file is group/world accessible',
                        'chmod 600 the token file'))
            except OSError:
                pass
    elif isinstance(api_key, str) and api_key:
        result['issues'].append(_issue(
            'warning', 'opencode_inline_api_key',
            'OpenCode apiKey appears inline in config',
            'use a {file:...} reference with mode 0600, never commit secrets'))
    else:
        result['issues'].append(_issue(
            'warning', 'opencode_api_key_missing',
            'thalamus provider has no apiKey configured',
            'add {file:~/.config/rbx-thalamus-desktop/client.token}'))
    models = provider.get('models') if isinstance(provider.get('models'), dict) else {}
    result['models'] = sorted(models)
    if not models:
        result['issues'].append(_issue(
            'warning', 'opencode_models_missing',
            'thalamus provider has no models configured',
            'configure thalamus-auto model'))
    if not base_url:
        result['issues'].append(_issue(
            'critical', 'opencode_base_url_missing',
            'thalamus provider baseURL is missing',
            'set baseURL to the private Thalamus gateway URL'))
    return result


def check_token_file(path):
    result = {'path': str(path), 'issues': []}
    if not path.is_file():
        result['issues'].append(_issue(
            'warning', 'token_file_missing', 'Token file not found',
            'provide a readable token file or omit --token-file for auth-less probe'))
        result['exists'] = False
        return result
    result['exists'] = True
    try:
        mode = path.stat().st_mode
        result['mode_0600'] = not bool(mode & (stat.S_IRWXG | stat.S_IRWXO))
        if not result['mode_0600']:
            result['issues'].append(_issue(
                'warning', 'token_file_permissions',
                'Token file is group/world accessible', 'chmod 600 the token file'))
    except OSError as exc:
        result['issues'].append(_issue(
            'warning', 'token_file_stat_failed', 'Could not stat token file: ' + type(exc).__name__,
            'check permissions'))
    return result


def _auth_headers(token_file=None):
    headers = {'Accept': 'application/json'}
    token_loaded = False
    if token_file is not None and token_file.is_file():
        try:
            token = token_file.read_text().strip()
            if token:
                headers['Authorization'] = 'Bearer ' + token
                token_loaded = True
        except OSError:
            pass
    return headers, token_loaded


def probe_readyz(base_url, token_file=None, timeout=5.0):
    """Read-only authenticated /readyz probe: gateway/storage/draining state."""
    if not base_url:
        return {'skipped': True, 'reason': 'no_base_url'}
    target = base_url.rstrip('/') + '/readyz'
    headers, token_loaded = _auth_headers(token_file)
    request = urllib.request.Request(target, headers=headers, method='GET')
    import time as _time
    started = _time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(65536)
            elapsed = round((_time.monotonic() - started) * 1000.0, 1)
            payload = {}
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {}
            result = {
                'ok': response.status == 200 and bool(payload.get('ready', True)),
                'status': response.status,
                'url': _safe_url(target),
                'latency_ms': elapsed,
                'auth_sent': token_loaded,
                'ready': bool(payload.get('ready', False)),
                'draining': bool(payload.get('draining', False)),
                'storage': payload.get('storage'),
                'reason': payload.get('reason'),
                'storage_error': payload.get('storage_error'),
                'expired_responses': payload.get('expired_responses'),
                'response_replay': payload.get('response_replay'),
                'unresolved_requests': payload.get('unresolved_requests'),
            }
            if not result['ok']:
                result['category'] = (
                    'draining' if result['draining'] else
                    'storage_unavailable' if result['storage'] == 'unavailable' else
                    str(result['reason'] or 'not_ready'))
                result['recommendation'] = (
                    'gateway is restarting/draining; retry shortly'
                    if result['draining'] else
                    'check SQLite/PVC health and THALAMUS-LEDGER-STORAGE runbook'
                    if result['storage'] == 'unavailable' else
                    'check /readyz reason and gateway logs/correlation')
            return result
    except urllib.error.HTTPError as exc:
        elapsed = round((_time.monotonic() - started) * 1000.0, 1)
        payload = {}
        try:
            payload = json.loads(exc.read(65536))
        except Exception:
            payload = {}
        result = {
            'ok': False, 'status': exc.code, 'url': _safe_url(target),
            'latency_ms': elapsed, 'auth_sent': token_loaded,
            'ready': bool(payload.get('ready', False)),
            'draining': bool(payload.get('draining', False)),
            'storage': payload.get('storage'),
            'reason': payload.get('reason'),
            'storage_error': payload.get('storage_error'),
            'expired_responses': payload.get('expired_responses'),
            'response_replay': payload.get('response_replay'),
            'unresolved_requests': payload.get('unresolved_requests'),
        }
        try:
            exc.close()
        except Exception:
            pass
        if exc.code in (401, 403):
            result['category'] = 'auth_rejected' if token_loaded else 'auth_required'
            result['recommendation'] = 'verify token/provider auth command for /readyz'
        elif result['draining']:
            result['category'] = 'draining'
            result['recommendation'] = 'gateway is restarting/draining; retry shortly'
        elif result['storage'] == 'unavailable':
            result['category'] = 'storage_unavailable'
            result['recommendation'] = 'check SQLite/PVC health and THALAMUS-LEDGER-STORAGE runbook'
        elif exc.code >= 500:
            result['category'] = 'gateway_error'
            result['recommendation'] = 'gateway reported not ready; check storage/policy/logs'
        else:
            result['category'] = 'http_error'
        return result
    except urllib.error.URLError as exc:
        reason = exc.reason
        elapsed = round((_time.monotonic() - started) * 1000.0, 1)
        if isinstance(reason, socket.timeout) or 'timed out' in str(reason):
            category = 'timeout'
        elif isinstance(reason, ConnectionRefusedError) or 'refused' in str(reason):
            category = 'connection_refused'
        elif isinstance(reason, socket.gaierror) or 'name or service' in str(reason):
            category = 'dns_error'
        else:
            category = 'connectivity_error'
        return {'ok': False, 'status': 0, 'url': _safe_url(target),
                'latency_ms': elapsed, 'auth_sent': token_loaded,
                'category': category, 'error_type': type(reason).__name__}
    except Exception as exc:
        return {'ok': False, 'status': 0, 'url': _safe_url(target),
                'category': 'probe_error', 'error_type': type(exc).__name__}


def probe(base_url, token_file=None, timeout=5.0):
    if not base_url:
        return {'skipped': True, 'reason': 'no_base_url'}
    target = base_url.rstrip('/') + '/models'
    headers = {'Accept': 'application/json'}
    token_loaded = False
    if token_file is not None and token_file.is_file():
        try:
            token = token_file.read_text().strip()
            if token:
                headers['Authorization'] = 'Bearer ' + token
                token_loaded = True
        except OSError:
            pass
    request = urllib.request.Request(target, headers=headers, method='GET')
    started = __import__('time').monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(2048)
            elapsed = round((__import__('time').monotonic() - started) * 1000.0, 1)
            result = {'ok': True, 'status': response.status,
                      'url': _safe_url(target), 'latency_ms': elapsed,
                      'auth_sent': token_loaded}
            if response.status != 200:
                result['ok'] = False
            try:
                payload = json.loads(body)
                models = payload.get('data') if isinstance(payload, dict) else None
                if isinstance(models, list):
                    result['model_count'] = len(models)
            except Exception:
                pass
            return result
    except urllib.error.HTTPError as exc:
        elapsed = round((__import__('time').monotonic() - started) * 1000.0, 1)
        result = {'ok': False, 'status': exc.code, 'url': _safe_url(target),
                  'latency_ms': elapsed, 'auth_sent': token_loaded}
        try:
            exc.close()
        except Exception:
            pass
        if exc.code in (401, 403):
            result['category'] = 'auth_rejected' if token_loaded else 'auth_required'
            result['recommendation'] = (
                'verify token/provider auth command; token was rejected'
                if token_loaded else 'pass --token-file to test authenticated /models')
        elif exc.code == 404:
            result['category'] = 'path_not_found'
            result['recommendation'] = 'check base_url path and gateway /models route'
        elif exc.code == 429:
            result['category'] = 'local_overload'
            result['recommendation'] = 'retry after Retry-After; check admission limits'
        elif exc.code >= 500:
            result['category'] = 'gateway_error'
            result['recommendation'] = 'check gateway /readyz, storage and policy health'
        else:
            result['category'] = 'http_error'
        return result
    except urllib.error.URLError as exc:
        reason = exc.reason
        elapsed = round((__import__('time').monotonic() - started) * 1000.0, 1)
        if isinstance(reason, socket.timeout) or 'timed out' in str(reason):
            category = 'timeout'
            rec = 'check tunnel/Tailscale connectivity and latency'
        elif isinstance(reason, ConnectionRefusedError) or 'refused' in str(reason):
            category = 'connection_refused'
            rec = 'start the private Mint/Tailscale forward or verify base_url'
        elif isinstance(reason, socket.gaierror) or 'name or service' in str(reason):
            category = 'dns_error'
            rec = 'fix hostname/DNS or use the loopback/private URL'
        else:
            category = 'connectivity_error'
            rec = 'check private tunnel/network policy and gateway readiness'
        return {'ok': False, 'status': 0, 'url': _safe_url(target),
                'latency_ms': elapsed, 'auth_sent': token_loaded,
                'category': category, 'recommendation': rec,
                'error_type': type(reason).__name__}
    except Exception as exc:
        return {'ok': False, 'status': 0, 'url': _safe_url(target),
                'category': 'probe_error', 'error_type': type(exc).__name__}


def diagnose(args):
    codex_path = Path(args.codex_config).expanduser()
    opencode_path = Path(args.opencode_config).expanduser()
    codex = inspect_codex(codex_path)
    opencode = inspect_opencode(opencode_path)
    issues = []
    issues.extend(codex.get('issues', []))
    issues.extend(opencode.get('issues', []))
    token_path = Path(args.token_file).expanduser() if args.token_file else None
    token = None
    if token_path is not None:
        token = check_token_file(token_path)
        issues.extend(token.get('issues', []))
    base_url = args.base_url or codex.get('base_url') or opencode.get('base_url')
    probe_result = {'skipped': True, 'reason': 'disabled'}
    readyz_result = {'skipped': True, 'reason': 'disabled'}
    if not args.no_probe:
        probe_result = probe(base_url, token_path, timeout=args.timeout)
        if not probe_result.get('skipped') and not probe_result.get('ok'):
            category = probe_result.get('category')
            severity = 'warning' if category == 'auth_required' and token_path is None else 'critical'
            issues.append(_issue(
                severity, 'probe_' + str(category or 'failed'),
                'Gateway /models probe failed: ' + str(category or probe_result.get('status')),
                probe_result.get('recommendation')))
        readyz_result = probe_readyz(base_url, token_path, timeout=args.timeout)
        if not readyz_result.get('skipped') and not readyz_result.get('ok'):
            category = readyz_result.get('category') or 'not_ready'
            if category == 'draining':
                severity = 'warning'
            elif category == 'auth_required' and token_path is None:
                severity = 'warning'
            else:
                severity = 'critical'
            issues.append(_issue(
                severity, 'readyz_' + str(category),
                'Gateway /readyz probe failed: ' + str(category),
                readyz_result.get('recommendation') or
                'inspect source/error/phase/reconnection and THALAMUS-RESPONSE-RECOVERY.md'))
    critical = [item for item in issues if item['severity'] == 'critical']
    warnings = [item for item in issues if item['severity'] == 'warning']
    result = {
        'schema': SCHEMA,
        'codex': codex,
        'opencode': opencode,
        'token_file': None if token is None else {
            key: value for key, value in token.items() if key != 'issues'},
        'probe': probe_result,
        'readyz_probe': readyz_result,
        'issues': issues,
        'ok': not critical,
        'critical_count': len(critical),
        'warning_count': len(warnings),
    }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex-config', default='~/.codex/config.toml')
    parser.add_argument('--opencode-config', default='~/.config/opencode/opencode.json')
    parser.add_argument('--token-file')
    parser.add_argument('--base-url')
    parser.add_argument('--timeout', type=float, default=5.0)
    parser.add_argument('--no-probe', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    result = diagnose(args)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print('Thalamus client doctor:', 'OK' if result['ok'] else 'CRITICAL')
        print('  codex:', result['codex'].get('base_url'), 'present=' + str(result['codex']['present']))
        print('  opencode:', result['opencode'].get('base_url'), 'present=' + str(result['opencode']['present']))
        print('  probe:', result['probe'])
        print('  readyz probe:', result['readyz_probe'])
        for item in result['issues']:
            print('  [%s] %s: %s' % (item['severity'], item['code'], item['message']))
            if item.get('recommendation'):
                print('    ->', item['recommendation'])
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
