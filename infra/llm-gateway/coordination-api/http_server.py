"""Small authenticated HTTP wrapper around CoordinationStore (stdlib server)."""
from __future__ import annotations

import hmac
import http.server
import json
import os
import secrets
import threading
import time
from collections import Counter

from service import (CoordinationError, CoordinationStore, decode_ciphertext,
                     encode_ciphertext)


def _audit(event, **fields):
    payload = {"event": event}
    payload.update({k: v for k, v in fields.items() if v is not None})
    print("coordination_api", json.dumps(payload, sort_keys=True, separators=(",", ":")),
          flush=True)


_REQUEST_ACTION_PATHS = frozenset((
    "/v1/requests/begin", "/v1/requests/renew", "/v1/requests/finish",
    "/v1/requests/finish_exception", "/v1/requests/delivery",
    "/v1/requests/reconcile",
))


def _metric_path(path):
    """Bound metric label cardinality and keep request ids out of labels."""
    if path.startswith("/v1/requests/") and path not in _REQUEST_ACTION_PATHS:
        return "/v1/requests/{id}"
    return path


class CoordinationRequestHandler(http.server.BaseHTTPRequestHandler):
    server_version = "ThalamusCoordination/1"
    protocol_version = "HTTP/1.1"
    max_body = 32 * 1024 * 1024

    def log_message(self, *args):
        return

    def _reply(self, status, payload):
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        token = self.server.api_token
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        supplied = header.removeprefix("Bearer ").strip()
        return hmac.compare_digest(supplied.encode(), token.encode())

    def _body(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise CoordinationError("invalid_request", "Invalid Content-Length", status=400)
        if size < 0 or size > self.max_body:
            raise CoordinationError("request_too_large", "Body exceeds API limit",
                                    status=413)
        raw = self.rfile.read(size) if size else b"{}"
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise CoordinationError("invalid_request", "Invalid JSON body", status=400) from exc
        if not isinstance(body, dict):
            raise CoordinationError("invalid_request", "JSON body must be an object",
                                    status=400)
        return body

    def _dispatch(self, method, path, body):
        store = self.server.store
        if method == "GET":
            if path == "/healthz":
                return 200, {"ok": True}
            if path == "/readyz":
                return 200, store.readyz()
            if path == "/metrics":
                return 200, {"__text__": self.server.metrics_text(store)}
            if path == "/v1/snapshot":
                return 200, store.snapshot()
            if path.startswith("/v1/requests/"):
                result = store.lookup(path[len("/v1/requests/"):])
                if result is None:
                    raise CoordinationError("idempotency_request_missing",
                                            "Request not found", status=404)
                return 200, result
            raise CoordinationError("not_found", "Path not found", status=404)
        if method != "POST":
            raise CoordinationError("not_found", "Method not allowed", status=405)
        if path == "/v1/instances/heartbeat":
            return 200, store.heartbeat_instance(
                body.get("instance_id"), body.get("lease_seconds"))
        if path == "/v1/requests/begin":
            result = store.begin(
                body.get("tenant"), body.get("client"), body.get("key"),
                body.get("fingerprint"), key_source=body.get("key_source", "unknown"),
                user=body.get("user"), session_hash=body.get("session_hash"),
                owner_instance=body.get("owner_instance"),
                lease_seconds=body.get("lease_seconds"),
                wait_seconds=body.get("wait_seconds", 0.0))
            if "response_ciphertext" in result:
                result = dict(result)
                result["response_ciphertext_b64"] = encode_ciphertext(
                    result.pop("response_ciphertext"))
            return 200, result
        if path == "/v1/attempts/reserve":
            return 200, store.reserve_attempt(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("attempt_id"), model=body.get("model"),
                reserved_micros=body.get("reserved_micros"),
                currency=body.get("currency", "USD"),
                pricing_basis=body.get("pricing_basis"),
                route_id=body.get("route_id"), route_class=body.get("route_class"),
                classifier_source=body.get("classifier_source"),
                attempt_index=body.get("attempt_index"), tenant=body.get("tenant"))
        if path == "/v1/requests/renew":
            return 200, store.renew_request(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("lease_seconds"))
        if path == "/v1/attempts/dispatch":
            return 200, store.mark_dispatch_started(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("attempt_id"))
        if path == "/v1/attempts/settle":
            return 200, store.settle_attempt(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("attempt_id"), body.get("status"), billing=body.get("billing"),
                provider_status=body.get("provider_status"),
                error=bool(body.get("error", False)))
        if path == "/v1/attempts/release":
            return 200, {"released": store.release_attempt(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("attempt_id"), body.get("reason", "released"))}
        if path == "/v1/requests/finish":
            ciphertext = decode_ciphertext(body.get("response_ciphertext_b64"))
            return 200, store.finish_request(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("status"), body.get("kind", "application/json"),
                reason=body.get("reason"), provider_status=body.get("provider_status"),
                response_ciphertext=ciphertext)
        if path == "/v1/requests/finish_exception":
            return 200, store.finish_exception(
                body.get("request_id"), body.get("owner"), body.get("fencing_token"),
                body.get("reason"))
        if path == "/v1/requests/delivery":
            return 200, store.record_delivery(
                body.get("request_id"), bool(body.get("delivered")),
                replayed=bool(body.get("replayed", False)))
        if path == "/v1/requests/reconcile":
            return 200, store.reconcile(
                body.get("request_id"), body.get("decision"),
                billed_micros=body.get("billed_micros"), reason=body.get("reason"))
        if path == "/v1/maintenance/recover":
            return 200, store.recover()
        if path == "/v1/maintenance/purge":
            return 200, store.purge_expired(body.get("limit", 16))
        if path == "/v1/maintenance/reconcile_blobs":
            return 200, store.reconcile_blob_storage()
        if path == "/v1/exposure_caps":
            caps = body.get("caps")
            if not isinstance(caps, dict):
                raise CoordinationError("invalid_request", "caps object required", status=400)
            store.set_exposure_caps(caps)
            return 200, {"ok": True}
        if path == "/v1/leases/acquire":
            return 200, store.acquire_coord_lease(
                body.get("kind"), body.get("scope"), body.get("owner"),
                body.get("ttl_seconds", 30), token=body.get("token"))
        if path == "/v1/leases/release":
            return 200, store.release_coord_lease(
                body.get("kind"), body.get("scope"), body.get("token"))
        if path == "/v1/leases/owns":
            return 200, {"owned": store.owns_coord_lease(
                body.get("kind"), body.get("scope"), body.get("token"))}
        raise CoordinationError("not_found", "Path not found", status=404)

    def _handle(self, method):
        path = self.path.split("?", 1)[0]
        started = time.monotonic()
        status_code = 500
        try:
            if path not in ("/healthz", "/readyz", "/metrics") and not self._authorized():
                status_code = 401
                self._reply(401, {"type": "error", "error": {
                    "reason": "auth_required", "message": "Bearer token required",
                    "status": 401, "retryable": False}})
                return
            body = self._body() if method == "POST" else {}
            status, payload = self._dispatch(method, path, body)
            status_code = status
            if isinstance(payload, dict) and "__text__" in payload:
                raw = payload["__text__"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._reply(status, payload)
        except CoordinationError as exc:
            status_code = exc.status
            self._reply(exc.status, {"type": "error", "error": exc.as_dict()})
        except Exception as exc:
            status_code = 503
            _audit("coordination_api_error", path=path, error=type(exc).__name__)
            self._reply(503, {"type": "error", "error": {
                "reason": "coordination_unavailable",
                "message": "Coordination storage or API unavailable",
                "status": 503, "retryable": True, "category": "storage"}})
        finally:
            elapsed = max(0.0, time.monotonic() - started)
            self.server.observe(method, _metric_path(path), status_code, elapsed)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class CoordinationHttpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    DURATION_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

    def init_metrics(self):
        self._metrics_lock = threading.Lock()
        self._http_counts = Counter()
        self._http_durations = {}

    def observe(self, method, path, status, elapsed):
        lock = getattr(self, "_metrics_lock", None)
        if lock is None:
            return
        with lock:
            key = (method, path, int(status))
            self._http_counts[key] += 1
            hist = self._http_durations.setdefault(key, {
                "buckets": [0] * len(self.DURATION_BUCKETS),
                "sum": 0.0, "count": 0})
            hist["count"] += 1
            hist["sum"] += elapsed
            for index, bound in enumerate(self.DURATION_BUCKETS):
                if elapsed <= bound:
                    hist["buckets"][index] += 1

    def metrics_text(self, store):
        lines = [store.metrics_text().rstrip("\n")]
        lock = getattr(self, "_metrics_lock", None)
        if lock is None:
            return "\n".join(lines) + "\n"
        with lock:
            counts = dict(self._http_counts)
            durations = {k: {"buckets": list(v["buckets"]), "sum": v["sum"],
                             "count": v["count"]}
                         for k, v in self._http_durations.items()}
        lines.append("# HELP thalamus_coordination_http_requests_total API requests by method/path/status")
        lines.append("# TYPE thalamus_coordination_http_requests_total counter")
        for (method, path, status), count in sorted(counts.items()):
            lines.append(f'thalamus_coordination_http_requests_total{{method="{method}",'
                         f'path="{path}",status="{status}"}} {count}')
        lines.append("# HELP thalamus_coordination_http_request_duration_seconds API request latency")
        lines.append("# TYPE thalamus_coordination_http_request_duration_seconds histogram")
        for (method, path, status), hist in sorted(durations.items()):
            base = f'method="{method}",path="{path}",status="{status}"'
            cumulative = 0
            for index, bound in enumerate(self.DURATION_BUCKETS):
                cumulative += hist["buckets"][index]
                lines.append(f'thalamus_coordination_http_request_duration_seconds_bucket'
                             f'{{{base},le="{bound:g}"}} {cumulative}')
            lines.append(f'thalamus_coordination_http_request_duration_seconds_bucket'
                         f'{{{base},le="+Inf"}} {hist["count"]}')
            lines.append(f'thalamus_coordination_http_request_duration_seconds_sum'
                         f'{{{base}}} {hist["sum"]:.6f}')
            lines.append(f'thalamus_coordination_http_request_duration_seconds_count'
                         f'{{{base}}} {hist["count"]}')
        return "\n".join(lines) + "\n"


def make_server(store, host="127.0.0.1", port=0, token=None):
    server = CoordinationHttpServer((host, int(port)), CoordinationRequestHandler)
    server.store = store
    server.api_token = token
    server.init_metrics()
    return server


def serve_forever(store, host="0.0.0.0", port=None, token=None):
    port = int(os.environ.get("PORT", "8080") if port is None else port)
    token = os.environ.get("THALAMUS_COORDINATION_API_TOKEN") if token is None else token
    interval = max(1.0, float(os.environ.get(
        "THALAMUS_COORDINATION_MAINTENANCE_INTERVAL_SECONDS", "15")))
    reconcile_interval = max(interval, float(os.environ.get(
        "THALAMUS_COORDINATION_RECONCILE_INTERVAL_SECONDS", "300")))
    stop = threading.Event()

    def maintenance_loop():
        last_reconcile = time.monotonic()
        while not stop.wait(interval):
            try:
                result = store.maintenance()
                if result.get("recovered") or result.get("purged", {}).get("purged_responses"):
                    _audit("maintenance", **result)
                if time.monotonic() - last_reconcile >= reconcile_interval:
                    reconciled = store.reconcile_blob_storage()
                    last_reconcile = time.monotonic()
                    if any(reconciled.values()):
                        _audit("blob_reconcile", **reconciled)
            except Exception as exc:
                _audit("maintenance_failed", error=type(exc).__name__)

    server = make_server(store, host=host, port=port, token=token)
    thread = threading.Thread(target=maintenance_loop, daemon=True)
    thread.start()
    _audit("listening", host=host, port=server.server_port)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    from blob_store import BlobStore
    db = os.environ["THALAMUS_DATABASE_URL"]
    backend = os.environ.get("THALAMUS_BLOB_BACKEND", "postgres")
    store = CoordinationStore(
        db, blob_store=BlobStore(backend, os.environ.get("THALAMUS_BLOB_DIR")),
        replay_enabled=os.environ.get("THALAMUS_RESPONSE_REPLAY", "1") == "1")
    store.apply_schema()
    serve_forever(store)
