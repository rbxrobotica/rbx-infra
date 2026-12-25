"""Offline test using the two installed desktop engines and the RBX Thalamus binary.

Only the upstream DeepSeek connection is stubbed. No live credentials are read.
Run this file directly with THALAMUS_TEST_BIN set. No Python dependencies.
"""

import http.client
import http.server
import importlib.util
import json
import os
import queue
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

home = Path.home()


def installed_claude():
    if "CLAUDE_DESKTOP_CODE" in os.environ:
        return Path(os.environ["CLAUDE_DESKTOP_CODE"])
    binaries = (home / ".config/Claude/claude-code").glob("*/*/claude")
    return max(binaries, key=lambda binary: binary.stat().st_mtime)


codex = os.environ.get("CODEX_DESKTOP_BIN", "/usr/lib/chatgpt/resources/codex")


def codex_test(addr, temp, key):
    ch = temp / ".codex"
    ch.mkdir()
    (ch / "config.toml").write_text(f'''model_provider="deepseek"
model="deepseek-flash"
model_reasoning_effort="low"
model_catalog_json="{home}/.codex/model-catalogs/deepseek.json"
web_search="disabled"
[model_providers.deepseek]
name="DeepSeek"
wire_api="responses"
requires_openai_auth=false
supports_websockets=false
base_url="{addr}"
env_key="MINT_TEST_BEARER"
request_max_retries=0
stream_max_retries=0
''')
    env = {
        "HOME": str(temp),
        "CODEX_HOME": str(ch),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "MINT_TEST_BEARER": key,
        "LANG": "C.UTF-8",
    }
    with subprocess.Popen(
        [codex, "app-server", "--strict-config", "--stdio"],
        env=env,
        cwd=temp,
        stdout=subprocess.PIPE,
        stdin=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as proc:

        def send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        q = queue.Queue()

        def reader():
            for line in proc.stdout:
                q.put(json.loads(line))
            q.put(None)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        try:
            send(
                {
                    "method": "initialize",
                    "id": 1,
                    "params": {
                        "clientInfo": {"name": "mint_probe", "version": "0.1"},
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            deadline = time.monotonic() + 40
            received = False
            while time.monotonic() < deadline:
                m = q.get(timeout=max(1, deadline - time.monotonic()))
                if not m:
                    raise ValueError("closed")
                if "error" in m:
                    print("rpc error", m["error"].get("code"), "message withheld")
                    return False
                if m.get("id") == 1 and not m.get("method"):
                    send({"method": "initialized", "params": {}})
                    send(
                        {
                            "id": 2,
                            "method": "thread/start",
                            "params": {
                                "cwd": str(temp),
                                "approvalPolicy": "never",
                                "sandbox": "read-only",
                                "ephemeral": True,
                                "modelProvider": "deepseek",
                                "model": "deepseek-flash",
                                "baseInstructions": "Test client. Return only OK. Do not use any tools.",
                            },
                        }
                    )
                elif m.get("id") == 2 and not m.get("method"):
                    print(
                        "Codex Desktop selected",
                        m["result"]["modelProvider"],
                        m["result"]["model"],
                        flush=True,
                    )
                    assert m["result"]["modelProvider"] == "deepseek"
                    send(
                        {
                            "id": 3,
                            "method": "turn/start",
                            "params": {
                                "threadId": m["result"]["thread"]["id"],
                                "input": [
                                    {"type": "text", "text": "Reply only OK.", "text_elements": []}
                                ],
                            },
                        }
                    )
                elif m.get("method") and "id" in m:
                    send({"id": m["id"], "error": {"code": -32601, "message": "unavailable"}})
                elif m.get("method") == "item/completed":
                    i = m["params"]["item"]
                    if i["type"] == "agentMessage":
                        received = i["text"].strip() == "OK"
                elif m.get("method") == "turn/completed":
                    print("codex status", m["params"]["turn"]["status"], received, flush=True)
                    return received and m["params"]["turn"]["status"] == "completed"
            return False
        finally:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()


def claude_test(addr, temp, key):
    env = {
        "HOME": str(temp),
        "CLAUDE_CONFIG_DIR": str(temp / ".claude"),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "ANTHROPIC_BASE_URL": addr + "/anthropic",
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": key,
        "LANG": "C.UTF-8",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
    }
    p = subprocess.run(
        [
            installed_claude(),
            "--bare",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--tools",
            "",
            "--model",
            "deepseek-flash",
            "--system-prompt",
            "Test client. Return only OK. Do not use tools.",
            "--output-format",
            "json",
            "-p",
            "Reply only OK.",
        ],
        env=env,
        cwd=temp,
        text=True,
        capture_output=True,
        check=False,
        timeout=42,
    )
    try:
        obj = json.loads(p.stdout)
    except ValueError:
        obj = {}
    ok = obj.get("result", "").strip() == "OK" and p.returncode == 0
    print(
        "Claude Desktop Code exit",
        p.returncode,
        "matched",
        ok,
        "models",
        list(obj.get("modelUsage", {}).keys()),
        flush=True,
    )
    return ok


def stream(path, model):
    if path == "/responses":
        out = {
            "type": "message",
            "id": "msg_fixture",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "OK", "annotations": []}],
        }
        resp = {
            "id": "resp_fixture",
            "object": "response",
            "status": "completed",
            "model": model,
            "output": [out],
            "usage": {"input_tokens": 33, "output_tokens": 1, "total_tokens": 34},
        }
        return [
            ("response.created", {"response": dict(resp, output=[], status="in_progress")}),
            (
                "response.output_item.added",
                {"output_index": 0, "item": dict(out, content=[], status="in_progress")},
            ),
            (
                "response.output_text.delta",
                {"item_id": out["id"], "output_index": 0, "content_index": 0, "delta": "OK"},
            ),
            ("response.output_item.done", {"output_index": 0, "item": out}),
            ("response.completed", {"response": resp}),
        ]
    else:
        return [
            (
                "message_start",
                {
                    "message": {
                        "id": "msg_dummy",
                        "model": model,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 33, "output_tokens": 0},
                    }
                },
            ),
            ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "OK"}}),
            ("content_block_stop", {"index": 0}),
            (
                "message_delta",
                {
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            ("message_stop", {}),
        ]


def main():
    root = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("gateway", root / "gateway.py")
    gateway = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gateway)
    key = "local-fixture-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        calls = []
        slow_once = os.environ.get("TEST_SLOW_RESPONSE") == "1"

        def simulate(path, body):
            nonlocal slow_once
            if slow_once:
                slow_once = False
                time.sleep(32)
            calls.append(path)
            model = json.loads(body)["model"]
            ev = stream(path, model)
            if model == "deepseek-v4-pro":
                return 402, "application/json", b"{}"
            return (
                200,
                "text/event-stream",
                "".join(
                    "event: " + event + "\ndata: " + json.dumps(dict(kv, type=event)) + "\n\n"
                    for event, kv in ev
                ).encode(),
            )

        gateway.forward = simulate
        server, back = gateway.listeners("127.0.0.1", key.encode(), 0, 0)
        addr = "http://127.0.0.1:" + str(server.server_port)
        gateway.POLICY = "127.0.0.1"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            gateway.POLICY_PORT = sock.getsockname()[1]
        cfg = json.loads((root / "policy.json").read_bytes())
        cfg["listen"] = f"127.0.0.1:{gateway.POLICY_PORT}"
        policy = tmp / "policy.json"
        policy.write_text(json.dumps(cfg))
        proc = subprocess.Popen(
            [os.environ["THALAMUS_TEST_BIN"], policy],
            cwd=tmp,
            env={
                "PATH": "/usr/bin:/bin",
                "LITELLM_ENDPOINT": "http://127.0.0.1:" + str(back.server_port),
            },
            stdout=subprocess.DEVNULL,
        )

        def check(path, token=key, model="deepseek-flash", port=None):
            c = http.client.HTTPConnection("127.0.0.1", port or server.server_port, timeout=45)
            c.request(
                "POST",
                path,
                json.dumps({"model": model, "stream": True}),
                {"Content-Type": "application/json", "Authorization": "Bearer " + token},
            )
            r = c.getresponse()
            r.read()
            return r.status

        try:
            for s in (server, back):
                threading.Thread(target=s.serve_forever, daemon=True).start()
            for _ in range(100):
                try:
                    with socket.create_connection(
                        (gateway.POLICY, gateway.POLICY_PORT), timeout=0.2
                    ):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("Thalamus did not start")
            assert check("/responses", token="wrong") == 401
            assert check("/responses", model="wrong") == 403
            assert check("/api/chat") == 404
            assert check("/v1/chat/completions", port=back.server_port) != 200
            assert calls == []
            assert check("/responses") == 200, calls
            calls.clear()
            for bad in (b'data: {"type":"error"}\n\n', b"data: {}\n\n"):
                try:
                    gateway.usage(bad, "text/event-stream", "codex")
                except ValueError:
                    pass
                else:
                    raise AssertionError("Broken stream accepted")
            for exe in (codex_test, claude_test):
                assert exe(addr, tmp, key), exe.__name__
            assert calls == ["/responses", "/anthropic/v1/messages"]
            assert check("/responses", model="deepseek-v4-pro") == 402
            # If audit is lost after a successful upstream call, withhold the content.
            def interrupted(path, body):
                reply = simulate(path, body)
                proc.terminate()
                proc.wait()
                return reply

            gateway.forward = interrupted
            assert check("/responses") == 503
            assert len(calls) == 4
            # Subsequent calls fail before dispatch, with no alternate route.
            assert check("/responses") == 503
            assert check("/anthropic/v1/messages") == 503
            assert len(calls) == 4
            assert not gateway.PENDING
            print(
                "PASS: desktop binaries, pinned Thalamus LiteLLM adapter, mock Flash + Pro/402, closed when policy server is unavailable."
            )
        finally:
            for s in (server, back):
                s.shutdown()
                s.server_close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait()


if __name__ == "__main__":
    main()
