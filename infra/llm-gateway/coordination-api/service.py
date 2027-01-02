"""Phase 1 Thalamus coordination/ledger API backed by PostgreSQL.

Implements durable idempotency, exposure-aware attempts, delivery evidence,
replay blob references, monotonic fencing tokens, instance/request leases and
safe recovery of active work after a replica disappears. It is intentionally
separate from the production SQLite gateway until Phase 1/migration gates are
approved (ADR-0506); no production cutover is performed by this module.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import secrets
import time

from blob_store import BlobStore, BlobStoreError

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:  # pragma: no cover - deployment installs psycopg
    psycopg = None
    dict_row = None

UNKNOWN_STATUSES = frozenset((408, 500, 502, 503, 504, 598))
DEFAULT_RETENTION_SECONDS = 900.0
MAX_RESPONSE_BYTES = 12 * 1024 * 1024
DEFAULT_STORE_LIMIT_BYTES = 128 * 1024 * 1024
DEFAULT_REQUEST_LEASE_SECONDS = 600.0
DEFAULT_INSTANCE_LEASE_SECONDS = 30.0
SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class CoordinationError(Exception):
    def __init__(self, reason, message=None, *, status=409, retryable=False,
                 category=None):
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason
        self.status = status
        self.retryable = retryable
        self.category = category

    def as_dict(self):
        return {"reason": self.reason, "message": self.message,
                "status": self.status, "retryable": bool(self.retryable),
                "category": self.category}


def _period_start(period, now):
    if period == "total":
        return 0.0
    if period == "day":
        return now - (now % 86400)
    if period == "month":
        current = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
        start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp()
    raise CoordinationError("invalid_exposure_period", "Unsupported exposure cap period",
                            status=500)


def _safe_cost_json(billing):
    if not isinstance(billing, dict):
        return None
    fields = {}
    for key in (
            "cost_basis", "monitored_cost_micros", "monitored_cost_currency",
            "monitored_cost_tariff", "input_tokens", "cached_input_tokens",
            "cache_write_tokens", "output_tokens", "attempt_outcome"):
        if key in billing:
            fields[key] = billing[key]
    return fields or None


class CoordinationStore:
    def __init__(self, database_url, *, blob_store=None, replay_enabled=True,
                 response_retention_seconds=DEFAULT_RETENTION_SECONDS,
                 response_store_limit_bytes=DEFAULT_STORE_LIMIT_BYTES,
                 request_lease_seconds=DEFAULT_REQUEST_LEASE_SECONDS,
                 instance_lease_seconds=DEFAULT_INSTANCE_LEASE_SECONDS,
                 clock=time.time, schema_path=SCHEMA_PATH):
        if psycopg is None:
            raise RuntimeError("psycopg is required for the PostgreSQL coordination API")
        self.database_url = database_url
        self.blob_store = blob_store or BlobStore("postgres")
        self.replay_enabled = bool(replay_enabled)
        self.response_retention_seconds = float(response_retention_seconds)
        if not 1 <= self.response_retention_seconds <= 900:
            raise ValueError("response retention must be between 1 and 900 seconds")
        self.response_store_limit_bytes = int(response_store_limit_bytes)
        self.request_lease_seconds = float(request_lease_seconds)
        self.instance_lease_seconds = float(instance_lease_seconds)
        self.clock = clock
        self.schema_path = Path(schema_path)

    # -- connection/schema -------------------------------------------------
    def _connect(self):
        return psycopg.connect(self.database_url, row_factory=dict_row,
                               connect_timeout=5)

    def apply_schema(self):
        raw = self.schema_path.read_text()
        statements = []
        current = []
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("--"):
                continue
            current.append(line)
            if stripped.endswith(";"):
                statements.append("\n".join(current))
                current = []
        if current:
            statements.append("\n".join(current))
        with self._connect() as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtext('thalamus_schema'))")
                for statement in statements:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(version,applied_at) VALUES (1,%s) "
                    "ON CONFLICT (version) DO NOTHING", (self.clock(),))
        return True

    def readyz(self):
        with self._connect() as conn:
            conn.execute("SELECT 1").fetchone()
            row = conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
        return {"ready": True, "schema_version": int(row["version"] or 0)}

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _request_id(tenant, client, key):
        return hashlib.sha256(f"{tenant}\0{client}\0{key}".encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_identity(tenant, client, key, fingerprint):
        for name, value in (("tenant", tenant), ("client", client), ("key", key)):
            if not isinstance(value, str) or not value:
                raise CoordinationError("invalid_idempotency_key",
                                        f"Invalid {name}", status=400)
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise CoordinationError("invalid_request", "Invalid fingerprint", status=400)

    def _next_fencing(self, conn):
        return int(conn.execute("SELECT nextval('thalamus_fencing_token_seq') AS n").fetchone()["n"])

    def _row(self, conn, request_id, *, lock=True):
        query = "SELECT * FROM request_ledger WHERE request_id=%s"
        if lock:
            query += " FOR UPDATE"
        return conn.execute(query, (request_id,)).fetchone()

    def _attempts(self, conn, request_id):
        return conn.execute(
            "SELECT * FROM request_attempts WHERE request_id=%s ORDER BY reserved_at, attempt_id",
            (request_id,)).fetchall()

    def _require_active_owner(self, conn, request_id, owner, fencing_token, now,
                              *, require_lease=False):
        row = self._row(conn, request_id, lock=True)
        if row is None:
            raise CoordinationError("idempotency_request_missing",
                                    "Request ledger entry not found", status=404)
        if row["state"] != "active" or row["owner"] != owner or int(
                row["fencing_token"]) != int(fencing_token or -1):
            raise CoordinationError("request_owner_lost",
                                    "Request ownership/fencing token is no longer current",
                                    status=409, retryable=False, category="fencing")
        if require_lease and (row["lease_expires"] is None or row["lease_expires"] <= now):
            raise CoordinationError("idempotency_lease_expired",
                                    "Durable request lease expired before dispatch",
                                    status=409, retryable=True, category="lease")
        return row

    def _recover_row_locked(self, conn, row, now):
        request_id = row["request_id"]
        attempts = self._attempts(conn, request_id)
        ambiguous = False
        for attempt in attempts:
            if attempt["settlement_state"] != "reserved" and attempt["state"] in (
                    "dispatched", "reserved"):
                ambiguous = True
            if attempt["state"] in ("reserved", "dispatched") and attempt["settlement_state"] == "reserved":
                if attempt["dispatch_started"]:
                    ambiguous = True
                    conn.execute(
                        "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                        "settlement_state='unknown', released_at=%s, updated_at=%s "
                        "WHERE request_id=%s AND attempt_id=%s",
                        (now, now, request_id, attempt["attempt_id"]))
                else:
                    conn.execute(
                        "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                        "settlement_state='released', actual_micros=0, "
                        "settlement_basis='process_recovery_not_dispatched', "
                        "released_at=%s, updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                        (now, now, request_id, attempt["attempt_id"]))
        after = self._attempts(conn, request_id)
        inconsistent = bool(row["dispatch_started"]) and not any(
            a["dispatch_started"] for a in after)
        if inconsistent or any(
                a["dispatch_started"] and a["state"] in (
                    "outcome_unknown", "dispatched", "reserved") for a in after):
            target, reason = "outcome_unknown", "process_crash_outcome_unknown"
        elif any(a["state"] == "completed" for a in after):
            target, reason = "completed_no_replay", "process_crash_response_unavailable"
        elif any(a["state"] == "rejected" for a in after):
            target, reason = "rejected", "process_crash_after_rejection"
        else:
            target, reason = "not_executed", "process_crash_before_dispatch"
        conn.execute(
            "UPDATE request_ledger SET state=%s, owner=NULL, owner_instance=NULL, "
            "lease_expires=NULL, final_reason=%s, updated_at=%s, completed_at=%s "
            "WHERE request_id=%s",
            (target, reason, now, now if target != "not_executed" else None, request_id))
        return target

    def _recover_due_locked(self, conn, now, limit=64):
        rows = conn.execute(
            "SELECT * FROM request_ledger r WHERE r.state='active' AND ("
            "(r.lease_expires IS NOT NULL AND r.lease_expires <= %s) OR "
            "(r.owner_instance IS NOT NULL AND EXISTS ("
            "SELECT 1 FROM coordination_instances i WHERE i.instance_id=r.owner_instance "
            "AND i.lease_expires <= %s))) ORDER BY r.updated_at LIMIT %s FOR UPDATE SKIP LOCKED",
            (now, now, limit)).fetchall()
        return {row["request_id"]: self._recover_row_locked(conn, row, now)
                for row in rows}

    def _resolve_unsettled_locked(self, conn, request_id, now):
        ambiguous = False
        for attempt in self._attempts(conn, request_id):
            if attempt["settlement_state"] != "reserved":
                continue
            if attempt["state"] not in ("reserved", "dispatched"):
                continue
            if attempt["dispatch_started"]:
                ambiguous = True
                conn.execute(
                    "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                    "settlement_state='unknown', released_at=%s, updated_at=%s "
                    "WHERE request_id=%s AND attempt_id=%s",
                    (now, now, request_id, attempt["attempt_id"]))
            else:
                conn.execute(
                    "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                    "settlement_state='released', actual_micros=0, "
                    "settlement_basis='request_ended_before_dispatch', released_at=%s, updated_at=%s "
                    "WHERE request_id=%s AND attempt_id=%s",
                    (now, now, request_id, attempt["attempt_id"]))
        return ambiguous

    def _exposure_used_locked(self, conn, scope, now):
        cap = conn.execute(
            "SELECT limit_micros,period FROM exposure_caps WHERE scope=%s FOR UPDATE",
            (scope,)).fetchone()
        if not cap:
            return None
        window_start = _period_start(cap["period"], now)
        params = [window_start]
        tenant_clause = ""
        if scope != "*":
            tenant_clause = " AND tenant=%s"
            params.append(scope)
        row = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN settlement_state='settled' "
            "THEN COALESCE(actual_micros,0) "
            "WHEN settlement_state IN ('reserved','unknown') "
            "THEN COALESCE(reserved_micros,0) ELSE 0 END),0) AS used "
            "FROM request_attempts WHERE ((settlement_state IN ('reserved','unknown')) "
            "OR reserved_at >= %s)" + tenant_clause, params).fetchone()
        return {"scope": scope, "limit_micros": int(cap["limit_micros"]),
                "period": cap["period"], "window_start": window_start,
                "used_micros": int(row["used"] or 0)}

    # -- instances and leases ---------------------------------------------
    def heartbeat_instance(self, instance_id, lease_seconds=None):
        if not isinstance(instance_id, str) or not instance_id:
            raise CoordinationError("invalid_instance", "instance_id required", status=400)
        now = self.clock()
        ttl = float(self.instance_lease_seconds if lease_seconds is None else lease_seconds)
        if ttl <= 0:
            raise CoordinationError("invalid_lease", "lease_seconds must be positive", status=400)
        expires = now + ttl
        with self._connect() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO coordination_instances(instance_id,lease_expires,heartbeat_at,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(instance_id) DO UPDATE SET "
                    "lease_expires=EXCLUDED.lease_expires, heartbeat_at=EXCLUDED.heartbeat_at, "
                    "updated_at=EXCLUDED.updated_at",
                    (instance_id, expires, now, now, now))
        return {"instance_id": instance_id, "lease_expires": expires}

    def acquire_coord_lease(self, kind, scope, owner, ttl_seconds, *, token=None):
        if not all(isinstance(v, str) and v for v in (kind, scope, owner)):
            raise CoordinationError("invalid_lease", "kind/scope/owner required", status=400)
        now = self.clock()
        ttl = float(ttl_seconds)
        if ttl <= 0:
            raise CoordinationError("invalid_lease", "ttl_seconds must be positive", status=400)
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT * FROM coord_leases WHERE kind=%s AND scope=%s FOR UPDATE",
                    (kind, scope)).fetchone()
                if row and row["expires_at"] > now:
                    raise CoordinationError("lease_busy", "Lease is currently held",
                                            status=409, retryable=True, category="lease")
                token = token or secrets.token_hex(16)
                fencing = self._next_fencing(conn)
                expires = now + ttl
                if row:
                    conn.execute(
                        "UPDATE coord_leases SET owner=%s, token=%s, fencing_token=%s, "
                        "expires_at=%s, acquired_at=%s, updated_at=%s WHERE kind=%s AND scope=%s",
                        (owner, token, fencing, expires, now, now, kind, scope))
                else:
                    conn.execute(
                        "INSERT INTO coord_leases(kind,scope,owner,token,fencing_token,expires_at,acquired_at,updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (kind, scope, owner, token, fencing, expires, now, now))
        return {"kind": kind, "scope": scope, "owner": owner, "token": token,
                "fencing_token": fencing, "lease_expires": expires}

    def release_coord_lease(self, kind, scope, token):
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT token FROM coord_leases WHERE kind=%s AND scope=%s FOR UPDATE",
                    (kind, scope)).fetchone()
                if not row or row["token"] != token:
                    return {"released": False}
                conn.execute("DELETE FROM coord_leases WHERE kind=%s AND scope=%s", (kind, scope))
        return {"released": True}

    def owns_coord_lease(self, kind, scope, token):
        now = self.clock()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token,expires_at FROM coord_leases WHERE kind=%s AND scope=%s",
                (kind, scope)).fetchone()
        return bool(row and row["token"] == token and row["expires_at"] > now)

    # -- request lifecycle -------------------------------------------------
    def begin(self, tenant, client, key, fingerprint, *, key_source="unknown",
              user=None, session_hash=None, owner_instance=None,
              lease_seconds=None, wait_seconds=0.0, poll_interval=0.05):
        self._validate_identity(tenant, client, key, fingerprint)
        if user is not None and (not isinstance(user, str) or not 1 <= len(user) <= 200):
            raise CoordinationError("invalid_request", "Invalid user attribution", status=400)
        if session_hash is not None and (not isinstance(session_hash, str)
                                         or len(session_hash) != 64):
            raise CoordinationError("invalid_request", "Invalid session attribution", status=400)
        request_id = self._request_id(tenant, client, key)
        lease_seconds = float(self.request_lease_seconds if lease_seconds is None else lease_seconds)
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            now = self.clock()
            with self._connect() as conn:
                with conn.transaction():
                    self._recover_due_locked(conn, now)
                    row = self._row(conn, request_id, lock=True)
                    if row is None:
                        owner = secrets.token_hex(16)
                        fencing = self._next_fencing(conn)
                        conn.execute(
                            "INSERT INTO request_ledger(request_id,tenant,client,user_label,"
                            "session_hash,key_source,fingerprint,state,owner,owner_instance,"
                            "fencing_token,lease_expires,created_at,updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,'active',%s,%s,%s,%s,%s,%s)",
                            (request_id, tenant, client, user, session_hash, key_source,
                             fingerprint, owner, owner_instance, fencing,
                             now + lease_seconds, now, now))
                        return {"outcome": "new", "request_id": request_id, "owner": owner,
                                "fencing_token": fencing, "state": "active",
                                "lease_expires": now + lease_seconds, "recovered": False}
                    if row["fingerprint"] != fingerprint:
                        raise CoordinationError("idempotency_key_conflict",
                                                "Idempotency key bound to a different payload",
                                                status=409, category="conflict")
                    if row["state"] == "active" and row["owner"] and row["lease_expires"] and row["lease_expires"] > now:
                        # Still in progress; leave transaction and optionally wait.
                        in_progress = True
                    else:
                        in_progress = False
                    if in_progress:
                        pass
                    else:
                        state = row["state"]
                        if state == "active":
                            state = self._recover_row_locked(conn, row, now)
                            row = self._row(conn, request_id, lock=True)
                        if state == "not_executed":
                            owner = secrets.token_hex(16)
                            fencing = self._next_fencing(conn)
                            conn.execute(
                                "UPDATE request_ledger SET state='active', owner=%s, "
                                "owner_instance=%s, fencing_token=%s, lease_expires=%s, "
                                "user_label=COALESCE(%s, user_label), "
                                "session_hash=COALESCE(%s, session_hash), dispatch_started=0, "
                                "final_status=NULL, final_reason=NULL, final_provider_status=NULL, "
                                "response_status=NULL, response_kind=NULL, response_ref=NULL, "
                                "response_size=NULL, response_expires=NULL, response_stored=0, "
                                "delivered_at=NULL, delivery_state='unknown', delivery_attempts=0, "
                                "completed_at=NULL, updated_at=%s WHERE request_id=%s",
                                (owner, owner_instance, fencing, now + lease_seconds, user,
                                 session_hash, now, request_id))
                            return {"outcome": "new", "request_id": request_id, "owner": owner,
                                    "fencing_token": fencing, "state": "active",
                                    "lease_expires": now + lease_seconds, "recovered": True}
                        if state in ("completed", "completed_no_replay"):
                            if (state == "completed" and row["response_stored"]
                                    and row["response_ref"] and self.replay_enabled):
                                if row["response_expires"] and row["response_expires"] > now:
                                    try:
                                        ciphertext = self.blob_store.get(conn, row["response_ref"])
                                    except BlobStoreError:
                                        ciphertext = None
                                    if ciphertext is not None:
                                        return {"outcome": "replay", "request_id": request_id,
                                                "state": state,
                                                "response_status": row["response_status"] or 200,
                                                "response_kind": row["response_kind"] or "application/json",
                                                "response_ciphertext": ciphertext,
                                                "response_stored": True}
                                    return {"outcome": "replay_unavailable",
                                            "request_id": request_id, "state": state}
                            return {"outcome": "replay_unavailable", "request_id": request_id,
                                    "state": state}
                        if state in ("outcome_unknown", "rejected",
                                     "reconciled_not_executed", "reconciled_unavailable"):
                            outcome = state if state != "reconciled_not_executed" else "not_executed"
                            return {"outcome": outcome, "request_id": request_id,
                                    "state": state}
                        raise CoordinationError("unexpected_state",
                                                f"Unexpected ledger state {state}", status=500)
            # in_progress path
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"outcome": "in_progress", "request_id": request_id,
                        "state": "active"}
            time.sleep(min(max(0.01, float(poll_interval)), remaining))

    def reserve_attempt(self, request_id, owner, fencing_token, attempt_id, *,
                        model, reserved_micros=None, currency="USD",
                        pricing_basis=None, route_id=None, route_class=None,
                        classifier_source=None, attempt_index=None, tenant=None):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                row = self._require_active_owner(conn, request_id, owner, fencing_token, now,
                                                 require_lease=True)
                if tenant is not None and tenant != row["tenant"]:
                    raise CoordinationError(
                        "tenant_mismatch",
                        "Attempt tenant does not match request tenant",
                        status=403, category="isolation")
                if self._recover_due_locked(conn, now):
                    row = self._require_active_owner(conn, request_id, owner, fencing_token,
                                                     now, require_lease=True)
                if conn.execute(
                        "SELECT 1 FROM request_attempts WHERE request_id=%s AND attempt_id=%s",
                        (request_id, attempt_id)).fetchone():
                    raise CoordinationError("duplicate_attempt_id",
                                            "Attempt already exists", status=409)
                if reserved_micros is not None and (
                        type(reserved_micros) is not int or reserved_micros < 0):
                    raise CoordinationError("invalid_request", "Invalid reserved_micros",
                                            status=400)
                caps = [self._exposure_used_locked(conn, scope, now)
                        for scope in ("*", tenant or row["tenant"])]
                caps = [cap for cap in caps if cap]
                if caps and reserved_micros is None:
                    raise CoordinationError("exposure_pricing_unavailable",
                                            "Exposure cannot be priced under cap",
                                            status=403, category="quota")
                for cap in caps:
                    if cap["used_micros"] + (reserved_micros or 0) > cap["limit_micros"]:
                        raise CoordinationError(
                            "exposure_budget_denied",
                            "Exposure cap exceeded for scope " + cap["scope"],
                            status=403, category="quota")
                conn.execute(
                    "INSERT INTO request_attempts(request_id,attempt_id,tenant,model,route_id,"
                    "route_class,classifier_source,attempt_index,state,dispatch_started,"
                    "reserved_micros,currency,pricing_basis,reserved_at,settlement_state,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'reserved',0,%s,%s,%s,%s,'reserved',%s)",
                    (request_id, attempt_id, tenant or row["tenant"], model, route_id,
                     route_class, classifier_source, attempt_index, reserved_micros,
                     currency, pricing_basis, now, now))
        return {"request_id": request_id, "attempt_id": attempt_id,
                "reserved_micros": reserved_micros, "state": "reserved"}

    def mark_dispatch_started(self, request_id, owner, fencing_token, attempt_id):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                row = self._require_active_owner(conn, request_id, owner, fencing_token, now,
                                                 require_lease=True)
                attempt = conn.execute(
                    "SELECT * FROM request_attempts WHERE request_id=%s AND attempt_id=%s FOR UPDATE",
                    (request_id, attempt_id)).fetchone()
                if not attempt:
                    raise CoordinationError("attempt_missing", "Attempt not found", status=404)
                if attempt["state"] != "reserved" or attempt["dispatch_started"]:
                    raise CoordinationError("attempt_already_dispatched",
                                            "Attempt is not dispatchable", status=409)
                conn.execute(
                    "UPDATE request_ledger SET dispatch_started=1, updated_at=%s WHERE request_id=%s",
                    (now, request_id))
                conn.execute(
                    "UPDATE request_attempts SET state='dispatched', dispatch_started=1, "
                    "dispatch_at=%s, updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                    (now, now, request_id, attempt_id))
        return {"dispatched": True, "request_id": request_id, "attempt_id": attempt_id}

    def settle_attempt(self, request_id, owner, fencing_token, attempt_id, status, *,
                       billing=None, provider_status=None, error=False):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                self._require_active_owner(conn, request_id, owner, fencing_token, now)
                attempt = conn.execute(
                    "SELECT * FROM request_attempts WHERE request_id=%s AND attempt_id=%s FOR UPDATE",
                    (request_id, attempt_id)).fetchone()
                if not attempt:
                    return None
                if attempt["settlement_state"] != "reserved":
                    return {"settlement_state": attempt["settlement_state"]}
                if not attempt["dispatch_started"]:
                    conn.execute(
                        "UPDATE request_attempts SET state='not_dispatched', "
                        "outcome='not_executed', settlement_state='released', actual_micros=0, "
                        "settlement_basis=%s, released_at=%s, updated_at=%s "
                        "WHERE request_id=%s AND attempt_id=%s",
                        ("dispatch_anomaly" if status == 200 else "not_dispatched",
                         now, now, request_id, attempt_id))
                    return {"settlement_state": "released", "actual_micros": 0}
                provider_status = provider_status if provider_status is not None else status
                cost_json = _safe_cost_json(billing)
                if error or status in UNKNOWN_STATUSES:
                    conn.execute(
                        "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                        "settlement_state='unknown', provider_status=%s, cost_json=%s::jsonb, "
                        "released_at=%s, updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                        (provider_status, json.dumps(cost_json) if cost_json else None,
                         now, now, request_id, attempt_id))
                    result = {"settlement_state": "unknown", "actual_micros": None}
                elif status == 200:
                    actual = billing.get("monitored_cost_micros") if isinstance(billing, dict) else None
                    if type(actual) is int and actual >= 0:
                        settlement_state = "settled"
                        basis = ((billing.get("monitored_cost_tariff")
                                  or billing.get("cost_basis") or "usage_observation"))
                        actual_value = actual
                    else:
                        settlement_state = "unknown"
                        basis = ((billing.get("cost_basis") if isinstance(billing, dict)
                                  else None) or "usage_unavailable")
                        actual_value = None
                    conn.execute(
                        "UPDATE request_attempts SET state='completed', outcome='completed', "
                        "settlement_state=%s, actual_micros=%s, settlement_basis=%s, "
                        "provider_status=%s, cost_json=%s::jsonb, released_at=%s, updated_at=%s "
                        "WHERE request_id=%s AND attempt_id=%s",
                        (settlement_state, actual_value, basis, provider_status,
                         json.dumps(cost_json) if cost_json else None, now, now,
                         request_id, attempt_id))
                    result = {"settlement_state": settlement_state,
                              "actual_micros": actual_value}
                else:
                    conn.execute(
                        "UPDATE request_attempts SET state='rejected', outcome='rejected', "
                        "settlement_state='released', actual_micros=0, "
                        "settlement_basis='provider_rejected', provider_status=%s, "
                        "cost_json=%s::jsonb, released_at=%s, updated_at=%s "
                        "WHERE request_id=%s AND attempt_id=%s",
                        (provider_status, json.dumps(cost_json) if cost_json else None,
                         now, now, request_id, attempt_id))
                    result = {"settlement_state": "released", "actual_micros": 0}
        return result

    def release_attempt(self, request_id, owner, fencing_token, attempt_id, reason):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                self._require_active_owner(conn, request_id, owner, fencing_token, now)
                attempt = conn.execute(
                    "SELECT * FROM request_attempts WHERE request_id=%s AND attempt_id=%s FOR UPDATE",
                    (request_id, attempt_id)).fetchone()
                if not attempt or attempt["settlement_state"] != "reserved":
                    return False
                if attempt["dispatch_started"]:
                    conn.execute(
                        "UPDATE request_attempts SET state='outcome_unknown', outcome='unknown', "
                        "settlement_state='unknown', settlement_basis=%s, released_at=%s, "
                        "updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                        (reason, now, now, request_id, attempt_id))
                else:
                    conn.execute(
                        "UPDATE request_attempts SET state='not_dispatched', outcome='not_executed', "
                        "settlement_state='released', actual_micros=0, settlement_basis=%s, "
                        "released_at=%s, updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                        (reason, now, now, request_id, attempt_id))
        return True

    def finish_request(self, request_id, owner, fencing_token, status, kind,
                       *, reason=None, provider_status=None, response_ciphertext=None):
        now = self.clock()
        status = int(status)
        with self._connect() as conn:
            with conn.transaction():
                row = self._require_active_owner(conn, request_id, owner, fencing_token, now)
                ambiguous = self._resolve_unsettled_locked(conn, request_id, now)
                attempts = self._attempts(conn, request_id)
                completed_attempt = any(
                    a["state"] == "completed" and a["dispatch_started"] for a in attempts)
                any_dispatched = any(a["dispatch_started"] for a in attempts)
                response_ref = response_size = response_status = response_kind = None
                response_expires = None
                response_stored = 0
                if status == 200 and completed_attempt and not ambiguous:
                    state = "completed_no_replay"
                    if (self.replay_enabled and isinstance(response_ciphertext, (bytes, bytearray))
                            and len(response_ciphertext) <= MAX_RESPONSE_BYTES):
                        stored = self.blob_store.stored_bytes(conn)
                        if stored + len(response_ciphertext) + 32 > self.response_store_limit_bytes:
                            pass
                        else:
                            ref, size, digest = self.blob_store.put(
                                conn, request_id, bytes(response_ciphertext),
                                now + self.response_retention_seconds, now=now)
                            response_ref, response_size = ref, size
                            response_status, response_kind = status, kind
                            response_expires = now + self.response_retention_seconds
                            response_stored = 1
                            state = "completed"
                elif status == 200:
                    state = "outcome_unknown" if ambiguous else "not_executed"
                else:
                    if ambiguous or (status in UNKNOWN_STATUSES and any_dispatched):
                        state = "outcome_unknown"
                    else:
                        state = "rejected" if any_dispatched else "not_executed"
                delivery_state = ("not_delivered"
                                  if state in ("completed", "completed_no_replay")
                                  else "not_applicable")
                conn.execute(
                    "UPDATE request_ledger SET state=%s, owner=NULL, owner_instance=NULL, "
                    "lease_expires=NULL, final_status=%s, final_reason=%s, "
                    "final_provider_status=%s, response_status=%s, response_kind=%s, "
                    "response_ref=%s, response_size=%s, response_expires=%s, response_stored=%s, "
                    "delivered_at=NULL, delivery_state=%s, delivery_attempts=0, updated_at=%s, "
                    "completed_at=%s WHERE request_id=%s",
                    (state, status, (reason or ("ok" if status == 200 else "failed"))[:120],
                     provider_status if provider_status is not None else status,
                     response_status, response_kind, response_ref, response_size,
                     response_expires, response_stored, delivery_state, now,
                     now if state != "not_executed" else None, request_id))
        return {"state": state, "response_stored": bool(response_stored),
                "response_ref": response_ref, "response_size": response_size}

    def finish_exception(self, request_id, owner, fencing_token, reason):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                row = self._row(conn, request_id, lock=True)
                if row is None:
                    return None
                if (row["state"] != "active" or row["owner"] != owner
                        or int(row["fencing_token"]) != int(fencing_token or -1)):
                    raise CoordinationError("request_owner_lost",
                                            "Request ownership/fencing token is no longer current",
                                            status=409, category="fencing")
                ambiguous = self._resolve_unsettled_locked(conn, request_id, now)
                if ambiguous:
                    state, final_reason = "outcome_unknown", "request_failed_after_dispatch"
                else:
                    state, final_reason = "not_executed", str(reason or "exception")[:120]
                conn.execute(
                    "UPDATE request_ledger SET state=%s, owner=NULL, owner_instance=NULL, "
                    "lease_expires=NULL, final_reason=%s, updated_at=%s, completed_at=%s "
                    "WHERE request_id=%s",
                    (state, final_reason, now, now if state != "not_executed" else None,
                     request_id))
        return {"state": state, "final_reason": final_reason}

    def record_delivery(self, request_id, delivered, *, replayed=False):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                row = self._row(conn, request_id, lock=True)
                if row is None:
                    return None
                if row["state"] not in ("completed", "completed_no_replay"):
                    raise CoordinationError(
                        "request_not_completed",
                        "Delivery evidence requires a completed request",
                        status=409, category="delivery")
                delivered_at = row["delivered_at"]
                if delivered:
                    delivered_at = delivered_at or now
                    delivery_state = "delivered"
                else:
                    delivery_state = ("delivered" if delivered_at is not None else "interrupted")
                conn.execute(
                    "UPDATE request_ledger SET delivered_at=%s, delivery_state=%s, "
                    "delivery_attempts=delivery_attempts+1, updated_at=%s WHERE request_id=%s",
                    (delivered_at, delivery_state, now, request_id))
        return {"delivery_state": delivery_state, "delivered_at": delivered_at,
                "replayed": bool(replayed)}

    def renew_request(self, request_id, owner, fencing_token, lease_seconds=None):
        now = self.clock()
        ttl = float(self.request_lease_seconds if lease_seconds is None else lease_seconds)
        if ttl <= 0:
            raise CoordinationError("invalid_lease", "lease_seconds must be positive",
                                    status=400)
        with self._connect() as conn:
            with conn.transaction():
                row = self._require_active_owner(conn, request_id, owner, fencing_token,
                                                 now, require_lease=True)
                expires = now + ttl
                conn.execute(
                    "UPDATE request_ledger SET lease_expires=%s, updated_at=%s "
                    "WHERE request_id=%s", (expires, now, request_id))
        return {"request_id": request_id, "lease_expires": expires,
                "fencing_token": int(row["fencing_token"])}

    def recover(self):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                recovered = self._recover_due_locked(conn, now)
        return {"recovered": recovered, "count": len(recovered)}

    def maintenance(self, purge_limit=16):
        recovered = self.recover()
        purged = self.purge_expired(purge_limit)
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                conn.execute(
                    "DELETE FROM coordination_instances WHERE lease_expires <= %s", (now,))
                conn.execute(
                    "DELETE FROM coord_leases WHERE expires_at <= %s", (now,))
        return {"recovered": recovered["count"], "recovered_states": recovered["recovered"],
                "purged": purged}

    def purge_expired(self, limit=16):
        now = self.clock()
        try:
            with self._connect() as conn:
                with conn.transaction():
                    blobs_removed, blob_bytes = self.blob_store.purge_expired(conn, now, limit)
                    rows = conn.execute(
                        "SELECT request_id FROM request_ledger WHERE response_expires IS NOT NULL "
                        "AND response_expires <= %s ORDER BY response_expires LIMIT %s FOR UPDATE",
                        (now, max(1, int(limit)))).fetchall()
                    purged = 0
                    for row in rows:
                        result = conn.execute(
                            "UPDATE request_ledger SET response_ref=NULL, response_size=NULL, "
                            "response_status=NULL, response_kind=NULL, response_expires=NULL, "
                            "response_stored=0, state=CASE WHEN state='completed' "
                            "THEN 'completed_no_replay' ELSE state END, updated_at=%s "
                            "WHERE request_id=%s", (now, row["request_id"]))
                        purged += result.rowcount
            self.blob_store.flush_deletions()
        except BaseException:
            self.blob_store.discard_deletions()
            raise
        return {"purged_responses": purged, "blobs_removed": blobs_removed,
                "blob_bytes": blob_bytes}

    def reconcile_blob_storage(self):
        """Repair orphan blobs/files and ledger rows without usable blobs."""
        now = self.clock()
        marked = 0
        orphan_metadata = 0
        try:
            with self._connect() as conn:
                with conn.transaction():
                    blob_rows = conn.execute(
                        "SELECT ref,backend,sha256 FROM response_blobs").fetchall()
                    by_ref = {row["ref"]: row for row in blob_rows}
                    referenced = {row["response_ref"] for row in conn.execute(
                        "SELECT DISTINCT response_ref FROM request_ledger "
                        "WHERE response_ref IS NOT NULL").fetchall()}
                    dangling = []
                    for row in conn.execute(
                            "SELECT request_id,response_ref FROM request_ledger "
                            "WHERE response_stored=1").fetchall():
                        ref = row["response_ref"]
                        meta = by_ref.get(ref)
                        missing = meta is None
                        if not missing and meta["backend"] == "filesystem":
                            object_key = str(ref).split(":", 1)[1]
                            missing = not self.blob_store._path(object_key).is_file()
                        elif not missing and meta["backend"] == "postgres":
                            missing = not conn.execute(
                                "SELECT 1 FROM response_blobs WHERE ref=%s "
                                "AND ciphertext IS NOT NULL", (ref,)).fetchone()
                        if missing:
                            dangling.append(row["request_id"])
                    for request_id in dangling:
                        conn.execute(
                            "UPDATE request_ledger SET response_ref=NULL, response_size=NULL, "
                            "response_status=NULL, response_kind=NULL, response_expires=NULL, "
                            "response_stored=0, state=CASE WHEN state='completed' "
                            "THEN 'completed_no_replay' ELSE state END, updated_at=%s "
                            "WHERE request_id=%s", (now, request_id))
                        marked += 1
                    # Recompute references after clearing dangling ledger rows;
                    # otherwise their metadata would survive as an orphan.
                    referenced = {row["response_ref"] for row in conn.execute(
                        "SELECT DISTINCT response_ref FROM request_ledger "
                        "WHERE response_ref IS NOT NULL").fetchall()}
                    removed_refs = set()
                    for ref in sorted(set(by_ref) - referenced):
                        self.blob_store.delete(conn, ref)
                        removed_refs.add(ref)
                        orphan_metadata += 1
                    remaining = [row for row in blob_rows if row["ref"] not in removed_refs]
                    known_objects = {str(row["ref"]).split(":", 1)[1] for row in remaining}
                    orphan_files = self.blob_store.schedule_orphan_files(known_objects)
            removed_files = self.blob_store.flush_deletions()
        except BaseException:
            self.blob_store.discard_deletions()
            raise
        return {"dangling_responses_marked_no_replay": marked,
                "orphan_metadata_removed": orphan_metadata,
                "orphan_files_scheduled": orphan_files,
                "orphan_files_removed": removed_files}

    def reconcile(self, request_id, decision, *, billed_micros=None, reason=None):
        if decision not in ("not_executed", "billed", "unavailable"):
            raise CoordinationError("invalid_request", "Unsupported reconciliation decision",
                                    status=400)
        if decision == "billed" and (type(billed_micros) is not int or billed_micros < 0):
            raise CoordinationError("invalid_request", "billed_micros must be non-negative",
                                    status=400)
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                row = self._row(conn, request_id, lock=True)
                if row is None:
                    raise CoordinationError("idempotency_request_missing",
                                            "Request not found", status=404)
                state = row["state"]
                if state == "active":
                    if row["owner"] and row["lease_expires"] and row["lease_expires"] > now:
                        raise CoordinationError("idempotency_request_in_progress",
                                                "Request still active", status=409)
                    state = self._recover_row_locked(conn, self._row(conn, request_id, lock=True), now)
                if state not in ("outcome_unknown", "not_executed", "rejected"):
                    raise CoordinationError("reconciliation_conflict",
                                            f"Request in state {state} cannot be reconciled",
                                            status=409)
                attempts = self._attempts(conn, request_id)
                if decision in ("billed", "unavailable") and not any(
                        a["dispatch_started"] for a in attempts):
                    raise CoordinationError(
                        "reconciliation_conflict",
                        "Request has no dispatched attempt to reconcile as billed/unavailable",
                        status=409)
                if decision == "not_executed" and any(
                        a["dispatch_started"] and (a["state"] == "completed"
                                                   or a["settlement_state"] == "settled")
                        for a in attempts):
                    raise CoordinationError("reconciliation_conflict",
                                            "Request has settled billable attempt", status=409)
                allocated = False
                target = ("reconciled_not_executed" if decision == "not_executed"
                          else "reconciled_unavailable")
                for attempt in attempts:
                    if not attempt["dispatch_started"]:
                        continue
                    if decision == "not_executed":
                        conn.execute(
                            "UPDATE request_attempts SET state='reconciled_not_executed', "
                            "outcome='reconciled_not_executed', settlement_state='released', "
                            "actual_micros=0, settlement_basis='reconciliation_not_executed', "
                            "updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                            (now, request_id, attempt["attempt_id"]))
                        target = "reconciled_not_executed"
                    else:
                        if decision == "billed":
                            amount = billed_micros if not allocated else 0
                            allocated = True
                            settlement, basis, astate = (
                                "settled", "provider_billing_evidence", "reconciled_billed")
                        else:
                            amount, settlement, basis, astate = (
                                None, "unknown", "reconciliation_unavailable",
                                "reconciled_unavailable")
                        conn.execute(
                            "UPDATE request_attempts SET state=%s, outcome=%s, "
                            "settlement_state=%s, actual_micros=%s, settlement_basis=%s, "
                            "updated_at=%s WHERE request_id=%s AND attempt_id=%s",
                            (astate, astate, settlement, amount, basis, now,
                             request_id, attempt["attempt_id"]))
                        target = "reconciled_unavailable"
                conn.execute(
                    "UPDATE request_ledger SET state=%s, owner=NULL, owner_instance=NULL, "
                    "lease_expires=NULL, final_reason=%s, updated_at=%s, completed_at=%s "
                    "WHERE request_id=%s",
                    (target, (reason or decision)[:120], now, now, request_id))
        return {"state": target}

    def lookup(self, request_id):
        with self._connect() as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                row = self._row(conn, request_id, lock=False)
                if not row:
                    return None
                attempts = self._attempts(conn, request_id)
        result = dict(row)
        result["attempts"] = [dict(a) for a in attempts]
        return result

    def snapshot(self):
        now = self.clock()
        with self._connect() as conn:
            # One repeatable snapshot so gauges are mutually consistent.
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                return self._snapshot_locked(conn, now)

    def _snapshot_locked(self, conn, now):
        states = {row["state"]: int(row["n"]) for row in conn.execute(
            "SELECT state,COUNT(*) AS n FROM request_ledger GROUP BY state").fetchall()}
        attempts = {row["settlement_state"]: int(row["n"]) for row in conn.execute(
            "SELECT settlement_state,COUNT(*) AS n FROM request_attempts "
            "GROUP BY settlement_state").fetchall()}
        delivery = {row["delivery_state"]: int(row["n"]) for row in conn.execute(
            "SELECT delivery_state,COUNT(*) AS n FROM request_ledger "
            "WHERE state IN ('completed','completed_no_replay') "
            "GROUP BY delivery_state").fetchall()}
        expired = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(response_size),0) AS b FROM request_ledger "
            "WHERE response_expires IS NOT NULL AND response_expires <= %s",
            (now,)).fetchone()
        exposure = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN settlement_state='settled' "
            "THEN COALESCE(actual_micros,0) "
            "WHEN settlement_state IN ('reserved','unknown') "
            "THEN COALESCE(reserved_micros,0) ELSE 0 END),0) AS e "
            "FROM request_attempts").fetchone()
        monitored = conn.execute(
            "SELECT COALESCE(SUM(COALESCE(actual_micros,0)),0) AS m "
            "FROM request_attempts WHERE settlement_state='settled'").fetchone()
        monitored_by_model = {
            row["model"]: int(row["m"] or 0) for row in conn.execute(
                "SELECT COALESCE(model,'unknown') AS model, "
                "COALESCE(SUM(COALESCE(actual_micros,0)),0) AS m "
                "FROM request_attempts WHERE settlement_state='settled' "
                "GROUP BY model").fetchall()}
        blobs = self.blob_store.stats(conn)
        instances = conn.execute(
            "SELECT COUNT(*) AS n FROM coordination_instances WHERE lease_expires > %s",
            (now,)).fetchone()
        leases = conn.execute(
            "SELECT COUNT(*) AS n FROM coord_leases WHERE expires_at > %s",
            (now,)).fetchone()
        return {
            "requests": states,
            "attempts": attempts,
            "delivery_states": delivery,
            "expired_responses": {"count": int(expired["n"] or 0),
                                  "ciphertext_bytes": int(expired["b"] or 0)},
            "exposure_micros": int(exposure["e"] or 0),
            "monitored_cost_micros": int(monitored["m"] or 0),
            "monitored_cost_by_model_micros": monitored_by_model,
            "blobs": blobs,
            "active_instances": int(instances["n"] or 0),
            "active_coord_leases": int(leases["n"] or 0),
        }

    def metrics_text(self):
        snap = self.snapshot()
        lines = []
        def metric(name, help_text, kind, samples):
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            for labels, value in samples:
                suffix = "{" + labels + "}" if labels else ""
                lines.append(f"{name}{suffix} {value}")
        metric("thalamus_coordination_ready", "Coordination API readiness.", "gauge",
               [("", 1)])
        metric("thalamus_coordination_requests", "Ledger requests by state.", "gauge",
               [(f'state="{k}"', int(v)) for k, v in sorted(snap["requests"].items())])
        metric("thalamus_coordination_attempts", "Attempts by settlement state.", "gauge",
               [(f'settlement_state="{k}"', int(v))
                for k, v in sorted(snap["attempts"].items())])
        metric("thalamus_coordination_delivery", "Completed requests by delivery state.",
               "gauge", [(f'delivery_state="{k}"', int(v))
                         for k, v in sorted(snap["delivery_states"].items())])
        metric("thalamus_coordination_expired_responses",
               "Expired replay responses not yet purged.", "gauge",
               [("", int(snap["expired_responses"]["count"]))])
        metric("thalamus_coordination_expired_response_bytes",
               "Expired replay ciphertext bytes not yet purged.", "gauge",
               [("", int(snap["expired_responses"]["ciphertext_bytes"]))])
        metric("thalamus_coordination_exposure_micros",
               "Current exposure in micros (ADR-0031; not billed/monitored cost).",
               "gauge", [("", int(snap["exposure_micros"]))])
        metric("thalamus_coordination_monitored_cost_micros",
               "Settled monitored operational cost in micros (ADR-0031; not billed).",
               "gauge", [("", int(snap["monitored_cost_micros"]))])
        metric("thalamus_coordination_monitored_cost_by_model_micros",
               "Settled monitored cost by model in micros.", "gauge",
               [(f'model="{k}"', int(v))
                for k, v in sorted(snap["monitored_cost_by_model_micros"].items())])
        metric("thalamus_coordination_blobs", "Replay blobs stored.", "gauge",
               [("", int(snap["blobs"]["count"]))])
        metric("thalamus_coordination_blob_bytes", "Replay blob bytes stored.", "gauge",
               [("", int(snap["blobs"]["bytes"]))])
        metric("thalamus_coordination_active_instances", "Active gateway instances.",
               "gauge", [("", int(snap["active_instances"]))])
        metric("thalamus_coordination_active_leases", "Active coordination leases.",
               "gauge", [("", int(snap["active_coord_leases"]))])
        return "\n".join(lines) + "\n"

    def set_exposure_caps(self, caps):
        now = self.clock()
        with self._connect() as conn:
            with conn.transaction():
                for scope, value in caps.items():
                    if isinstance(value, dict):
                        limit = value.get("limit_micros")
                        period = value.get("period", "month")
                        currency = value.get("currency", "USD")
                    else:
                        limit, period, currency = value, "month", "USD"
                    if type(limit) is not int or limit < 0:
                        raise CoordinationError("invalid_request", "Invalid limit_micros",
                                                status=400)
                    conn.execute(
                        "INSERT INTO exposure_caps(scope,limit_micros,currency,period) "
                        "VALUES (%s,%s,%s,%s) ON CONFLICT(scope) DO UPDATE SET "
                        "limit_micros=EXCLUDED.limit_micros, currency=EXCLUDED.currency, "
                        "period=EXCLUDED.period", (scope, limit, currency, period))
        return True


def encode_ciphertext(ciphertext):
    return None if ciphertext is None else base64.b64encode(bytes(ciphertext)).decode("ascii")


def decode_ciphertext(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise CoordinationError("invalid_request", "response_ciphertext_b64 must be string",
                                status=400)
    try:
        return base64.b64decode(value, validate=True)
    except Exception as exc:
        raise CoordinationError("invalid_request", "Invalid base64 ciphertext", status=400) from exc
