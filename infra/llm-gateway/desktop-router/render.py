#!/usr/bin/env python3
"""Produce a single-file bridge, preserving auth and one-use policy callbacks."""
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def replace(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f'baseline mismatch: {old[:70]}')
    return source.replace(old, new, 1)


def inject_error_helpers(code, profile):
    helpers = '''    def emit_error(self, code, reason, *, source="local", phase="request",
                   retryable=False, dispatch_occurred=False, retry_after=None,
                   provider_status=None, next_eligible_at=None, category=None,
                   message=None):
        body = error_body(
            code, reason, source=source, phase=phase, retryable=retryable,
            dispatch_occurred=dispatch_occurred, retry_after=retry_after,
            provider_status=provider_status, next_eligible_at=next_eligible_at,
            category=category,
            correlation_id=getattr(self, "correlation_id", None), message=message,
        )
        headers = {}
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        if code == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if not getattr(self.server, "backend", False):
            log_event(
                "inference_response", correlation_id=getattr(self, "correlation_id", None),
                tenant=getattr(self, "tenant", None), user=getattr(self, "user", None),
                path=self.path.split("?")[0], status=code, reason=reason,
                source=source, phase=phase, category=category,
                retryable=retryable,
                dispatch_occurred=dispatch_occurred, provider_status=provider_status,
                retry_after=retry_after, next_eligible_at=next_eligible_at,
            )
        try:
            self.reply(code, body, "application/json", extra_headers=headers)
        except (BrokenPipeError, ConnectionResetError):
            if not getattr(self.server, "backend", False):
                log_event(
                    "delivery_interrupted",
                    correlation_id=getattr(self, "correlation_id", None),
                    path=self.path.split("?")[0], status=code, reason=reason,
                    dispatch_occurred=dispatch_occurred,
                )

    def fail_result(self, result):
        raw = result[0]
        reason = getattr(result, "reason", None) or "provider_error"
        source = getattr(result, "source", None) or "local"
        phase = getattr(result, "phase", None) or "gateway"
        category = getattr(result, "category", None)
        retryable = bool(getattr(result, "retryable", False))
        dispatch = bool(getattr(result, "dispatch_occurred", False))
        provider_status = getattr(result, "provider_status", None)
        retry_after = getattr(result, "retry_after", None)
        next_eligible_at = getattr(result, "next_eligible_at", None)
        if raw == CIRCUIT_OPEN:
            code = 503
        elif raw == UNKNOWN_OUTCOME:
            code = 502
        elif raw in (400, 401, 402, 403, 409, 429, 499):
            code = raw
        else:
            code = 503 if source == "local" else 502
        self.emit_error(
            code, reason, source=source, phase=phase, category=category,
            retryable=retryable, dispatch_occurred=dispatch,
            retry_after=retry_after, provider_status=provider_status,
            next_eligible_at=next_eligible_at,
        )
        return code

    def fail_exception(self, exc):
        if isinstance(exc, GatewayDenied) or isinstance(getattr(exc, "reason_code", None), str):
            reason, status = exc.reason_code, getattr(exc, "status", 403)
            source = getattr(exc, "source", "local")
            phase = getattr(exc, "phase", "policy")
            retryable = bool(getattr(exc, "retryable", False))
            category = getattr(exc, "category", None)
        elif isinstance(exc, PermissionError):
            reason, status = denied_code(exc), denied_status(exc)
            source = "local"
            phase = ("isolation" if reason == "cross_tenant_access_denied"
                     else "validation" if reason == "invalid_request" else "policy")
            retryable = False
            category = None
        elif isinstance(exc, ValueError):
            reason, status, source, phase, retryable = (
                "invalid_request", 400, "local", "validation", False)
            category = "validation"
        else:
            reason, status, source, phase, retryable = (
                "gateway_unavailable", 503, "local", "gateway", True)
            category = "gateway"
        self.emit_error(
            status, reason, source=source, phase=phase, category=category,
            retryable=retryable, dispatch_occurred=False,
        )
        return status

    def fail(self, code, reason=""):
        reason_map = {
            400: "invalid_request",
            401: "auth_required",
            402: "provider_quota_exhausted",
            403: "policy_denied" if str(reason).startswith(("perm:", "policy")) else "access_denied",
            404: "not_found",
            413: "request_too_large",
            429: "local_overload",
            503: "gateway_unavailable",
        }
        machine = reason if reason in ERROR_MESSAGES else reason_map.get(code, "request_rejected")
        retryable = code == 429 or code == 503
        self.emit_error(
            code, machine, source="local", phase="request",
            retryable=retryable, dispatch_occurred=False,
        )
        return code

    def client_departed(self):
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            if not ready:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

'''
    return replace(code, '    def do_GET(self):\n', helpers + '    def do_GET(self):\n')

