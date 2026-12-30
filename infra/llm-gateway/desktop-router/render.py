#!/usr/bin/env python3
"""Produce a single-file bridge, preserving auth and one-use policy callbacks."""
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def replace(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f'baseline mismatch: {old[:70]}')
    return source.replace(old, new, 1)


def render(profile):
    code = (ROOT / f'{profile}-baseline.py').read_text()
    shared = (ROOT / 'router.py').read_text() + '\n' + (ROOT / 'lifecycle.py').read_text()
    code = replace(code, 'MODELS = ("deepseek-flash",)', 'MODELS = ("thalamus-auto",)')
    # Inference host is selected from a constant map; caller cannot influence it.
    code = replace(code, '    provider_key = (KEYS / "deepseek").read_text().strip()', '''    actual_model = json.loads(body)["model"]
    host, key_file = {"deepseek-flash": ("api.deepseek.com", "deepseek"), "gpt-6-luna": ("api.openai.com", "openai"), "mistral-5-nano": ("api.mistral.ai", "mistral")}[actual_model]
    classifier_call = path == CLASSIFIER_PATH
    if classifier_call and actual_model == MISTRAL:
        path = "/v1/chat/completions"
    elif actual_model == "gpt-6-luna":
        if path not in ("/responses", CLASSIFIER_PATH):
            raise PermissionError("Luna requires Responses")
        path = "/v1/responses"
    provider_key = (KEYS / key_file).read_text().strip()''')
    code = replace(code, 'if not provider_key.startswith("sk-") or not provider_key.isprintable():', 'if not provider_key or not provider_key.isprintable() or (actual_model != MISTRAL and not provider_key.startswith("sk-")):')
    code = replace(code, 'http.client.HTTPSConnection("api.deepseek.com", timeout=210)', 'http.client.HTTPSConnection(host, timeout=10 if classifier_call else 210)')
    code = replace(code, '        content = r.read(MAX_REPLY + 1)\n        if len(content) > MAX_REPLY:\n            raise ValueError\n        return r.status, r.headers.get_content_type(), content', '''        retry_after = r.headers.get("Retry-After")
        try:
            content = r.read(MAX_REPLY + 1)
            if len(content) > MAX_REPLY:
                raise ValueError("provider reply exceeds limit")
        except (OSError, ValueError, http.client.HTTPException):
            return ProviderResponse(UNKNOWN_OUTCOME, "application/json", b"", retry_after, r.status)
        return ProviderResponse(r.status, r.headers.get_content_type(), content, retry_after)''')
    code = replace(code, 'def mediate(path, body):', 'def mediate_fixed(path, body, routing=None):')
    code = replace(code, 'if model not in MODELS:', 'if model not in MODELS_ALLOWED and not (path == CLASSIFIER_PATH and model == MISTRAL):')
    if profile == 'mint':
        code = replace(code, '    client = PATHS[path]', '    client = \"codex\" if path == CLASSIFIER_PATH else PATHS[path]')
        code = replace(code, '    meta = {"operation": client, "model": model, "bytes": len(body)}', '    meta = {"operation": client, "model": model, "bytes": len(body), **(routing or {})}')
        code = replace(code, 'for name in MODELS\n', 'for name in ((DEEPSEEK,) if self.path.split("?")[0] == "/anthropic/v1/models" else MODELS)\n')
    else:
        code = replace(code, '    meta = {"operation": "codex", "model": model, "bytes": len(body)}', '    meta = {"operation": "codex", "model": model, "bytes": len(body), **(routing or {})}')
        code = replace(code, 'if effort is not None and effort not in EFFORTS:', 'if effort is not None and effort not in (EFFORTS if model == DEEPSEEK else ("low", "medium", "high")):')
    # Preserve provider-reported usage in the release receipt without exposing content.
    code = replace(code, 'result={"provider_status": code, "tokens": tokens},', 'result={"provider_status": provider_status, "tokens": tokens, **billing},')
    code = replace(code, '    tokens = None\n    try:', '    tokens = None\n    billing = {"cost_basis": "unknown", "cost_micros_estimate": None, "monitored_cost_micros": None, "monitored_cost_currency": "USD"}\n    provider_status = None\n    retry_after = None\n    try:')
    code = replace(code, '        code, kind, data = dispatch()', '        upstream = dispatch()\n        code, kind, data = upstream\n        provider_status = getattr(upstream, "provider_status", code)\n        retry_after = getattr(upstream, "retry_after", None)')
    code = replace(code, '        code, kind, data = 502, "application/json", b""', '        code, kind, data = UNKNOWN_OUTCOME, "application/json", b""')
    code = replace(code, '    finish, _ = check_phase(', '    billing["attempt_outcome"] = "unknown" if code == UNKNOWN_OUTCOME or code == 408 or code >= 500 else "completed" if code == 200 else "rejected"\n    finish, _ = check_phase(')

    if profile == 'mint':
        code = replace(code, '            tokens = usage(data, kind, client)', '            tokens = usage(data, kind, client)\n            if path in ("/responses", CLASSIFIER_PATH):\n                billing = cost_observation(data, kind, model)')
    else:
        code = replace(code, '            tokens = usage(data, kind)', '            tokens = usage(data, kind)\n            billing = cost_observation(data, kind, model)')
    code = replace(code, '    finish, _ = check_phase(', '    if path == CLASSIFIER_PATH:\n        billing["classifier_result"] = classifier_result(model, code, kind, data) or "failed"\n    finish, _ = check_phase(')
    code = replace(code, 'code, kind, data = mediate(path, body)', 'code, kind, data = mediate(path, body, desktop_thread(self.headers))')
    code = code.replace('DeepSeek: saldo insuficiente. Confira o saldo antes de continuar.', 'Thalamus: saldo insuficiente nas rotas elegíveis.')
    code = code.replace('DeepSeek: limite de uso. Confira o painel antes de tentar novamente.', 'Thalamus: limite de uso nas rotas elegíveis ou afinidade de sessão.')
    code = code.replace('Chamada interrompida no caminho RBX. Sem rota alternativa.', 'Chamada interrompida no caminho governado RBX.')
    code = code.replace('except PermissionError:\n            self.fail(403)', 'except PermissionError as exc:\n            print("route_denied", str(exc) if str(exc) in ("unknown continuation; start a new task in Thalamus", "conflicting route affinity", "unknown virtual model", "model not permitted") else "policy_or_callback", flush=True)\n            self.fail(403)')
    # The originating bridge keeps the prompt and provider dispatch closure in
    # memory. Any sibling on the shared local PVC may consume the one-use
    # authorization callback; only the origin can execute the provider call.
    metadata = 'metadata' if profile == 'mint' else 'body'
    code = replace(code, f'    ticket = {{"binding": ({metadata}, payload, result)}}', f'''    if ROUTER.database:
        ROUTER.callback_register({metadata}, result)
        try:
            audit, outcome = policy_call(call)
            if not ROUTER.callback_verified(handle, audit, outcome):
                raise PermissionError("callback receipt mismatch")
            return audit, partial(forward, *payload) if payload is not None else None
        finally:
            ROUTER.callback_forget(handle)
    ticket = {{"binding": ({metadata}, payload, result)}}''')
    code = replace(code, '    with LOCK:\n        ticket = PENDING.get(metadata["request"])', '''    if ROUTER.database:
        if msg["role"] != "user" or req["model"] != metadata["model"]:
            raise PermissionError("callback binding mismatch")
        summary = ROUTER.callback_consume(metadata, audit)
        tokens = summary.get("tokens")
        return {"model": req["model"], "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": encode(summary).decode()}}],
                "usage": {"total_tokens": tokens} if tokens is not None else {}}
    with LOCK:
        ticket = PENDING.get(metadata["request"])''')
    # A disconnected desktop must not trigger a second HTTP write or traceback.
    code = replace(code, '            self.reply(code, data, kind)\n        except PermissionError', '            self.reply(code, data, kind)\n        except (BrokenPipeError, ConnectionResetError):\n            print("desktop_disconnected", flush=True)\n        except PermissionError')
    code = replace(code, 'SLOTS = threading.BoundedSemaphore(3)\n', '')
    code = replace(code, 'if not is_backend and not SLOTS.acquire(blocking=False):\n            return self.fail(503)', 'if not is_backend:\n            admission = DRAIN.admit()\n            if admission != 200:\n                return self.fail(admission)')
    code = replace(code, 'SLOTS.release()', 'DRAIN.release()')
    code = replace(code, '    def do_GET(self):\n', '    def do_GET(self):\n        if not self.server.backend and self.path.split("?")[0] == "/readyz":\n            return self.reply(200 if DRAIN.ready() else 503, b"{}")\n')
    code = replace(code, '    threading.Thread(target=back.serve_forever, daemon=True).start()\n    front.serve_forever()', '    run_servers(front, back, DRAIN)')
    # Preserve transport metadata for circuit accounting after the release receipt.
    code = replace(code, '    return code, kind, data if code == 200 else b""', '    return ProviderResponse(code, kind, data if code == 200 else b"", retry_after)')
    code = replace(code, 'code if code in (400, 401, 402, 403, 429) else 502', '503 if code == CIRCUIT_OPEN else code if code in (400, 401, 402, 403, 429) else 502')
    # Existing explicit DeepSeek requests remain supported during bootstrap migration.
    wrapper = '''\n\nDRAIN = GracefulDrain(3)\nROUTER = RouteState(os.environ.get("THALAMUS_AFFINITY_DB"))\n\ndef governed_attempt(path, body, details=None):\n    model = json.loads(body)["model"]\n    details = details or {"route_id": secrets.token_hex(16), "attempt_id": secrets.token_hex(16), "requested_model": model, "route_class": "explicit", "attempt": 1}\n    generation = ROUTER.circuits.acquire(model)\n    if generation is None:\n        print("circuit_skip", model, "route_id", details.get("route_id"), "attempt_id", details.get("attempt_id"), flush=True)\n        return CIRCUIT_OPEN, "application/json", b""\n    try:\n        result = mediate_fixed(path, body, details)\n    except PermissionError:\n        ROUTER.circuits.finish(model, generation, 403)\n        raise\n    except Exception:\n        ROUTER.circuits.finish(model, generation, UNKNOWN_OUTCOME)\n        raise\n    ROUTER.circuits.finish(model, generation, result[0], getattr(result, "retry_after", None))\n    return result\n\ndef mediate(path, body, thread=None):\n    req = json.loads(body, object_pairs_hook=unique_fields)\n    if req.get("model") == DEEPSEEK:\n        return governed_attempt(path, body)\n    if req.get("model") != AUTO or path != "/responses":\n        raise PermissionError("model not permitted")\n    available = {model for model, key in ((DEEPSEEK, "deepseek"), (LUNA, "openai")) if (KEYS / key).is_file()}\n    def execute(model, payload, details):\n        return governed_attempt(path, encode(payload), details)\n    classifier_available = available | ({MISTRAL} if (KEYS / "mistral").is_file() else set())\n    def classifier(text, route_id):\n        return semantic_classify(text, classifier_available, lambda model, payload, details: governed_attempt(CLASSIFIER_PATH, encode(payload), details), route_id)\n    try:\n        return route_request(req, thread, available, ROUTER, execute, classifier)\n    except PermissionError:\n        items = req.get("input")\n        kinds = sorted({(item.get("type") if item.get("type") in ("message", "reasoning", "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output", "item_reference", "compaction") else "other", item.get("role") if item.get("role") in ("user", "assistant", "developer", "system") else "other") for item in items if isinstance(item, dict)}) if isinstance(items, list) else []\n        print("route_rejected", "thread_present", bool(thread), "previous_present", bool(req.get("previous_response_id")), "conversation_present", bool(req.get("conversation")), "item_kinds", kinds, flush=True)\n        raise\n\n'''
    code = replace(code, 'if __name__ == "__main__":', shared + wrapper + 'if __name__ == "__main__":')
    compile(code, f'{profile}-gateway.py', 'exec')
    return code


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', choices=('mint','caue'))
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(render(args.profile))
