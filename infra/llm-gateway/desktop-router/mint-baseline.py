"""Private Mint ingress and Thalamus BackendPort transport, on distinct listeners.

Only the tunneled port accepts desktop credentials. Backend callbacks require
a one-use request binding and network access from the dedicated policy pod.
"""

import contextlib
import hmac
import http.client
import http.server
import json
import secrets
import threading
import time
import uuid
from functools import partial
from pathlib import Path

POLICY = "mint-policy.thalamus.svc.cluster.local"
POLICY_PORT = 8080
POLICY_CONNECT_ATTEMPTS = 3
POLICY_RETRY_DELAYS = (0.25, 0.5)
PORT = 18192
BACK = 4000
KEYS = Path("/run/mint")
MODELS = ("deepseek-flash",)
PATHS = {"/responses": "codex", "/anthropic/v1/messages": "claude"}
SLOTS = threading.BoundedSemaphore(3)
PENDING = {}
LOCK = threading.Lock()
MAX_REPLY = 12 * 1024 * 1024


def encode(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def policy_call(request):
    payload = encode(request)
    headers = {"Content-Type": "application/json"}
    for attempt in range(1, POLICY_CONNECT_ATTEMPTS + 1):
        try:
            with contextlib.closing(http.client.HTTPConnection(POLICY, POLICY_PORT, timeout=35)) as conn:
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
    if (
        doc.get("decision") != "Allow"
        or doc.get("backend_error")
        or post.get("status") != "Valid"
        or not post.get("executable_by_agent")
        or not post.get("schema_valid")
    ):
        raise PermissionError
    return str(uuid.UUID(post["audit_id"])), json.loads(doc["backend_content"])


def forward(path, body):
    provider_key = (KEYS / "deepseek").read_text().strip()
    if not provider_key.startswith("sk-") or not provider_key.isprintable():
        raise ValueError
    headers = {"Authorization": "Bearer " + provider_key, "Content-Type": "application/json"}
    if path == "/anthropic/v1/messages":
        headers["anthropic-version"] = "2023-06-01"
    with contextlib.closing(http.client.HTTPSConnection("api.deepseek.com", timeout=210)) as conn:
        conn.request("POST", path, body, headers)
        r = conn.getresponse()
        content = r.read(MAX_REPLY + 1)
        if len(content) > MAX_REPLY:
            raise ValueError
        return r.status, r.headers.get_content_type(), content


def usage(data, kind, client):
    if kind == "application/json":
        events = [json.loads(data)]
    elif kind == "text/event-stream":
        events = [
            json.loads(line[5:])
            for line in data.splitlines()
            if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]")
        ]
        final = "response.completed" if client == "codex" else "message_stop"
        if not events or events[-1].get("type") != final:
            raise ValueError
    else:
        raise ValueError
    counters = {}
    for event in events:
        if event.get("error") or event.get("type") == "error":
            raise ValueError
        payload = event.get("response") or event.get("message") or event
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


def check_phase(metadata, *, payload=None, result=None):
    """Bind one Thalamus callback to one dispatch or one completed response."""
    handle = secrets.token_hex(24)
    metadata = {**metadata, "request": handle}
    call = {
        "tenant": "rbx",
        "product": "mint-desktop",
        "workflow": "coding",
        "user": metadata["operation"],
        "intent": metadata["operation"] + "." + metadata["phase"],
        "prompt": encode(metadata).decode(),
        "requested_backend": {"id": metadata["model"], "backend_type": "Model"},
    }
    ticket = {"binding": (metadata, payload, result)}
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


def unique_fields(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError
    return obj


def mediate(path, body):
    """Require authorization before billing and a linked audit before delivery.

    The pinned Thalamus adapter has a 30 s callback deadline. Keep provider I/O
    between the two short policy calls, on the same private cluster bridge.
    Never put source code, conversations or tool output in the audit database.
    """
    model = json.loads(body, object_pairs_hook=unique_fields).get("model")
    if model not in MODELS:
        raise PermissionError
    client = PATHS[path]
    meta = {"operation": client, "model": model, "bytes": len(body)}
    start, dispatch = check_phase({**meta, "phase": "dispatch"}, payload=(path, body))
    if not dispatch:
        raise PermissionError
    tokens = None
    try:
        code, kind, data = dispatch()
        if code == 200:
            tokens = usage(data, kind, client)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        code, kind, data = 502, "application/json", b""
    finish, _ = check_phase(
        {**meta, "phase": "release", "dispatch_audit": start},
        result={"provider_status": code, "tokens": tokens},
    )
    print(
        "audit",
        finish,
        "dispatch",
        start,
        "client",
        client,
        "model",
        model,
        "status",
        code,
        flush=True,
    )
    return code, kind, data if code == 200 else b""


def backend(req, audit):
    # Only this callback can issue a dispatch. Consume the handle exactly once.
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

    def reply(self, code, body, kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, code):
        text = {
            402: "DeepSeek: saldo insuficiente. Confira o saldo antes de continuar.",
            429: "DeepSeek: limite de uso. Confira o painel antes de tentar novamente.",
        }
        self.reply(
            code,
            encode(
                {
                    "type": "error",
                    "error": {
                        "type": "api_error",
                        "message": text.get(
                            code, "Chamada interrompida no caminho RBX. Sem rota alternativa."
                        ),
                    },
                }
            ),
        )

    def authorized(self):
        if self.headers.get("Origin"):
            return False
        token = self.headers.get("Authorization", "").removeprefix("Bearer ") or self.headers.get(
            "x-api-key", ""
        )
        return hmac.compare_digest(token.encode(), self.server.client_token)

    def do_GET(self):
        if self.server.backend or not self.authorized():
            return self.fail(401)
        if self.path.split("?")[0] not in ("/models", "/anthropic/v1/models"):
            return self.fail(404)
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
        if not is_backend and not self.authorized():
            return self.fail(401)
        path = self.path.split("?")[0]
        if not (path == "/v1/chat/completions" if is_backend else path in PATHS):
            return self.fail(404)
        if (
            self.headers.get("Transfer-Encoding")
            or self.headers.get_content_type() != "application/json"
        ):
            return self.fail(400)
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
        except PermissionError:
            self.fail(403)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            http.client.HTTPException,
        ):
            self.fail(503)
        finally:
            if not is_backend:
                SLOTS.release()


def listeners(host, token, client_port=PORT, back_port=BACK):
    front = http.server.ThreadingHTTPServer((host, client_port), Request)
    front.backend = False
    front.client_token = token
    back = http.server.ThreadingHTTPServer((host, back_port), Request)
    back.backend = True
    return front, back


if __name__ == "__main__":
    token = (KEYS / "client").read_bytes().strip()
    if len(token) != 64:
        raise SystemExit("Gateway client token unavailable.")
    front, back = listeners("0.0.0.0", token)
    threading.Thread(target=back.serve_forever, daemon=True).start()
    front.serve_forever()