def render(profile):
    code = (ROOT / f'{profile}-baseline.py').read_text()
    shared = ((ROOT / 'router.py').read_text() + '\n'
              + (ROOT / 'request_ledger.py').read_text() + '\n'
              + (ROOT / 'coordination.py').read_text() + '\n'
              + (ROOT / 'lifecycle.py').read_text())
    if profile == 'mint':
        code = replace(
            code,
            '''    if (
        doc.get("decision") != "Allow"
        or doc.get("backend_error")
        or post.get("status") != "Valid"
        or not post.get("executable_by_agent")
        or not post.get("schema_valid")
    ):
        raise PermissionError
''',
            '''    if (
        doc.get("decision") != "Allow"
        or doc.get("backend_error")
        or post.get("status") != "Valid"
        or not post.get("executable_by_agent")
        or not post.get("schema_valid")
    ):
        raise policy_denied(doc)
''',
        )
    else:
        code = replace(
            code,
            '''    if (doc.get("decision") != "Allow" or doc.get("backend_error")
            or post.get("status") != "Valid" or not post.get("executable_by_agent")
            or not post.get("schema_valid")):
        raise PermissionError
''',
            '''    if (doc.get("decision") != "Allow" or doc.get("backend_error")
            or post.get("status") != "Valid" or not post.get("executable_by_agent")
            or not post.get("schema_valid")):
        raise policy_denied(doc)
''',
        )
    # Replace baseline failure helpers before text localisation below.
    if profile == 'mint':
        code = replace(
            code,
            '''    def fail(self, code):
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
''',
            '''    def fail(self, code, reason=""):
        return _BASELINE_FAIL(self, code, reason)
''',
        )
        code = replace(
            code,
            '''    def reply(self, code, body, kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
''',
            '''    def reply(self, code, body, kind="application/json", extra_headers=None):
        self.send_response(code)
        if getattr(self, "correlation_id", None):
            self.send_header("X-Correlation-Id", self.correlation_id)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
''',
        )
    else:
        code = replace(
            code,
            '''    def fail(self, code, reason=""):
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
''',
            '''    def fail(self, code, reason=""):
        return _BASELINE_FAIL(self, code, reason)
''',
        )
        code = replace(
            code,
            '''        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
''',
            '''        self.send_response(code)
        if getattr(self, "correlation_id", None):
            self.send_header("X-Correlation-Id", self.correlation_id)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
''',
        )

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
    pre_dispatch_cancel = '''    if routing and routing.get("cancel_check") is not None and routing["cancel_check"]():
        raise GatewayDenied("client_cancelled",
                            "Client disconnected before provider dispatch",
                            status=499, source="local", phase="pre_dispatch",
                            retryable=False, category="cancelled")
'''
    if profile == 'mint':
        code = replace(code, '    client = PATHS[path]', '    client = "codex" if path == CLASSIFIER_PATH else PATHS[path]')
        code = replace(code, '    meta = {"operation": client, "model": model, "bytes": len(body)}', '    meta = {"operation": client, "model": model, "bytes": len(body), **{k: v for k, v in (routing or {}).items() if k not in ("lease_guard", "cancel_check")}}\n' + pre_dispatch_cancel.rstrip('\n'))
        code = replace(code, 'for name in MODELS\n', 'for name in ((DEEPSEEK,) if self.path.split("?")[0] == "/anthropic/v1/models" else MODELS)\n')
    else:
        code = replace(code, '    meta = {"operation": "codex", "model": model, "bytes": len(body)}', '    meta = {"operation": "codex", "model": model, "bytes": len(body), **{k: v for k, v in (routing or {}).items() if k not in ("lease_guard", "cancel_check")}}\n' + pre_dispatch_cancel.rstrip('\n'))
        code = replace(code, 'if effort is not None and effort not in EFFORTS:', 'if effort is not None and effort not in (EFFORTS if model == DEEPSEEK else ("low", "medium", "high")):')
    # Preserve provider-reported usage in the release receipt without exposing content.
    code = replace(code, 'result={"provider_status": code, "tokens": tokens},', 'result={"provider_status": provider_status, "tokens": tokens, **billing},')
    code = replace(code, '    tokens = None\n    try:', '''    if routing and routing.get("cancel_check") is not None and routing["cancel_check"]():
        raise GatewayDenied("client_cancelled",
                            "Client disconnected before provider dispatch",
                            status=499, source="local", phase="pre_dispatch",
                            retryable=False, category="cancelled")
    if routing and routing.get("lease_guard") is not None and not routing["lease_guard"].still_owned():
        raise GatewayDenied("coordination_lease_lost",
                            "Conversation coordination lease was lost before dispatch",
                            status=409, source="coordination", phase="pre_dispatch",
                            retryable=True, category="coordination")
    if routing and routing.get("ledger_request_id"):
        IDEMPOTENCY.mark_dispatch_started(routing["ledger_request_id"],
                                          routing["attempt_id"],
                                          routing["ledger_owner"])
    if routing is not None:
        routing["dispatch_started"] = True
    tokens = None
    billing = {"cost_basis": "unknown", "cost_micros_estimate": None, "monitored_cost_micros": None, "monitored_cost_currency": "USD"}
    provider_status = None
    retry_after = None
    try:''')
    code = replace(code, '        code, kind, data = dispatch()', '        upstream = dispatch()\n        code, kind, data = upstream\n        provider_status = getattr(upstream, "provider_status", code)\n        retry_after = getattr(upstream, "retry_after", None)')
    code = replace(code, '        code, kind, data = 502, "application/json", b""', '        code, kind, data = UNKNOWN_OUTCOME, "application/json", b""')
    code = replace(code, '    finish, _ = check_phase(', '    billing["attempt_outcome"] = "unknown" if code == UNKNOWN_OUTCOME or code == 408 or code >= 500 else "completed" if code == 200 else "rejected"\n    finish, _ = check_phase(')

    if profile == 'mint':
        code = replace(code, '            tokens = usage(data, kind, client)', '            tokens = usage(data, kind, client)\n            if path in ("/responses", CLASSIFIER_PATH):\n                billing = cost_observation(data, kind, model)')
    else:
        code = replace(code, '            tokens = usage(data, kind)', '            tokens = usage(data, kind)\n            billing = cost_observation(data, kind, model)')
    code = replace(code, '    finish, _ = check_phase(', '    if path == CLASSIFIER_PATH:\n        billing["classifier_result"] = classifier_result(model, code, kind, data) or "failed"\n    finish, _ = check_phase(')
    code = code.replace('DeepSeek: saldo insuficiente. Confira o saldo antes de continuar.', 'Thalamus: saldo insuficiente nas rotas elegíveis.')
    code = code.replace('DeepSeek: limite de uso. Confira o painel antes de tentar novamente.', 'Thalamus: limite de uso nas rotas elegíveis ou afinidade de sessão.')
    code = code.replace('Chamada interrompida no caminho RBX. Sem rota alternativa.', 'Chamada interrompida no caminho governado RBX.')
    code = inject_error_helpers(code, profile)
    # The originating bridge keeps the prompt and provider dispatch closure in
    # memory. Any sibling on the shared local PVC may consume the one-use
    # authorization callback; only the origin can execute the provider call.
    metadata = 'metadata' if profile == 'mint' else 'body'
    code = replace(code, f'    ticket = {{"binding": ({metadata}, payload, result)}}', f'''    if ROUTER.database:
        ROUTER.callback_register({metadata}, result)
        try:
            audit, outcome = policy_call(call)
            if not ROUTER.callback_verified(handle, audit, outcome):
                raise GatewayDenied("policy_denied", "callback receipt mismatch", phase="callback")
            return audit, partial(forward, *payload) if payload is not None else None
        finally:
            ROUTER.callback_forget(handle)
    ticket = {{"binding": ({metadata}, payload, result)}}''')
    code = replace(code, '    with LOCK:\n        ticket = PENDING.get(metadata["request"])', '''    if ROUTER.database:
        if msg["role"] != "user" or req["model"] != metadata["model"]:
            raise GatewayDenied("policy_denied", "callback binding mismatch", phase="callback")
        summary = ROUTER.callback_consume(metadata, audit)
        tokens = summary.get("tokens")
        return {"model": req["model"], "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": encode(summary).decode()}}],
                "usage": {"total_tokens": tokens} if tokens is not None else {}}
    with LOCK:
        ticket = PENDING.get(metadata["request"])''')
    code = replace(code, 'SLOTS = threading.BoundedSemaphore(3)\n', '')
    code = replace(
        code,
        '        if not is_backend and not SLOTS.acquire(blocking=False):\n            return self.fail(503)',
        '        if not is_backend and not DRAIN.ready():\n            return self.fail(503, "local_service_draining")',
    )
    code = replace(code, 'SLOTS.release()', 'pass')
    # Correlate each incoming delivery before authentication/admission and carry
    # the verified identity into mediation and all error responses.
    code = replace(
        code,
        '    def do_POST(self):\n        is_backend = self.server.backend\n',
        '''    def do_POST(self):
        is_backend = self.server.backend
        self.correlation_id = request_correlation(self.headers)
        if not is_backend:
            log_event("desktop_ingress", correlation_id=self.correlation_id,
                      path=self.path.split("?")[0], client=CLIENT)
''',
    )
    inference_result = '''            tenant, user = request_identity(self)
            self.tenant, self.user = tenant, user
            idempotency = identify_request(self.headers, path, body)
            result = mediate(path, body, desktop_thread(self.headers),
                             correlation_id=self.correlation_id, tenant=tenant,
                             user=user, cancel_check=self.client_departed,
                             idempotency=idempotency)
            code, kind, data = result
            if code != 200:
                self.fail_result(result)
                return
            replay = bool(getattr(result, "idempotency_replayed", False))
            extra_headers = {}
            if getattr(result, "idempotency_request_id", None):
                extra_headers["X-Idempotency-Request-Id"] = result.idempotency_request_id
                extra_headers["X-Idempotency-Replayed"] = "true" if replay else "false"
            try:
                self.reply(code, data, kind, extra_headers=extra_headers)
            except (BrokenPipeError, ConnectionResetError):
                METRICS.record_delivery(False, replay)
                if getattr(result, "idempotency_request_id", None):
                    try:
                        IDEMPOTENCY.record_delivery(result.idempotency_request_id, False,
                                                    replayed=replay)
                    except Exception:
                        pass
                raise
            METRICS.record_delivery(True, replay)
            if getattr(result, "idempotency_request_id", None):
                try:
                    IDEMPOTENCY.record_delivery(result.idempotency_request_id, True,
                                                replayed=replay)
                except Exception:
                    pass
            if not is_backend:
                log_event("inference_response", correlation_id=self.correlation_id,
                          tenant=tenant, user=user, path=path, status=code,
                          reason="idempotency_replay" if replay else "ok",
                          source="idempotency" if replay else "provider",
                          phase="replay" if replay else "completed",
                          retryable=False,
                          dispatch_occurred=False if replay else bool(getattr(result, "dispatch_occurred", True)),
                          queue_wait_ms=getattr(result, "queue_wait_ms", None))
'''
    mint_tail = '''            code, kind, data = mediate(path, body)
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
                pass
'''
    caue_tail = '''            code, kind, data = mediate(path, body)
            if code != 200:
                return self.fail(code if code in (400, 401, 402, 403, 429) else 502)
            self.reply(code, data, kind)
        except PermissionError as exc:
            self.fail(403, "perm:" + str(exc))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
            self.fail(503, "exc:" + type(exc).__name__)
        finally:
            if not is_backend:
                pass
'''
    exception_tail = '''        except (BrokenPipeError, ConnectionResetError):
            log_event("delivery_interrupted",
                      correlation_id=getattr(self, "correlation_id", None),
                      path=self.path.split("?")[0], dispatch_occurred=True)
        except Exception as exc:
            self.fail_exception(exc)
        finally:
            if not is_backend:
                pass
'''
    code = replace(code, mint_tail if profile == 'mint' else caue_tail,
                   inference_result + exception_tail)
    code = replace(
        code,
        '    def do_GET(self):\n',
        '''    def do_GET(self):
        self.correlation_id = request_correlation(self.headers)
        if self.path.split("?")[0] == "/metrics" and bool(self.server.backend) == METRICS_BACKEND:
            return self.reply(200, prometheus_metrics_text().encode(),
                              "text/plain; version=0.0.4; charset=utf-8")
        if not self.server.backend and self.path.split("?")[0] == "/readyz":
            allowed, denied = readyz_authorized(self)
            if not allowed:
                return self.fail(*denied)
            ready, payload = readiness_state()
            return self.reply(200 if ready else 503, encode(payload))
''',
    )
    code = replace(
        code,
        '    threading.Thread(target=back.serve_forever, daemon=True).start()\n    front.serve_forever()',
        '    run_servers(front, back, DRAIN, float(os.environ.get(\"THALAMUS_DRAIN_SECONDS\", \"600\")), summary=lambda: IDEMPOTENCY.snapshot(), maintenance=periodic_maintenance, maintenance_interval=MAINTENANCE_INTERVAL_SECONDS, storage_probe=lambda: IDEMPOTENCY.probe_storage(), storage_probe_interval=STORAGE_PROBE_INTERVAL_SECONDS)',
    )
    # Preserve transport metadata for circuit accounting after the release receipt.
    code = replace(code, '    return code, kind, data if code == 200 else b""', '    return ProviderResponse(code, kind, data if code == 200 else b"", retry_after, provider_status if provider_status is not None else code, billing=billing)')
    # Existing explicit DeepSeek requests remain supported during bootstrap migration.
    user = 'mint-desktop' if profile == 'mint' else 'caue'
    if profile == 'mint':
        identity_snippet = '''def request_identity(request):
    return TENANT, USER
'''
    else:
        identity_snippet = '''def request_identity(request):
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    try:
        claims = b64url_json(token.split(".")[1])
    except Exception:
        claims = {}
    subject = claims.get("sub") if isinstance(claims, dict) else None
    if not isinstance(subject, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", subject):
        subject = ALLOWED_SUB
    tenant = claims.get("urn:zitadel:iam:org:id") if isinstance(claims, dict) else None
    if not isinstance(tenant, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", tenant):
        tenant = TENANT
    return tenant, "caue:" + subject
'''
    if profile == 'mint':
        readiness_auth = '''def readyz_authorized(handler):
    peer = handler.client_address[0] if handler.client_address else ""
    if peer in ("127.0.0.1", "::1"):
        return True, None
    if handler.authorized():
        return True, None
    return False, (401, "readyz_auth")
'''
    else:
        readiness_auth = '''def readyz_authorized(handler):
    peer = handler.client_address[0] if handler.client_address else ""
    if peer in ("127.0.0.1", "::1"):
        return True, None
    status, reason = verify_bearer(handler.headers.get("Authorization", ""))
    if status == 200:
        return True, None
    return False, (status, "readyz:" + reason)
'''
    wrapper = f'''\n\nINSTANCE_ID = os.environ.get("THALAMUS_INSTANCE_ID") or (socket.gethostname() + "-" + str(os.getpid()) + "-" + secrets.token_hex(4))
STARTED_AT = time.time()
METRICS_BACKEND = {str(profile == 'caue')}
TENANT = "rbx"
CLIENT = "{profile}"
USER = "{user}"
COORDINATION = SharedCoordination(os.environ.get("THALAMUS_AFFINITY_DB"))
DRAIN = GracefulDrain(
    int(os.environ.get("THALAMUS_MAX_ACTIVE", "3")),
    max_queue=int(os.environ.get("THALAMUS_MAX_QUEUE", "32")),
    admission_deadline=float(os.environ.get("THALAMUS_ADMISSION_DEADLINE_SECONDS", "30")),
    max_per_tenant=int(os.environ.get("THALAMUS_MAX_QUEUED_PER_TENANT", "8")),
    max_per_user=int(os.environ.get("THALAMUS_MAX_QUEUED_PER_USER", "4")),
    shared=COORDINATION,
)
ROUTER = RouteState(os.environ.get("THALAMUS_AFFINITY_DB"), coordination=COORDINATION)
METRICS = RuntimeMetrics()

def _ledger_cap(name):
    raw = os.environ.get(name)
    if not raw:
        return None
    value = int(raw)
    if value < 0:
        raise ValueError(name + " must be non-negative")
    return value

_LEDGER_LIMITS = {{}}
_ledger_cap_micros = _ledger_cap("THALAMUS_EXPOSURE_CAP_MICROS")
if _ledger_cap_micros is not None:
    _LEDGER_LIMITS["*"] = {{
        "limit_micros": _ledger_cap_micros,
        "period": os.environ.get("THALAMUS_EXPOSURE_CAP_PERIOD", "month"),
    }}
_PREVIOUS_RESPONSE_KEYS = [
    key for key in os.environ.get("THALAMUS_RESPONSE_PREVIOUS_KEYS", "")
    .replace(",", " ").split() if key]
IDEMPOTENCY = RequestLedger(
    ROUTER.database,
    response_key=os.environ.get("THALAMUS_RESPONSE_KEY"),
    response_previous_keys=_PREVIOUS_RESPONSE_KEYS or None,
    replay_enabled=os.environ.get("THALAMUS_RESPONSE_REPLAY", "0") == "1",
    response_retention_seconds=float(
        os.environ.get("THALAMUS_RESPONSE_RETENTION_SECONDS", "900")),
    response_store_limit_bytes=int(
        os.environ.get("THALAMUS_RESPONSE_STORE_LIMIT_BYTES", "134217728")),
    lease_seconds=float(os.environ.get("THALAMUS_REQUEST_LEASE_SECONDS", "600")),
    limits=_LEDGER_LIMITS or None,
)
IDEMPOTENCY_WAIT_SECONDS = max(0.0, float(os.environ.get(
    "THALAMUS_IDEMPOTENCY_WAIT_SECONDS", "30")))
MAINTENANCE_INTERVAL_SECONDS = max(1.0, float(os.environ.get(
    "THALAMUS_MAINTENANCE_INTERVAL_SECONDS", "30")))
STORAGE_PROBE_INTERVAL_SECONDS = max(0.5, float(os.environ.get(
    "THALAMUS_STORAGE_PROBE_INTERVAL_SECONDS", "10")))


def periodic_maintenance():
    result = IDEMPOTENCY.maintenance(
        purge_limit=int(os.environ.get("THALAMUS_MAINTENANCE_PURGE_LIMIT", "16")))
    try:
        COORDINATION.expire_stale()
    except Exception:
        pass
    return result
try:
    RECOVERY = IDEMPOTENCY.recover_expired()
except Exception as _recovery_exc:
    RECOVERY = []
    log_event("request_recovery_failed", instance_id=INSTANCE_ID, profile=CLIENT,
              error=type(_recovery_exc).__name__)
RECOVERY_STATES = {{}}
for _request_id, _state in RECOVERY:
    RECOVERY_STATES[_state] = RECOVERY_STATES.get(_state, 0) + 1
if RECOVERY:
    log_event("request_recovery", instance_id=INSTANCE_ID, profile=CLIENT,
              recovered=len(RECOVERY), states=RECOVERY_STATES)

def readiness_state():
    payload = {{
        "ready": False,
        "draining": not DRAIN.ready(),
        "profile": CLIENT,
        "instance_id": INSTANCE_ID,
        "started_at": STARTED_AT,
        "storage": "ephemeral" if not ROUTER.database else "checking",
    }}
    if not DRAIN.ready():
        payload["reason"] = "draining"
        return False, payload
    try:
        probe = IDEMPOTENCY.probe_storage()
    except Exception as exc:
        payload["storage"] = "unavailable"
        payload["reason"] = "storage_unavailable"
        payload["storage_error"] = type(exc).__name__
        return False, payload
    payload["storage_health"] = IDEMPOTENCY.storage_health()
    if not probe.get("probe_ok"):
        payload["storage"] = "degraded" if payload["storage_health"].get("degraded") else "unavailable"
        payload["reason"] = "storage_unavailable"
        payload["storage_error"] = probe.get("error") or "probe_failed"
        return False, payload
    try:
        summary = IDEMPOTENCY.snapshot()
        coordination = COORDINATION.stats()
    except Exception as exc:
        payload["reason"] = "coordination_unavailable"
        payload["storage_error"] = type(exc).__name__
        return False, payload
    payload["storage"] = "ok" if ROUTER.database else "ephemeral"
    payload["coordination"] = coordination
    payload["requests"] = summary.get("requests", {{}})
    payload["delivery_states"] = summary.get("delivery_states", {{}})
    payload["expired_responses"] = summary.get("expired_responses", {{}})
    payload["exposure_micros"] = summary.get("exposure_micros", 0)
    payload["unresolved_requests"] = sum(
        int(summary.get("requests", {{}}).get(name, 0))
        for name in ("active", "outcome_unknown", "reconciled_unavailable"))
    payload["recovered_requests"] = RECOVERY_STATES
    payload["response_replay"] = {{
        "enabled": bool(getattr(IDEMPOTENCY, "replay_enabled", False)),
        "key_present": getattr(IDEMPOTENCY, "vault", None) is not None,
        "retention_seconds": getattr(IDEMPOTENCY, "retention_seconds", None),
        "store_limit_bytes": getattr(IDEMPOTENCY, "response_store_limit_bytes", None),
        "compression": getattr(IDEMPOTENCY, "response_compression", "none"),
    }}
    payload["ready"] = True
    return True, payload


def prometheus_metrics_text():
    lines = []
    def _label(value):
        return json.dumps(str(value))[1:-1]
    def _sample(name, help_text, kind, samples):
        lines.append("# HELP " + name + " " + help_text)
        lines.append("# TYPE " + name + " " + kind)
        for labels, value in samples:
            suffix = ("{{" + labels + "}}") if labels else ""
            lines.append(name + suffix + " " + str(value))
    summary = {{}}
    storage = {{}}
    coordination = {{}}
    drain = {{}}
    circuits = []
    storage_up = 0
    try:
        summary = IDEMPOTENCY.snapshot()
        storage = IDEMPOTENCY.storage_stats()
        coordination = COORDINATION.stats()
        storage_up = 1 if storage.get("available", bool(ROUTER.database)) else 0
    except Exception:
        storage_up = 0
    try:
        drain = DRAIN.snapshot()
    except Exception:
        drain = {{}}
    try:
        circuits = ROUTER.circuits.snapshot()
    except Exception:
        circuits = []
    ready = 1 if (DRAIN.ready() and storage_up) else 0
    _sample("thalamus_ready", "Thalamus gateway ready (1=yes).", "gauge",
            [("", ready)])
    _sample("thalamus_draining", "Thalamus gateway draining (1=yes).", "gauge",
            [("", 0 if DRAIN.ready() else 1)])
    _sample("thalamus_storage_up", "Ledger storage read succeeded.", "gauge",
            [("", storage_up)])
    health = IDEMPOTENCY.storage_health()
    probe_ok = health.get("probe_ok")
    probe_value = 0 if health.get("degraded") else (1 if probe_ok is None else (1 if probe_ok else 0))
    _sample("thalamus_storage_probe_ok",
            "Lightweight ledger write probe succeeded (1) or failed (0).", "gauge",
            [("", probe_value)])
    _sample("thalamus_storage_degraded",
            "Ledger storage marked degraded after consecutive probe failures.", "gauge",
            [("", 1 if health.get("degraded") else 0)])
    _sample("thalamus_storage_probe_consecutive_failures",
            "Consecutive lightweight storage probe failures.", "gauge",
            [("", int(health.get("consecutive_failures", 0) or 0))])
    _sample("thalamus_storage_probe_latency_ms",
            "Last lightweight storage probe latency in milliseconds.", "gauge",
            [("", float(health.get("last_latency_ms", 0.0) or 0.0))])
    _sample("thalamus_storage_probe_last_success_age_seconds",
            "Age in seconds since last successful storage probe (0 if never/unknown).",
            "gauge", [("", float(health.get("last_success_age_seconds") or 0.0))])
    _sample("thalamus_request_states", "Current ledger request rows by state.",
            "gauge", [('state="' + _label(k) + '"', int(v))
                      for k, v in sorted(summary.get("requests", {{}}).items())])
    _sample("thalamus_attempt_states", "Current ledger attempt rows by settlement state.",
            "gauge", [('settlement_state="' + _label(k) + '"', int(v))
                      for k, v in sorted(summary.get("attempts", {{}}).items())])
    _sample("thalamus_delivery_states", "Completed ledger requests by delivery state.",
            "gauge", [('delivery_state="' + _label(k) + '"', int(v))
                      for k, v in sorted(summary.get("delivery_states", {{}}).items())])
    expired = summary.get("expired_responses", {{}})
    _sample("thalamus_expired_responses", "Expired response rows not yet purged.",
            "gauge", [("", int(expired.get("count", 0)))])
    _sample("thalamus_expired_response_ciphertext_bytes",
            "Ciphertext bytes belonging to expired response rows.",
            "gauge", [("", int(expired.get("ciphertext_bytes", 0)))])
    _sample("thalamus_exposure_micros",
            "Current exposure in micros (reserved/unknown/settled, ADR-0031).",
            "gauge", [("", int(summary.get("exposure_micros", 0)))])
    unresolved = sum(int(summary.get("requests", {{}}).get(name, 0))
                     for name in ("active", "outcome_unknown", "reconciled_unavailable"))
    _sample("thalamus_unresolved_requests", "Active or unknown-outcome requests.",
            "gauge", [("", unresolved)])
    _sample("thalamus_monitored_cost_micros",
            "Settled monitored operational cost in micros (ADR-0031; not billed).",
            "gauge", [("", int(summary.get("monitored_cost_micros", 0) or 0))])
    _sample("thalamus_fallback_requests",
            "Requests with more than one model attempt or affinity fallback.",
            "gauge", [("", int(summary.get("fallback_requests", 0) or 0))])
    model_samples = []
    model_cost_samples = []
    for model, states in sorted(summary.get("attempts_by_model", {{}}).items()):
        for settlement, count in sorted(states.items()):
            model_samples.append(('model="' + _label(model) + '",settlement_state="'
                                  + _label(settlement) + '"', int(count)))
    for model, cost in sorted(
            summary.get("monitored_cost_by_model_micros", {{}}).items()):
        model_cost_samples.append(('model="' + _label(model) + '"', int(cost or 0)))
    _sample("thalamus_attempts_by_model", "Ledger attempts by model and settlement state.",
            "gauge", model_samples)
    _sample("thalamus_monitored_cost_by_model_micros",
            "Settled monitored cost in micros by model (ADR-0031; not billed).",
            "gauge", model_cost_samples)
    classifier_samples = [('model="' + _label(model) + '"', int(count))
                          for model, count in sorted(
                              summary.get("classifier_attempts", {{}}).items())]
    classifier_cost_samples = [('model="' + _label(model) + '"', int(cost or 0))
                               for model, cost in sorted(
                                   summary.get("classifier_monitored_cost_micros", {{}}).items())]
    classifier_source_samples = [('classifier_source="' + _label(source) + '"', int(count))
                                 for source, count in sorted(
                                     summary.get("classifier_sources", {{}}).items())]
    _sample("thalamus_classifier_attempts", "Classifier attempts by model.",
            "gauge", classifier_samples)
    _sample("thalamus_classifier_monitored_cost_micros",
            "Settled monitored cost in micros of classifier attempts (ADR-0031).",
            "gauge", classifier_cost_samples)
    _sample("thalamus_execution_classifier_sources",
            "Execution attempts by classifier/source that selected the route.",
            "gauge", classifier_source_samples)
    cap_samples = []
    cap_used_samples = []
    cap_ratio_samples = []
    for cap in summary.get("exposure_caps", []):
        labels = 'scope="' + _label(cap.get("scope", "")) + '",period="' + _label(cap.get("period", "")) + '"'
        cap_samples.append((labels, int(cap.get("limit_micros", 0) or 0)))
        cap_used_samples.append((labels, int(cap.get("used_micros", 0) or 0)))
        cap_ratio_samples.append((labels, round(float(cap.get("utilization_ratio", 0.0) or 0.0), 6)))
    _sample("thalamus_exposure_cap_micros",
            "Configured technical exposure cap in micros (not budget authorization).",
            "gauge", cap_samples)
    _sample("thalamus_exposure_cap_used_micros",
            "Exposure used against the technical cap in micros.", "gauge",
            cap_used_samples)
    _sample("thalamus_exposure_cap_utilization_ratio",
            "Exposure used divided by technical cap (0-1).", "gauge",
            cap_ratio_samples)
    _sample("thalamus_admission_active", "Currently active inference execution slots.",
            "gauge", [("", int(drain.get("active", 0) or 0))])
    _sample("thalamus_admission_queued", "Currently queued admission waiters.",
            "gauge", [("", int(drain.get("queued", 0) or 0))])
    _sample("thalamus_admission_capacity", "Configured active execution slot capacity.",
            "gauge", [("", int(drain.get("capacity", 0) or 0))])
    _sample("thalamus_admission_max_queue", "Configured admission max queue.",
            "gauge", [("", int(drain.get("max_queue", 0) or 0))])
    _sample("thalamus_admission_admitted_total", "Admitted requests in this process.",
            "counter", [("", int(drain.get("admitted", 0) or 0))])
    _sample("thalamus_admission_completed_total", "Released execution slots in this process.",
            "counter", [("", int(drain.get("completed", 0) or 0))])
    _sample("thalamus_admission_wait_seconds_total",
            "Sum of admission wait seconds in this process.", "counter",
            [("", round(float(drain.get("wait_ms_total", 0.0) or 0.0) / 1000.0, 6))])
    _sample("thalamus_admission_wait_seconds_max",
            "Maximum admission wait seconds in this process.", "gauge",
            [("", round(float(drain.get("wait_ms_max", 0.0) or 0.0) / 1000.0, 6))])
    _sample("thalamus_admission_max_active_observed",
            "Maximum concurrently active slots observed in this process.", "gauge",
            [("", int(drain.get("max_active", 0) or 0))])
    _sample("thalamus_admission_max_queued_observed",
            "Maximum queued waiters observed in this process.", "gauge",
            [("", int(drain.get("max_queued", 0) or 0))])
    reject_map = (("queue_full", "queue_full"), ("tenant_limited", "tenant_limited"),
                  ("user_limited", "user_limited"), ("deadline", "deadline"),
                  ("reservation_conflict", "reservation_conflict"),
                  ("canceled", "canceled"), ("draining", "draining"),
                  ("storage_unavailable", "storage_unavailable"))
    _sample("thalamus_admission_rejected_total",
            "Admission rejections in this process by reason.", "counter",
            [('reason="' + _label(label) + '"', int(drain.get(key, 0) or 0))
             for key, label in reject_map])
    _sample("thalamus_circuit_open", "Circuit breaker open flag by model.", "gauge",
            [('model="' + _label(item.get("model", "")) + '"',
              1 if item.get("state") == "open" else 0) for item in circuits])
    _sample("thalamus_circuit_half_open", "Circuit breaker half-open flag by model.",
            "gauge", [('model="' + _label(item.get("model", "")) + '"',
                       1 if item.get("state") == "half_open" else 0)
                      for item in circuits])
    _sample("thalamus_circuit_failures", "Consecutive circuit breaker failures by model.",
            "gauge", [('model="' + _label(item.get("model", "")) + '"',
                       int(item.get("failures", 0) or 0)) for item in circuits])
    _sample("thalamus_circuit_retry_after_seconds",
            "Seconds until an open/half-open circuit becomes eligible.", "gauge",
            [('model="' + _label(item.get("model", "")) + '"',
              int(item.get("retry_after_seconds", 0) or 0)) for item in circuits])
    replay = {{
        "enabled": 1 if getattr(IDEMPOTENCY, "replay_enabled", False) else 0,
        "retention_seconds": int(getattr(IDEMPOTENCY, "retention_seconds", 0) or 0),
        "store_limit_bytes": int(getattr(IDEMPOTENCY, "response_store_limit_bytes", 0) or 0),
        "key_present": 1 if getattr(IDEMPOTENCY, "vault", None) is not None else 0,
    }}
    _sample("thalamus_response_replay_enabled", "Encrypted response replay enabled.",
            "gauge", [("", replay["enabled"])])
    _sample("thalamus_response_replay_key_present", "Replay vault key present.",
            "gauge", [("", replay["key_present"])])
    _sample("thalamus_response_replay_retention_seconds", "Replay retention seconds.",
            "gauge", [("", replay["retention_seconds"])])
    _sample("thalamus_response_store_limit_bytes", "Replay ciphertext store limit bytes.",
            "gauge", [("", replay["store_limit_bytes"])])
    for name, key in (("thalamus_storage_database_bytes", "database_bytes"),
                      ("thalamus_storage_wal_bytes", "wal_bytes"),
                      ("thalamus_storage_page_size", "page_size"),
                      ("thalamus_storage_page_count", "page_count"),
                      ("thalamus_storage_freelist_count", "freelist_count"),
                      ("thalamus_storage_auto_vacuum", "auto_vacuum")):
        _sample(name, "SQLite ledger " + key.replace("_", " ") + ".",
                "gauge", [("", int(storage.get(key, 0) or 0))])
    _sample("thalamus_coordination_active_slots", "Active shared execution slots.",
            "gauge", [("", int(coordination.get("active_slots", 0) or 0))])
    _sample("thalamus_coordination_expired_slots", "Expired shared execution slots.",
            "gauge", [("", int(coordination.get("expired_slots", 0) or 0))])
    _sample("thalamus_coordination_active_conversations",
            "Active shared conversation reservations.", "gauge",
            [("", int(coordination.get("active_conversations", 0) or 0))])
    _sample("thalamus_coordination_expired_conversations",
            "Expired shared conversation reservations.", "gauge",
            [("", int(coordination.get("expired_conversations", 0) or 0))])
    lines.extend(METRICS.render_prometheus())
    return "\\n".join(lines) + "\\n"

{readiness_auth}
{identity_snippet}
def _BASELINE_FAIL(request, code, reason=""):
    reason_map = {{
        400: "invalid_request",
        401: "auth_required",
        402: "provider_quota_exhausted",
        403: "policy_denied" if str(reason).startswith(("perm:", "policy")) else "access_denied",
        404: "not_found",
        413: "request_too_large",
        429: "local_overload",
        503: "gateway_unavailable",
    }}
    machine = reason if reason in ERROR_MESSAGES else reason_map.get(code, "request_rejected")
    request.emit_error(code, machine, source="local", phase="request",
                       retryable=(code == 429 or code == 503), dispatch_occurred=False)
    return code

def governed_attempt(path, body, details=None):
    model = json.loads(body)["model"]
    details = dict(details or {{"route_id": secrets.token_hex(16), "attempt_id": secrets.token_hex(16), "requested_model": model, "route_class": "explicit", "attempt": 1}})
    lease_guard = details.get("lease_guard")
    if lease_guard is not None and not lease_guard.still_owned():
        raise GatewayDenied("coordination_lease_lost",
                            "Conversation coordination lease was lost before dispatch",
                            status=409, source="coordination", phase="pre_dispatch",
                            retryable=True, category="coordination")
    ledger_request = details.get("ledger_request_id")
    ledger_attempt = details.get("attempt_id")
    ledger_owner = details.get("ledger_owner")
    if ledger_request:
        try:
            IDEMPOTENCY.reserve_attempt(
                ledger_request, ledger_owner, details.get("ledger_tenant", TENANT),
                ledger_attempt, model, body, details.get("route_id"),
                route_class=details.get("route_class"),
                classifier_source=details.get("classifier_source"),
                attempt_index=details.get("attempt"))
        except LedgerDenied as exc:
            raise GatewayDenied(exc.reason_code, str(exc), status=exc.status,
                                source=exc.source, phase=exc.phase,
                                retryable=exc.retryable, category=exc.category)
    generation = ROUTER.circuits.acquire(model)
    if generation is None:
        if ledger_request:
            IDEMPOTENCY.release_attempt(ledger_request, ledger_attempt, ledger_owner,
                                        "circuit_open")
        wait_after, next_at = ROUTER.circuits.wait_info(model)
        print("circuit_skip", model, "route_id", details.get("route_id"), "attempt_id", details.get("attempt_id"), flush=True)
        log_event("provider_skipped", correlation_id=details.get("correlation_id"), model=model,
                  reason="circuit_open", source="circuit", phase="pre_dispatch",
                  retryable=True, retry_after=wait_after, next_eligible_at=next_at,
                  dispatch_occurred=False)
        return RouteResult(CIRCUIT_OPEN, "application/json", b"", reason="circuit_open",
                           source="circuit", phase="pre_dispatch", category="circuit",
                           retryable=True, retry_after=wait_after,
                           next_eligible_at=next_at, dispatch_occurred=False,
                           correlation_id=details.get("correlation_id"))
    try:
        result = mediate_fixed(path, body, details)
    except PermissionError as exc:
        dispatched = bool(details.get("dispatch_started"))
        if getattr(exc, "reason_code", None) != "coordination_lease_lost":
            # Local policy refusals/failures before dispatch must not poison
            # the provider circuit; after dispatch the outcome is unknown.
            ROUTER.circuits.finish(model, generation,
                                   UNKNOWN_OUTCOME if dispatched else 403)
        if ledger_request:
            IDEMPOTENCY.settle_attempt(ledger_request, ledger_attempt, ledger_owner,
                                       UNKNOWN_OUTCOME, error=True)
        raise
    except Exception:
        dispatched = bool(details.get("dispatch_started"))
        # Pre-dispatch failures (for example policy Service endpoint refusal)
        # did not reach the provider and must not open its circuit breaker.
        ROUTER.circuits.finish(model, generation,
                               UNKNOWN_OUTCOME if dispatched else 403)
        if ledger_request:
            IDEMPOTENCY.settle_attempt(ledger_request, ledger_attempt, ledger_owner,
                                       UNKNOWN_OUTCOME, error=True)
        raise
    ROUTER.circuits.finish(model, generation, result[0], getattr(result, "retry_after", None))
    if ledger_request:
        IDEMPOTENCY.settle_attempt(ledger_request, ledger_attempt, ledger_owner, result[0],
                                   getattr(result, "billing", None),
                                   getattr(result, "provider_status", None))
    return result

def _mediate_core(path, body, thread=None, correlation_id=None, tenant=TENANT, user=USER,
                  cancel_check=None, ledger_request=None, ledger_owner=None):
    correlation_id = correlation_id or secrets.token_hex(16)
    req = json.loads(body, object_pairs_hook=unique_fields)
    if req.get("model") == DEEPSEEK:
        pass
    elif req.get("model") != AUTO or path != "/responses":
        raise GatewayDenied("invalid_request", "model not permitted", status=400, phase="validation")
    started = time.monotonic()
    deadline = started + DRAIN.admission_deadline
    scope = conversation_scope(req, thread) or ("request:" + correlation_id)
    log_event("conversation_scope", correlation_id=correlation_id, tenant=tenant,
              scope_kind=scope.split(":", 1)[0],
              scope_hash=hashlib.sha256((tenant + "\\0" + scope).encode()).hexdigest(),
              thread_present=bool(thread))
    with contextlib.ExitStack() as stack:
        rejected = DRAIN.precheck(tenant, user, deadline=deadline,
                                  cancel_check=cancel_check,
                                  correlation_id=correlation_id, path=path,
                                  phase="reservation", started=started)
        if rejected is not None:
            return local_outcome_result(rejected, correlation_id)
        lock = stack.enter_context(ROUTER.reserve_scope(
            scope, tenant=tenant, timeout=0, deadline=deadline,
            cancel_check=cancel_check, immediate=True))
        lease = None
        if not lock:
            if lock.reason in ("cancelled", "deadline"):
                reason = ("client_cancelled" if lock.reason == "cancelled"
                          else "local_admission_deadline_exceeded")
                rejected = DRAIN.reject(tenant, user, reason,
                                        correlation_id=correlation_id, path=path,
                                        phase="reservation", started=started)
                return local_outcome_result(rejected, correlation_id)
            registration = DRAIN.register_pending(
                tenant, user, deadline=deadline, cancel_check=cancel_check,
                correlation_id=correlation_id, path=path, state="reservation",
                phase="reservation", started=started)
            if not registration:
                return local_outcome_result(registration.outcome, correlation_id)
            lease = registration.lease
            try:
                lock = stack.enter_context(ROUTER.reserve_scope(
                    scope, tenant=tenant,
                    timeout=max(0.0, deadline - time.monotonic()),
                    deadline=deadline, cancel_check=cancel_check))
            except BaseException:
                DRAIN.drop_pending(lease, "client_cancelled", phase="reservation")
                raise
            if not lock:
                reason = ("client_cancelled" if lock.reason == "cancelled"
                          else "session_reservation_conflict")
                rejected = DRAIN.drop_pending(lease, reason, phase="reservation")
                lease = None
                return local_outcome_result(rejected, correlation_id)
        if lease is not None:
            if not DRAIN.mark_ready(lease):
                rejected = DRAIN.drop_pending(lease, "client_cancelled", phase="reservation")
                lease = None
                return local_outcome_result(rejected, correlation_id)
            outcome = DRAIN.wait_pending(lease, deadline=deadline, cancel_check=cancel_check)
            lease = None
            if not outcome.admitted:
                return local_outcome_result(outcome, correlation_id)
            ticket = outcome.ticket
        else:
            outcome = DRAIN.try_admit(tenant, user, deadline=deadline,
                                      cancel_check=cancel_check,
                                      correlation_id=correlation_id, path=path,
                                      started=started)
            if outcome is None:
                registration = DRAIN.register_pending(
                    tenant, user, deadline=deadline, cancel_check=cancel_check,
                    correlation_id=correlation_id, path=path, state="slot",
                    phase="admission", started=started)
                if not registration:
                    return local_outcome_result(registration.outcome, correlation_id)
                lease = registration.lease
                try:
                    outcome = DRAIN.wait_pending(lease, deadline=deadline,
                                                 cancel_check=cancel_check)
                except BaseException:
                    DRAIN.drop_pending(lease, "client_cancelled", phase="admission")
                    raise
                lease = None
                if not outcome.admitted:
                    return local_outcome_result(outcome, correlation_id)
                ticket = outcome.ticket
            elif not outcome.admitted:
                return local_outcome_result(outcome, correlation_id)
            else:
                ticket = outcome.ticket
        try:
            wait_ms = round(outcome.wait_ms, 3)
            if cancel_check and cancel_check():
                rejected = DRAIN.reject(tenant, user, "client_cancelled",
                                        correlation_id=correlation_id, path=path,
                                        phase="dispatch", started=started)
                return local_outcome_result(rejected, correlation_id)
            if time.monotonic() >= deadline:
                rejected = DRAIN.reject(tenant, user, "local_admission_deadline_exceeded",
                                        correlation_id=correlation_id, path=path,
                                        phase="dispatch", started=started)
                return local_outcome_result(rejected, correlation_id)
            if req.get("model") == DEEPSEEK:
                details = {{"route_id": secrets.token_hex(16), "attempt_id": secrets.token_hex(16),
                           "requested_model": DEEPSEEK, "route_class": "explicit", "attempt": 1,
                           "correlation_id": correlation_id, "queue_wait_ms": wait_ms,
                           "ledger_request_id": ledger_request, "ledger_owner": ledger_owner,
                           "ledger_tenant": tenant, "lease_guard": lock,
                           "cancel_check": cancel_check}}
                try:
                    result = governed_attempt(path, body, details)
                except PermissionError as exc:
                    log_route_rejected(exc, req, thread=thread, correlation_id=correlation_id,
                                       tenant=tenant, user=user)
                    raise
                return ensure_route_result(result, correlation_id)
            available = {{model for model, key in ((DEEPSEEK, "deepseek"), (LUNA, "openai")) if (KEYS / key).is_file()}}
            def execute(model, payload, details):
                merged = dict(details)
                merged.update({{"correlation_id": correlation_id, "queue_wait_ms": wait_ms,
                                "ledger_request_id": ledger_request, "ledger_owner": ledger_owner,
                                "ledger_tenant": tenant, "lease_guard": lock,
                                "cancel_check": cancel_check}})
                return governed_attempt(path, encode(payload), merged)
            classifier_available = available | ({{MISTRAL}} if (KEYS / "mistral").is_file() else set())
            def classifier(text, route_id):
                def classify_call(model, payload, details):
                    merged = dict(details)
                    merged.update({{"correlation_id": correlation_id, "queue_wait_ms": wait_ms,
                                    "ledger_request_id": ledger_request, "ledger_owner": ledger_owner,
                                    "ledger_tenant": tenant, "lease_guard": lock,
                                    "cancel_check": cancel_check}})
                    return governed_attempt(CLASSIFIER_PATH, encode(payload), merged)
                return semantic_classify(text, classifier_available, classify_call, route_id)
            try:
                result = route_request(req, thread, available, ROUTER, execute, classifier,
                                       tenant=tenant, correlation_id=correlation_id,
                                       lock_held=True, queue_wait_ms=wait_ms)
            except PermissionError as exc:
                log_route_rejected(exc, req, thread=thread, correlation_id=correlation_id,
                                   tenant=tenant, user=user)
                raise
            return ensure_route_result(result, correlation_id)
        finally:
            ticket.release()

def _idempotency_failure_result(admission, correlation_id):
    mapping = {{
        "conflict": (409, "idempotency_key_conflict", "conflict", False),
        "in_progress": (409, "idempotency_request_in_progress", "idempotency", True),
        "outcome_unknown": (502, "idempotency_outcome_unknown", "idempotency", False),
        "rejected": (409, "idempotency_request_rejected", "idempotency", False),
        "replay_unavailable": (409, "idempotency_response_unavailable", "idempotency", False),
        "reconciled_unavailable": (409, "idempotency_response_unavailable", "idempotency", False),
        "not_executed": (409, "idempotency_request_not_executed", "idempotency", False),
    }}
    status, reason, category, retryable = mapping.get(
        admission.outcome, (409, "idempotency_request_rejected", "idempotency", False))
    return RouteResult(status, "application/json", b"", reason=reason, source="ledger",
                       phase="idempotency", category=category, retryable=retryable,
                       dispatch_occurred=False, correlation_id=correlation_id,
                       idempotency_request_id=admission.request_id,
                       idempotency_replayed=False,
                       idempotency_source=admission.request_key_source)

def mediate_impl(path, body, thread=None, correlation_id=None, tenant=TENANT, user=USER,
                 cancel_check=None, idempotency=None):
    correlation_id = correlation_id or secrets.token_hex(16)
    if IDEMPOTENCY.is_storage_degraded():
        return local_error(503, "local_storage_unavailable", phase="admission",
                           correlation_id=correlation_id, retryable=True,
                           category="gateway")
    if idempotency is None:
        return _mediate_core(path, body, thread, correlation_id, tenant, user, cancel_check)
    fingerprint = idempotency.get("fingerprint") if isinstance(idempotency, dict) else None
    if not fingerprint:
        if not isinstance(idempotency, dict) or not idempotency.get("key"):
            raise LedgerDenied("invalid_idempotency_key", "Invalid idempotency identity",
                               status=400, phase="validation")
        req = json.loads(body, object_pairs_hook=unique_fields)
        idempotency = dict(idempotency, fingerprint=request_fingerprint(path, req))
        fingerprint = idempotency["fingerprint"]
    try:
        scope_doc = json.loads(body, object_pairs_hook=unique_fields)
        scope_key = (conversation_scope(scope_doc, thread)
                     if isinstance(scope_doc, dict) else None)
    except (ValueError, TypeError):
        scope_key = None
    session_hash = (hashlib.sha256((tenant + "\\0" + scope_key).encode()).hexdigest()
                    if scope_key else None)
    admission = IDEMPOTENCY.begin(tenant, CLIENT, idempotency["key"], fingerprint,
                                  key_source=idempotency.get("source", "unknown"),
                                  user=user, session_hash=session_hash,
                                  wait_seconds=IDEMPOTENCY_WAIT_SECONDS)
    if admission.outcome == "replay":
        return RouteResult(200, admission.response_kind or "application/json",
                           admission.response_body or b"", reason="ok",
                           source="idempotency", phase="replay", retryable=False,
                           dispatch_occurred=False, correlation_id=correlation_id,
                           idempotency_request_id=admission.request_id,
                           idempotency_replayed=True,
                           idempotency_source=admission.request_key_source)
    if admission.outcome != "new":
        return _idempotency_failure_result(admission, correlation_id)
    log_event("idempotency_admitted", correlation_id=correlation_id,
              request_id=admission.request_id,
              source=admission.request_key_source, recovered=admission.recovered)
    try:
        result = _mediate_core(path, body, thread, correlation_id, tenant, user,
                               cancel_check, ledger_request=admission.request_id,
                               ledger_owner=admission.owner)
    except BaseException as exc:
        try:
            IDEMPOTENCY.finish_exception(admission.request_id, admission.owner, exc)
        except Exception as ledger_exc:
            log_event("request_ledger_error", correlation_id=correlation_id,
                      request_id=admission.request_id, phase="finish_exception",
                      error=type(ledger_exc).__name__,
                      detail=str(ledger_exc)[:200])
            try:
                IDEMPOTENCY.defer_finish_exception(admission.request_id,
                                                   admission.owner, exc)
            except Exception:
                pass
        raise
    try:
        IDEMPOTENCY.finish_result(admission.request_id, admission.owner, result)
    except Exception as ledger_exc:
        log_event("request_ledger_error", correlation_id=correlation_id,
                  request_id=admission.request_id, phase="finish_result",
                  error=type(ledger_exc).__name__, detail=str(ledger_exc)[:200])
    result.idempotency_request_id = admission.request_id
    result.idempotency_replayed = False
    result.idempotency_source = admission.request_key_source
    return result


def mediate(path, body, thread=None, correlation_id=None, tenant=TENANT, user=USER,
            cancel_check=None, idempotency=None):
    started = time.monotonic()
    try:
        result = mediate_impl(path, body, thread, correlation_id, tenant, user,
                              cancel_check, idempotency)
    except BaseException as exc:
        METRICS.record_exception(exc, max(0.0, time.monotonic() - started))
        raise
    avoided = 0
    replayed = bool(getattr(result, "idempotency_replayed", False))
    if replayed and getattr(result, "idempotency_request_id", None):
        try:
            avoided = IDEMPOTENCY.estimated_avoided_micros(result.idempotency_request_id)
        except Exception:
            avoided = 0
    METRICS.record_request(result, max(0.0, time.monotonic() - started),
                           avoided_micros=avoided,
                           replay_bytes=(len(result[2]) if replayed and len(result) > 2 else 0))
    return result
'''
    code = replace(code, 'if __name__ == "__main__":', shared + wrapper + 'if __name__ == "__main__":')
    compile(code, f'{profile}-gateway.py', 'exec')
    return code


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', choices=('mint', 'caue'))
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(render(args.profile))
