"""Durable request identity, exposure ledger and bounded response replay.

Standard-library only because this module is embedded into the generated Mint
and Cauê bridges. It never logs request or response content, never stores
provider credentials and never decides routing policy by itself.
"""
import base64
import contextlib
import ctypes
import ctypes.util
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import weakref

IDEMPOTENCY_KEY_RE = re.compile(r'[A-Za-z0-9_.:/=+-]{8,200}')
MAX_RESPONSE_BYTES = 12 * 1024 * 1024
UNKNOWN_STATUSES = frozenset((408, 500, 502, 503, 504, 598))
TERMINAL_REQUEST_STATES = frozenset((
    'completed', 'completed_no_replay', 'rejected', 'outcome_unknown',
    'reconciled_not_executed', 'reconciled_unavailable',
))
ACTIVE_ATTEMPT_STATES = frozenset(('reserved', 'dispatched'))
UNSETTLED_EXPOSURE_STATES = frozenset(('reserved', 'unknown'))
DEFAULT_LEASE_SECONDS = 600.0
DEFAULT_RESPONSE_RETENTION_SECONDS = 900.0
MAX_RESPONSE_RETENTION_SECONDS = 900.0
DEFAULT_RESPONSE_STORE_LIMIT_BYTES = 128 * 1024 * 1024
PRICE_BOOK_VERSION = 'thalamus-conservative-2026-12-31-v2'
TARIFFS = {
    # rates are micros per million tokens: input, cached_input, cache_write, output
    'deepseek-flash': ((300000, 6000, 300000, 1200000), 32768, 'deepseek-peak-ceiling-2026-12-29'),
    'gpt-6-luna': (
        (250000, 20000, 250000, 750000), 32768, 'openai-long-context-ceiling-2026-12-29'),
    # Official Mistral standard global pricing fetched 2026-12-31:
    # https://docs.mistral.ai/inference/pricing ($0.105 input, $0.0125 cached
    # input, $0.30 output per million tokens). No cache-write rate is
    # published, so cache writes are conservatively charged at the input rate.
    # Regional (EU) inference is +10% and needs a separate tariff snapshot.
    'mistral-5-nano': (
        (105000, 12500, 105000, 300000), 32768, 'mistral-standard-2026-12-31'),
}
OUTPUT_TOKEN_DEFAULT = 32768


class LedgerDenied(Exception):
    """Stable machine-readable idempotency or exposure denial."""
    def __init__(self, reason_code, message=None, *, status=409, source='local',
                 phase='idempotency', retryable=False, category=None):
        super().__init__(message or reason_code)
        self.reason_code = reason_code
        self.status = status
        self.source = source
        self.phase = phase
        self.retryable = retryable
        self.category = category


def _log(event, **fields):
    payload = {'event': event}
    payload.update({key: value for key, value in fields.items() if value is not None})
    print('audit_event', json.dumps(payload, sort_keys=True, separators=(',', ':')),
          flush=True)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode('utf-8')


def _header(headers, name):
    if not headers:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    target = name.lower()
    for key, item in headers.items():
        if key.lower() == target:
            return item
    return None


def request_fingerprint(path, req):
    """Bind an idempotency key to the canonical desktop request."""
    material = _canonical({'path': path, 'request': req})
    return hashlib.sha256(material).hexdigest()


def _codex_key(headers, path, fingerprint):
    raw = _header(headers, 'x-codex-turn-metadata')
    if not isinstance(raw, str) or len(raw) > 8192:
        return None
    try:
        metadata = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(metadata, dict):
        return None
    thread_id = metadata.get('thread_id')
    turn_id = metadata.get('turn_id')
    request_kind = metadata.get('request_kind')
    installation_id = metadata.get('installation_id')
    if not all(isinstance(value, str) and 0 < len(value) <= 200
               for value in (thread_id, turn_id, request_kind)):
        return None
    if installation_id is not None and (not isinstance(installation_id, str)
                                        or len(installation_id) > 200):
        return None
    # Codex 0.177.1 reuses thread_id and turn_id across tool-loop model calls;
    # only the canonical payload distinguishes one logical request from the
    # next. The same retry reuses both the identifiers and the payload.
    material = _canonical({
        'client': 'codex', 'installation_id': installation_id,
        'thread_id': thread_id, 'turn_id': turn_id,
        'request_kind': request_kind, 'path': path, 'fingerprint': fingerprint,
    })
    return 'codex-' + hashlib.sha256(material).hexdigest()


def _opencode_key(headers, path, fingerprint):
    """Derive a retry-safe identity for OpenCode named sessions.

    OpenCode 2.6.7 sends session aliases but no request id; its retries reuse
    the byte-identical body and only change trace headers. Derive the key from
    the validated session + canonical request payload so a retry replays the
    same ledger record and a new turn gets a new record. Only explicit
    OpenCode headers are considered; Codex and anonymous requests are not
    affected.
    """
    values = []
    for field in ('x-opencode-session-id', 'x-opencode-session', 'x-session-affinity'):
        value = _header(headers, field)
        if value is not None:
            values.append(value)
    if not values:
        return None
    # OpenCode 2.6.7 also aliases the same session in x-session-id; when an
    # OpenCode identity header is present, a conflicting generic alias is a
    # malformed request rather than a silent second session.
    generic_session = _header(headers, 'x-session-id')
    if generic_session is not None:
        values.append(generic_session)
    if any(not isinstance(value, str)
           or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', value)
           for value in values) or len(set(values)) != 1:
        raise LedgerDenied('invalid_request', 'Conflicting or invalid OpenCode session headers',
                           status=400, phase='validation', category='validation')
    material = _canonical({
        'client': 'opencode', 'session': values[0], 'path': path,
        'fingerprint': fingerprint,
    })
    return 'opencode-' + hashlib.sha256(material).hexdigest()


def identify_request(headers, path, body):
    """Return a stable logical request identity, or None for ephemeral calls.

    Explicit Idempotency-Key / X-Idempotency-Key headers are authoritative and
    compared against the payload fingerprint by the ledger. Codex and OpenCode
    clients use derived per-request identities because their wire retry
    headers identify the session/conversation, not the individual model call.
    """
    explicit = _header(headers, 'idempotency-key')
    if explicit is None:
        explicit = _header(headers, 'x-idempotency-key')
    if explicit is not None:
        if not isinstance(explicit, str) or not IDEMPOTENCY_KEY_RE.fullmatch(explicit):
            raise LedgerDenied('invalid_idempotency_key',
                               'Idempotency-Key must be 8-200 safe characters',
                               status=400, phase='validation', category='validation')
        req = json.loads(body, object_pairs_hook=_unique_fields)
        if not isinstance(req, dict):
            raise LedgerDenied('invalid_request', 'Request body must be a JSON object',
                               status=400, phase='validation', category='validation')
        return {'key': 'explicit:' + explicit, 'source': 'header',
                'fingerprint': request_fingerprint(path, req)}
    try:
        req = json.loads(body, object_pairs_hook=_unique_fields)
    except (ValueError, TypeError):
        return None
    if not isinstance(req, dict):
        return None
    fingerprint = request_fingerprint(path, req)
    derived = _codex_key(headers, path, fingerprint)
    if derived:
        return {'key': derived, 'source': 'codex_turn_metadata',
                'fingerprint': fingerprint}
    opencode = _opencode_key(headers, path, fingerprint)
    if opencode:
        return {'key': opencode, 'source': 'opencode_session',
                'fingerprint': fingerprint}
    return None


def request_idempotency_key(headers, path, body):
    """Compatibility alias used by generated gateways."""
    return identify_request(headers, path, body)


def _unique_fields(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError('duplicate JSON field')
    return obj


def response_vault_key(value):
    if value is None or value == '':
        return None
    if isinstance(value, bytes):
        raw = value
    else:
        text = str(value).strip()
        try:
            if len(text) == 64 and re.fullmatch(r'[0-9a-fA-F]{64}', text):
                raw = bytes.fromhex(text)
            else:
                raw = base64.b64decode(text, validate=True)
        except (ValueError, TypeError):
            raw = text.encode('utf-8')
    if len(raw) < 16:
        raise ValueError('response vault key must be at least 16 bytes')
    return hashlib.sha256(raw).digest()


_EVP_CTRL_GCM_SET_IVLEN = 0x9
_EVP_CTRL_GCM_GET_TAG = 0x10
_EVP_CTRL_GCM_SET_TAG = 0x11
_AES_256_GCM_KEY_BYTES = 32
_GCM_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_LIBCRYPTO = None
_LIBCRYPTO_ERROR = None


def _load_libcrypto():
    """Load OpenSSL's libcrypto for the standardized AES-256-GCM primitive.

    The official python:slim bridge image does not ship third-party Python
    crypto packages, but Python's own ssl/hashlib modules already link
    OpenSSL, so libcrypto is present in every supported runtime. If it is not,
    response replay fails closed rather than falling back to a bespoke cipher.
    """
    global _LIBCRYPTO, _LIBCRYPTO_ERROR
    if _LIBCRYPTO is not None:
        return _LIBCRYPTO
    if _LIBCRYPTO_ERROR is not None:
        raise ValueError(_LIBCRYPTO_ERROR)
    try:
        path = ctypes.util.find_library('crypto') or 'libcrypto.so.3'
        lib = ctypes.CDLL(path)
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
        for name in ('EVP_EncryptInit_ex', 'EVP_DecryptInit_ex'):
            getattr(lib, name).argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_void_p]
            getattr(lib, name).restype = ctypes.c_int
        for name in ('EVP_EncryptUpdate', 'EVP_DecryptUpdate'):
            getattr(lib, name).argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                ctypes.c_void_p, ctypes.c_int]
            getattr(lib, name).restype = ctypes.c_int
        for name in ('EVP_EncryptFinal_ex', 'EVP_DecryptFinal_ex'):
            getattr(lib, name).argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
            getattr(lib, name).restype = ctypes.c_int
        lib.EVP_CIPHER_CTX_ctrl.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
    except (OSError, AttributeError) as exc:
        _LIBCRYPTO_ERROR = f'OpenSSL libcrypto unavailable for response vault: {type(exc).__name__}'
        raise ValueError(_LIBCRYPTO_ERROR) from exc
    _LIBCRYPTO = lib
    return lib


