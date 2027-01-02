#!/usr/bin/env python3
"""Export redacted Thalamus ledger cost, delivery and audit evidence.

Reads the desktop bridge affinity SQLite ledger in read-only mode and emits a
versioned JSON document. Follows ADR-0031 vocabulary strictly:

- monitored_cost_micros: settled operational usage priced by the dated tariff
- billed_cost_micros: null (no provider invoice/charge evidence in this DB)
- reconciled_cost_micros / billing_variance_micros / paid_amount_micros: null
- exposure caps are reported as exposure caps, never as budget authorization

The ledger stores hashed request identifiers, not prompts, headers or raw
session IDs. Attribution is available by tenant, client, model and request;
session/task attribution requires a separate authorized correlation source.
No prompt, response body, token or secret is exported.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys

SCHEMA = "rbx.finops.thalamus-operational-ledger.v1"
DEFAULT_ANOMALY_THRESHOLD_MICROS = 100_000
PROVIDER_BY_MODEL = {
    "deepseek-flash": "deepseek",
    "gpt-6-luna": "openai",
    "mistral-5-nano": "mistral",
}


def _provider_for_model(model):
    return PROVIDER_BY_MODEL.get(model or "", "unknown")


OBSERVED_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "cached_input_tokens",
    "cache_write_tokens", "total_tokens", "reasoning_tokens",
)
OBSERVED_METADATA_FIELDS = (
    "cost_basis", "monitored_cost_tariff", "attempt_outcome",
    "classifier_result",
)


def _observed_usage(raw):
    """Whitelist token/cache metadata from attempt cost_json; never content."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(doc, dict):
        return None
    result = {}
    for field in OBSERVED_USAGE_FIELDS:
        value = doc.get(field)
        if type(value) is int and value >= 0:
            result[field] = value
    for field in OBSERVED_METADATA_FIELDS:
        value = doc.get(field)
        if isinstance(value, str) and len(value) <= 120:
            result[field] = value
    return result or None


def _period_start(period, now):
    if period == "total":
        return 0.0
    if period == "day":
        return now - (now % 86400)
    if period == "month":
        current = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
        start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp()
    raise ValueError("unsupported exposure cap period")

LEDGER_REQUIRED = {
    "request_id", "tenant", "client", "key_source", "state",
    "final_status", "final_reason", "final_provider_status",
    "response_stored", "dispatch_started", "created_at", "updated_at",
    "completed_at",
}
ATTEMPT_REQUIRED = {
    "request_id", "attempt_id", "tenant", "model", "route_id", "state",
    "dispatch_started", "provider_status", "outcome", "reserved_micros",
    "currency", "pricing_basis", "reserved_at", "settlement_state",
    "actual_micros", "settlement_basis", "updated_at",
}


