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
    shared = (ROOT / 'router.py').read_text()
    code = replace(code, 'MODELS = ("deepseek-flash",)', 'MODELS = ("thalamus-auto",)')
    # Inference host is selected from a constant map; caller cannot influence it.
    code = replace(code, '    provider_key = (KEYS / "deepseek").read_text().strip()', '''    actual_model = json.loads(body)["model"]
    host, key_file = {"deepseek-flash": ("api.deepseek.com", "deepseek"), "gpt-6-luna": ("api.openai.com", "openai")}[actual_model]
    if actual_model == "gpt-6-luna":
        if path != "/responses":
            raise PermissionError("Luna requires Responses")
        path = "/v1/responses"
    provider_key = (KEYS / key_file).read_text().strip()''')
    code = replace(code, 'http.client.HTTPSConnection("api.deepseek.com", timeout=210)', 'http.client.HTTPSConnection(host, timeout=210)')
    code = replace(code, 'def mediate(path, body):', 'def mediate_fixed(path, body, routing=None):')
    code = replace(code, 'if model not in MODELS:', 'if model not in MODELS_ALLOWED:')
    if profile == 'mint':
        code = replace(code, '    meta = {"operation": client, "model": model, "bytes": len(body)}', '    meta = {"operation": client, "model": model, "bytes": len(body), **(routing or {})}')
        code = replace(code, 'for name in MODELS\n', 'for name in ((DEEPSEEK,) if self.path.split("?")[0] == "/anthropic/v1/models" else MODELS)\n')
    else:
        code = replace(code, '    meta = {"operation": "codex", "model": model, "bytes": len(body)}', '    meta = {"operation": "codex", "model": model, "bytes": len(body), **(routing or {})}')
        code = replace(code, 'if effort is not None and effort not in EFFORTS:', 'if effort is not None and effort not in (EFFORTS if model == DEEPSEEK else ("low", "medium", "high")):')
    # Preserve provider-reported usage in the release receipt without exposing content.
    code = replace(code, 'result={"provider_status": code, "tokens": tokens},', 'result={"provider_status": code, "tokens": tokens, **billing},')
    code = replace(code, '    tokens = None\n    try:', '    tokens = None\n    billing = {"cost_basis": "unknown", "cost_micros_estimate": None}\n    try:')
    if profile == 'mint':
        code = replace(code, '            tokens = usage(data, kind, client)', '            tokens = usage(data, kind, client)\n            if path == "/responses":\n                billing = billing_observation(data, kind, model)')
    else:
        code = replace(code, '            tokens = usage(data, kind)', '            tokens = usage(data, kind)\n            billing = billing_observation(data, kind, model)')
    code = replace(code, 'code, kind, data = mediate(path, body)', 'code, kind, data = mediate(path, body, self.headers.get("session_id") or self.headers.get("x-codex-session-id"))')
    code = code.replace('DeepSeek: saldo insuficiente. Confira o saldo antes de continuar.', 'Thalamus: saldo insuficiente nas rotas elegíveis.')
    code = code.replace('DeepSeek: limite de uso. Confira o painel antes de tentar novamente.', 'Thalamus: limite de uso nas rotas elegíveis ou afinidade de sessão.')
    code = code.replace('Chamada interrompida no caminho RBX. Sem rota alternativa.', 'Chamada interrompida no caminho governado RBX.')
    # Existing explicit DeepSeek requests remain supported during bootstrap migration.
    wrapper = '''\n\nROUTER = RouteState()\n\ndef mediate(path, body, thread=None):\n    req = json.loads(body, object_pairs_hook=unique_fields)\n    if req.get("model") == DEEPSEEK:\n        return mediate_fixed(path, body)\n    if req.get("model") != AUTO or path != "/responses":\n        raise PermissionError("model not permitted")\n    available = {model for model, key in ((DEEPSEEK, "deepseek"), (LUNA, "openai")) if (KEYS / key).is_file()}\n    def execute(model, payload, details):\n        return mediate_fixed(path, encode(payload), details)\n    return route_request(req, thread, available, ROUTER, execute)\n\n'''
    code = replace(code, 'if __name__ == "__main__":', shared + wrapper + 'if __name__ == "__main__":')
    compile(code, f'{profile}-gateway.py', 'exec')
    return code


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', choices=('mint','caue'))
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(render(args.profile))