def _c_buffer(data):
    if not data:
        return None
    return (ctypes.c_ubyte * len(data)).from_buffer_copy(data)


class ResponseVault:
    """AES-256-GCM authenticated encryption for bounded response storage.

    Uses the standardized OpenSSL EVP AES-256-GCM construction (96-bit random
    nonce, 128-bit authentication tag) with the request identity bound as
    additional authenticated data. Version prefix `v2`; replay stays disabled
    unless the operator explicitly enables it and supplies a vault key.
    """
    VERSION = b'v2'
    COMPRESSED_VERSION = b'v3'
    AAD_PREFIX = b'thalamus-response-v2\0'

    def __init__(self, key, previous_keys=None, compress=False):
        primary = response_vault_key(key)
        if primary is None:
            raise ValueError('response vault key required')
        if len(primary) != _AES_256_GCM_KEY_BYTES:
            raise ValueError('response vault key derivation failed')
        keys = [primary]
        for previous in previous_keys or []:
            derived = response_vault_key(previous)
            if derived is None:
                continue
            if len(derived) != _AES_256_GCM_KEY_BYTES:
                raise ValueError('response vault previous key derivation failed')
            if derived not in keys:
                keys.append(derived)
        # `key` remains the active encryption key; `keys` includes previous
        # rotation keys for decrypting responses written before rotation.
        self.key = primary
        self.keys = tuple(keys)
        self.compress = bool(compress)
        _load_libcrypto()

    def encrypt(self, plaintext, associated):
        if not isinstance(plaintext, (bytes, bytearray)):
            raise ValueError('response must be bytes')
        plaintext = bytes(plaintext)
        version = self.VERSION
        payload = plaintext
        if self.compress and plaintext:
            try:
                compressed = gzip.compress(plaintext, compresslevel=6, mtime=0)
            except (OSError, ValueError):
                compressed = None
            if compressed is not None and len(compressed) + 1 < len(plaintext):
                version = self.COMPRESSED_VERSION
                payload = compressed
        lib = _load_libcrypto()
        nonce = os.urandom(_GCM_NONCE_BYTES)
        aad = self.AAD_PREFIX + associated.encode('utf-8')
        ciphertext = (ctypes.c_ubyte * (len(plaintext) + 16))()
        outlen = ctypes.c_int(0)
        ctx = lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise ValueError('response vault cipher context unavailable')
        try:
            if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
                raise ValueError('response vault cipher init failed')
            if lib.EVP_CIPHER_CTX_ctrl(
                    ctx, _EVP_CTRL_GCM_SET_IVLEN, _GCM_NONCE_BYTES, None) != 1:
                raise ValueError('response vault nonce setup failed')
            key_buf = _c_buffer(self.key)
            nonce_buf = _c_buffer(nonce)
            if lib.EVP_EncryptInit_ex(ctx, None, None, key_buf, nonce_buf) != 1:
                raise ValueError('response vault key setup failed')
            aad_buf = _c_buffer(aad)
            if lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(outlen), aad_buf, len(aad)) != 1:
                raise ValueError('response vault aad update failed')
            pt_buf = _c_buffer(payload) or ctypes.c_ubyte(0)
            outlen.value = 0
            if lib.EVP_EncryptUpdate(
                    ctx, ciphertext, ctypes.byref(outlen), ctypes.cast(
                        ctypes.byref(pt_buf), ctypes.c_void_p) if not payload else pt_buf,
                    len(payload)) != 1:
                raise ValueError('response vault encryption failed')
            total = outlen.value
            if lib.EVP_EncryptFinal_ex(
                    ctx, ctypes.byref(ciphertext, total), ctypes.byref(outlen)) != 1:
                raise ValueError('response vault encryption finalization failed')
            total += outlen.value
            tag = (ctypes.c_ubyte * _GCM_TAG_BYTES)()
            if lib.EVP_CIPHER_CTX_ctrl(
                    ctx, _EVP_CTRL_GCM_GET_TAG, _GCM_TAG_BYTES,
                    ctypes.cast(tag, ctypes.c_void_p)) != 1:
                raise ValueError('response vault tag retrieval failed')
            return version + nonce + bytes(tag) + bytes(ciphertext[:total])
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)

    def _decrypt_with_key(self, key, blob, nonce, tag, ciphertext, aad):
        lib = _load_libcrypto()
        plaintext = (ctypes.c_ubyte * (len(ciphertext) + 16))()
        outlen = ctypes.c_int(0)
        ctx = lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise ValueError('response vault cipher context unavailable')
        try:
            if lib.EVP_DecryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
                raise ValueError('response vault cipher init failed')
            if lib.EVP_CIPHER_CTX_ctrl(
                    ctx, _EVP_CTRL_GCM_SET_IVLEN, _GCM_NONCE_BYTES, None) != 1:
                raise ValueError('response vault nonce setup failed')
            key_buf = _c_buffer(key)
            nonce_buf = _c_buffer(nonce)
            if lib.EVP_DecryptInit_ex(ctx, None, None, key_buf, nonce_buf) != 1:
                raise ValueError('response vault key setup failed')
            aad_buf = _c_buffer(aad)
            if lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(outlen), aad_buf, len(aad)) != 1:
                raise ValueError('response vault aad update failed')
            ct_buf = _c_buffer(ciphertext) or ctypes.c_ubyte(0)
            outlen.value = 0
            if lib.EVP_DecryptUpdate(
                    ctx, plaintext, ctypes.byref(outlen), ctypes.cast(
                        ctypes.byref(ct_buf), ctypes.c_void_p) if not ciphertext else ct_buf,
                    len(ciphertext)) != 1:
                raise ValueError('response vault decryption failed')
            total = outlen.value
            tag_buf = _c_buffer(tag)
            if lib.EVP_CIPHER_CTX_ctrl(
                    ctx, _EVP_CTRL_GCM_SET_TAG, _GCM_TAG_BYTES,
                    ctypes.cast(tag_buf, ctypes.c_void_p)) != 1:
                raise ValueError('response vault tag setup failed')
            if lib.EVP_DecryptFinal_ex(
                    ctx, ctypes.byref(plaintext, total), ctypes.byref(outlen)) != 1:
                raise ValueError('encrypted response authentication failed')
            total += outlen.value
            return bytes(plaintext[:total])
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)

    def decrypt(self, blob, associated):
        if not isinstance(blob, (bytes, bytearray)):
            raise ValueError('invalid encrypted response')
        blob = bytes(blob)
        header = len(self.VERSION) + _GCM_NONCE_BYTES + _GCM_TAG_BYTES
        if len(blob) < header:
            raise ValueError('invalid encrypted response')
        version = blob[:len(self.VERSION)]
        if version not in (self.VERSION, self.COMPRESSED_VERSION):
            raise ValueError('unsupported encrypted response version')
        nonce_start = len(self.VERSION)
        tag_start = nonce_start + _GCM_NONCE_BYTES
        body_start = tag_start + _GCM_TAG_BYTES
        nonce = blob[nonce_start:tag_start]
        tag = blob[tag_start:body_start]
        ciphertext = blob[body_start:]
        aad = self.AAD_PREFIX + associated.encode('utf-8')
        last_error = None
        for key in self.keys:
            try:
                plain = self._decrypt_with_key(key, blob, nonce, tag, ciphertext, aad)
                if version == self.COMPRESSED_VERSION:
                    try:
                        plain = gzip.decompress(plain)
                    except (OSError, ValueError) as exc:
                        raise ValueError('compressed response decode failed') from exc
                return plain
            except ValueError as exc:
                last_error = exc
        raise last_error or ValueError('encrypted response authentication failed')


def _period_start(period, now):
    if period == 'total':
        return 0.0
    if period == 'day':
        return now - (now % 86400)
    if period == 'month':
        import datetime
        current = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
        start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp()
    raise ValueError('unsupported exposure cap period')


def estimate_exposure(model, body):
    """Conservative maximum provider exposure before dispatch.

    Input token count is bounded by request UTF-8 byte length; output count is
    bounded by max_output_tokens/max_tokens capped at the gateway output limit.
    Cache discounts are ignored for the reservation ceiling.
    """
    tariff = TARIFFS.get(model)
    if tariff is None:
        return {'reserved_micros': None, 'currency': 'USD',
                'pricing_basis': 'unpriced', 'model': model}
    rates, model_output_cap, price_basis = tariff
    try:
        doc = json.loads(body)
        if not isinstance(doc, dict):
            doc = {}
    except (ValueError, TypeError):
        doc = {}
    output_cap = doc.get('max_output_tokens', doc.get('max_tokens', OUTPUT_TOKEN_DEFAULT))
    if type(output_cap) is not int or output_cap <= 0:
        output_cap = OUTPUT_TOKEN_DEFAULT
    output_cap = min(output_cap, model_output_cap if model != 'deepseek-flash' else OUTPUT_TOKEN_DEFAULT)
    input_ceiling = len(body) if isinstance(body, (bytes, bytearray)) else len(body.encode('utf-8'))
    max_input_rate = max(rates[0], rates[1], rates[2])
    output_rate = rates[3]
    micros = (input_ceiling * max_input_rate + output_cap * output_rate + 999999) // 1000000
    return {'reserved_micros': max(0, micros), 'currency': 'USD',
            'pricing_basis': price_basis, 'model': model,
            'input_tokens_ceiling': input_ceiling,
            'output_tokens_ceiling': output_cap}


