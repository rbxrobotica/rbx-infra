"""Private Tailscale ingress for Caue's Codex client with ZITADEL OAuth + Thalamus audit."""
import base64
import contextlib
from functools import partial
import hashlib
import http.client
import http.server
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
import uuid

POLICY = "caue-policy.thalamus.svc.cluster.local"
POLICY_PORT = 8080
POLICY_CONNECT_ATTEMPTS = 3
POLICY_RETRY_DELAYS = (0.25, 0.5)
PORT = 8080
BACK = 4000
KEYS = Path("/run/mint")
ISSUER = "https://auth.merovelis.com"
ISSUER_HOST = "auth.merovelis.com"
ALLOWED_SUB = "378352043569447020"
PROJECT_ID = "392196344078403230"
CLIENT_ID = "405712747993499142"
MODELS = ("deepseek-flash",)
EFFORTS = ("low", "high")
SLOTS = threading.BoundedSemaphore(3)
PENDING = {}
LOCK = threading.Lock()
AUTH_CACHE = {}
AUTH_LOCK = threading.Lock()
MAX_REPLY = 12 * 1024 * 1024


def encode(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def unique_fields(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError
    return obj


def b64url_bytes(segment):
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def b64url_json(segment):
    return json.loads(b64url_bytes(segment))


def der_len(n):
    if n < 0x80:
        return bytes([n])
    out = []
    while n:
        out.append(n & 0xFF)
        n >>= 8
    return bytes([0x80 | len(out), *reversed(out)])


def der_tlv(tag, val):
    return bytes([tag]) + der_len(len(val)) + val


def der_int(b):
    b = b.lstrip(b"\x00") or b"\x00"
    if b[0] & 0x80:
        b = b"\x00" + b
    return der_tlv(0x02, b)


def rsa_jwk_to_pem(jwk):
    rsa_pub = der_tlv(0x30, der_int(b64url_bytes(jwk["n"])) + der_int(b64url_bytes(jwk["e"])))
    alg_id = bytes.fromhex("300d06092a864886f70d0101010500")
    spki = der_tlv(0x30, alg_id + der_tlv(0x03, b"\x00" + rsa_pub))
    b64 = base64.encodebytes(spki).decode("ascii")
    return f"-----BEGIN PUBLIC KEY-----\n{b64}-----END PUBLIC KEY-----\n".encode("ascii")


JWKS_CACHE = {"keys": {}, "exp": 0}
JWKS_LOCK = threading.Lock()


def get_jwk_pem(kid, force=False):
    now = time.time()
    with JWKS_LOCK:
        if not force and now < JWKS_CACHE["exp"] and kid in JWKS_CACHE["keys"]:
            return JWKS_CACHE["keys"][kid]
    with contextlib.closing(http.client.HTTPSConnection(ISSUER_HOST, timeout=10)) as conn:
        conn.request("GET", "/oauth/v2/keys")
        resp = conn.getresponse()
        if resp.status != 200:
            raise ConnectionError("jwks_" + str(resp.status))
        jwks = json.loads(resp.read(131072))
    keys = {}
    for k in jwks.get("keys") or []:
        if k.get("kty") == "RSA" and k.get("kid") and k.get("n") and k.get("e"):
            keys[k["kid"]] = rsa_jwk_to_pem(k)
    with JWKS_LOCK:
        JWKS_CACHE["keys"] = keys
        JWKS_CACHE["exp"] = now + 300
        return keys.get(kid)


def verify_rs256(signing_input, sig_bytes, pem):
    with tempfile.TemporaryDirectory() as tmp:
        p_pem = Path(tmp) / "pub.pem"
        p_sig = Path(tmp) / "sig.bin"
        p_pem.write_bytes(pem)
        p_sig.write_bytes(sig_bytes)
        res = subprocess.run(
            ["/usr/bin/openssl", "dgst", "-sha256", "-verify", str(p_pem), "-signature", str(p_sig)],
            input=signing_input,
            capture_output=True,
            timeout=5,
        )
        return res.returncode == 0


def verify_bearer(auth_header):
    if not auth_header or not auth_header.startswith("Bearer "):
        return 401, "no_bearer"
    token = auth_header[7:].strip()
    if not token:
        return 401, "empty"
    parts = token.split(".")
    if len(parts) != 3:
        return 401, "not_jwt:" + str(len(parts))
    try:
        header = b64url_json(parts[0])
        claims = b64url_json(parts[1])
        sig_bytes = b64url_bytes(parts[2])
    except Exception:
        return 401, "bad_b64"
    if header.get("alg") != "RS256" or not header.get("kid"):
        return 401, "bad_alg:" + str(header.get("alg"))
    now = int(time.time())
    if claims.get("iss") != ISSUER:
        return 401, "bad_iss:" + str(claims.get("iss"))
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp <= now:
        return 401, "expired"
    aud = claims.get("aud") or []
    if isinstance(aud, str):
        aud = [aud]
    if PROJECT_ID not in aud and CLIENT_ID not in aud:
        return 403, "bad_aud:" + str(aud)
    if claims.get("sub") != ALLOWED_SUB:
        return 403, "bad_sub:" + str(claims.get("sub"))

    digest = hashlib.sha256(token.encode()).hexdigest()
    with AUTH_LOCK:
        cached = AUTH_CACHE.get(digest)
        if cached and cached[0] > now and cached[0] <= exp:
            return 200, "cached"

    try:
        pem = get_jwk_pem(header["kid"]) or get_jwk_pem(header["kid"], force=True)
    except Exception as exc:
        return 401, "jwks_exc:" + type(exc).__name__
    if not pem:
        return 401, "unknown_kid"
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    try:
        valid_signature = verify_rs256(signing_input, sig_bytes, pem)
    except (OSError, subprocess.SubprocessError) as exc:
        return 503, "signature_verification_unavailable:" + type(exc).__name__
    if not valid_signature:
        return 401, "bad_sig"

    with AUTH_LOCK:
        if len(AUTH_CACHE) > 128:
            AUTH_CACHE.clear()
        AUTH_CACHE[digest] = (min(now + 45, int(exp)), claims.get("sub"))
    return 200, "ok"


def policy_call(request):
    payload = encode(request)
    headers = {"Content-Type": "application/json"}
    for attempt in range(1, POLICY_CONNECT_ATTEMPTS + 1):
        try:
            with contextlib.closing(http.client.HTTPConnection(POLICY, POLICY_PORT, timeout=232)) as conn:
                conn.request("POST", "/v1/call", payload, headers)
                reply = conn.getresponse()
                if reply.status != 200:
                    raise ConnectionError
                doc = json.loads(reply.read(MAX_REPLY * 2))
            break
        except ConnectionRefusedError:
            if attempt >= POLICY_CONNECT_ATTEMPTS:
                raise
            # A refused TCP connect happens before the policy request is sent;
            # retrying this pre-dispatch call cannot duplicate a provider call.
            print("audit_event", json.dumps({"attempt": attempt, "event": "policy_connect_retry"}), flush=True)
            time.sleep(POLICY_RETRY_DELAYS[attempt - 1])
    post = doc.get("post_call") or {}
    if (doc.get("decision") != "Allow" or doc.get("backend_error")
            or post.get("status") != "Valid" or not post.get("executable_by_agent")
            or not post.get("schema_valid")):
        raise PermissionError
    return str(uuid.UUID(post["audit_id"])), json.loads(doc["backend_content"])


def check_phase(meta, payload=None, result=None):
    handle = secrets.token_hex(24)
    body = {**meta, "request": handle}
    call = dict(
        tenant="rbx",
        product="caue-desktop",
        workflow="coding",
        user="caue",
        intent="codex.inference",
        prompt=encode(body).decode(),
        requested_backend={"id": meta["model"], "backend_type": "Model"},
    )
    ticket = {"binding": (body, payload, result)}
    with LOCK:
        PENDING[handle] = ticket
    try:
        audit, outcome = policy_call(call)
        if ticket.get("audit") != audit or ticket.get("summary") != outcome or not outcome:
            raise PermissionError
        return audit, ticket.get("dispatch")
    finally:
        with LOCK:
            PENDING.pop(handle, None)


def forward(path, body):
    provider_key = (KEYS / "deepseek").read_text().strip()
    if not provider_key.startswith("sk-") or not provider_key.isprintable():
        raise ValueError
    headers = {"Authorization": "Bearer " + provider_key, "Content-Type": "application/json"}
    with contextlib.closing(http.client.HTTPSConnection("api.deepseek.com", timeout=210)) as conn:
        conn.request("POST", path, body, headers)
        r = conn.getresponse()
        content = r.read(MAX_REPLY + 1)
        if len(content) > MAX_REPLY:
            raise ValueError
        return r.status, r.headers.get_content_type(), content


def usage(data, kind):
    if kind == "application/json":
        events = [json.loads(data)]
    elif kind == "text/event-stream":
        events = [
            json.loads(line[5:])
            for line in data.splitlines()
            if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]")
        ]
        if not events or events[-1].get("type") != "response.completed":
            raise ValueError
    else:
        raise ValueError
    counters = {}
    for event in events:
        if event.get("error") or event.get("type") == "error":
            raise ValueError
        payload = event.get("response") or event
        if isinstance(payload, dict):
            counters.update(payload.get("usage") or {})
    count = counters.get("total_tokens")
    if count is None:
        count = (
            counters["input_tokens"]
            + counters["output_tokens"]
            + counters.get("cache_read_input_tokens", 0)
            + counters.get("cache_creation_input_tokens", 0)
        )
    if not isinstance(count, int) or count <= 0:
        raise ValueError
    return count


def mediate(path, body):
    req = json.loads(body, object_pairs_hook=unique_fields)
    model = req.get("model")
    if model not in MODELS:
        raise PermissionError
    reasoning = req.get("reasoning")
    if reasoning is not None:
        if not isinstance(reasoning, dict):
            raise PermissionError
        effort = reasoning.get("effort")
        if effort is not None and effort not in EFFORTS:
            raise PermissionError
    meta = {"operation": "codex", "model": model, "bytes": len(body)}
    start, dispatch = check_phase({**meta, "phase": "dispatch"}, payload=(path, body))
    if not dispatch:
        raise PermissionError
    tokens = None
    try:
        code, kind, data = dispatch()
        if code == 200:
            tokens = usage(data, kind)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        code, kind, data = 502, "application/json", b""
    finish, _ = check_phase(
        {**meta, "phase": "release", "dispatch_audit": start},
        result={"provider_status": code, "tokens": tokens},
    )
    print("audit", finish, "dispatch", start, "user caue model", model, "status", code, flush=True)
    return code, kind, data if code == 200 else b""


def backend(req, audit):
    (msg,) = req["messages"]
    metadata = json.loads(msg["content"])
    with LOCK:
        ticket = PENDING.get(metadata["request"])
        if ticket is None or "binding" not in ticket:
            raise PermissionError
        expected, payload, result = ticket["binding"]
        if msg["role"] != "user" or metadata != expected or req["model"] != expected["model"]:
            raise PermissionError
        del ticket["binding"]
    if payload is not None:
        ticket["dispatch"] = partial(forward, *payload)
    summary = {"request": metadata["request"], "phase": metadata["phase"], **(result or {})}
    ticket["summary"] = summary
    ticket["audit"] = audit
    tokens = summary.get("tokens")
    return {
        "model": req["model"],
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": encode(summary).decode()},
            }
        ],
        "usage": {"total_tokens": tokens} if tokens is not None else {},
    }


