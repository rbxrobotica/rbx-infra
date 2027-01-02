#!/usr/bin/env python3
"""Compare redacted Thalamus monitored cost with normalized provider evidence.

Inputs are deliberately separate and read-only:

1. the JSON produced by `export-thalamus-operational-cost.py` (monitored cost
   from settled ledger attempts, ADR-0031);
2. a normalized provider usage/billing evidence file with schema
   `rbx.finops.provider-usage.v1` (obtained separately from provider console,
   invoice, or organization usage API; credentials/raw invoice files never
   enter the ledger or this script).

The output follows ADR-0031 vocabulary: monitored_cost_micros comes from the
ledger, billed_cost_micros only from supplied provider evidence,
billing_variance_micros = billed - monitored, reconciled_cost_micros is set
only for entries within tolerance, and paid_amount_micros is passed through as
separate financial evidence. This script never mutates the ledger.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sys

SCHEMA = "rbx.finops.thalamus-provider-reconciliation.v1"
PROVIDER_SCHEMA = "rbx.finops.provider-usage.v1"
SUPPORTED_PROVIDERS = {"deepseek", "openai", "mistral"}


def _parse_time(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be an ISO timestamp")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid {name} timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _require_int(value, name, *, allow_none=False):
    if value is None and allow_none:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer micros value")
    return value


def _validate_usage(doc):
    if not isinstance(doc, dict) or doc.get("schema") != PROVIDER_SCHEMA:
        raise ValueError(
            f"provider usage file must use schema {PROVIDER_SCHEMA}")
    entries = doc.get("providers")
    if not isinstance(entries, list) or not entries:
        raise ValueError("provider usage file must contain a non-empty providers list")
    normalized = []
    by_provider = {}
    for index, raw in enumerate(entries):
        if not isinstance(raw, dict):
            raise ValueError(f"providers[{index}] must be an object")
        provider = raw.get("provider")
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError(
                f"providers[{index}].provider must be one of {sorted(SUPPORTED_PROVIDERS)}")
        currency = raw.get("currency", "USD")
        if currency != "USD":
            raise ValueError(f"providers[{index}].currency must be USD")
        start_raw = raw.get("window_start")
        end_raw = raw.get("window_end")
        start = _parse_time(start_raw, f"providers[{index}].window_start")
        end = _parse_time(end_raw, f"providers[{index}].window_end")
        if end <= start:
            raise ValueError(f"providers[{index}] window_end must be after window_start")
        for prior in by_provider.get(provider, []):
            if start < prior["_end"] and prior["_start"] < end:
                raise ValueError(
                    f"overlapping provider usage windows for {provider} are not allowed")
        billed = raw.get("billed_cost_micros")
        if billed is None:
            if raw.get("source") not in ("missing", "unavailable"):
                raise ValueError(
                    f"providers[{index}].billed_cost_micros is required unless source=missing|unavailable")
        else:
            billed = _require_int(billed, f"providers[{index}].billed_cost_micros")
        paid = _require_int(raw.get("paid_amount_micros"),
                            f"providers[{index}].paid_amount_micros", allow_none=True)
        for field in ("invoice_id", "source", "evidence_ref"):
            if raw.get(field) is not None and not isinstance(raw.get(field), str):
                raise ValueError(f"providers[{index}].{field} must be a string")
        entry = {
            "provider": provider,
            "window_start": start_raw,
            "window_end": end_raw,
            "currency": currency,
            "monitored_cost_micros": 0,
            "monitored_attempts": 0,
            "billed_cost_micros": billed,
            "reconciled_cost_micros": None,
            "billing_variance_micros": None,
            "billing_variance_ratio": None,
            "paid_amount_micros": paid,
            "invoice_id": raw.get("invoice_id"),
            "source": raw.get("source") or "unspecified",
            "evidence_ref": raw.get("evidence_ref"),
            "status": "pending",
            "_start": start,
            "_end": end,
        }
        normalized.append(entry)
        by_provider.setdefault(provider, []).append(entry)
    return normalized


def reconcile(export_doc, usage_doc, *, tolerance_ratio=0.0,
              tolerance_micros=0, generated_at=None):
    if not isinstance(export_doc, dict) or export_doc.get("schema") != (
            "rbx.finops.thalamus-operational-ledger.v1"):
        raise ValueError("export file must use rbx.finops.thalamus-operational-ledger.v1")
    if not isinstance(tolerance_ratio, (int, float)) or tolerance_ratio < 0:
        raise ValueError("tolerance_ratio must be non-negative")
    if type(tolerance_micros) is not int or tolerance_micros < 0:
        raise ValueError("tolerance_micros must be a non-negative integer")
    entries = _validate_usage(usage_doc)
    records = export_doc.get("records")
    if not isinstance(records, list):
        raise ValueError("export file is missing records list")

    unpriced_by_provider = {}
    for record in records:
        for attempt in record.get("attempts", []):
            provider = attempt.get("provider") or "unknown"
            actual = attempt.get("monitored_cost_micros")
            reserved_at = attempt.get("reserved_at")
            if type(actual) is not int or actual < 0:
                # Attempts without a settled monitored cost are not allocated.
                continue
            if not isinstance(reserved_at, str):
                # Fall back to request creation as a coarse window marker only
                # when attempt timestamp is absent; unknown providers are kept
                # unreconciled rather than silently assigned.
                reserved_at = record.get("created_at")
            if not isinstance(reserved_at, str):
                unpriced_by_provider[provider] = unpriced_by_provider.get(provider, 0) + 1
                continue
            try:
                ts = _parse_time(reserved_at, "reserved_at")
            except ValueError:
                unpriced_by_provider[provider] = unpriced_by_provider.get(provider, 0) + 1
                continue
            matched = False
            for entry in entries:
                if entry["provider"] == provider and entry["_start"] <= ts < entry["_end"]:
                    entry["monitored_cost_micros"] += actual
                    entry["monitored_attempts"] += 1
                    matched = True
                    break
            if not matched:
                key = provider if provider != "unknown" else "unmatched_attempts"
                unpriced_by_provider[key] = unpriced_by_provider.get(key, 0) + 1

    for entry in entries:
        monitored = entry["monitored_cost_micros"]
        billed = entry["billed_cost_micros"]
        allowed = max(tolerance_micros, int(monitored * tolerance_ratio))
        if billed is None:
            entry["status"] = "missing_provider_evidence"
        else:
            variance = billed - monitored
            entry["billing_variance_micros"] = variance
            entry["billing_variance_ratio"] = (
                variance / monitored if monitored else None)
            if abs(variance) <= allowed:
                entry["status"] = "reconciled"
                entry["reconciled_cost_micros"] = billed
            else:
                entry["status"] = "variance"
        entry.pop("_start", None)
        entry.pop("_end", None)

    with_billed = [entry for entry in entries if entry["billed_cost_micros"] is not None]
    with_reconciled = [entry for entry in entries
                       if entry["reconciled_cost_micros"] is not None]
    with_paid = [entry for entry in entries if entry["paid_amount_micros"] is not None]
    total_monitored = sum(entry["monitored_cost_micros"] for entry in entries)
    total_billed = sum(entry["billed_cost_micros"] for entry in with_billed) if with_billed else None
    total_reconciled = (sum(entry["reconciled_cost_micros"] for entry in with_reconciled)
                        if with_reconciled and len(with_reconciled) == len(entries)
                        else None)
    total_paid = sum(entry["paid_amount_micros"] for entry in with_paid) if with_paid else None
    statuses = {entry["status"] for entry in entries}
    if "variance" in statuses:
        overall = "variance_detected"
    elif "missing_provider_evidence" in statuses:
        overall = "incomplete"
    else:
        overall = "reconciled"
    generated = generated_at or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "schema": SCHEMA,
        "generated_at": generated,
        "source": {
            "export_schema": export_doc.get("schema"),
            "export_generated_at": export_doc.get("generated_at"),
            "provider_usage_schema": usage_doc.get("schema"),
            "provider_usage_as_of": usage_doc.get("as_of"),
            "read_only": True,
            "ledger_modified": False,
            "privacy": "aggregates monitored attempts with separately supplied provider billing evidence; no credentials or raw invoice content",
        },
        "tolerance": {
            "ratio": tolerance_ratio,
            "micros": tolerance_micros,
            "rule": "abs(billed - monitored) <= max(tolerance_micros, monitored * tolerance_ratio)",
        },
        "measures": {
            "budget_limit_micros": None,
            "budget_limit_reason": "authorized budgets live in governance/policy, not ledger reconciliation",
            "monitored_cost_micros": total_monitored,
            "billed_cost_micros": total_billed,
            "reconciled_cost_micros": total_reconciled,
            "billing_variance_micros": (
                total_billed - total_monitored if total_billed is not None else None),
            "paid_amount_micros": total_paid,
            "currency": "USD",
            "reconciliation_status": overall,
        },
        "providers": entries,
        "unreconciled": {
            "reason": "monitored attempts outside supplied provider windows or without timestamp",
            "counts": dict(sorted(unpriced_by_provider.items())),
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-file", required=True,
                        help="JSON from export-thalamus-operational-cost.py")
    parser.add_argument("--provider-usage-file", required=True,
                        help="normalized provider usage/billing evidence JSON")
    parser.add_argument("--tolerance-ratio", type=float, default=0.0)
    parser.add_argument("--tolerance-micros", type=int, default=0)
    parser.add_argument("--output", default="-")
    args = parser.parse_args(argv)
    try:
        export_doc = json.loads(Path(args.export_file).read_text(encoding="utf-8"))
        usage_doc = json.loads(Path(args.provider_usage_file).read_text(encoding="utf-8"))
        document = reconcile(
            export_doc, usage_doc,
            tolerance_ratio=args.tolerance_ratio,
            tolerance_micros=args.tolerance_micros)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    if args.output == "-":
        sys.stdout.write(text)
    else:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