class RequestAdmission:
    __slots__ = ('outcome', 'request_id', 'owner', 'fingerprint', 'state',
                 'response_status', 'response_kind', 'response_body',
                 'request_key_source', 'recovered')

    def __init__(self, outcome, *, request_id=None, owner=None, fingerprint=None,
                 state=None, response_status=None, response_kind=None,
                 response_body=None, request_key_source=None, recovered=False):
        self.outcome = outcome
        self.request_id = request_id
        self.owner = owner
        self.fingerprint = fingerprint
        self.state = state
        self.response_status = response_status
        self.response_kind = response_kind
        self.response_body = response_body
        self.request_key_source = request_key_source
        self.recovered = recovered


class RequestLedger:
    """SQLite request ledger shared by processes mounting the affinity volume."""

    def __init__(self, database=None, *, response_key=None, replay_enabled=False,
                 response_previous_keys=None,
                 response_retention_seconds=DEFAULT_RESPONSE_RETENTION_SECONDS,
                 response_store_limit_bytes=DEFAULT_RESPONSE_STORE_LIMIT_BYTES,
                 lease_seconds=DEFAULT_LEASE_SECONDS, limits=None, clock=time.time,
                 busy_timeout_ms=None, response_compression=None):
        self.database = database or None
        self.clock = clock
        if busy_timeout_ms is None:
            busy_timeout_ms = int(os.environ.get(
                'THALAMUS_SQLITE_BUSY_TIMEOUT_MS', '15000'))
        if type(busy_timeout_ms) is not int or busy_timeout_ms < 0:
            raise ValueError('busy_timeout_ms must be a non-negative integer')
        self.busy_timeout_ms = busy_timeout_ms
        self._deferred_exceptions = []
        self._deferred_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._storage_health = {
            'probe_ok': None,
            'last_probe_at': None,
            'last_success_at': None,
            'last_latency_ms': None,
            'consecutive_failures': 0,
            'degraded': False,
            'last_error': None,
            'last_error_detail': None,
        }
        self.lease_seconds = float(lease_seconds)
        requested_retention = float(response_retention_seconds)
        if requested_retention > MAX_RESPONSE_RETENTION_SECONDS:
            raise ValueError(
                'response retention exceeds the approved initial ceiling of 900 seconds')
        self.retention_seconds = max(1.0, requested_retention)
        if type(response_store_limit_bytes) is not int or response_store_limit_bytes < 0:
            raise ValueError('response store limit must be a non-negative integer')
        self.response_store_limit_bytes = response_store_limit_bytes
        self.replay_enabled = bool(replay_enabled)
        if response_compression is None:
            response_compression = os.environ.get("THALAMUS_RESPONSE_COMPRESSION", "none")
        if response_compression is None:
            response_compression = "none"
        response_compression = str(response_compression).lower()
        if response_compression not in ("none", "gzip"):
            raise ValueError("response_compression must be none or gzip")
        self.response_compression = response_compression
        self.vault = (ResponseVault(response_key, response_previous_keys,
                                    compress=(response_compression == "gzip"))
                      if response_key else None)
        if self.replay_enabled and self.vault is None:
            raise ValueError('response replay requires a response vault key')
        self._lock = threading.RLock()
        self._memory = None
        if self.database is None:
            self._memory = sqlite3.connect(':memory:', check_same_thread=False)
            weakref.finalize(self, self._memory.close)
        else:
            # WAL keeps readers on other bridge processes from blocking short
            # ledger writes on the shared affinity volume. Best effort: an
            # existing rollback-journal database remains valid if WAL cannot
            # be enabled while another process holds a lock.
            try:
                with contextlib.closing(sqlite3.connect(self.database, timeout=5.0)) as conn:
                    conn.execute('PRAGMA journal_mode=WAL')
            except sqlite3.Error:
                pass
        with self._transaction() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS request_ledger (
                request_id TEXT PRIMARY KEY,
                tenant TEXT NOT NULL,
                client TEXT NOT NULL,
                user_label TEXT,
                session_hash TEXT,
                key_source TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                state TEXT NOT NULL,
                owner TEXT,
                lease_expires REAL,
                route_id TEXT,
                final_status INTEGER,
                final_reason TEXT,
                final_provider_status INTEGER,
                response_status INTEGER,
                response_kind TEXT,
                response_enc BLOB,
                response_expires REAL,
                response_stored INTEGER NOT NULL DEFAULT 0,
                dispatch_started INTEGER NOT NULL DEFAULT 0,
                delivered_at REAL,
                delivery_state TEXT NOT NULL DEFAULT 'unknown',
                delivery_attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )''')
            columns = {row[1] for row in conn.execute(
                'PRAGMA table_info(request_ledger)').fetchall()}
            if 'delivered_at' not in columns:
                conn.execute('ALTER TABLE request_ledger ADD COLUMN delivered_at REAL')
            if 'delivery_state' not in columns:
                conn.execute("ALTER TABLE request_ledger ADD COLUMN delivery_state "
                             "TEXT NOT NULL DEFAULT 'unknown'")
            if 'delivery_attempts' not in columns:
                conn.execute('ALTER TABLE request_ledger ADD COLUMN '
                             'delivery_attempts INTEGER NOT NULL DEFAULT 0')
            if 'user_label' not in columns:
                conn.execute('ALTER TABLE request_ledger ADD COLUMN user_label TEXT')
            if 'session_hash' not in columns:
                conn.execute('ALTER TABLE request_ledger ADD COLUMN session_hash TEXT')
            conn.execute('''CREATE TABLE IF NOT EXISTS request_attempts (
                request_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                tenant TEXT NOT NULL,
                model TEXT,
                route_id TEXT,
                route_class TEXT,
                classifier_source TEXT,
                attempt_index INTEGER,
                state TEXT NOT NULL,
                dispatch_started INTEGER NOT NULL DEFAULT 0,
                dispatch_at REAL,
                released_at REAL,
                provider_status INTEGER,
                outcome TEXT,
                reserved_micros INTEGER,
                currency TEXT NOT NULL DEFAULT 'USD',
                pricing_basis TEXT,
                reserved_at REAL NOT NULL,
                settlement_state TEXT NOT NULL,
                actual_micros INTEGER,
                settlement_basis TEXT,
                cost_json TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (request_id, attempt_id)
            )''')
            attempt_columns = {row[1] for row in conn.execute(
                'PRAGMA table_info(request_attempts)').fetchall()}
            if 'route_class' not in attempt_columns:
                conn.execute('ALTER TABLE request_attempts ADD COLUMN route_class TEXT')
            if 'classifier_source' not in attempt_columns:
                conn.execute('ALTER TABLE request_attempts ADD COLUMN '
                             'classifier_source TEXT')
            if 'attempt_index' not in attempt_columns:
                conn.execute('ALTER TABLE request_attempts ADD COLUMN attempt_index INTEGER')
            conn.execute('''CREATE TABLE IF NOT EXISTS exposure_limits (
                scope TEXT PRIMARY KEY,
                limit_micros INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'USD',
                period TEXT NOT NULL DEFAULT 'month'
            )''')
            conn.execute('CREATE INDEX IF NOT EXISTS request_attempts_tenant '
                         'ON request_attempts(tenant, settlement_state, reserved_at)')
            conn.execute('CREATE TABLE IF NOT EXISTS ledger_probe ('
                         'id INTEGER PRIMARY KEY CHECK (id = 1), checked_at REAL NOT NULL)')
        if limits:
            self.set_limits(limits)

    @contextlib.contextmanager
    def _transaction(self):
        if self._memory is not None:
            with self._lock:
                conn = self._memory
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return
        conn = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000.0)
        try:
            conn.execute(f'PRAGMA busy_timeout={int(self.busy_timeout_ms)}')
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def _read_transaction(self):
        """Deferred read transaction: WAL readers never take the writer lock."""
        if self._memory is not None:
            with self._lock:
                yield self._memory
            return
        conn = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000.0)
        try:
            conn.execute(f'PRAGMA busy_timeout={int(self.busy_timeout_ms)}')
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            yield conn
        finally:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()

    def health(self, now=None):
        """Verify the ledger storage accepts a durable write (readiness probe)."""
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            conn.execute(
                'INSERT INTO ledger_probe(id,checked_at) VALUES (1,?) '
                'ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at',
                (now,))
            row = conn.execute('SELECT checked_at FROM ledger_probe WHERE id=1').fetchone()
        if not row or float(row[0]) != float(now):
            raise sqlite3.OperationalError('ledger probe did not persist')
        return True

    def set_limits(self, limits):
        now = self.clock()
        with self._transaction() as conn:
            for scope, value in limits.items():
                if isinstance(value, dict):
                    micros = value.get('limit_micros')
                    period = value.get('period', 'month')
                    currency = value.get('currency', 'USD')
                else:
                    micros, period, currency = value, 'month', 'USD'
                if type(micros) is not int or micros < 0:
                    raise ValueError('limit_micros must be a non-negative integer')
                _period_start(period, now)
                conn.execute(
                    'INSERT INTO exposure_limits(scope,limit_micros,currency,period) '
                    'VALUES (?,?,?,?) ON CONFLICT(scope) DO UPDATE SET '
                    'limit_micros=excluded.limit_micros,currency=excluded.currency,period=excluded.period',
                    (str(scope), micros, currency, period))

    def _purge_expired_responses(self, now=None, limit=4):
        """Purge expired response ciphertext in bounded, isolated transactions.

        A single bulk UPDATE clearing many large WAL-mode BLOB rows produced a
        sqlite3 disk I/O error in production on 2027-01-02 (expired rows ~35 MB),
        turning every new request into HTTP 503 gateway_unavailable. Limit the
        work per request and isolate each row update; a purge failure is logged
        and never blocks new inference/ledger writes (expired rows remain
        non-replayable because response_expires <= now is checked on read).
        """
        now = self.clock() if now is None else now
        try:
            with self._read_transaction() as conn:
                rows = conn.execute(
                    'SELECT request_id FROM request_ledger '
                    'WHERE response_expires IS NOT NULL AND response_expires <= ? '
                    'ORDER BY response_expires, request_id LIMIT ?',
                    (now, max(1, int(limit)))).fetchall()
        except sqlite3.Error as exc:
            _log('response_purge_failed', error=type(exc).__name__,
                 detail=str(exc)[:200], phase='select')
            return 0
        purged = 0
        for (request_id,) in rows:
            try:
                with self._transaction() as conn:
                    purged += conn.execute(
                        "UPDATE request_ledger SET response_enc=NULL, response_stored=0, "
                        "response_expires=NULL, state=CASE WHEN state='completed' "
                        "THEN 'completed_no_replay' ELSE state END "
                        'WHERE request_id=? AND response_expires IS NOT NULL '
                        'AND response_expires <= ?', (request_id, now)).rowcount
            except sqlite3.Error as exc:
                _log('response_purge_failed', error=type(exc).__name__,
                     detail=str(exc)[:200], request_id=request_id, phase='update')
                break
        return purged

    def _attempts(self, conn, request_id):
        rows = conn.execute(
            'SELECT attempt_id,state,dispatch_started,settlement_state,reserved_micros,'
            'actual_micros,provider_status,outcome FROM request_attempts '
            'WHERE request_id=? ORDER BY reserved_at, attempt_id', (request_id,)).fetchall()
        return rows

    def _recover_row_locked(self, conn, row, now):
        request_id, state, owner, lease, dispatch_started = row
        if state != 'active' or (owner and lease and lease > now):
            return state
        attempts = self._attempts(conn, request_id)
        ambiguous = []
        changed = False
        for attempt in attempts:
            attempt_id, attempt_state, dispatched, settlement, reserved, actual, pstatus, outcome = attempt
            if dispatched and attempt_state in ACTIVE_ATTEMPT_STATES:
                ambiguous.append(attempt_id)
                conn.execute(
                    "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                    "settlement_state='unknown', released_at=?, updated_at=? "
                    'WHERE request_id=? AND attempt_id=?',
                    (now, now, request_id, attempt_id))
                changed = True
            elif not dispatched and attempt_state in ACTIVE_ATTEMPT_STATES:
                conn.execute(
                    "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                    "settlement_state='released', actual_micros=0, "
                    "settlement_basis='process_recovery_not_dispatched', released_at=?, updated_at=? "
                    'WHERE request_id=? AND attempt_id=?',
                    (now, now, request_id, attempt_id))
                changed = True
        after = self._attempts(conn, request_id)
        # If any attempt cannot be proven not dispatched, never redispatch.
        # A request-level dispatch marker without a matching attempt row is
        # also treated as ambiguous rather than trusting an incomplete write.
        inconsistent = bool(dispatch_started) and not any(a[2] for a in after)
        if inconsistent or any(a[2] and a[1] in ('outcome_unknown', 'dispatched', 'reserved')
                               for a in after):
            target = ('outcome_unknown', 'process_crash_outcome_unknown')
        elif any(a[1] == 'completed' for a in after):
            # The provider call completed; only the response was lost in the crash.
            target = ('completed_no_replay', 'process_crash_response_unavailable')
        elif any(a[1] == 'rejected' for a in after):
            target = ('rejected', 'process_crash_after_rejection')
        else:
            target = ('not_executed', 'process_crash_before_dispatch')
        conn.execute(
            'UPDATE request_ledger SET state=?, owner=NULL, lease_expires=NULL, '
            'final_reason=?, updated_at=?, completed_at=? WHERE request_id=?',
            (target[0], target[1], now, now if target[0] != 'not_executed' else None,
             request_id))
        return target[0]

    def recover_expired(self, now=None):
        now = self.clock() if now is None else now
        recovered = []
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT request_id,state,owner,lease_expires,dispatch_started "
                "FROM request_ledger WHERE state='active' AND lease_expires IS NOT NULL "
                'AND lease_expires <= ?', (now,)).fetchall()
            for row in rows:
                state = self._recover_row_locked(conn, row, now)
                recovered.append((row[0], state))
        for request_id, state in recovered:
            _log('request_recovered', request_id=request_id, state=state)
        return recovered

    def begin(self, tenant, client, key, fingerprint, *, key_source='unknown',
              user=None, session_hash=None, now=None, wait_seconds=0.0,
              poll_interval=0.05):
        """Claim or classify a logical request.

        If an identical request is already in flight, optionally wait up to
        ``wait_seconds`` for it to finish so a real-client retry can receive a
        replay (or the terminal conflict/unknown outcome) instead of failing
        immediately with 409 idempotency_request_in_progress. The wait is
        bounded and happens before admission/locks, so it consumes no
        execution capacity and never dispatches a second provider attempt.
        """
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            admission = self._begin_once(
                tenant, client, key, fingerprint, key_source=key_source,
                user=user, session_hash=session_hash, now=now)
            if admission.outcome != 'in_progress':
                return admission
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return admission
            time.sleep(min(max(0.01, float(poll_interval)), remaining))

    def _begin_once(self, tenant, client, key, fingerprint, *, key_source='unknown',
                    user=None, session_hash=None, now=None):
        if not all(isinstance(value, str) and value for value in (tenant, client, key)):
            raise LedgerDenied('invalid_idempotency_key', 'Invalid idempotency scope',
                               status=400, phase='validation')
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise LedgerDenied('invalid_request', 'Invalid request fingerprint',
                               status=400, phase='validation')
        if user is not None and (not isinstance(user, str) or not 1 <= len(user) <= 200):
            raise LedgerDenied('invalid_request', 'Invalid user attribution',
                               status=400, phase='validation')
        if session_hash is not None and (not isinstance(session_hash, str)
                                         or not re.fullmatch(r'[0-9a-f]{64}', session_hash)):
            raise LedgerDenied('invalid_request', 'Invalid session attribution',
                               status=400, phase='validation')
        now = self.clock() if now is None else now
        request_id = hashlib.sha256(f'{tenant}\0{client}\0{key}'.encode('utf-8')).hexdigest()
        owner = secrets.token_hex(16)
        # Read-only fast path: replay, expired responses, in-progress lease
        # checks and terminal states do not need the SQLite writer lock. This
        # keeps retries observable/serving even while another process writes
        # a large encrypted response.
        try:
            with self._read_transaction() as conn:
                row = conn.execute(
                    'SELECT request_id,fingerprint,state,owner,lease_expires,response_status,'
                    'response_kind,response_enc,response_expires,response_stored,dispatch_started '
                    'FROM request_ledger WHERE request_id=?', (request_id,)).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            (_, stored_fp, state, current_owner, lease, response_status, response_kind,
             response_enc, response_expires, response_stored, stored_dispatch) = row
            if stored_fp != fingerprint:
                raise LedgerDenied('idempotency_key_conflict',
                                   'Idempotency key is bound to a different request payload',
                                   status=409, phase='idempotency', category='conflict')
            if state == 'active' and current_owner and lease and lease > now:
                return RequestAdmission('in_progress', request_id=request_id,
                                        fingerprint=fingerprint, state=state,
                                        request_key_source=key_source)
            if state in ('completed', 'completed_no_replay'):
                if (state == 'completed' and response_stored and response_enc
                        and self.replay_enabled):
                    if response_expires and response_expires > now and self.vault:
                        try:
                            plain = self.vault.decrypt(bytes(response_enc), request_id)
                            return RequestAdmission(
                                'replay', request_id=request_id, fingerprint=fingerprint,
                                state=state, response_status=response_status or 200,
                                response_kind=response_kind or 'application/json',
                                response_body=plain, request_key_source=key_source)
                        except (ValueError, TypeError):
                            with self._transaction() as conn:
                                conn.execute(
                                    "UPDATE request_ledger SET state='completed_no_replay', "
                                    'response_enc=NULL, response_stored=0, updated_at=? '
                                    "WHERE request_id=? AND state='completed'",
                                    (now, request_id))
                            _log('response_replay_failed', request_id=request_id)
                            return RequestAdmission('replay_unavailable', request_id=request_id,
                                                    fingerprint=fingerprint,
                                                    state='completed_no_replay',
                                                    request_key_source=key_source)
                return RequestAdmission('replay_unavailable', request_id=request_id,
                                        fingerprint=fingerprint, state=state,
                                        request_key_source=key_source)
            if state in ('outcome_unknown', 'rejected', 'reconciled_not_executed',
                         'reconciled_unavailable'):
                outcome = state if state != 'reconciled_not_executed' else 'not_executed'
                return RequestAdmission(outcome, request_id=request_id,
                                        fingerprint=fingerprint, state=state,
                                        request_key_source=key_source)
        with self._transaction() as conn:
            row = conn.execute(
                'SELECT request_id,fingerprint,state,owner,lease_expires,response_status,'
                'response_kind,response_enc,response_expires,response_stored,dispatch_started '
                'FROM request_ledger WHERE request_id=?', (request_id,)).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO request_ledger(request_id,tenant,client,user_label,'
                    'session_hash,key_source,fingerprint,'
                    'state,owner,lease_expires,created_at,updated_at) '
                    "VALUES (?,?,?,?,?,?,?,'active',?,?,?,?)",
                    (request_id, tenant, client, user, session_hash, key_source, fingerprint,
                     owner, now + self.lease_seconds, now, now))
                return RequestAdmission('new', request_id=request_id, owner=owner,
                                        fingerprint=fingerprint, state='active',
                                        request_key_source=key_source)
            (_, stored_fp, state, current_owner, lease, response_status, response_kind,
             response_enc, response_expires, response_stored, stored_dispatch) = row
            if stored_fp != fingerprint:
                raise LedgerDenied('idempotency_key_conflict',
                                   'Idempotency key is bound to a different request payload',
                                   status=409, phase='idempotency', category='conflict')
            if state == 'active':
                if current_owner and lease and lease > now:
                    return RequestAdmission('in_progress', request_id=request_id,
                                            fingerprint=fingerprint, state=state,
                                            request_key_source=key_source)
                state = self._recover_row_locked(
                    conn, (request_id, state, current_owner, lease, stored_dispatch), now)
            if state == 'not_executed':
                conn.execute(
                    "UPDATE request_ledger SET state='active', owner=?, lease_expires=?, "
                    'user_label=COALESCE(?, user_label), '
                    'session_hash=COALESCE(?, session_hash), '
                    'dispatch_started=0, final_status=NULL, final_reason=NULL, '
                    'final_provider_status=NULL, response_status=NULL, response_kind=NULL, '
                    'response_enc=NULL, response_expires=NULL, response_stored=0, '
                    "delivered_at=NULL, delivery_state='unknown', delivery_attempts=0, "
                    'completed_at=NULL, updated_at=? WHERE request_id=?',
                    (owner, now + self.lease_seconds, user, session_hash, now, request_id))
                return RequestAdmission('new', request_id=request_id, owner=owner,
                                        fingerprint=fingerprint, state='active',
                                        request_key_source=key_source, recovered=True)
            if state in ('completed', 'completed_no_replay'):
                if (state == 'completed' and response_stored and response_enc
                        and self.replay_enabled):
                    if response_expires and response_expires > now and self.vault:
                        try:
                            plain = self.vault.decrypt(bytes(response_enc), request_id)
                            return RequestAdmission(
                                'replay', request_id=request_id, fingerprint=fingerprint,
                                state=state, response_status=response_status or 200,
                                response_kind=response_kind or 'application/json',
                                response_body=plain, request_key_source=key_source)
                        except (ValueError, TypeError):
                            conn.execute(
                                "UPDATE request_ledger SET state='completed_no_replay', "
                                'response_enc=NULL, response_stored=0, updated_at=? '
                                'WHERE request_id=?', (now, request_id))
                            _log('response_replay_failed', request_id=request_id)
                            return RequestAdmission('replay_unavailable', request_id=request_id,
                                                    fingerprint=fingerprint,
                                                    state='completed_no_replay',
                                                    request_key_source=key_source)
                return RequestAdmission('replay_unavailable', request_id=request_id,
                                        fingerprint=fingerprint, state=state,
                                        request_key_source=key_source)
            if state in ('outcome_unknown', 'rejected', 'reconciled_not_executed',
                         'reconciled_unavailable'):
                outcome = state if state != 'reconciled_not_executed' else 'not_executed'
                return RequestAdmission(outcome, request_id=request_id,
                                        fingerprint=fingerprint, state=state,
                                        request_key_source=key_source)
            return RequestAdmission(state, request_id=request_id, fingerprint=fingerprint,
                                    state=state, request_key_source=key_source)

    def _exposure_used_locked(self, conn, scope, now):
        limit = conn.execute(
            'SELECT limit_micros,period FROM exposure_limits WHERE scope=?', (scope,)).fetchone()
        if not limit:
            return None
        limit_micros, period = limit
        window_start = _period_start(period, now)
        params = [window_start]
        tenant_clause = ''
        if scope != '*':
            tenant_clause = ' AND tenant=?'
            params.append(scope)
        # Unsettled reservations stay visible across window boundaries.
        row = conn.execute(
            'SELECT COALESCE(SUM(CASE WHEN settlement_state=\'settled\' '
            'THEN COALESCE(actual_micros,0) '
            'WHEN settlement_state IN (\'reserved\',\'unknown\') '
            'THEN COALESCE(reserved_micros,0) ELSE 0 END),0) '
            'FROM request_attempts WHERE ((settlement_state IN (\'reserved\',\'unknown\')) '
            'OR reserved_at >= ?)' + tenant_clause, params).fetchone()
        return {'scope': scope, 'limit_micros': limit_micros, 'period': period,
                'window_start': window_start, 'used_micros': int(row[0] or 0)}

    def reserve_attempt(self, request_id, owner, tenant, attempt_id, model, body,
                        route_id=None, *, route_class=None, classifier_source=None,
                        attempt_index=None, now=None):
        now = self.clock() if now is None else now
        if route_class is not None and (not isinstance(route_class, str)
                                        or len(route_class) > 80):
            raise LedgerDenied('invalid_request', 'Invalid route attribution',
                               status=400, phase='validation')
        if classifier_source is not None and (not isinstance(classifier_source, str)
                                              or len(classifier_source) > 80):
            raise LedgerDenied('invalid_request', 'Invalid classifier attribution',
                               status=400, phase='validation')
        if attempt_index is not None and (type(attempt_index) is not int
                                          or attempt_index < 1):
            raise LedgerDenied('invalid_request', 'Invalid attempt index',
                               status=400, phase='validation')
        estimate = estimate_exposure(model, body)
        reserved_micros = estimate['reserved_micros']
        pricing_basis = estimate['pricing_basis']
        currency = estimate['currency']
        with self._transaction() as conn:
            request = conn.execute(
                'SELECT owner,state,lease_expires FROM request_ledger WHERE request_id=?',
                (request_id,)).fetchone()
            if not request or request[1] != 'active' or request[0] != owner:
                raise LedgerDenied('idempotency_request_lost',
                                   'Request no longer owns its ledger lease',
                                   status=409, phase='idempotency', retryable=False)
            if request[2] is not None and request[2] <= now:
                raise LedgerDenied('idempotency_lease_expired',
                                   'Request ledger lease expired before dispatch',
                                   status=409, phase='idempotency')
            existing = conn.execute(
                'SELECT 1 FROM request_attempts WHERE request_id=? AND attempt_id=?',
                (request_id, attempt_id)).fetchone()
            if existing:
                raise RuntimeError('duplicate attempt identifier')
            limits = []
            for scope in ('*', tenant):
                info = self._exposure_used_locked(conn, scope, now)
                if info:
                    limits.append(info)
            if reserved_micros is None and limits:
                _log('exposure_pricing_unavailable', request_id=request_id,
                     tenant=tenant, model=model, attempt_id=attempt_id)
                raise LedgerDenied(
                    'exposure_pricing_unavailable',
                    'Conservative exposure cannot be priced for a capped account',
                    status=403, phase='pre_dispatch', category='quota')
            if reserved_micros is not None:
                for info in limits:
                    projected = info['used_micros'] + reserved_micros
                    if projected > info['limit_micros']:
                        _log('exposure_budget_denied', request_id=request_id,
                             tenant=tenant, model=model, attempt_id=attempt_id,
                             scope=info['scope'], used_micros=info['used_micros'],
                             reserved_micros=reserved_micros,
                             limit_micros=info['limit_micros'], period=info['period'],
                             currency=currency)
                        raise LedgerDenied(
                            'exposure_budget_denied',
                            'Conservative exposure reservation exceeds the configured cap',
                            status=403, phase='pre_dispatch', category='quota')
            conn.execute(
                'INSERT INTO request_attempts(request_id,attempt_id,tenant,model,route_id,'
                'route_class,classifier_source,attempt_index,state,'
                'reserved_micros,currency,pricing_basis,reserved_at,settlement_state,'
                'updated_at) '
                "VALUES (?,?,?,?,?,?,?,?,'reserved',?,?,?,?, 'reserved',?)",
                (request_id, attempt_id, tenant, model, route_id, route_class,
                 classifier_source, attempt_index, reserved_micros, currency,
                 pricing_basis, now, now))
            conn.execute(
                'UPDATE request_ledger SET lease_expires=?, updated_at=? WHERE request_id=?',
                (max(request[2] or 0, now + self.lease_seconds), now, request_id))
        _log('exposure_reserved', request_id=request_id, attempt_id=attempt_id,
             tenant=tenant, model=model, reserved_micros=reserved_micros,
             pricing_basis=pricing_basis, currency=currency)
        return {'attempt_id': attempt_id, 'reserved_micros': reserved_micros,
                'currency': currency, 'pricing_basis': pricing_basis}

    def mark_dispatch_started(self, request_id, attempt_id, owner, *, now=None):
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            request = conn.execute(
                'SELECT owner,state,lease_expires,route_id FROM request_ledger '
                'WHERE request_id=?', (request_id,)).fetchone()
            if not request or request[1] != 'active' or request[0] != owner:
                raise OSError('request ledger ownership lost before provider dispatch')
            if request[2] is not None and request[2] <= now:
                raise OSError('request ledger lease expired before provider dispatch')
            attempt = conn.execute(
                'SELECT state,dispatch_started,model,route_id FROM request_attempts '
                'WHERE request_id=? AND attempt_id=?', (request_id, attempt_id)).fetchone()
            if not attempt or attempt[0] != 'reserved' or attempt[1]:
                raise OSError('request ledger attempt missing or already dispatched')
            conn.execute(
                "UPDATE request_attempts SET state='dispatched', dispatch_started=1, "
                'dispatch_at=?, updated_at=? WHERE request_id=? AND attempt_id=?',
                (now, now, request_id, attempt_id))
            conn.execute(
                'UPDATE request_ledger SET dispatch_started=1, lease_expires=?, updated_at=? '
                'WHERE request_id=?',
                (max(request[2] or 0, now + self.lease_seconds), now, request_id))
            model = attempt[2]
            route_id = attempt[3] or request[3]
        _log('provider_dispatch_recorded', request_id=request_id, attempt_id=attempt_id,
             route_id=route_id, model=model)
        return True

    def _owns_active_request_locked(self, conn, request_id, owner, now):
        """Fencing: only the current owner may mutate an active request while
        its lease is valid. A paused/partitioned instance cannot settle,
        release or finish after another owner took over or its lease expired.
        """
        if not isinstance(owner, str) or not owner:
            return False
        row = conn.execute(
            'SELECT state,owner,lease_expires FROM request_ledger WHERE request_id=?',
            (request_id,)).fetchone()
        return bool(row and row[0] == 'active' and row[1] == owner
                    and row[2] is not None and row[2] > now)

    def settle_attempt(self, request_id, attempt_id, owner, status, billing=None,
                       provider_status=None, error=False, *, now=None):
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            if not self._owns_active_request_locked(conn, request_id, owner, now):
                return None
            attempt = conn.execute(
                'SELECT state,dispatch_started,settlement_state,model,reserved_micros '
                'FROM request_attempts WHERE request_id=? AND attempt_id=?',
                (request_id, attempt_id)).fetchone()
            if not attempt:
                return None
            attempt_state, dispatched, settlement, model, reserved = attempt
            if settlement != 'reserved':
                return {'settlement_state': settlement}
            if not dispatched:
                conn.execute(
                    "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                    "settlement_state='released', actual_micros=0, "
                    'settlement_basis=?, released_at=?, updated_at=? '
                    'WHERE request_id=? AND attempt_id=?',
                    ('dispatch_anomaly' if status == 200 else 'not_dispatched',
                     now, now, request_id, attempt_id))
                if status == 200:
                    _log('ledger_dispatch_anomaly', request_id=request_id,
                         attempt_id=attempt_id, status=status, error=bool(error))
                return {'settlement_state': 'released', 'actual_micros': 0}
            provider_status = provider_status if provider_status is not None else status
            cost_json = None
            if isinstance(billing, dict):
                safe_fields = {
                    key: billing.get(key) for key in (
                        'cost_basis', 'monitored_cost_micros', 'monitored_cost_currency',
                        'monitored_cost_tariff', 'input_tokens', 'cached_input_tokens',
                        'cache_write_tokens', 'output_tokens', 'attempt_outcome')
                    if key in billing
                }
                cost_json = json.dumps(safe_fields, sort_keys=True, separators=(',', ':'))
            if error or status in UNKNOWN_STATUSES:
                conn.execute(
                    "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                    "settlement_state='unknown', provider_status=?, cost_json=?, "
                    'released_at=?, updated_at=? WHERE request_id=? AND attempt_id=?',
                    (provider_status, cost_json, now, now, request_id, attempt_id))
                result = {'settlement_state': 'unknown', 'actual_micros': None}
            elif status == 200:
                actual = billing.get('monitored_cost_micros') if isinstance(billing, dict) else None
                if type(actual) is int and actual >= 0:
                    settlement_state = 'settled'
                    settlement_basis = (billing.get('monitored_cost_tariff')
                                        or billing.get('cost_basis') or 'usage_observation')
                    actual_value = actual
                else:
                    settlement_state = 'unknown'
                    settlement_basis = ((billing.get('cost_basis') if isinstance(billing, dict)
                                         else None) or 'usage_unavailable')
                    actual_value = None
                conn.execute(
                    "UPDATE request_attempts SET state='completed', outcome='completed', "
                    'settlement_state=?, actual_micros=?, settlement_basis=?, provider_status=?, '
                    'cost_json=?, released_at=?, updated_at=? '
                    'WHERE request_id=? AND attempt_id=?',
                    (settlement_state, actual_value, settlement_basis, provider_status,
                     cost_json, now, now, request_id, attempt_id))
                result = {'settlement_state': settlement_state,
                          'actual_micros': actual_value}
            else:
                conn.execute(
                    "UPDATE request_attempts SET state='rejected', outcome='rejected', "
                    "settlement_state='released', actual_micros=0, "
                    "settlement_basis='provider_rejected', provider_status=?, cost_json=?, "
                    'released_at=?, updated_at=? WHERE request_id=? AND attempt_id=?',
                    (provider_status, cost_json, now, now, request_id, attempt_id))
                result = {'settlement_state': 'released', 'actual_micros': 0}
        _log('attempt_settled', request_id=request_id, attempt_id=attempt_id,
             model=model, status=provider_status, state=result['settlement_state'],
             reserved_micros=reserved, actual_micros=result.get('actual_micros'))
        return result

    def release_attempt(self, request_id, attempt_id, owner, reason, *, now=None):
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            if not self._owns_active_request_locked(conn, request_id, owner, now):
                return False
            attempt = conn.execute(
                'SELECT state,dispatch_started,settlement_state FROM request_attempts '
                'WHERE request_id=? AND attempt_id=?', (request_id, attempt_id)).fetchone()
            if not attempt or attempt[2] != 'reserved':
                return False
            if attempt[1]:
                conn.execute(
                    "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                    "settlement_state='unknown', settlement_basis=?, released_at=?, updated_at=? "
                    'WHERE request_id=? AND attempt_id=?',
                    (reason, now, now, request_id, attempt_id))
            else:
                conn.execute(
                    "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                    "settlement_state='released', actual_micros=0, settlement_basis=?, "
                    'released_at=?, updated_at=? WHERE request_id=? AND attempt_id=?',
                    (reason, now, now, request_id, attempt_id))
        return True

    def _resolve_unsettled_locked(self, conn, request_id, owner, now):
        rows = conn.execute(
            'SELECT attempt_id,state,dispatch_started,settlement_state FROM request_attempts '
            'WHERE request_id=?', (request_id,)).fetchall()
        ambiguous = False
        for attempt_id, state, dispatched, settlement in rows:
            if settlement != 'reserved' and state in ('dispatched', 'reserved'):
                # settle_attempt may have failed after dispatch was recorded
                conn.execute(
                    "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                    "settlement_state='unknown', released_at=?, updated_at=? "
                    'WHERE request_id=? AND attempt_id=?',
                    (now, now, request_id, attempt_id))
                ambiguous = True
            elif settlement == 'reserved':
                if dispatched:
                    conn.execute(
                        "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                        "settlement_state='unknown', released_at=?, updated_at=? "
                        'WHERE request_id=? AND attempt_id=?',
                        (now, now, request_id, attempt_id))
                    ambiguous = True
                else:
                    conn.execute(
                        "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                        "settlement_state='released', actual_micros=0, "
                        "settlement_basis='request_ended_before_dispatch', released_at=?, updated_at=? "
                        'WHERE request_id=? AND attempt_id=?',
                        (now, now, request_id, attempt_id))
            elif state == 'outcome_unknown' or settlement == 'unknown':
                if state == 'outcome_unknown':
                    ambiguous = True
        return ambiguous

    def finish_exception(self, request_id, owner, exc=None, *, now=None, reason=None):
        now = self.clock() if now is None else now
        reason = (reason or getattr(exc, 'reason_code', None)
                  or (type(exc).__name__ if exc is not None else 'unknown'))
        with self._transaction() as conn:
            if not self._owns_active_request_locked(conn, request_id, owner, now):
                return None
            ambiguous = self._resolve_unsettled_locked(conn, request_id, owner, now)
            if ambiguous:
                state = 'outcome_unknown'
                final_reason = 'request_failed_after_dispatch'
            else:
                state = 'not_executed'
                final_reason = str(reason)[:120]
            conn.execute(
                'UPDATE request_ledger SET state=?, owner=NULL, lease_expires=NULL, '
                'final_reason=?, updated_at=?, completed_at=? WHERE request_id=?',
                (state, final_reason, now, now if state != 'not_executed' else None, request_id))
        _log('request_finished', request_id=request_id, state=state,
             reason=final_reason, exception=True)
        return state

    def defer_finish_exception(self, request_id, owner, exc=None, *, reason=None):
        """Queue a failed exception finalization for bounded in-process retry."""
        reason = (reason or getattr(exc, 'reason_code', None)
                  or (type(exc).__name__ if exc is not None else 'unknown'))
        with self._deferred_lock:
            if len(self._deferred_exceptions) >= 1024:
                self._deferred_exceptions = self._deferred_exceptions[-512:]
            self._deferred_exceptions.append((request_id, owner, str(reason)[:120]))
        return True

    def drain_deferred_exceptions(self, now=None):
        """Retry failed finish_exception calls after transient storage errors.

        If ownership/lease was already lost, finish_exception returns None and
        the normal lease recovery path owns the row. Transient sqlite errors
        are re-queued for the next maintenance cycle; no provider dispatch is
        performed here and dispatch/outcome_unknown markers in SQLite remain
        authoritative.
        """
        now = self.clock() if now is None else now
        with self._deferred_lock:
            pending = self._deferred_exceptions
            self._deferred_exceptions = []
        finalized = 0
        requeue = []
        for request_id, owner, reason in pending:
            try:
                self.finish_exception(request_id, owner, now=now, reason=reason)
                finalized += 1
            except sqlite3.Error as exc:
                _log('deferred_finalization_failed', request_id=request_id,
                     error=type(exc).__name__, detail=str(exc)[:200])
                requeue.append((request_id, owner, reason))
        if requeue:
            with self._deferred_lock:
                self._deferred_exceptions = requeue + self._deferred_exceptions
        return finalized

    def finish_result(self, request_id, owner, result, *, now=None):
        now = self.clock() if now is None else now
        status = int(result[0])
        kind = result[1]
        data = result[2]
        reason = getattr(result, 'reason', None)
        provider_status = getattr(result, 'provider_status', None)
        prepared_enc = None
        encrypt_failed = False
        if (status == 200 and self.replay_enabled and self.vault is not None
                and isinstance(data, (bytes, bytearray))
                and len(data) <= MAX_RESPONSE_BYTES):
            try:
                prepared_enc = self.vault.encrypt(bytes(data), request_id)
            except (ValueError, TypeError) as exc:
                encrypt_failed = True
                _log('response_replay_skipped', request_id=request_id,
                     reason='encrypt_failed', error=type(exc).__name__)
        with self._transaction() as conn:
            if not self._owns_active_request_locked(conn, request_id, owner, now):
                return None
            ambiguous = self._resolve_unsettled_locked(conn, request_id, owner, now)
            completed_attempt = conn.execute(
                "SELECT 1 FROM request_attempts WHERE request_id=? AND state='completed' "
                'AND dispatch_started=1 LIMIT 1', (request_id,)).fetchone()
            response_enc = None
            response_stored = 0
            response_expires = None
            if status == 200 and completed_attempt and not ambiguous:
                state = 'completed_no_replay'
                if prepared_enc is not None:
                    stored_bytes = conn.execute(
                        'SELECT COALESCE(SUM(LENGTH(response_enc)),0) FROM request_ledger '
                        'WHERE response_enc IS NOT NULL').fetchone()[0]
                    if stored_bytes + len(prepared_enc) + 32 > self.response_store_limit_bytes:
                        _log('response_replay_skipped', request_id=request_id,
                             reason='store_limit', response_bytes=len(data))
                    else:
                        response_enc = prepared_enc
                        response_stored = 1
                        response_expires = now + self.retention_seconds
                        state = 'completed'
            elif status == 200:
                # Never record a completed paid receipt without a dispatch marker.
                state = 'outcome_unknown' if ambiguous else 'not_executed'
                _log('ledger_dispatch_anomaly', request_id=request_id,
                     status=status, reason='success_without_recorded_dispatch')
            else:
                any_dispatched = conn.execute(
                    'SELECT 1 FROM request_attempts WHERE request_id=? '
                    'AND dispatch_started=1 LIMIT 1', (request_id,)).fetchone()
                # A 5xx only implies an unknown provider outcome once a dispatch
                # was actually recorded. Local pre-dispatch rejections (storage
                # unavailable, drain, admission) never consumed provider budget
                # and must not poison the idempotency key.
                if ambiguous or (status in UNKNOWN_STATUSES and any_dispatched):
                    state = 'outcome_unknown'
                else:
                    state = 'rejected' if any_dispatched else 'not_executed'
            delivery_state = ('not_delivered'
                              if state in ('completed', 'completed_no_replay')
                              else 'not_applicable')
            conn.execute(
                'UPDATE request_ledger SET state=?, owner=NULL, lease_expires=NULL, '
                'final_status=?, final_reason=?, final_provider_status=?, '
                'response_status=?, response_kind=?, response_enc=?, response_expires=?, '
                'response_stored=?, delivered_at=NULL, delivery_state=?, '
                'delivery_attempts=0, updated_at=?, completed_at=? WHERE request_id=?',
                (state, status, (reason or ('ok' if status == 200 else 'failed'))[:120],
                 provider_status if provider_status is not None else status,
                 status if response_stored else None, kind if response_stored else None,
                 response_enc, response_expires, response_stored, delivery_state, now,
                 now if state != 'not_executed' else None, request_id))
        _log('request_finished', request_id=request_id, state=state, status=status,
             final_reason=reason, response_stored=bool(response_stored),
             delivery_state=delivery_state)
        return state

    def record_delivery(self, request_id, delivered, *, replayed=False, now=None):
        """Separate provider completion from client response delivery.

        Called by the ingress only after the HTTP response write succeeds or
        fails on a broken client connection. It never changes provider
        accounting or authorization state; it records whether the completed
        result reached a client at least once and how many delivery attempts
        occurred.
        """
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            row = conn.execute(
                'SELECT state,delivered_at FROM request_ledger WHERE request_id=?',
                (request_id,)).fetchone()
            if not row:
                return None
            state, delivered_at = row
            if delivered:
                delivered_at = delivered_at or now
                delivery_state = 'delivered'
            else:
                delivery_state = ('delivered' if delivered_at is not None
                                  else 'interrupted')
            conn.execute(
                'UPDATE request_ledger SET delivered_at=?, delivery_state=?, '
                'delivery_attempts=delivery_attempts+1, updated_at=? WHERE request_id=?',
                (delivered_at, delivery_state, now, request_id))
        _log('response_delivery', request_id=request_id, delivered=bool(delivered),
             replayed=bool(replayed), delivery_state=delivery_state)
        return {'delivery_state': delivery_state, 'delivered_at': delivered_at}

    def reconcile(self, request_id, decision, *, billed_micros=None, reason=None, now=None):
        if decision not in ('not_executed', 'billed', 'unavailable'):
            raise ValueError('unsupported reconciliation decision')
        if decision == 'billed' and (type(billed_micros) is not int or billed_micros < 0):
            raise ValueError('billed_micros must be a non-negative integer')
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            row = conn.execute(
                'SELECT state,owner,lease_expires,dispatch_started FROM request_ledger '
                'WHERE request_id=?', (request_id,)).fetchone()
            if not row:
                raise LedgerDenied('idempotency_request_missing', 'Request ledger entry not found',
                                   status=404, phase='reconciliation')
            state, owner, lease, dispatch_started = row
            if state == 'active':
                if owner and lease and lease > now:
                    raise LedgerDenied('idempotency_request_in_progress',
                                       'Request is still active; cannot reconcile yet',
                                       status=409, phase='reconciliation')
                state = self._recover_row_locked(
                    conn, (request_id, state, owner, lease, dispatch_started), now)
            if state not in ('outcome_unknown', 'not_executed', 'rejected'):
                raise LedgerDenied('idempotency_reconciliation_conflict',
                                   f'Request in state {state} cannot be reconciled',
                                   status=409, phase='reconciliation')
            if decision == 'not_executed':
                settled = conn.execute(
                    "SELECT 1 FROM request_attempts WHERE request_id=? AND dispatch_started=1 "
                    "AND (state='completed' OR settlement_state='settled') LIMIT 1",
                    (request_id,)).fetchone()
                if settled:
                    raise LedgerDenied(
                        'idempotency_reconciliation_conflict',
                        'Request has a settled billable attempt; reconcile as billed/unavailable',
                        status=409, phase='reconciliation')
            rows = conn.execute(
                'SELECT attempt_id,dispatch_started,settlement_state FROM request_attempts '
                'WHERE request_id=?', (request_id,)).fetchall()
            allocated = False
            target_state = ('reconciled_not_executed' if decision == 'not_executed'
                            else 'reconciled_unavailable')
            for attempt_id, dispatched, settlement in rows:
                if not dispatched:
                    continue
                if decision == 'not_executed':
                    conn.execute(
                        "UPDATE request_attempts SET state='reconciled_not_executed', "
                        "outcome='reconciled_not_executed', settlement_state='released', "
                        "actual_micros=0, settlement_basis='reconciliation_not_executed', "
                        'updated_at=? WHERE request_id=? AND attempt_id=?',
                        (now, request_id, attempt_id))
                    target_state = 'reconciled_not_executed'
                else:
                    amount = billed_micros if (decision == 'billed' and not allocated) else 0
                    if decision == 'billed':
                        allocated = True
                        settlement = 'settled'
                        basis = 'provider_billing_evidence'
                        attempt_state = 'reconciled_billed'
                    else:
                        settlement = 'unknown'
                        amount = None
                        basis = 'reconciliation_unavailable'
                        attempt_state = 'reconciled_unavailable'
                    conn.execute(
                        'UPDATE request_attempts SET state=?, outcome=?, settlement_state=?, '
                        'actual_micros=?, settlement_basis=?, updated_at=? '
                        'WHERE request_id=? AND attempt_id=?',
                        (attempt_state, attempt_state, settlement, amount, basis, now,
                         request_id, attempt_id))
                    target_state = 'reconciled_unavailable'
            conn.execute(
                'UPDATE request_ledger SET state=?, owner=NULL, lease_expires=NULL, '
                'final_reason=?, updated_at=?, completed_at=? WHERE request_id=?',
                (target_state, (reason or decision)[:120], now, now, request_id))
        _log('request_reconciled', request_id=request_id, decision=decision,
             state=target_state, billed_micros=billed_micros)
        return target_state

    def lookup(self, request_id):
        with self._read_transaction() as conn:
            row = conn.execute(
                'SELECT tenant,client,user_label,session_hash,key_source,fingerprint,'
                'state,owner,lease_expires,'
                'final_status,final_reason,response_stored,response_expires,dispatch_started,'
                'delivered_at,delivery_state,delivery_attempts,'
                'created_at,updated_at,completed_at FROM request_ledger WHERE request_id=?',
                (request_id,)).fetchone()
            if not row:
                return None
            attempts = conn.execute(
                'SELECT attempt_id,model,route_class,classifier_source,attempt_index,'
                'state,dispatch_started,settlement_state,'
                'reserved_micros,actual_micros,provider_status,outcome,pricing_basis,'
                'settlement_basis FROM request_attempts WHERE request_id=? '
                'ORDER BY reserved_at, attempt_id', (request_id,)).fetchall()
        keys = ('tenant', 'client', 'user_label', 'session_hash', 'key_source',
                'fingerprint', 'state', 'owner',
                'lease_expires', 'final_status', 'final_reason', 'response_stored',
                'response_expires', 'dispatch_started', 'delivered_at', 'delivery_state',
                'delivery_attempts', 'created_at', 'updated_at', 'completed_at')
        value = dict(zip(keys, row))
        value['attempts'] = [dict(zip((
            'attempt_id', 'model', 'route_class', 'classifier_source', 'attempt_index',
            'state', 'dispatch_started', 'settlement_state',
            'reserved_micros', 'actual_micros', 'provider_status', 'outcome',
            'pricing_basis', 'settlement_basis'), attempt)) for attempt in attempts]
        return value

    def snapshot(self):
        now = self.clock()
        with self._read_transaction() as conn:
            states = dict(conn.execute(
                'SELECT state,COUNT(*) FROM request_ledger GROUP BY state').fetchall())
            attempts = dict(conn.execute(
                'SELECT settlement_state,COUNT(*) FROM request_attempts '
                'GROUP BY settlement_state').fetchall())
            delivery = dict(conn.execute(
                "SELECT delivery_state,COUNT(*) FROM request_ledger "
                "WHERE state IN ('completed','completed_no_replay') "
                'GROUP BY delivery_state').fetchall())
            expired_row = conn.execute(
                'SELECT COUNT(*), COALESCE(SUM(LENGTH(response_enc)),0) '
                'FROM request_ledger WHERE response_expires IS NOT NULL '
                'AND response_expires <= ?', (now,)).fetchone()
            exposure = conn.execute(
                'SELECT COALESCE(SUM(CASE WHEN settlement_state=\'settled\' '
                'THEN COALESCE(actual_micros,0) '
                'WHEN settlement_state IN (\'reserved\',\'unknown\') '
                'THEN COALESCE(reserved_micros,0) ELSE 0 END),0) '
                'FROM request_attempts').fetchone()[0]
            monitored = conn.execute(
                "SELECT COALESCE(SUM(COALESCE(actual_micros,0)),0) "
                "FROM request_attempts WHERE settlement_state='settled'").fetchone()[0]
            attempts_by_model = {}
            monitored_by_model = {}
            for model, settlement, count, cost in conn.execute(
                    'SELECT COALESCE(model,\'unknown\'), settlement_state, COUNT(*), '
                    'COALESCE(SUM(CASE WHEN settlement_state=\'settled\' '
                    'THEN COALESCE(actual_micros,0) ELSE 0 END),0) '
                    'FROM request_attempts GROUP BY model, settlement_state'):
                attempts_by_model.setdefault(str(model), {})[str(settlement)] = int(count)
                monitored_by_model[str(model)] = (
                    monitored_by_model.get(str(model), 0) + int(cost or 0))
            fallback = conn.execute(
                "SELECT COUNT(DISTINCT request_id) FROM request_attempts "
                "WHERE COALESCE(attempt_index,1) > 1 "
                "OR route_class='affinity_fallback'").fetchone()[0]
            classifier_attempts = {}
            classifier_cost = {}
            classifier_sources = {}
            for model, source, count, cost in conn.execute(
                    "SELECT COALESCE(model,'unknown'), COALESCE(classifier_source,'unknown'), "
                    "COUNT(*), COALESCE(SUM(CASE WHEN settlement_state='settled' "
                    "THEN COALESCE(actual_micros,0) ELSE 0 END),0) "
                    "FROM request_attempts WHERE route_class='classifier' "
                    'GROUP BY model, classifier_source'):
                classifier_attempts[str(model)] = (
                    classifier_attempts.get(str(model), 0) + int(count))
                classifier_cost[str(model)] = (
                    classifier_cost.get(str(model), 0) + int(cost or 0))
            for source, count in conn.execute(
                    "SELECT COALESCE(classifier_source,'unknown'), COUNT(*) "
                    "FROM request_attempts WHERE COALESCE(route_class,'') != 'classifier' "
                    'GROUP BY classifier_source'):
                classifier_sources[str(source)] = int(count)
            exposure_caps = []
            for scope, limit_micros, currency, period in conn.execute(
                    'SELECT scope, limit_micros, currency, period '
                    'FROM exposure_limits ORDER BY scope'):
                info = self._exposure_used_locked(conn, scope, now) or {}
                used = int(info.get('used_micros', 0) or 0)
                limit_micros = int(limit_micros or 0)
                exposure_caps.append({
                    'scope': scope,
                    'limit_micros': limit_micros,
                    'used_micros': used,
                    'currency': currency,
                    'period': period,
                    'utilization_ratio': (used / limit_micros) if limit_micros else 0.0,
                })
        return {'requests': states, 'attempts': attempts,
                'delivery_states': delivery,
                'expired_responses': {'count': int(expired_row[0]),
                                      'ciphertext_bytes': int(expired_row[1] or 0)},
                'exposure_micros': int(exposure or 0),
                'monitored_cost_micros': int(monitored or 0),
                'attempts_by_model': attempts_by_model,
                'monitored_cost_by_model_micros': monitored_by_model,
                'fallback_requests': int(fallback or 0),
                'classifier_attempts': classifier_attempts,
                'classifier_monitored_cost_micros': classifier_cost,
                'classifier_sources': classifier_sources,
                'exposure_caps': exposure_caps}

    def estimated_avoided_micros(self, request_id):
        """Conservative monitored-cost estimate avoided by serving replay.

        Uses settled actual cost when present, otherwise reserved exposure.
        This is an estimate for operational benefit tracking, never billed or
        reconciled cost (ADR-0031).
        """
        with self._read_transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN settlement_state='settled' "
                'THEN COALESCE(actual_micros,0) '
                "WHEN settlement_state IN ('reserved','unknown') "
                'THEN COALESCE(reserved_micros,0) ELSE 0 END),0) '
                'FROM request_attempts WHERE request_id=?', (request_id,)).fetchone()
        return int(row[0] or 0)

    def storage_stats(self):
        """Read-only SQLite storage diagnostics for /metrics and /readyz."""
        if not self.database:
            return {'available': False}
        path = Path(self.database)
        result = {'available': True,
                  'database_bytes': path.stat().st_size if path.exists() else 0,
                  'wal_bytes': (path.parent / (path.name + '-wal')).stat().st_size
                  if (path.parent / (path.name + '-wal')).exists() else 0}
        try:
            conn = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000.0)
            try:
                conn.execute(f'PRAGMA busy_timeout={int(self.busy_timeout_ms)}')
                page_size = conn.execute('PRAGMA page_size').fetchone()[0]
                page_count = conn.execute('PRAGMA page_count').fetchone()[0]
                freelist_count = conn.execute('PRAGMA freelist_count').fetchone()[0]
                auto_vacuum = conn.execute('PRAGMA auto_vacuum').fetchone()[0]
                journal_mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
            finally:
                conn.close()
            result.update({
                'page_size': int(page_size),
                'page_count': int(page_count),
                'freelist_count': int(freelist_count),
                'auto_vacuum': int(auto_vacuum),
                'journal_mode': str(journal_mode),
            })
        except sqlite3.Error as exc:
            result['available'] = False
            result['error'] = type(exc).__name__
        return result

    def probe_storage(self, timeout_ms=None):
        """Lightweight periodic write probe for degradation detection.

        Uses a short busy timeout (default 250 ms) so it never holds/waits on
        the writer lock like a request; two consecutive failures mark storage
        degraded and admission fails closed quickly with retryable 503 until a
        later probe succeeds. This is deliberately separate from request
        transactions and does not write request content.
        """
        if timeout_ms is None:
            timeout_ms = int(os.environ.get('THALAMUS_STORAGE_PROBE_TIMEOUT_MS', '250'))
        timeout_ms = max(1, int(timeout_ms))
        now = self.clock()
        started = time.monotonic()
        ok = True
        error = detail = None
        try:
            if self._memory is not None:
                conn = self._memory
                with self._lock:
                    conn.execute('BEGIN IMMEDIATE')
                    conn.execute(
                        'INSERT INTO ledger_probe(id,checked_at) VALUES (1,?) '
                        'ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at',
                        (now,))
                    conn.commit()
            else:
                conn = sqlite3.connect(self.database, timeout=timeout_ms / 1000.0)
                try:
                    conn.execute(f'PRAGMA busy_timeout={timeout_ms}')
                    conn.execute('BEGIN IMMEDIATE')
                    conn.execute(
                        'INSERT INTO ledger_probe(id,checked_at) VALUES (1,?) '
                        'ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at',
                        (now,))
                    conn.commit()
                finally:
                    conn.close()
        except sqlite3.Error as exc:
            ok = False
            error = type(exc).__name__
            detail = str(exc)[:200]
        latency_ms = round((time.monotonic() - started) * 1000.0, 3)
        with self._health_lock:
            state = self._storage_health
            state['probe_ok'] = ok
            state['last_probe_at'] = now
            state['last_latency_ms'] = latency_ms
            if ok:
                state['last_success_at'] = now
                state['consecutive_failures'] = 0
                state['degraded'] = False
                state['last_error'] = None
                state['last_error_detail'] = None
            else:
                state['consecutive_failures'] += 1
                state['degraded'] = state['consecutive_failures'] >= 2
                state['last_error'] = error
                state['last_error_detail'] = detail
            result = self.storage_health_locked(now)
        result.update({'probe_ok': ok, 'latency_ms': latency_ms,
                       'error': error, 'error_detail': detail})
        return result

    def storage_health_locked(self, now=None):
        now = self.clock() if now is None else now
        state = self._storage_health
        age = (None if state['last_success_at'] is None
               else round(max(0.0, now - state['last_success_at']), 3))
        return {
            'probe_ok': state['probe_ok'],
            'last_probe_at': state['last_probe_at'],
            'last_success_at': state['last_success_at'],
            'last_success_age_seconds': age,
            'last_latency_ms': state['last_latency_ms'],
            'consecutive_failures': state['consecutive_failures'],
            'degraded': state['degraded'],
            'last_error': state['last_error'],
            'last_error_detail': state['last_error_detail'],
        }

    def storage_health(self):
        with self._health_lock:
            return self.storage_health_locked()

    def is_storage_degraded(self):
        with self._health_lock:
            return bool(self._storage_health['degraded'])

    def checkpoint(self, mode='PASSIVE'):
        """Bound WAL growth with a non-blocking SQLite checkpoint attempt."""
        if self.database is None:
            return None
        if mode not in ('PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'):
            raise ValueError('unsupported checkpoint mode')
        conn = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000.0)
        try:
            conn.execute(f'PRAGMA busy_timeout={int(self.busy_timeout_ms)}')
            return conn.execute(f'PRAGMA wal_checkpoint({mode})').fetchone()
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def maintenance(self, now=None, purge_limit=16):
        """Periodic safe cleanup even when no new requests arrive."""
        now = self.clock() if now is None else now
        deferred = self.drain_deferred_exceptions(now)
        recovered = self.recover_expired(now)
        purged = self._purge_expired_responses(now, limit=purge_limit)
        checkpoint = self.checkpoint('PASSIVE') if purged else None
        if deferred or recovered or purged:
            _log('ledger_maintenance', recovered=len(recovered),
                 purged_responses=purged, deferred_finalized=deferred,
                 checkpoint=checkpoint)
        return {'recovered': len(recovered), 'purged_responses': purged,
                'deferred_finalized': deferred, 'checkpoint': checkpoint}