class Request(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, code, body, kind="application/json", extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, code, reason=""):
        if not getattr(self.server, "backend", False):
            print("http", self.command, self.path.split("?")[0], "status", code, "reason", reason, flush=True)
        text = {
            401: "Autenticação ZITADEL necessária.",
            402: "DeepSeek: saldo insuficiente. Confira o saldo antes de continuar.",
            403: "Acesso negado pela política do Thalamus.",
            429: "DeepSeek: limite de uso. Confira o painel antes de tentar novamente.",
        }
        headers = {"WWW-Authenticate": "Bearer"} if code == 401 else None
        self.reply(
            code,
            encode(
                {
                    "type": "error",
                    "error": {
                        "type": "api_error",
                        "message": text.get(code, "Chamada interrompida no caminho RBX."),
                    },
                }
            ),
            extra_headers=headers,
        )

    def do_GET(self):
        if self.server.backend:
            return self.fail(401)
        if self.path.split("?")[0] != "/models":
            return self.fail(404)
        auth_status, auth_reason = verify_bearer(self.headers.get("Authorization", ""))
        if auth_status != 200:
            return self.fail(auth_status, "get_models:" + auth_reason)
        self.reply(
            200,
            encode(
                {
                    "object": "list",
                    "data": [
                        {"id": name, "object": "model", "type": "model", "display_name": name}
                        for name in MODELS
                    ],
                    "has_more": False,
                }
            ),
        )

    def do_POST(self):
        is_backend = self.server.backend
        if not is_backend:
            auth_status, auth_reason = verify_bearer(self.headers.get("Authorization", ""))
            if auth_status != 200:
                return self.fail(auth_status, "post:" + auth_reason)
        path = self.path.split("?")[0]
        if not (path == "/v1/chat/completions" if is_backend else path == "/responses"):
            return self.fail(404, "path")
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
            return self.fail(400, "headers:" + str(self.headers.get("Transfer-Encoding")) + ":" + str(self.headers.get_content_type()))
        if not is_backend and not SLOTS.acquire(blocking=False):
            return self.fail(503)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= (16384 if is_backend else 16 * 1024 * 1024):
                return self.fail(413)
            body = self.rfile.read(size)
            if len(body) != size:
                return self.fail(400)
            if is_backend:
                audit = str(uuid.UUID(self.headers.get("x-audit-id", "")))
                return self.reply(200, encode(backend(json.loads(body), audit)))
            code, kind, data = mediate(path, body)
            if code != 200:
                return self.fail(code if code in (400, 401, 402, 403, 429) else 502)
            self.reply(code, data, kind)
        except PermissionError as exc:
            self.fail(403, "perm:" + str(exc))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
            self.fail(503, "exc:" + type(exc).__name__)
        finally:
            if not is_backend:
                SLOTS.release()


def listeners():
    front = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Request)
    front.backend = False
    back = http.server.ThreadingHTTPServer(("0.0.0.0", BACK), Request)
    back.backend = True
    return front, back


if __name__ == "__main__":
    front, back = listeners()
    threading.Thread(target=back.serve_forever, daemon=True).start()
    front.serve_forever()
