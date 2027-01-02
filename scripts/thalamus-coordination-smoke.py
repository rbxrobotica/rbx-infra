#!/usr/bin/env python3
"""Synthetic staging smoke/gate checks for the Thalamus coordination API.

No provider calls and no paid inference. Each run uses a unique run id so it is
safe to execute repeatedly against a disposable staging database. It exercises
auth, readiness, metrics, durable idempotency/replay, fingerprint and fencing
conflicts, multi-tenant isolation, concurrent exposure-cap locking, abrupt
instance lease loss/recovery without duplicate dispatch, delivery after a
simulated crash between completion and delivery, and blob reconciliation.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       "infra/llm-gateway/coordination-api"))
from client import CoordinationApiClient, CoordinationApiError  # noqa: E402

FP = "a" * 64


class CheckFailure(AssertionError):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailure(message)


def expect_error(fn, status, reason):
    try:
        fn()
    except CoordinationApiError as exc:
        require(exc.status == status,
                f"expected HTTP {status}, got {exc.status} ({exc.reason})")
        if reason is not None:
            require(exc.reason == reason,
                    f"expected reason {reason}, got {exc.reason}")
        return exc
    raise CheckFailure(f"expected error {status}/{reason}, call succeeded")


def complete(client, tenant, client_name, key, *, ciphertext, cost=17,
             reserved=500, owner_instance=None, instance_id=None):
    begin_fields = {"key_source": "header"}
    if owner_instance:
        begin_fields["owner_instance"] = owner_instance
    adm = client.begin(tenant, client_name, key, FP, **begin_fields)
    require(adm["outcome"] == "new", f"begin expected new, got {adm['outcome']}")
    attempt = f"att-{uuid.uuid4().hex[:12]}"
    client.reserve_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                           attempt, model="gpt-6-luna",
                           reserved_micros=reserved)
    client.mark_dispatch_started(adm["request_id"], adm["owner"],
                                 adm["fencing_token"], attempt)
    client.settle_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                          attempt, 200,
                          billing={"monitored_cost_micros": cost,
                                   "cost_basis": "staging-smoke-synthetic"},
                          provider_status=200)
    finished = client.finish_request(
        adm["request_id"], adm["owner"], adm["fencing_token"], 200,
        "application/json", response_ciphertext=ciphertext)
    require(finished["state"] == "completed", f"finish state {finished['state']}")
    return adm, attempt


def run(args):
    checks = []
    run_id = args.run_id or uuid.uuid4().hex[:12]
    tenant = args.tenant
    client_name = args.client
    client = CoordinationApiClient(args.base_url, args.token, timeout=args.timeout)

    def check(name, fn):
        fn()
        checks.append(name)

    def auth_check():
        if not args.token:
            return
        bad = CoordinationApiClient(args.base_url, "invalid-token",
                                    timeout=args.timeout)
        expect_error(bad.snapshot, 401, "auth_required")

    def readiness_check():
        ready = client.readyz()
        require(ready.get("ready") is True and ready.get("schema_version", 0) >= 1,
                f"unexpected readyz: {ready}")

    def metrics_check():
        text = client.metrics()
        for name in ("thalamus_coordination_ready",
                     "thalamus_coordination_exposure_micros",
                     "thalamus_coordination_monitored_cost_micros",
                     "thalamus_coordination_http_request_duration_seconds_bucket",
                     "thalamus_coordination_http_requests_total"):
            require(name in text, f"metric missing: {name}")

    def idempotency_replay_check():
        key = f"smoke-idem-{run_id}"
        payload = f"smoke-response-{run_id}".encode()
        adm, _ = complete(client, tenant, client_name, key,
                          ciphertext=payload, cost=17)
        expect_error(lambda: client.begin(tenant, client_name, key, "b" * 64,
                                          key_source="header"),
                     409, "idempotency_key_conflict")
        expect_error(lambda: client.reserve_attempt(
            adm["request_id"], adm["owner"], adm["fencing_token"] + 1,
            "att-bad-fencing", model="gpt-6-luna", reserved_micros=1),
            409, "request_owner_lost")
        replay = client.begin(tenant, client_name, key, FP, key_source="header")
        require(replay["outcome"] == "replay", f"replay outcome {replay['outcome']}")
        require(replay["response_ciphertext"] == payload,
                "replay ciphertext mismatch")
        row = client.lookup(adm["request_id"])
        require(len(row["attempts"]) == 1, "replay created an extra attempt")
        require(row["delivery_state"] == "not_delivered",
                "completion unexpectedly marked delivered")
        client.record_delivery(adm["request_id"], False)
        require(client.lookup(adm["request_id"])["delivery_state"] == "interrupted",
                "delivery interruption not recorded")
        client.record_delivery(adm["request_id"], True, replayed=True)
        row = client.lookup(adm["request_id"])
        require(row["delivery_state"] == "delivered" and
                row["delivery_attempts"] == 2, "delivery evidence mismatch")
        require(len(row["attempts"]) == 1, "delivery/replay changed attempts")

    def multi_tenant_check():
        key = f"smoke-tenant-{run_id}"
        other = client.begin(args.other_tenant, client_name, key, FP,
                             key_source="header")
        first = client.begin(tenant, client_name, key, FP, key_source="header")
        require(other["request_id"] != first["request_id"],
                "same key collided across tenants")
        expect_error(lambda: client.reserve_attempt(
            first["request_id"], first["owner"], first["fencing_token"],
            "att-cross", model="gpt-6-luna", reserved_micros=1,
            tenant=args.other_tenant),
            403, "tenant_mismatch")
        for adm in (first, other):
            client.finish_exception(adm["request_id"], adm["owner"],
                                    adm["fencing_token"], "smoke_cleanup")

    def concurrency_check():
        cap_tenant = f"smoke-cap-{run_id}"
        client.set_exposure_caps({
            cap_tenant: {"limit_micros": 100, "period": "month"}})
        requests = [client.begin(cap_tenant, client_name, f"cap-{run_id}-{i}",
                                 FP, key_source="header") for i in range(2)]
        barrier = threading.Barrier(2)
        results = []

        def reserve(index):
            adm = requests[index]
            barrier.wait()
            try:
                results.append(("ok", client.reserve_attempt(
                    adm["request_id"], adm["owner"], adm["fencing_token"],
                    f"att-cap-{index}", model="gpt-6-luna",
                    reserved_micros=100)))
            except CoordinationApiError as exc:
                results.append(("error", exc.reason))

        threads = [threading.Thread(target=reserve, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(args.timeout)
        require(not any(t.is_alive() for t in threads), "cap threads did not finish")
        oks = [value for kind, value in results if kind == "ok"]
        errors = [value for kind, value in results if kind == "error"]
        require(len(oks) == 1 and errors == ["exposure_budget_denied"],
                f"unexpected concurrent cap results: {results}")
        for adm in requests:
            client.finish_exception(adm["request_id"], adm["owner"],
                                    adm["fencing_token"], "smoke_cap_cleanup")

    def abrupt_lease_recovery_check():
        instance = f"smoke-instance-{run_id}"
        client.heartbeat_instance(instance, 1)
        key = f"smoke-crash-{run_id}"
        adm = client.begin(tenant, client_name, key, FP, key_source="header",
                           owner_instance=instance, lease_seconds=600)
        client.reserve_attempt(adm["request_id"], adm["owner"],
                               adm["fencing_token"], "att-crash",
                               model="gpt-6-luna", reserved_micros=100)
        time.sleep(1.25)
        recovered = client.recover()
        require(recovered["recovered"].get(adm["request_id"]) == "not_executed",
                f"unexpected recovery result: {recovered}")
        require(client.lookup(adm["request_id"])["state"] == "not_executed",
                "recovered request should be not_executed")
        expect_error(lambda: client.finish_exception(
            adm["request_id"], adm["owner"], adm["fencing_token"], "late"),
            409, "request_owner_lost")
        reclaimed = client.begin(tenant, client_name, key, FP, key_source="header")
        require(reclaimed["outcome"] == "new" and reclaimed.get("recovered") is True,
                f"reclaim failed: {reclaimed}")
        client.reserve_attempt(reclaimed["request_id"], reclaimed["owner"],
                               reclaimed["fencing_token"], "att-recovered",
                               model="gpt-6-luna", reserved_micros=100)
        client.mark_dispatch_started(reclaimed["request_id"], reclaimed["owner"],
                                     reclaimed["fencing_token"], "att-recovered")
        client.settle_attempt(reclaimed["request_id"], reclaimed["owner"],
                              reclaimed["fencing_token"], "att-recovered", 200,
                              billing={"monitored_cost_micros": 20},
                              provider_status=200)
        client.finish_request(
            reclaimed["request_id"], reclaimed["owner"],
            reclaimed["fencing_token"], 200, "application/json",
            response_ciphertext=f"recovered-{run_id}".encode())
        row = client.lookup(adm["request_id"])
        require(len(row["attempts"]) == 2, f"expected 2 attempts, got {row['attempts']}")
        states = sorted((a["state"], a["settlement_state"]) for a in row["attempts"])
        require(states == [("completed", "settled"),
                           ("not_dispatched", "released")],
                f"unexpected attempt states: {states}")

    def blob_reconcile_and_metrics_check():
        result = client.reconcile_blobs()
        for key in ("dangling_responses_marked_no_replay",
                    "orphan_metadata_removed", "orphan_files_scheduled",
                    "orphan_files_removed"):
            require(key in result, f"reconcile response missing {key}")
        snapshot = client.snapshot()
        for field in ("exposure_micros", "monitored_cost_micros",
                      "monitored_cost_by_model_micros", "blobs"):
            require(field in snapshot, f"snapshot missing {field}")
        text = client.metrics()
        require("thalamus_coordination_monitored_cost_micros" in text,
                "monitored cost metric missing after workload")

    check("auth_rejects_invalid_bearer", auth_check)
    check("readyz_schema", readiness_check)
    check("prometheus_metrics_present", metrics_check)
    check("idempotency_replay_fencing_delivery", idempotency_replay_check)
    check("multi_tenant_isolation", multi_tenant_check)
    check("concurrent_exposure_cap", concurrency_check)
    check("abrupt_lease_recovery_no_duplicate_dispatch", abrupt_lease_recovery_check)
    check("blob_reconcile_and_financial_metrics", blob_reconcile_and_metrics_check)
    return {"ok": True, "run_id": run_id, "tenant": tenant,
            "checks": checks, "base_url": args.base_url}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--token",
                        default=os.environ.get("THALAMUS_COORDINATION_API_TOKEN"))
    parser.add_argument("--tenant", default="rbx")
    parser.add_argument("--other-tenant", default="rbx-other")
    parser.add_argument("--client", default="mint")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    if not args.token:
        parser.error("--token or THALAMUS_COORDINATION_API_TOKEN is required")
    try:
        report = run(args)
    except (CheckFailure, CoordinationApiError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__,
                          "message": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
