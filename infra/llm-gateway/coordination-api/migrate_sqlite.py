#!/usr/bin/env python3
"""Backfill a frozen/hardened SQLite ledger into PostgreSQL (Phase 1).

Reads the SQLite database read-only, refuses active requests (freeze first),
copies ledger/attempts/exposure caps and replay ciphertext blobs into the
PostgreSQL coordination schema + configured blob store, then reconciles
counts/states/sums and emits a redacted report. Never mutates SQLite.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys

from blob_store import BlobStore
from service import CoordinationError, CoordinationStore


class MigrationBlocked(Exception):
    pass


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _sqlite_summary(conn):
    ledger = conn.execute(
        "SELECT state,delivery_state,COUNT(*) FROM request_ledger "
        "GROUP BY state,delivery_state").fetchall()
    attempts = conn.execute(
        "SELECT settlement_state,COUNT(*),COALESCE(SUM(actual_micros),0),"
        "COALESCE(SUM(reserved_micros),0) FROM request_attempts "
        "GROUP BY settlement_state").fetchall()
    responses = conn.execute(
        "SELECT COUNT(*),COALESCE(SUM(LENGTH(response_enc)),0) FROM request_ledger "
        "WHERE response_enc IS NOT NULL AND response_stored=1").fetchone()
    exposure = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN settlement_state='settled' "
        "THEN COALESCE(actual_micros,0) "
        "WHEN settlement_state IN ('reserved','unknown') "
        "THEN COALESCE(reserved_micros,0) ELSE 0 END),0) FROM request_attempts").fetchone()[0]
    return {
        "requests": int(conn.execute("SELECT COUNT(*) FROM request_ledger").fetchone()[0]),
        "requests_by_state_delivery": {f"{s}:{d}": int(n) for s, d, n in ledger},
        "attempts": int(conn.execute("SELECT COUNT(*) FROM request_attempts").fetchone()[0]),
        "attempts_by_settlement": {
            s: {"count": int(n), "actual_micros": int(actual or 0),
                "reserved_micros": int(reserved or 0)}
            for s, n, actual, reserved in attempts},
        "responses": {"count": int(responses[0] or 0), "bytes": int(responses[1] or 0)},
        "exposure_micros": int(exposure or 0),
    }


def _pg_summary(conn):
    ledger = conn.execute(
        "SELECT state,delivery_state,COUNT(*) AS n FROM request_ledger "
        "GROUP BY state,delivery_state").fetchall()
    attempts = conn.execute(
        "SELECT settlement_state,COUNT(*) AS n,COALESCE(SUM(actual_micros),0) AS actual,"
        "COALESCE(SUM(reserved_micros),0) AS reserved FROM request_attempts "
        "GROUP BY settlement_state").fetchall()
    responses = conn.execute(
        "SELECT COUNT(*) AS n,COALESCE(SUM(bytes),0) AS b FROM response_blobs").fetchone()
    exposure = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN settlement_state='settled' "
        "THEN COALESCE(actual_micros,0) "
        "WHEN settlement_state IN ('reserved','unknown') "
        "THEN COALESCE(reserved_micros,0) ELSE 0 END),0) AS e FROM request_attempts").fetchone()
    return {
        "requests": int(conn.execute("SELECT COUNT(*) AS n FROM request_ledger").fetchone()["n"]),
        "requests_by_state_delivery": {
            f"{r['state']}:{r['delivery_state']}": int(r["n"]) for r in ledger},
        "attempts": int(conn.execute("SELECT COUNT(*) AS n FROM request_attempts").fetchone()["n"]),
        "attempts_by_settlement": {
            r["settlement_state"]: {"count": int(r["n"]),
                                    "actual_micros": int(r["actual"] or 0),
                                    "reserved_micros": int(r["reserved"] or 0)}
            for r in attempts},
        "responses": {"count": int(responses["n"] or 0), "bytes": int(responses["b"] or 0)},
        "exposure_micros": int(exposure["e"] or 0),
    }


def migrate(sqlite_path, store, *, allow_active=False):
    sqlite_path = Path(sqlite_path)
    if not sqlite_path.is_file():
        raise FileNotFoundError(sqlite_path)
    source = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True, timeout=5.0)
    source.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in source.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = {"request_ledger", "request_attempts"} - tables
        if missing:
            raise ValueError("unsupported SQLite schema; missing " + ", ".join(sorted(missing)))
        ledger_cols = _columns(source, "request_ledger")
        attempt_cols = _columns(source, "request_attempts")
        active = [row[0] for row in source.execute(
            "SELECT request_id FROM request_ledger WHERE state='active'").fetchall()]
        if active and not allow_active:
            raise MigrationBlocked(
                f"active requests present ({len(active)}); drain/freeze and reconcile before backfill")
        source_summary = _sqlite_summary(source)
        rows = source.execute("SELECT * FROM request_ledger ORDER BY created_at, request_id").fetchall()
        attempt_rows = source.execute(
            "SELECT * FROM request_attempts ORDER BY reserved_at, attempt_id").fetchall()
        caps = []
        if "exposure_limits" in tables:
            caps = source.execute(
                "SELECT scope,limit_micros,currency,period FROM exposure_limits ORDER BY scope").fetchall()
    finally:
        source.close()

    store.apply_schema()
    now = store.clock()
    try:
        with store._connect() as conn:
            # One transaction covers import + reconciliation: any mismatch
            # rolls back the entire target so a failed backfill is retryable.
            with conn.transaction():
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('thalamus_backfill'))")
                existing = conn.execute(
                    "SELECT COUNT(*) AS n FROM request_ledger").fetchone()["n"]
                if int(existing) != 0:
                    raise MigrationBlocked("target request_ledger is not empty")
                for cap in caps:
                    conn.execute(
                        "INSERT INTO exposure_caps(scope,limit_micros,currency,period) "
                        "VALUES (%s,%s,%s,%s) ON CONFLICT(scope) DO UPDATE SET "
                        "limit_micros=EXCLUDED.limit_micros, currency=EXCLUDED.currency, "
                        "period=EXCLUDED.period",
                        (cap["scope"], cap["limit_micros"], cap["currency"], cap["period"]))
                for row in rows:
                    response_ref = response_size = None
                    response_stored = int(row["response_stored"] or 0)
                    if (response_stored and "response_enc" in row.keys()
                            and row["response_enc"] is not None):
                        ref, size, digest = store.blob_store.put(
                            conn, row["request_id"], bytes(row["response_enc"]),
                            row["response_expires"], now=now)
                        response_ref, response_size = ref, size
                    else:
                        response_stored = 0
                    fencing = store._next_fencing(conn)
                    def col(name, default=None):
                        return row[name] if name in row.keys() else default
                    conn.execute(
                        "INSERT INTO request_ledger(request_id,tenant,client,user_label,"
                        "session_hash,key_source,fingerprint,state,owner,owner_instance,"
                        "fencing_token,lease_expires,route_id,final_status,final_reason,"
                        "final_provider_status,response_status,response_kind,response_ref,"
                        "response_size,response_expires,response_stored,dispatch_started,"
                        "delivered_at,delivery_state,delivery_attempts,created_at,updated_at,"
                        "completed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                        "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (row["request_id"], row["tenant"], row["client"],
                         col("user_label"), col("session_hash"),
                         row["key_source"], row["fingerprint"], row["state"],
                         col("owner") if row["state"] == "active" and allow_active else None,
                         None, fencing, col("lease_expires") if allow_active else None,
                         col("route_id"), row["final_status"], row["final_reason"],
                         row["final_provider_status"], row["response_status"],
                         col("response_kind"), response_ref, response_size,
                         row["response_expires"] if response_stored else None,
                         response_stored, int(row["dispatch_started"] or 0),
                         col("delivered_at"), col("delivery_state") or "unknown",
                         int(col("delivery_attempts") or 0), row["created_at"],
                         row["updated_at"], row["completed_at"]))
                for row in attempt_rows:
                    def acol(name, default=None):
                        return row[name] if name in row.keys() else default
                    cost_json = acol("cost_json")
                    conn.execute(
                        "INSERT INTO request_attempts(request_id,attempt_id,tenant,model,"
                        "route_id,route_class,classifier_source,attempt_index,state,"
                        "dispatch_started,dispatch_at,released_at,provider_status,outcome,"
                        "reserved_micros,currency,pricing_basis,reserved_at,settlement_state,"
                        "actual_micros,settlement_basis,cost_json,updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)",
                        (row["request_id"], row["attempt_id"], row["tenant"],
                         acol("model"), acol("route_id"), acol("route_class"),
                         acol("classifier_source"), acol("attempt_index"), row["state"],
                         int(row["dispatch_started"] or 0), acol("dispatch_at"),
                         acol("released_at"), row["provider_status"], row["outcome"],
                         row["reserved_micros"], row["currency"], acol("pricing_basis"),
                         row["reserved_at"], row["settlement_state"], row["actual_micros"],
                         acol("settlement_basis"), cost_json, row["updated_at"]))
                target_summary = _pg_summary(conn)
                mismatches = []
                for field in ("requests", "requests_by_state_delivery", "attempts",
                              "attempts_by_settlement", "exposure_micros"):
                    if source_summary[field] != target_summary[field]:
                        mismatches.append({"field": field,
                                           "sqlite": source_summary[field],
                                           "postgres": target_summary[field]})
                if source_summary["responses"] != target_summary["responses"]:
                    mismatches.append({"field": "responses",
                                       "sqlite": source_summary["responses"],
                                       "postgres": target_summary["responses"]})
                if mismatches:
                    raise MigrationBlocked(
                        "reconciliation mismatch: " + json.dumps(mismatches))
        store.blob_store.mark_committed()
    except BaseException:
        store.blob_store.cleanup_created()
        raise
    report = {
        "schema": "rbx.thalamus.sqlite-to-postgres-migration.v1",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": {"sqlite": str(sqlite_path), "summary": source_summary},
        "target": {"postgres": "configured", "summary": target_summary},
        "reconciled": True,
        "mismatches": [],
    }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", required=True)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--blob-backend", default="filesystem",
                        choices=("postgres", "filesystem"))
    parser.add_argument("--blob-dir")
    parser.add_argument("--report")
    parser.add_argument("--allow-active", action="store_true")
    args = parser.parse_args(argv)
    store = CoordinationStore(
        args.database_url,
        blob_store=BlobStore(args.blob_backend, args.blob_dir))
    try:
        report = migrate(args.sqlite, store, allow_active=args.allow_active)
    except (OSError, ValueError, CoordinationError, MigrationBlocked) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2) + "\n"
    if args.report:
        Path(args.report).write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