def _timestamp(value):
    if value is None:
        return None
    try:
        return dt.datetime.fromtimestamp(
            float(value), dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return None


def _parse_time(value, name):
    if value is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid {name} timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def export(db_path, *, since=None, until=None,
           anomaly_threshold_micros=DEFAULT_ANOMALY_THRESHOLD_MICROS,
           now=None):
    path = Path(db_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Thalamus ledger database not found: {path}")
    since_ts = _parse_time(since, "since")
    until_ts = _parse_time(until, "until")
    if type(anomaly_threshold_micros) is not int or anomaly_threshold_micros < 0:
        raise ValueError("anomaly threshold must be a non-negative integer")

    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        required_tables = {"request_ledger", "request_attempts"}
        missing_tables = sorted(required_tables - tables)
        if missing_tables:
            raise ValueError(
                "unsupported Thalamus ledger schema; missing tables: "
                + ", ".join(missing_tables))
        ledger_columns = _columns(conn, "request_ledger")
        attempt_columns = _columns(conn, "request_attempts")
        missing_ledger = sorted(LEDGER_REQUIRED - ledger_columns)
        missing_attempts = sorted(ATTEMPT_REQUIRED - attempt_columns)
        if missing_ledger or missing_attempts:
            details = []
            if missing_ledger:
                details.append("request_ledger: " + ", ".join(missing_ledger))
            if missing_attempts:
                details.append("request_attempts: " + ", ".join(missing_attempts))
            raise ValueError("unsupported Thalamus ledger schema; missing "
                             + "; ".join(details))
        delivery_available = {
            "delivery_state": "delivery_state" in ledger_columns,
            "delivery_attempts": "delivery_attempts" in ledger_columns,
            "delivered_at": "delivered_at" in ledger_columns,
        }
        ledger_optional = (
            "user_label", "session_hash", "delivery_state",
            "delivery_attempts", "delivered_at")
        ledger_optional_select = ", ".join(
            name if name in ledger_columns else f"NULL AS {name}"
            for name in ledger_optional)
        attempt_optional = ("route_class", "classifier_source", "attempt_index")
        attempt_optional_select = ", ".join(
            name if name in attempt_columns else f"NULL AS {name}"
            for name in attempt_optional)
        clauses = []
        params = []
        if since_ts is not None:
            clauses.append("created_at >= ?")
            params.append(since_ts)
        if until_ts is not None:
            clauses.append("created_at < ?")
            params.append(until_ts)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        ledger_rows = conn.execute(
            "SELECT request_id, tenant, client, key_source, state, final_status, "
            "final_reason, final_provider_status, response_stored, dispatch_started, "
            f"created_at, updated_at, completed_at, {ledger_optional_select} "
            f"FROM request_ledger{where} ORDER BY created_at, request_id", params).fetchall()
        request_ids = [row[0] for row in ledger_rows]
        attempts_by_request = {request_id: [] for request_id in request_ids}
        if request_ids:
            placeholders = ",".join("?" for _ in request_ids)
            attempt_rows = conn.execute(
                "SELECT request_id, attempt_id, tenant, model, route_id, state, "
                "dispatch_started, provider_status, outcome, reserved_micros, currency, "
                "pricing_basis, reserved_at, settlement_state, actual_micros, "
                f"settlement_basis, updated_at, {attempt_optional_select}, cost_json "
                "FROM request_attempts "
                f"WHERE request_id IN ({placeholders}) ORDER BY reserved_at, attempt_id",
                request_ids).fetchall()
            for row in attempt_rows:
                attempts_by_request[row[0]].append(row)
        exposure_caps = []
        reference_ts = (until_ts if until_ts is not None
                        else dt.datetime.now(dt.timezone.utc).timestamp())
        if "exposure_limits" in tables:
            for scope, limit_micros, currency, period in conn.execute(
                    "SELECT scope, limit_micros, currency, period "
                    "FROM exposure_limits ORDER BY scope"):
                window_start = _period_start(period, reference_ts)
                params = [window_start]
                tenant_clause = ""
                if scope != "*":
                    tenant_clause = " AND tenant=?"
                    params.append(scope)
                used_row = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN settlement_state='settled' "
                    "THEN COALESCE(actual_micros,0) "
                    "WHEN settlement_state IN ('reserved','unknown') "
                    "THEN COALESCE(reserved_micros,0) ELSE 0 END),0) "
                    "FROM request_attempts WHERE "
                    "((settlement_state IN ('reserved','unknown')) OR reserved_at >= ?)"
                    + tenant_clause, params).fetchone()
                used = int(used_row[0] or 0)
                limit_value = int(limit_micros or 0)
                exposure_caps.append({
                    "scope": scope,
                    "exposure_cap_micros": limit_value,
                    "used_micros": used,
                    "utilization_ratio": (used / limit_value) if limit_value else None,
                    "window_start": _timestamp(window_start),
                    "currency": currency,
                    "period": period,
                    "kind": "exposure_cap_not_budget_authorization",
                })

    records = []
    anomalies = []
    states = {}
    delivery_states = {}
    by_tenant_client_model = {}
    by_tenant_provider_model = {}
    by_tenant = {}
    by_tenant_user = {}
    by_session_task = {}
    monitored_total = 0
    attempt_count_total = 0
    fallback_requests = 0
    retry_requests = 0
    requests_with_cost = 0
    requests_without_cost = 0
    unknown_outcome_requests = 0
    completed_not_delivered = 0
    delivery_attempts_total = 0
    estimated_replay_requests = 0
    estimated_replay_deliveries = 0
    estimated_replay_avoided_micros = 0
    estimated_replay_unpriced = 0
    classifier_attempts = 0
    classifier_monitored_cost_micros = 0
    classifier_by_model = {}
    execution_attempts_by_source = {}
    execution_cost_by_source = {}

    for row in ledger_rows:
        (request_id, tenant, client, key_source, state, final_status,
         final_reason, final_provider_status, response_stored, dispatch_started,
         created_at, updated_at, completed_at, user_label, session_hash,
         delivery_state, delivery_attempts, delivered_at) = row
        delivery_state = delivery_state if delivery_available["delivery_state"] else "unknown"
        delivery_attempts = delivery_attempts if delivery_available["delivery_attempts"] else None
        delivered_at = delivered_at if delivery_available["delivered_at"] else None
        states[state] = states.get(state, 0) + 1
        delivery_states[delivery_state] = delivery_states.get(delivery_state, 0) + 1
        attempts = []
        models = set()
        for attempt in attempts_by_request.get(request_id, []):
            (_, attempt_id, attempt_tenant, model, route_id, attempt_state,
             attempt_dispatch_started, provider_status, outcome, reserved_micros,
             currency, pricing_basis, reserved_at, settlement_state, actual_micros,
             settlement_basis, attempt_updated_at, route_class,
             classifier_source, attempt_index, attempt_cost_json) = attempt
            models.add(model or "unknown")
            provider = _provider_for_model(model)
            attempts.append({
                "attempt_id": attempt_id,
                "model": model,
                "provider": provider,
                "route_id": route_id,
                "route_class": route_class,
                "classifier_source": classifier_source,
                "attempt_index": attempt_index,
                "state": attempt_state,
                "dispatch_started": bool(attempt_dispatch_started),
                "provider_status": provider_status,
                "outcome": outcome,
                "reserved_micros": reserved_micros,
                "currency": currency,
                "pricing_basis": pricing_basis,
                "reserved_at": _timestamp(reserved_at),
                "settlement_state": settlement_state,
                "monitored_cost_micros": actual_micros,
                "settlement_basis": settlement_basis,
                "observed_usage": _observed_usage(attempt_cost_json),
                "updated_at": _timestamp(attempt_updated_at),
            })
        attempt_count = len(attempts)
        attempt_count_total += attempt_count
        models_sorted = sorted(models)
        fallback = len(models_sorted) > 1
        retry = attempt_count > 1
        if fallback:
            fallback_requests += 1
        if retry:
            retry_requests += 1
        request_cost = 0
        request_has_cost = False
        for attempt in attempts:
            actual = attempt["monitored_cost_micros"]
            if type(actual) is int and actual >= 0:
                request_cost += actual
                request_has_cost = True
                monitored_total += actual
        # Count reserved exposure exactly once per unsettled attempt.
        unsettled_reserved = sum(
            attempt["reserved_micros"] for attempt in attempts
            if attempt["settlement_state"] in ("reserved", "unknown")
            and type(attempt["reserved_micros"]) is int
            and attempt["reserved_micros"] >= 0)
        if request_has_cost:
            requests_with_cost += 1
        else:
            requests_without_cost += 1
        if delivery_attempts is not None:
            delivery_attempts_total += int(delivery_attempts)
            extra_deliveries = max(int(delivery_attempts) - 1, 0)
        else:
            extra_deliveries = 0
        replay_cost_basis = request_cost if request_has_cost else unsettled_reserved
        replay_avoided = extra_deliveries * replay_cost_basis if extra_deliveries else 0
        if extra_deliveries:
            estimated_replay_requests += 1
            estimated_replay_deliveries += extra_deliveries
            estimated_replay_avoided_micros += replay_avoided
            if not request_has_cost and not unsettled_reserved:
                estimated_replay_unpriced += 1
        if state in ("outcome_unknown", "reconciled_unavailable"):
            unknown_outcome_requests += 1
        completed = state in ("completed", "completed_no_replay")
        not_delivered = completed and delivery_state in ("not_delivered", "interrupted")
        if not_delivered:
            completed_not_delivered += 1
        record = {
            "request_id": request_id,
            "tenant": tenant,
            "client": client,
            "user_label": user_label,
            "session_hash": session_hash,
            "key_source": key_source,
            "state": state,
            "final_status": final_status,
            "final_reason": final_reason,
            "final_provider_status": final_provider_status,
            "response_stored": bool(response_stored),
            "dispatch_started": bool(dispatch_started),
            "delivery_state": delivery_state,
            "delivery_attempts": delivery_attempts,
            "estimated_replay_attempts": extra_deliveries,
            "estimated_replay_avoided_monitored_cost_micros": replay_avoided,
            "delivered_at": _timestamp(delivered_at),
            "created_at": _timestamp(created_at),
            "updated_at": _timestamp(updated_at),
            "completed_at": _timestamp(completed_at),
            "attempt_count": attempt_count,
            "models": models_sorted,
            "fallback": fallback,
            "retry": retry,
            "monitored_cost_micros": request_cost if request_has_cost else None,
            "monitored_cost_currency": "USD" if request_has_cost else None,
            "reserved_exposure_micros": unsettled_reserved or None,
            "attempts": attempts,
        }
        records.append(record)
        # Per-model attempt aggregation preserves the true cost of every
        # attempt (including failed/fallback attempts).
        for attempt in attempts:
            provider = attempt["provider"]
            key = (tenant, client, attempt["model"] or "unknown")
            bucket = by_tenant_client_model.setdefault(key, {
                "tenant": tenant, "client": client, "model": attempt["model"] or "unknown",
                "provider": provider,
                "attempts": 0, "requests": set(), "completed_attempts": 0,
                "rejected_attempts": 0, "unknown_attempts": 0,
                "monitored_cost_micros": 0, "reserved_exposure_micros": 0,
            })
            bucket["attempts"] += 1
            bucket["requests"].add(request_id)
            if attempt["state"] == "completed":
                bucket["completed_attempts"] += 1
            elif attempt["state"] == "rejected":
                bucket["rejected_attempts"] += 1
            elif attempt["state"] == "outcome_unknown":
                bucket["unknown_attempts"] += 1
            actual = attempt["monitored_cost_micros"]
            if type(actual) is int and actual >= 0:
                bucket["monitored_cost_micros"] += actual
            if attempt["settlement_state"] in ("reserved", "unknown"):
                amount = attempt["reserved_micros"]
                if type(amount) is int and amount >= 0:
                    bucket["reserved_exposure_micros"] += amount
            task_key = (tenant, client, user_label, session_hash,
                        attempt["route_class"] or "unknown")
            provider_key = (tenant, provider, attempt["model"] or "unknown")
            provider_bucket = by_tenant_provider_model.setdefault(provider_key, {
                "tenant": tenant, "provider": provider,
                "model": attempt["model"] or "unknown",
                "attempts": 0, "requests": set(), "completed_attempts": 0,
                "rejected_attempts": 0, "unknown_attempts": 0,
                "monitored_cost_micros": 0, "reserved_exposure_micros": 0,
            })
            provider_bucket["attempts"] += 1
            provider_bucket["requests"].add(request_id)
            if attempt["state"] == "completed":
                provider_bucket["completed_attempts"] += 1
            elif attempt["state"] == "rejected":
                provider_bucket["rejected_attempts"] += 1
            elif attempt["state"] == "outcome_unknown":
                provider_bucket["unknown_attempts"] += 1
            if type(actual) is int and actual >= 0:
                provider_bucket["monitored_cost_micros"] += actual
            if attempt["settlement_state"] in ("reserved", "unknown"):
                amount = attempt["reserved_micros"]
                if type(amount) is int and amount >= 0:
                    provider_bucket["reserved_exposure_micros"] += amount
            if attempt["route_class"] == "classifier":
                classifier_attempts += 1
                if type(actual) is int and actual >= 0:
                    classifier_monitored_cost_micros += actual
                cm = classifier_by_model.setdefault(attempt["model"] or "unknown", {
                    "model": attempt["model"] or "unknown", "attempts": 0,
                    "monitored_cost_micros": 0,
                })
                cm["attempts"] += 1
                if type(actual) is int and actual >= 0:
                    cm["monitored_cost_micros"] += actual
            else:
                source_label = attempt["classifier_source"] or "unknown"
                execution_attempts_by_source[source_label] = (
                    execution_attempts_by_source.get(source_label, 0) + 1)
                if type(actual) is int and actual >= 0:
                    execution_cost_by_source[source_label] = (
                        execution_cost_by_source.get(source_label, 0) + actual)
            task_bucket = by_session_task.setdefault(task_key, {
                "tenant": tenant, "client": client, "user_label": user_label,
                "session_hash": session_hash,
                "route_class": attempt["route_class"] or "unknown",
                "attempts": 0, "requests": set(), "models": set(),
                "monitored_cost_micros": 0, "reserved_exposure_micros": 0,
            })
            task_bucket["attempts"] += 1
            task_bucket["requests"].add(request_id)
            task_bucket["models"].add(attempt["model"] or "unknown")
            if type(actual) is int and actual >= 0:
                task_bucket["monitored_cost_micros"] += actual
            if attempt["settlement_state"] in ("reserved", "unknown"):
                amount = attempt["reserved_micros"]
                if type(amount) is int and amount >= 0:
                    task_bucket["reserved_exposure_micros"] += amount
        tenant_bucket = by_tenant.setdefault(tenant, {
            "tenant": tenant, "requests": 0, "monitored_cost_micros": 0,
            "reserved_exposure_micros": 0, "completed_not_delivered": 0,
            "unknown_outcome_requests": 0,
        })
        tenant_bucket["requests"] += 1
        tenant_bucket["monitored_cost_micros"] += request_cost
        tenant_bucket["reserved_exposure_micros"] += unsettled_reserved
        if not_delivered:
            tenant_bucket["completed_not_delivered"] += 1
        if state in ("outcome_unknown", "reconciled_unavailable"):
            tenant_bucket["unknown_outcome_requests"] += 1
        user_bucket = by_tenant_user.setdefault((tenant, client, user_label), {
            "tenant": tenant, "client": client, "user_label": user_label,
            "requests": 0, "monitored_cost_micros": 0, "reserved_exposure_micros": 0,
            "completed_not_delivered": 0, "unknown_outcome_requests": 0,
        })
        user_bucket["requests"] += 1
        user_bucket["monitored_cost_micros"] += request_cost
        user_bucket["reserved_exposure_micros"] += unsettled_reserved
        if not_delivered:
            user_bucket["completed_not_delivered"] += 1
        if state in ("outcome_unknown", "reconciled_unavailable"):
            user_bucket["unknown_outcome_requests"] += 1

        if (request_has_cost and request_cost >= anomaly_threshold_micros):
            anomalies.append({"kind": "monitored_cost_above_threshold",
                              "request_id": request_id, "tenant": tenant,
                              "value_micros": request_cost,
                              "threshold_micros": anomaly_threshold_micros})
        if state in ("outcome_unknown", "reconciled_unavailable"):
            anomalies.append({"kind": "unknown_outcome", "request_id": request_id,
                              "tenant": tenant})
        if not_delivered:
            anomalies.append({"kind": "completed_not_delivered", "request_id": request_id,
                              "tenant": tenant, "delivery_state": delivery_state})
        if unsettled_reserved > 0 and state != "active":
            anomalies.append({"kind": "unresolved_exposure", "request_id": request_id,
                              "tenant": tenant,
                              "reserved_micros": unsettled_reserved})
        if state in ("completed", "completed_no_replay") and not request_has_cost:
            anomalies.append({"kind": "monitored_cost_unavailable",
                              "request_id": request_id, "tenant": tenant})

    for bucket in list(by_tenant_client_model.values()):
        bucket["requests"] = len(bucket["requests"])
    for bucket in list(by_tenant_provider_model.values()):
        bucket["requests"] = len(bucket["requests"])
    for bucket in list(by_session_task.values()):
        bucket["requests"] = len(bucket["requests"])
        bucket["models"] = sorted(bucket["models"])
    generated = now or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    # Normalize total reserved exposure from per-attempt unsettled values.
    reserved_total = sum(
        attempt["reserved_micros"] for record in records for attempt in record["attempts"]
        if attempt["settlement_state"] in ("reserved", "unknown")
        and type(attempt["reserved_micros"]) is int and attempt["reserved_micros"] >= 0)
    return {
        "schema": SCHEMA,
        "generated_at": generated,
        "source": {
            "system": "thalamus-desktop-ledger",
            "read_only": True,
            "privacy": "hashed request identifiers/session hashes and operational metadata only; no prompts, responses, headers, tokens or secrets",
            "session_attribution": "session_hash is sha256(tenant + conversation scope); raw thread/session headers are not stored; user_label, route_class and classifier_source attribute user/task/model where recorded",
            "currency": "USD",
        },
        "measures": {
            "budget_limit_micros": None,
            "budget_limit_reason": "authorized budgets live in governance/policy, not this ledger",
            "budget_reservation_micros": None,
            "exposure_caps": exposure_caps,
            "monitored_cost_micros": "settled operational tariff-priced usage",
            "billed_cost_micros": None,
            "billed_cost_reason": "no provider billing evidence in this database",
            "reconciled_cost_micros": None,
            "billing_variance_micros": None,
            "paid_amount_micros": None,
            "reconciliation_status": "unreconciled",
        },
        "summary": {
            "requests": len(records),
            "attempts": attempt_count_total,
            "requests_by_state": states,
            "requests_by_delivery_state": delivery_states,
            "requests_with_monitored_cost": requests_with_cost,
            "requests_without_monitored_cost": requests_without_cost,
            "monitored_cost_micros_total": monitored_total,
            "monitored_cost_currency": "USD",
            "reserved_exposure_micros_total": reserved_total,
            "fallback_requests": fallback_requests,
            "retry_requests": retry_requests,
            "unknown_outcome_requests": unknown_outcome_requests,
            "completed_not_delivered_requests": completed_not_delivered,
            "delivery_attempts_total": delivery_attempts_total,
            "estimated_replay_requests": estimated_replay_requests,
            "estimated_replay_deliveries": estimated_replay_deliveries,
            "estimated_replay_avoided_monitored_cost_micros": estimated_replay_avoided_micros,
            "estimated_replay_unpriced_requests": estimated_replay_unpriced,
            "estimated_replay_cost_basis": "extra delivery attempts beyond the first multiplied by original request monitored or unresolved reserved cost; estimate only, never billed/reconciled cost",
            "classifier_attempts": classifier_attempts,
            "classifier_monitored_cost_micros": classifier_monitored_cost_micros,
            "classifier_cost_share_of_monitored": (
                (classifier_monitored_cost_micros / monitored_total)
                if monitored_total > 0 else None),
            "classifier_attempts_by_model": [
                classifier_by_model[key] for key in sorted(classifier_by_model)
            ],
            "execution_attempts_by_classifier_source": dict(
                sorted(execution_attempts_by_source.items())),
            "execution_cost_by_classifier_source_micros": dict(
                sorted(execution_cost_by_source.items())),
            "billed_cost_micros_total": None,
            "reconciled_cost_micros_total": None,
            "billing_variance_micros_total": None,
            "paid_amount_micros_total": None,
        },
        "by_tenant": list(by_tenant.values()),
        "by_tenant_client_model": [
            {**bucket, "requests": bucket["requests"]}
            for _, bucket in sorted(by_tenant_client_model.items())
        ],
        "by_tenant_provider_model": [
            {**bucket, "requests": bucket["requests"]}
            for _, bucket in sorted(by_tenant_provider_model.items(),
                                   key=lambda item: tuple(str(x) for x in item[0]))
        ],
        "by_tenant_user": list(by_tenant_user.values()),
        "by_session_task": [
            {**bucket, "models": sorted(bucket["models"])}
            for _, bucket in sorted(by_session_task.items(),
                                     key=lambda item: tuple(str(x) for x in item[0]))
        ],
        "anomalies": anomalies,
        "records": records,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True,
                        help="path to the Thalamus affinity SQLite ledger (read-only)")
    parser.add_argument("--since", help="ISO timestamp lower bound on created_at")
    parser.add_argument("--until", help="ISO timestamp upper bound on created_at")
    parser.add_argument("--anomaly-threshold-micros", type=int,
                        default=DEFAULT_ANOMALY_THRESHOLD_MICROS)
    parser.add_argument("--output", default="-", help="JSON output path or -")
    parser.add_argument("--compact", action="store_true")
    args = parser.parse_args(argv)
    try:
        document = export(
            args.db, since=args.since, until=args.until,
            anomaly_threshold_micros=args.anomaly_threshold_micros)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(document, ensure_ascii=False,
                      indent=None if args.compact else 2) + "\n"
    if args.output == "-":
        sys.stdout.write(text)
    else:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
