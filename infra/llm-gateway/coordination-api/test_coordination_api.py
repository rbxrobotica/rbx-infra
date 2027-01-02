"""PostgreSQL integration and HTTP tests for the Phase 1 coordination API.

Set THALAMUS_TEST_DATABASE_URL to a disposable PostgreSQL database (or run
local podman postgres on 127.0.0.1:55432 with test/test/test). Tests skip when
PostgreSQL or psycopg is unavailable.
"""
import base64
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import psycopg
except ModuleNotFoundError:
    psycopg = None
from blob_store import BlobStore
from client import CoordinationApiClient, CoordinationApiError
from http_server import make_server
from service import CoordinationError, CoordinationStore
import migrate_sqlite
from migrate_sqlite import MigrationBlocked, migrate
sys.path.insert(0, str(HERE.parent / "desktop-router"))
from request_ledger import RequestLedger, request_fingerprint
from router import RouteResult

DSN = os.environ.get(
    "THALAMUS_TEST_DATABASE_URL", "postgresql://test:test@127.0.0.1:55432/test")
FP = "a" * 64


class FakeClock:
    def __init__(self, value=1800000000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def _pg_available():
    if psycopg is None:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=1) as conn:
            conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


@unittest.skipUnless(_pg_available(), "PostgreSQL test database unavailable")
class CoordinationApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bootstrap = CoordinationStore(DSN, clock=FakeClock())
        cls.bootstrap.apply_schema()

    def setUp(self):
        self.clock = FakeClock()
        self.store = CoordinationStore(
            DSN, blob_store=BlobStore("postgres"), clock=self.clock,
            response_retention_seconds=30, response_store_limit_bytes=1024)
        with self.store._connect() as conn:
            with conn.transaction():
                conn.execute(
                    "TRUNCATE request_attempts, request_ledger, response_blobs, "
                    "coordination_instances, coord_leases, exposure_caps, circuits "
                    "RESTART IDENTITY CASCADE")
                conn.execute("ALTER SEQUENCE thalamus_fencing_token_seq RESTART WITH 1")

    def _begin(self, key="key-1", **kwargs):
        params = dict(key_source="header", user="user-a", session_hash="b" * 64)
        params.update(kwargs)
        return self.store.begin("rbx", "mint", key, FP, **params)

    def _completed(self, key="key-1", ciphertext=b"encrypted-response-v2",
                   actual=42, reserved=100):
        adm = self._begin(key, key_source="header")
        self.store.reserve_attempt(adm["request_id"], adm["owner"],
                                   adm["fencing_token"], "att-1",
                                   model="gpt-6-luna", reserved_micros=reserved,
                                   pricing_basis="test-tariff")
        self.store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                         adm["fencing_token"], "att-1")
        self.store.settle_attempt(adm["request_id"], adm["owner"],
                                  adm["fencing_token"], "att-1", 200,
                                  billing={"monitored_cost_micros": actual,
                                           "cost_basis": "test-tariff"},
                                  provider_status=200)
        self.store.finish_request(adm["request_id"], adm["owner"],
                                  adm["fencing_token"], 200, "application/json",
                                  response_ciphertext=ciphertext)
        return adm

    def test_durable_idempotency_replay_fencing_and_expiry(self):
        adm = self._begin()
        self.assertEqual(adm["outcome"], "new")
        duplicate = self._begin()
        self.assertEqual(duplicate["outcome"], "in_progress")
        with self.assertRaises(CoordinationError) as caught:
            self.store.begin("rbx", "mint", "key-1", "c" * 64, key_source="header")
        self.assertEqual(caught.exception.reason, "idempotency_key_conflict")
        with self.assertRaises(CoordinationError) as caught:
            self.store.reserve_attempt(adm["request_id"], adm["owner"],
                                       adm["fencing_token"] + 1, "att-1",
                                       model="gpt-6-luna", reserved_micros=100)
        self.assertEqual(caught.exception.reason, "request_owner_lost")
        self.store.reserve_attempt(adm["request_id"], adm["owner"],
                                   adm["fencing_token"], "att-1",
                                   model="gpt-6-luna", reserved_micros=100,
                                   pricing_basis="test-tariff")
        self.store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                         adm["fencing_token"], "att-1")
        self.store.settle_attempt(adm["request_id"], adm["owner"],
                                  adm["fencing_token"], "att-1", 200,
                                  billing={"monitored_cost_micros": 42},
                                  provider_status=200)
        finished = self.store.finish_request(
            adm["request_id"], adm["owner"], adm["fencing_token"], 200,
            "application/json", response_ciphertext=b"encrypted-response-v2")
        self.assertEqual(finished["state"], "completed")
        self.assertTrue(finished["response_stored"])
        replay = self._begin()
        self.assertEqual(replay["outcome"], "replay")
        self.assertEqual(replay["response_ciphertext"], b"encrypted-response-v2")
        self.assertEqual(replay["response_status"], 200)
        self.assertEqual(len(self.store.lookup(adm["request_id"])["attempts"]), 1)
        # Completed request cannot be mutated by the old owner/fencing token.
        with self.assertRaises(CoordinationError) as caught:
            self.store.finish_request(adm["request_id"], adm["owner"],
                                      adm["fencing_token"], 200, "application/json")
        self.assertEqual(caught.exception.reason, "request_owner_lost")
        self.clock.advance(31)
        expired = self._begin()
        self.assertEqual(expired["outcome"], "replay_unavailable")
        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["expired_responses"]["count"], 1)
        purged = self.store.purge_expired()
        self.assertEqual(purged["purged_responses"], 1)
        self.assertGreaterEqual(purged["blobs_removed"], 1)
        row = self.store.lookup(adm["request_id"])
        self.assertEqual(row["response_stored"], 0)
        self.assertEqual(row["state"], "completed_no_replay")
        self.assertEqual(self.store.snapshot()["expired_responses"]["count"], 0)

    def test_abrupt_replica_loss_fences_and_reclaims_without_duplicate(self):
        self.store.heartbeat_instance("replica-a", 5)
        adm = self._begin("key-crash", owner_instance="replica-a",
                          lease_seconds=600)
        self.store.reserve_attempt(adm["request_id"], adm["owner"],
                                   adm["fencing_token"], "att-old",
                                   model="gpt-6-luna", reserved_micros=300)
        self.clock.advance(6)
        # A second replica starts the same logical request; expired instance
        # lease allows recovery as not_executed and re-claim with new fencing.
        reclaimed = self.store.begin(
            "rbx", "mint", "key-crash", FP, key_source="header",
            user="user-a", session_hash="b" * 64, owner_instance="replica-b")
        self.assertEqual(reclaimed["outcome"], "new")
        self.assertTrue(reclaimed["recovered"])
        self.assertNotEqual(reclaimed["fencing_token"], adm["fencing_token"])
        with self.assertRaises(CoordinationError) as caught:
            self.store.mark_dispatch_started(
                adm["request_id"], adm["owner"], adm["fencing_token"], "att-old")
        self.assertEqual(caught.exception.reason, "request_owner_lost")
        self.store.reserve_attempt(reclaimed["request_id"], reclaimed["owner"],
                                   reclaimed["fencing_token"], "att-new",
                                   model="gpt-6-luna", reserved_micros=300)
        self.store.mark_dispatch_started(
            reclaimed["request_id"], reclaimed["owner"], reclaimed["fencing_token"],
            "att-new")
        self.store.settle_attempt(
            reclaimed["request_id"], reclaimed["owner"], reclaimed["fencing_token"],
            "att-new", 200, billing={"monitored_cost_micros": 55}, provider_status=200)
        self.store.finish_request(
            reclaimed["request_id"], reclaimed["owner"], reclaimed["fencing_token"],
            200, "application/json", response_ciphertext=b"new-response")
        row = self.store.lookup(adm["request_id"])
        self.assertEqual(row["state"], "completed")
        self.assertEqual(row["delivery_state"], "not_delivered")
        old_attempts = {a["attempt_id"]: a for a in row["attempts"]}
        self.assertEqual(old_attempts["att-old"]["state"], "not_dispatched")
        self.assertEqual(old_attempts["att-old"]["settlement_state"], "released")
        self.assertEqual(old_attempts["att-new"]["settlement_state"], "settled")
        self.assertEqual(self.store.snapshot()["exposure_micros"], 55)

    def test_dispatched_crash_becomes_outcome_unknown_and_reconciles(self):
        self.store.heartbeat_instance("replica-a", 5)
        adm = self._begin("key-dispatched", owner_instance="replica-a",
                          lease_seconds=600)
        self.store.reserve_attempt(adm["request_id"], adm["owner"],
                                   adm["fencing_token"], "att-1",
                                   model="gpt-6-luna", reserved_micros=500)
        self.store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                         adm["fencing_token"], "att-1")
        self.clock.advance(6)
        recovered = self.store.recover()
        self.assertEqual(recovered["recovered"][adm["request_id"]], "outcome_unknown")
        row = self.store.lookup(adm["request_id"])
        self.assertEqual(row["state"], "outcome_unknown")
        self.assertEqual(row["attempts"][0]["state"], "outcome_unknown")
        self.assertEqual(row["attempts"][0]["settlement_state"], "unknown")
        self.assertEqual(self.store.snapshot()["exposure_micros"], 500)
        # Old owner cannot settle/finish after recovery fencing.
        with self.assertRaises(CoordinationError):
            self.store.settle_attempt(
                adm["request_id"], adm["owner"], adm["fencing_token"], "att-1", 200,
                billing={"monitored_cost_micros": 10})
        with self.assertRaises(CoordinationError):
            self.store.finish_request(
                adm["request_id"], adm["owner"], adm["fencing_token"], 200,
                "application/json")
        # Durable idempotency returns terminal outcome, never redispatches.
        terminal = self._begin("key-dispatched")
        self.assertEqual(terminal["outcome"], "outcome_unknown")
        self.assertEqual(len(self.store.lookup(adm["request_id"])["attempts"]), 1)
        reconciled = self.store.reconcile(
            adm["request_id"], "billed", billed_micros=77, reason="provider-evidence")
        self.assertEqual(reconciled["state"], "reconciled_unavailable")
        row = self.store.lookup(adm["request_id"])
        self.assertEqual(row["attempts"][0]["settlement_state"], "settled")
        self.assertEqual(row["attempts"][0]["actual_micros"], 77)
        self.assertEqual(self.store.snapshot()["exposure_micros"], 77)

    def test_concurrent_exposure_cap_and_waiting_retry(self):
        self.store.set_exposure_caps({"rbx": {"limit_micros": 1000, "period": "month"}})
        results = []
        barrier = threading.Barrier(2)

        def reserve(key):
            adm = self._begin(key)
            barrier.wait(2)
            try:
                self.store.reserve_attempt(adm["request_id"], adm["owner"],
                                           adm["fencing_token"], "att",
                                           model="gpt-6-luna", reserved_micros=600)
                results.append(("ok", key))
            except CoordinationError as exc:
                results.append((exc.reason, key))

        threads = [threading.Thread(target=reserve, args=(k,))
                   for k in ("cap-a", "cap-b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(sorted(r[0] for r in results), ["exposure_budget_denied", "ok"])
        # Two identical concurrent begins: one wins; after completion the
        # waiting retry observes replay with a single dispatch/attempt.
        first = self._begin("wait-key")
        outcome = {}

        def waiter():
            outcome.update(self._begin("wait-key", wait_seconds=2))

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.15)
        self.store.reserve_attempt(first["request_id"], first["owner"],
                                   first["fencing_token"], "wait-att",
                                   model="gpt-6-luna", reserved_micros=10)
        self.store.mark_dispatch_started(first["request_id"], first["owner"],
                                         first["fencing_token"], "wait-att")
        self.store.settle_attempt(first["request_id"], first["owner"],
                                  first["fencing_token"], "wait-att", 200,
                                  billing={"monitored_cost_micros": 5}, provider_status=200)
        self.store.finish_request(first["request_id"], first["owner"],
                                  first["fencing_token"], 200, "application/json",
                                  response_ciphertext=b"wait-response")
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome["outcome"], "replay")
        self.assertEqual(outcome["response_ciphertext"], b"wait-response")
        self.assertEqual(len(self.store.lookup(first["request_id"])["attempts"]), 1)

    def test_filesystem_blob_backend_store_limit_and_purge(self):
        with tempfile.TemporaryDirectory() as tmp:
            fs_store = CoordinationStore(
                DSN, blob_store=BlobStore("filesystem", tmp), clock=self.clock,
                response_retention_seconds=5, response_store_limit_bytes=1024)
            adm = fs_store.begin("rbx", "mint", "fs-key", FP, key_source="header")
            fs_store.reserve_attempt(adm["request_id"], adm["owner"],
                                     adm["fencing_token"], "att-fs",
                                     model="gpt-6-luna", reserved_micros=10)
            fs_store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                           adm["fencing_token"], "att-fs")
            fs_store.settle_attempt(adm["request_id"], adm["owner"],
                                    adm["fencing_token"], "att-fs", 200,
                                    billing={"monitored_cost_micros": 5},
                                    provider_status=200)
            result = fs_store.finish_request(
                adm["request_id"], adm["owner"], adm["fencing_token"], 200,
                "application/json", response_ciphertext=b"filesystem-ciphertext")
            self.assertEqual(result["state"], "completed")
            self.assertTrue(result["response_ref"].startswith("filesystem:"))
            files = list((Path(tmp) / "objects").rglob("*"))
            self.assertTrue(any(p.is_file() for p in files))
            replay = fs_store.begin("rbx", "mint", "fs-key", FP, key_source="header")
            self.assertEqual(replay["response_ciphertext"], b"filesystem-ciphertext")
            self.clock.advance(6)
            purged = fs_store.purge_expired()
            self.assertEqual(purged["purged_responses"], 1)
            self.assertGreaterEqual(purged["blobs_removed"], 1)
            self.assertFalse(any(p.is_file() for p in (Path(tmp) / "objects").rglob("*")))
            # Store limit fails closed to completed_no_replay without dispatch retry.
            limited = CoordinationStore(
                DSN, blob_store=BlobStore("postgres"), clock=self.clock,
                response_store_limit_bytes=4)
            adm2 = limited.begin("rbx", "mint", "limit-key", FP, key_source="header")
            limited.reserve_attempt(adm2["request_id"], adm2["owner"],
                                    adm2["fencing_token"], "att-limit",
                                    model="gpt-6-luna", reserved_micros=10)
            limited.mark_dispatch_started(adm2["request_id"], adm2["owner"],
                                          adm2["fencing_token"], "att-limit")
            limited.settle_attempt(adm2["request_id"], adm2["owner"],
                                   adm2["fencing_token"], "att-limit", 200,
                                   billing={"monitored_cost_micros": 5},
                                   provider_status=200)
            result2 = limited.finish_request(
                adm2["request_id"], adm2["owner"], adm2["fencing_token"], 200,
                "application/json", response_ciphertext=b"too-large")
            self.assertEqual(result2["state"], "completed_no_replay")
            self.assertFalse(result2["response_stored"])

    def test_financial_exposure_delivery_and_finish_exception(self):
        adm = self._completed("fin-key", actual=120, reserved=500)
        self.store.record_delivery(adm["request_id"], False)
        self.assertEqual(self.store.lookup(adm["request_id"])["delivery_state"], "interrupted")
        self.store.record_delivery(adm["request_id"], True, replayed=True)
        row = self.store.lookup(adm["request_id"])
        self.assertEqual(row["delivery_state"], "delivered")
        self.assertEqual(row["delivery_attempts"], 2)
        replay = self._begin("fin-key")
        self.assertEqual(replay["outcome"], "replay")
        self.assertEqual(self.store.snapshot()["exposure_micros"], 120)
        self.assertEqual(self.store.snapshot()["attempts"].get("settled"), 1)
        # Exception before dispatch finalizes not_executed without exposure.
        adm2 = self._begin("exception-key")
        self.store.reserve_attempt(adm2["request_id"], adm2["owner"],
                                   adm2["fencing_token"], "att-ex",
                                   model="gpt-6-luna", reserved_micros=400)
        result = self.store.finish_exception(
            adm2["request_id"], adm2["owner"], adm2["fencing_token"], "policy_denied")
        self.assertEqual(result["state"], "not_executed")
        row2 = self.store.lookup(adm2["request_id"])
        self.assertEqual(row2["attempts"][0]["settlement_state"], "released")
        self.assertEqual(row2["attempts"][0]["actual_micros"], 0)
        self.assertEqual(self.store.snapshot()["exposure_micros"], 120)
        # Coord leases expose fencing and expiry.
        lease = self.store.acquire_coord_lease("conversation", "thread:1", "a", 5)
        self.assertTrue(self.store.owns_coord_lease("conversation", "thread:1", lease["token"]))
        with self.assertRaises(CoordinationError) as caught:
            self.store.acquire_coord_lease("conversation", "thread:1", "b", 5)
        self.assertEqual(caught.exception.reason, "lease_busy")
        self.clock.advance(6)
        self.assertFalse(self.store.owns_coord_lease("conversation", "thread:1", lease["token"]))
        lease2 = self.store.acquire_coord_lease("conversation", "thread:1", "b", 5)
        self.assertGreater(lease2["fencing_token"], lease["fencing_token"])

    def test_http_api_authentication_and_client_roundtrip(self):
        store = CoordinationStore(
            DSN, blob_store=BlobStore("postgres"), clock=self.clock,
            response_retention_seconds=30)
        server = make_server(store, port=0, token="secret-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        base = f"http://127.0.0.1:{server.server_port}"
        unauthenticated = CoordinationApiClient(base)
        with self.assertRaises(CoordinationApiError) as caught:
            unauthenticated.snapshot()
        self.assertEqual(caught.exception.status, 401)
        client = CoordinationApiClient(base, token="secret-token")
        adm = client.begin("rbx", "mint", "http-key", FP, key_source="header",
                           user="u", session_hash="d" * 64)
        client.reserve_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                               "att-http", model="gpt-6-luna", reserved_micros=25)
        client.mark_dispatch_started(adm["request_id"], adm["owner"],
                                     adm["fencing_token"], "att-http")
        client.settle_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                              "att-http", 200, billing={"monitored_cost_micros": 7},
                              provider_status=200)
        client.finish_request(adm["request_id"], adm["owner"], adm["fencing_token"],
                              200, "application/json", response_ciphertext=b"http-encrypted")
        replay = client.begin("rbx", "mint", "http-key", FP, key_source="header",
                              user="u", session_hash="d" * 64)
        self.assertEqual(replay["outcome"], "replay")
        self.assertEqual(replay["response_ciphertext"], b"http-encrypted")
        snapshot = client.snapshot()
        self.assertEqual(snapshot["blobs"]["backend"], "postgres")
        self.assertEqual(snapshot["monitored_cost_micros"], 7)
        self.assertEqual(client.recover()["count"], 0)
        self.assertEqual(client.purge_expired()["blobs_removed"], 0)
        self.assertEqual(client.reconcile_blobs()["orphan_metadata_removed"], 0)
        metrics = client.metrics()
        self.assertIn("thalamus_coordination_http_request_duration_seconds_bucket", metrics)
        self.assertIn("thalamus_coordination_monitored_cost_micros", metrics)
        self.assertIn("thalamus_coordination_exposure_micros", metrics)
        self.assertIn("thalamus_coordination_http_requests_total", metrics)

    def test_two_http_servers_abrupt_replica_recovery_renew_and_metrics(self):
        store_a = CoordinationStore(
            DSN, blob_store=BlobStore("postgres"), clock=self.clock,
            instance_lease_seconds=1, request_lease_seconds=600)
        store_b = CoordinationStore(
            DSN, blob_store=BlobStore("postgres"), clock=self.clock,
            instance_lease_seconds=1, request_lease_seconds=600)
        server_a = make_server(store_a, port=0, token="token-a")
        server_b = make_server(store_b, port=0, token="token-b")
        thread_a = threading.Thread(target=server_a.serve_forever, daemon=True)
        thread_b = threading.Thread(target=server_b.serve_forever, daemon=True)
        thread_a.start()
        thread_b.start()
        self.addCleanup(server_a.server_close)
        self.addCleanup(server_b.server_close)
        self.addCleanup(server_a.shutdown)
        self.addCleanup(server_b.shutdown)
        client_a = CoordinationApiClient(f"http://127.0.0.1:{server_a.server_port}", "token-a")
        client_b = CoordinationApiClient(f"http://127.0.0.1:{server_b.server_port}", "token-b")
        client_a.heartbeat_instance("replica-a", 1)
        adm = client_a.begin("rbx", "mint", "http-crash", FP, key_source="header",
                             owner_instance="replica-a", lease_seconds=600)
        client_a.reserve_attempt(adm["request_id"], adm["owner"],
                                 adm["fencing_token"], "att-crash",
                                 model="gpt-6-luna", reserved_micros=50)
        renewed = client_a.renew_request(adm["request_id"], adm["owner"],
                                         adm["fencing_token"], lease_seconds=600)
        self.assertEqual(renewed["lease_expires"], self.clock.value + 600)
        with self.assertRaises(CoordinationApiError) as caught:
            client_a.renew_request(adm["request_id"], adm["owner"],
                                   adm["fencing_token"] + 1)
        self.assertEqual(caught.exception.status, 409)
        # Simulate abrupt replica/API death, then recovery by the peer server.
        server_a.shutdown()
        server_a.server_close()
        self.clock.advance(2)
        recovered = client_b.recover()
        self.assertEqual(recovered["recovered"][adm["request_id"]], "not_executed")
        self.assertEqual(client_b.lookup(adm["request_id"])["state"], "not_executed")
        with self.assertRaises(CoordinationApiError) as caught:
            client_b.finish_exception(adm["request_id"], adm["owner"],
                                      adm["fencing_token"], "late")
        self.assertEqual(caught.exception.reason, "request_owner_lost")
        reclaimed = client_b.begin("rbx", "mint", "http-crash", FP, key_source="header",
                                   owner_instance="replica-b")
        self.assertEqual(reclaimed["outcome"], "new")
        self.assertTrue(reclaimed["recovered"])
        metrics = client_b.metrics()
        self.assertIn("thalamus_coordination_requests", metrics)
        self.assertIn('state="active"', metrics)
        self.assertIn("thalamus_coordination_exposure_micros", metrics)

    def test_blob_failure_between_put_and_commit_and_orphan_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fs = BlobStore("filesystem", tmp)
            store = CoordinationStore(DSN, blob_store=fs, clock=self.clock,
                                      response_retention_seconds=30)

            class FailAfterPut(BlobStore):
                def put(self, conn, request_id, data, expires_at, now=None):
                    super().put(conn, request_id, data, expires_at, now=now)
                    raise RuntimeError("simulated failure after blob write")

            failing = FailAfterPut("filesystem", tmp)
            store.blob_store = failing
            adm = store.begin("rbx", "mint", "blob-fail", FP, key_source="header")
            store.reserve_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                                  "att-fail", model="gpt-6-luna", reserved_micros=50)
            store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                        adm["fencing_token"], "att-fail")
            store.settle_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                                 "att-fail", 200, billing={"monitored_cost_micros": 9},
                                 provider_status=200)
            with self.assertRaises(RuntimeError):
                store.finish_request(adm["request_id"], adm["owner"],
                                     adm["fencing_token"], 200, "application/json",
                                     response_ciphertext=b"orphan-ciphertext")
            # Transaction rolled back: request still active, blob metadata gone,
            # but the filesystem object written before rollback is orphaned.
            self.assertEqual(store.lookup(adm["request_id"])["state"], "active")
            self.assertEqual(store.snapshot()["blobs"]["count"], 0)
            files = [p for p in (Path(tmp) / "objects").rglob("*") if p.is_file()]
            self.assertTrue(files)
            store.blob_store = BlobStore("filesystem", tmp)
            reconciled = store.reconcile_blob_storage()
            self.assertGreaterEqual(reconciled["orphan_files_removed"], 1)
            self.assertFalse(any(p.is_file() for p in (Path(tmp) / "objects").rglob("*")))
            finished = store.finish_request(
                adm["request_id"], adm["owner"], adm["fencing_token"], 200,
                "application/json", response_ciphertext=b"recovered-ciphertext")
            self.assertEqual(finished["state"], "completed")
            store.record_delivery(adm["request_id"], True)
            replay = store.begin("rbx", "mint", "blob-fail", FP, key_source="header")
            self.assertEqual(replay["outcome"], "replay")
            self.assertEqual(replay["response_ciphertext"], b"recovered-ciphertext")
            row = store.lookup(adm["request_id"])
            self.assertEqual(row["delivery_state"], "delivered")
            self.assertEqual(len(row["attempts"]), 1)
            # Simulate a record whose blob disappeared outside the service.
            for p in (Path(tmp) / "objects").rglob("*"):
                if p.is_file():
                    p.unlink()
            repaired = store.reconcile_blob_storage()
            self.assertEqual(repaired["dangling_responses_marked_no_replay"], 1)
            self.assertEqual(store.lookup(adm["request_id"])["state"],
                             "completed_no_replay")
            self.assertEqual(store.snapshot()["blobs"]["count"], 0)
            unavailable = store.begin("rbx", "mint", "blob-fail", FP,
                                      key_source="header")
            self.assertEqual(unavailable["outcome"], "replay_unavailable")
            self.assertEqual(len(store.lookup(adm["request_id"])["attempts"]), 1)
            # An orphan metadata row not referenced by a ledger is removed too.
            with store._connect() as conn:
                with conn.transaction():
                    conn.execute(
                        "INSERT INTO response_blobs(ref,request_id,backend,ciphertext,bytes,sha256,created_at,expires_at) "
                        "VALUES ('postgres:orphan',NULL,'postgres',%s,3,%s,%s,%s)",
                        (b"abc", "a" * 64, self.clock(), self.clock() + 60))
            repaired2 = store.reconcile_blob_storage()
            self.assertEqual(repaired2["orphan_metadata_removed"], 1)
            self.assertEqual(store.snapshot()["blobs"]["count"], 0)

    def test_filesystem_blob_deletion_is_deferred_until_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            fs = BlobStore("filesystem", tmp)
            store = CoordinationStore(DSN, blob_store=fs, clock=self.clock)
            adm = store.begin("rbx", "mint", "deferred-delete", FP, key_source="header")
            store.reserve_attempt(adm["request_id"], adm["owner"],
                                  adm["fencing_token"], "att-def",
                                  model="gpt-6-luna", reserved_micros=50)
            store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                        adm["fencing_token"], "att-def")
            store.settle_attempt(adm["request_id"], adm["owner"],
                                 adm["fencing_token"], "att-def", 200,
                                 billing={"monitored_cost_micros": 4},
                                 provider_status=200)
            store.finish_request(adm["request_id"], adm["owner"],
                                 adm["fencing_token"], 200, "application/json",
                                 response_ciphertext=b"keep-on-rollback")
            ref = store.lookup(adm["request_id"])["response_ref"]
            self.assertTrue(ref.startswith("filesystem:"))
            path = fs._path(ref.split(":", 1)[1])
            self.assertTrue(path.is_file())
            with store._connect() as conn:
                try:
                    with conn.transaction():
                        fs.delete(conn, ref)
                        raise RuntimeError("rollback deletion")
                except RuntimeError:
                    pass
            fs.discard_deletions()
            # DB rollback restored the metadata and the staged unlink was discarded.
            self.assertTrue(path.is_file())
            self.assertIsNotNone(store.lookup(adm["request_id"])["response_ref"])
            self.assertEqual(store.reconcile_blob_storage()["orphan_files_removed"], 0)

    def test_multi_tenant_isolation_and_exposure_caps_rows(self):
        store = CoordinationStore(DSN, blob_store=BlobStore("postgres"),
                                  clock=self.clock)
        store.set_exposure_caps({"*": {"limit_micros": 1000, "period": "month"},
                                 "tenant-a": {"limit_micros": 500, "period": "month"},
                                 "tenant-b": {"limit_micros": 1000, "period": "month"}})
        a = store.begin("tenant-a", "caue", "shared-key", FP, key_source="header")
        b = store.begin("tenant-b", "caue", "shared-key", FP, key_source="header")
        self.assertNotEqual(a["request_id"], b["request_id"])
        with self.assertRaises(CoordinationError) as caught:
            store.reserve_attempt(a["request_id"], a["owner"], a["fencing_token"],
                                  "att-cross", model="gpt-6-luna",
                                  reserved_micros=1, tenant="tenant-b")
        self.assertEqual(caught.exception.reason, "tenant_mismatch")
        self.assertFalse(store.lookup(a["request_id"])["attempts"])
        # A cap on tenant-b must not consume or block tenant-a's row lock.
        a_extra = store.begin("tenant-a", "caue", "shared-key-2", FP,
                              key_source="header")
        store.reserve_attempt(a["request_id"], a["owner"], a["fencing_token"],
                              "att", model="gpt-6-luna", reserved_micros=500)
        with self.assertRaises(CoordinationError) as caught:
            store.reserve_attempt(a_extra["request_id"], a_extra["owner"],
                                  a_extra["fencing_token"], "att", model="gpt-6-luna",
                                  reserved_micros=1)
        self.assertEqual(caught.exception.reason, "exposure_budget_denied")
        for adm, label in ((a, b"tenant-a-secret"), (b, b"tenant-b-secret")):
            if adm is b:
                store.reserve_attempt(adm["request_id"], adm["owner"],
                                      adm["fencing_token"], "att", model="gpt-6-luna",
                                      reserved_micros=500)
            store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                        adm["fencing_token"], "att")
            store.settle_attempt(adm["request_id"], adm["owner"],
                                 adm["fencing_token"], "att", 200,
                                 billing={"monitored_cost_micros": 40},
                                 provider_status=200)
            store.finish_request(adm["request_id"], adm["owner"],
                                 adm["fencing_token"], 200, "application/json",
                                 response_ciphertext=label)
        replay_a = store.begin("tenant-a", "caue", "shared-key", FP, key_source="header")
        replay_b = store.begin("tenant-b", "caue", "shared-key", FP, key_source="header")
        self.assertEqual(replay_a["response_ciphertext"], b"tenant-a-secret")
        self.assertEqual(replay_b["response_ciphertext"], b"tenant-b-secret")
        self.assertEqual(store.snapshot()["requests"].get("completed"), 2)

    def test_observability_latency_cost_and_exposure_metrics(self):
        store = CoordinationStore(DSN, blob_store=BlobStore("postgres"),
                                  clock=self.clock)
        server = make_server(store, port=0, token="metrics-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = CoordinationApiClient(f"http://127.0.0.1:{server.server_port}",
                                       "metrics-token")
        A = client.begin("rbx", "mint", "metric-key", FP, key_source="header")
        client.reserve_attempt(A["request_id"], A["owner"], A["fencing_token"],
                               "att-m", model="gpt-6-luna", reserved_micros=120)
        client.mark_dispatch_started(A["request_id"], A["owner"], A["fencing_token"],
                                     "att-m")
        client.settle_attempt(A["request_id"], A["owner"], A["fencing_token"],
                              "att-m", 200, billing={"monitored_cost_micros": 31},
                              provider_status=200)
        client.finish_request(A["request_id"], A["owner"], A["fencing_token"],
                              200, "application/json", response_ciphertext=b"metric")
        client.lookup(A["request_id"])
        text = client.metrics()
        self.assertIn("thalamus_coordination_ready 1", text)
        self.assertIn('path="/v1/requests/{id}"', text)
        self.assertNotIn(A["request_id"], text)
        self.assertIn("thalamus_coordination_exposure_micros 31", text)
        self.assertIn("thalamus_coordination_monitored_cost_micros 31", text)
        self.assertIn('thalamus_coordination_monitored_cost_by_model_micros{model="gpt-6-luna"} 31', text)
        self.assertIn("thalamus_coordination_http_request_duration_seconds_count", text)
        # Unknown outcome keeps exposure reserved but not monitored cost.
        B = client.begin("rbx", "mint", "metric-unknown", FP, key_source="header")
        client.reserve_attempt(B["request_id"], B["owner"], B["fencing_token"],
                               "att-u", model="gpt-6-luna", reserved_micros=200)
        client.mark_dispatch_started(B["request_id"], B["owner"], B["fencing_token"],
                                     "att-u")
        client.settle_attempt(B["request_id"], B["owner"], B["fencing_token"],
                              "att-u", 502, error=True, provider_status=502)
        client.finish_request(B["request_id"], B["owner"], B["fencing_token"],
                              502, "application/json")
        text = client.metrics()
        self.assertIn("thalamus_coordination_exposure_micros 231", text)
        self.assertIn("thalamus_coordination_monitored_cost_micros 31", text)

    def test_delivery_failure_after_completion_replay_no_duplicate_cost(self):
        store = CoordinationStore(DSN, blob_store=BlobStore("postgres"),
                                  clock=self.clock)
        adm = self._begin("deliver-after-commit")
        store.reserve_attempt(adm["request_id"], adm["owner"], adm["fencing_token"],
                              "att-d", model="gpt-6-luna", reserved_micros=300)
        store.mark_dispatch_started(adm["request_id"], adm["owner"],
                                    adm["fencing_token"], "att-d")
        store.settle_attempt(adm["request_id"], adm["owner"],
                             adm["fencing_token"], "att-d", 200,
                             billing={"monitored_cost_micros": 55},
                             provider_status=200)
        store.finish_request(adm["request_id"], adm["owner"],
                             adm["fencing_token"], 200, "application/json",
                             response_ciphertext=b"committed-ciphertext")
        # Crash/failure after finish commit and before client delivery: the
        # response exists, delivery is not marked, and no cost is invented.
        row = store.lookup(adm["request_id"])
        self.assertEqual(row["state"], "completed")
        self.assertEqual(row["delivery_state"], "not_delivered")
        self.assertEqual(store.snapshot()["monitored_cost_micros"], 55)
        replay = store.begin("rbx", "mint", "deliver-after-commit", FP,
                             key_source="header")
        self.assertEqual(replay["outcome"], "replay")
        self.assertEqual(replay["response_ciphertext"], b"committed-ciphertext")
        self.assertEqual(len(store.lookup(adm["request_id"])["attempts"]), 1)
        self.assertEqual(store.snapshot()["monitored_cost_micros"], 55)
        store.record_delivery(adm["request_id"], False)
        self.assertEqual(store.lookup(adm["request_id"])["delivery_state"], "interrupted")
        store.record_delivery(adm["request_id"], True, replayed=True)
        self.assertEqual(store.lookup(adm["request_id"])["delivery_state"], "delivered")
        # Delivery evidence is only valid for completed requests.
        active = self._begin("delivery-active")
        with self.assertRaises(CoordinationError) as caught:
            store.record_delivery(active["request_id"], True)
        self.assertEqual(caught.exception.reason, "request_not_completed")

    def test_migration_mismatch_rolls_back_and_cleans_blobs(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_path = Path(tmp) / "one.sqlite"
            ledger = RequestLedger(
                str(sqlite_path), response_key="cd" * 32, replay_enabled=True,
                response_retention_seconds=30, clock=self.clock)
            req = {"model": "gpt-6-luna", "input": "rollback"}
            fp = request_fingerprint("/responses", req)
            adm = ledger.begin("rbx", "mint", "explicit:rollback-1", fp,
                               key_source="header")
            ledger.reserve_attempt(adm.request_id, adm.owner, "rbx", "att-r",
                                   "gpt-6-luna", json.dumps(req).encode(), "route-r")
            ledger.mark_dispatch_started(adm.request_id, "att-r", adm.owner)
            ledger.settle_attempt(adm.request_id, "att-r", adm.owner, 200,
                                  {"monitored_cost_micros": 12}, provider_status=200)
            ledger.finish_result(adm.request_id, adm.owner,
                                 RouteResult(200, "application/json", b'{"id":"r"}'))
            fs_dir = Path(tmp) / "blobs"
            target = CoordinationStore(
                DSN, blob_store=BlobStore("filesystem", fs_dir), clock=self.clock,
                response_retention_seconds=30)
            with target._connect() as conn:
                with conn.transaction():
                    conn.execute("TRUNCATE request_attempts, request_ledger, "
                                 "response_blobs, coordination_instances, coord_leases, "
                                 "exposure_caps, circuits RESTART IDENTITY CASCADE")
            original_summary = migrate_sqlite._pg_summary

            def mismatched(conn):
                summary = dict(original_summary(conn))
                summary["exposure_micros"] = int(summary["exposure_micros"]) + 1
                return summary

            with mock.patch.object(migrate_sqlite, "_pg_summary", mismatched):
                with self.assertRaises(MigrationBlocked):
                    migrate(sqlite_path, target)
            self.assertIsNone(target.lookup(adm.request_id))
            snapshot = target.snapshot()
            self.assertEqual(snapshot["requests"], {})
            self.assertEqual(snapshot["blobs"]["count"], 0)
            self.assertFalse(any(p.is_file() for p in (fs_dir / "objects").rglob("*")))
            # A clean retry succeeds after the failed import rolled back fully.
            report = migrate(sqlite_path, target)
            self.assertTrue(report["reconciled"])
            self.assertEqual(target.lookup(adm.request_id)["state"], "completed")

    def test_sqlite_backfill_reconciles_and_preserves_replay(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_path = Path(tmp) / "routes.sqlite"
            ledger = RequestLedger(
                str(sqlite_path), response_key="ab" * 32, replay_enabled=True,
                response_retention_seconds=30, clock=self.clock)
            req = {"model": "gpt-6-luna", "input": "backfill replay"}
            fp = request_fingerprint("/responses", req)
            adm = ledger.begin("rbx", "mint", "explicit:backfill-1", fp,
                               key_source="header", user="user-a",
                               session_hash="e" * 64)
            ledger.reserve_attempt(adm.request_id, adm.owner, "rbx", "att-mig",
                                   "gpt-6-luna", json.dumps(req).encode(),
                                   "route-mig", route_class="general",
                                   classifier_source="rules", attempt_index=1)
            ledger.mark_dispatch_started(adm.request_id, "att-mig", adm.owner)
            ledger.settle_attempt(adm.request_id, "att-mig", adm.owner, 200,
                                  {"monitored_cost_micros": 42,
                                   "cost_basis": "test-tariff"},
                                  provider_status=200)
            self.assertEqual(ledger.finish_result(
                adm.request_id, adm.owner,
                RouteResult(200, "application/json", b'{"id":"resp_backfill"}')),
                "completed")
            ledger.record_delivery(adm.request_id, True)
            ledger.set_limits({"*": {"limit_micros": 1000000, "period": "month"}})
            with sqlite3.connect(sqlite_path) as raw:
                expected_cipher = raw.execute(
                    "SELECT response_enc FROM request_ledger WHERE request_id=?",
                    (adm.request_id,)).fetchone()[0]
            fs_dir = Path(tmp) / "blobs"
            target = CoordinationStore(
                DSN, blob_store=BlobStore("filesystem", fs_dir), clock=self.clock,
                response_retention_seconds=30)
            with target._connect() as conn:
                with conn.transaction():
                    conn.execute("TRUNCATE request_attempts, request_ledger, "
                                 "response_blobs, coordination_instances, coord_leases, "
                                 "exposure_caps, circuits RESTART IDENTITY CASCADE")
            import hashlib
            source_hash = hashlib.sha256(sqlite_path.read_bytes()).hexdigest()
            report = migrate(sqlite_path, target)
            self.assertEqual(hashlib.sha256(sqlite_path.read_bytes()).hexdigest(), source_hash)
            self.assertTrue(report["reconciled"])
            self.assertEqual(report["mismatches"], [])
            self.assertEqual(report["source"]["summary"]["exposure_micros"], 42)
            row = target.lookup(adm.request_id)
            self.assertEqual(row["state"], "completed")
            self.assertEqual(row["delivery_state"], "delivered")
            self.assertEqual(row["attempts"][0]["actual_micros"], 42)
            replay = target.begin(
                "rbx", "mint", "explicit:backfill-1", fp, key_source="header",
                user="user-a", session_hash="e" * 64)
            self.assertEqual(replay["outcome"], "replay")
            self.assertEqual(bytes(replay["response_ciphertext"]), bytes(expected_cipher))
            # Active source requests block a backfill until drained/frozen.
            active_db = Path(tmp) / "active.sqlite"
            active_ledger = RequestLedger(str(active_db), clock=self.clock)
            active_ledger.begin("rbx", "mint", "explicit:active-1", fp,
                                key_source="header")
            with self.assertRaises(MigrationBlocked):
                migrate(active_db, target)

    def test_http_concurrent_wait_retry(self):
        store = CoordinationStore(
            DSN, blob_store=BlobStore("postgres"), clock=self.clock)
        server = make_server(store, port=0, token=None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = CoordinationApiClient(f"http://127.0.0.1:{server.server_port}", timeout=10)
        first = client.begin("rbx", "mint", "http-wait", FP, key_source="header")
        outcome = {}

        def waiting():
            outcome.update(client.begin("rbx", "mint", "http-wait", FP,
                                        key_source="header", wait_seconds=3))

        t = threading.Thread(target=waiting)
        t.start()
        time.sleep(0.15)
        client.reserve_attempt(first["request_id"], first["owner"],
                               first["fencing_token"], "att", model="gpt-6-luna",
                               reserved_micros=10)
        client.mark_dispatch_started(first["request_id"], first["owner"],
                                     first["fencing_token"], "att")
        client.settle_attempt(first["request_id"], first["owner"],
                              first["fencing_token"], "att", 200,
                              billing={"monitored_cost_micros": 3}, provider_status=200)
        client.finish_request(first["request_id"], first["owner"],
                              first["fencing_token"], 200, "application/json",
                              response_ciphertext=b"wait")
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertEqual(outcome["outcome"], "replay")
        self.assertEqual(outcome["response_ciphertext"], b"wait")


if __name__ == "__main__":
    unittest.main()
