"""Standard-library client for the Thalamus coordination API (Phase 1)."""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request


class CoordinationApiError(Exception):
    def __init__(self, status, reason, message=None, *, retryable=False):
        super().__init__(message or reason)
        self.status = status
        self.reason = reason
        self.message = message or reason
        self.retryable = bool(retryable)


class CoordinationApiClient:
    def __init__(self, base_url, token=None, timeout=30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = float(timeout)

    def _request(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read())
                error = body.get("error", {})
            except Exception:
                error = {}
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            raise CoordinationApiError(
                exc.code, error.get("reason", "http_error"),
                error.get("message"), retryable=error.get("retryable", False))
        except urllib.error.URLError as exc:
            raise CoordinationApiError(0, "connectivity_error", str(exc.reason),
                                       retryable=True)

    def heartbeat_instance(self, instance_id, lease_seconds=None):
        payload = {"instance_id": instance_id}
        if lease_seconds is not None:
            payload["lease_seconds"] = lease_seconds
        return self._request("POST", "/v1/instances/heartbeat", payload)

    def begin(self, tenant, client, key, fingerprint, **fields):
        payload = {"tenant": tenant, "client": client, "key": key,
                   "fingerprint": fingerprint}
        payload.update({k: v for k, v in fields.items() if v is not None})
        result = self._request("POST", "/v1/requests/begin", payload)
        if result.get("response_ciphertext_b64") is not None:
            result = dict(result)
            result["response_ciphertext"] = base64.b64decode(
                result.pop("response_ciphertext_b64"))
        return result

    def reserve_attempt(self, request_id, owner, fencing_token, attempt_id, **fields):
        payload = {"request_id": request_id, "owner": owner,
                   "fencing_token": fencing_token, "attempt_id": attempt_id}
        payload.update(fields)
        return self._request("POST", "/v1/attempts/reserve", payload)

    def mark_dispatch_started(self, request_id, owner, fencing_token, attempt_id):
        return self._request("POST", "/v1/attempts/dispatch", {
            "request_id": request_id, "owner": owner,
            "fencing_token": fencing_token, "attempt_id": attempt_id})

    def settle_attempt(self, request_id, owner, fencing_token, attempt_id, status, **fields):
        payload = {"request_id": request_id, "owner": owner,
                   "fencing_token": fencing_token, "attempt_id": attempt_id,
                   "status": status}
        payload.update(fields)
        return self._request("POST", "/v1/attempts/settle", payload)

    def release_attempt(self, request_id, owner, fencing_token, attempt_id, reason="released"):
        return self._request("POST", "/v1/attempts/release", {
            "request_id": request_id, "owner": owner,
            "fencing_token": fencing_token, "attempt_id": attempt_id,
            "reason": reason})

    def finish_request(self, request_id, owner, fencing_token, status, kind="application/json",
                       *, response_ciphertext=None, **fields):
        payload = {"request_id": request_id, "owner": owner,
                   "fencing_token": fencing_token, "status": status, "kind": kind}
        payload.update({k: v for k, v in fields.items() if v is not None})
        if response_ciphertext is not None:
            payload["response_ciphertext_b64"] = base64.b64encode(
                bytes(response_ciphertext)).decode("ascii")
        return self._request("POST", "/v1/requests/finish", payload)

    def finish_exception(self, request_id, owner, fencing_token, reason):
        return self._request("POST", "/v1/requests/finish_exception", {
            "request_id": request_id, "owner": owner,
            "fencing_token": fencing_token, "reason": reason})

    def record_delivery(self, request_id, delivered, replayed=False):
        return self._request("POST", "/v1/requests/delivery", {
            "request_id": request_id, "delivered": delivered, "replayed": replayed})

    def reconcile(self, request_id, decision, **fields):
        payload = {"request_id": request_id, "decision": decision}
        payload.update(fields)
        return self._request("POST", "/v1/requests/reconcile", payload)

    def renew_request(self, request_id, owner, fencing_token, lease_seconds=None):
        payload = {"request_id": request_id, "owner": owner,
                   "fencing_token": fencing_token}
        if lease_seconds is not None:
            payload["lease_seconds"] = lease_seconds
        return self._request("POST", "/v1/requests/renew", payload)

    def metrics(self):
        try:
            with urllib.request.urlopen(self.base_url + "/metrics", timeout=self.timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise CoordinationApiError(exc.code, "metrics_http_error")
        except urllib.error.URLError as exc:
            raise CoordinationApiError(0, "connectivity_error", str(exc.reason), retryable=True)

    def readyz(self):
        return self._request("GET", "/readyz")

    def recover(self):
        return self._request("POST", "/v1/maintenance/recover", {})

    def purge_expired(self, limit=16):
        return self._request("POST", "/v1/maintenance/purge", {"limit": limit})

    def reconcile_blobs(self):
        return self._request("POST", "/v1/maintenance/reconcile_blobs", {})

    def set_exposure_caps(self, caps):
        return self._request("POST", "/v1/exposure_caps", {"caps": caps})

    def snapshot(self):
        return self._request("GET", "/v1/snapshot")

    def lookup(self, request_id):
        return self._request("GET", "/v1/requests/" + urllib.parse.quote(request_id))

    def acquire_lease(self, kind, scope, owner, ttl_seconds, token=None):
        payload = {"kind": kind, "scope": scope, "owner": owner,
                   "ttl_seconds": ttl_seconds}
        if token is not None:
            payload["token"] = token
        return self._request("POST", "/v1/leases/acquire", payload)

    def release_lease(self, kind, scope, token):
        return self._request("POST", "/v1/leases/release", {
            "kind": kind, "scope": scope, "token": token})

    def owns_lease(self, kind, scope, token):
        return self._request("POST", "/v1/leases/owns", {
            "kind": kind, "scope": scope, "token": token})
