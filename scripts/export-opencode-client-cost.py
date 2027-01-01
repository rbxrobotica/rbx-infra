#!/usr/bin/env python3
"""Export OpenCode client-reported usage and cost without claiming billing.

Reads ~/.local/share/opencode/opencode.db in read-only mode and emits a
versioned JSON document. Values from `session_v2.cost` are explicitly
`client_reported_cost`; they are never labels for provider-billed or reconciled
cost. `billed_cost`, `reconciled_cost` and `billing_variance` stay null until
provider billing evidence is matched by the authorized reconciliation process
(ADR-0031).

No prompts, messages, titles, paths or tool contents are exported.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import sqlite3
import sys

SCHEMA = "rbx.finops.opencode-client-reported.v1"
DEFAULT_DB = Path.home() / ".local/share/opencode/opencode.db"
MICROS = Decimal(1_000_000)


def _micros(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001 - malformed evidence must stay explicit
        raise ValueError("invalid client-reported cost") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("invalid client-reported cost")
    return int((amount * MICROS).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _timestamp_ms(value):
    if value is None:
        return None
    try:
        return dt.datetime.fromtimestamp(int(value) / 1000, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return None


def _model_fields(raw):
    provider_id = model_id = variant = None
    if isinstance(raw, str) and raw:
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, dict):
        provider_id = raw.get("providerID")
        model_id = raw.get("id")
        variant = raw.get("variant")
    return provider_id, model_id, variant


def export(db_path, *, now=None):
    path = Path(db_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"OpenCode database not found: {path}")
    uri = f"file:{path}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(session_v2)")}
        required = {
            "id", "parent_id", "cost", "tokens_input", "tokens_output",
            "tokens_reasoning", "tokens_cache_read", "tokens_cache_write",
            "model", "time_created", "time_updated", "idle_outcome",
        }
        missing = sorted(required - columns)
        if missing:
            raise ValueError(f"unsupported OpenCode schema; missing: {', '.join(missing)}")
        rows = conn.execute(
            "SELECT id, parent_id, model, cost, tokens_input, tokens_output, "
            "tokens_reasoning, tokens_cache_read, tokens_cache_write, "
            "time_created, time_updated, idle_outcome "
            "FROM session_v2 ORDER BY time_created, id"
        ).fetchall()

    records = []
    client_reported_total = 0
    clients_with_cost = 0
    usage_totals = {key: 0 for key in (
        "input_tokens", "output_tokens", "reasoning_tokens",
        "cache_read_tokens", "cache_write_tokens")}
    for (session_id, parent_id, model, cost, t_in, t_out, t_reason,
         t_cache_read, t_cache_write, created, updated, outcome) in rows:
        provider_id, model_id, variant = _model_fields(model)
        client_cost = _micros(cost)
        if client_cost is not None:
            client_reported_total += client_cost
            clients_with_cost += 1
        usage = {
            "input_tokens": t_in,
            "output_tokens": t_out,
            "reasoning_tokens": t_reason,
            "cache_read_tokens": t_cache_read,
            "cache_write_tokens": t_cache_write,
            "source": "opencode.session_v2",
            "source_kind": "client_reported_not_proxy_observed",
        }
        for key in usage_totals:
            value = usage[key]
            if type(value) is int and value >= 0:
                usage_totals[key] += value
        records.append({
            "session_id": session_id,
            "parent_id": parent_id,
            "provider_id": provider_id,
            "model_id": model_id,
            "variant": variant,
            "session_created_at": _timestamp_ms(created),
            "session_updated_at": _timestamp_ms(updated),
            "session_outcome": outcome,
            "client_reported_cost_micros": client_cost,
            "client_reported_cost_currency": "USD" if client_cost is not None else None,
            "client_reported_cost_currency_basis": (
                "assumed_opencode_usd_cost_contract_no_currency_column"
                if client_cost is not None else None),
            "client_reported_cost_source": "opencode.session_v2.cost",
            "observed_usage": usage,
            "monitored_cost_micros": None,
            "monitored_cost_reason": "direct_provider_usage_not_observed_by_governed_proxy",
            "billed_cost_micros": None,
            "billed_cost_currency": None,
            "billed_cost_reason": "no_provider_billing_evidence",
            "reconciled_cost_micros": None,
            "reconciliation_status": "unreconciled",
            "billing_variance_micros": None,
            "paid_amount_micros": None,
        })

    generated = now or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "schema": SCHEMA,
        "generated_at": generated,
        "source": {
            "system": "opencode",
            "database_table": "opencode.session_v2",
            "read_only": True,
            "privacy": "no prompts, messages, titles, paths or tool contents exported",
            "currency_assumption": "opencode.session_v2.cost has no currency column; USD is assumed from the OpenCode cost contract and must be confirmed before reconciliation",
        },
        "measures": {
            "client_reported_cost_micros": "cost reported by the OpenCode client; not provider invoicing",
            "observed_usage": "tokens reported by the OpenCode client; not governed-proxy observation",
            "monitored_cost_micros": None,
            "billed_cost_micros": None,
            "reconciled_cost_micros": None,
            "billing_variance_micros": None,
        },
        "summary": {
            "sessions": len(records),
            "sessions_with_client_reported_cost": clients_with_cost,
            "client_reported_cost_total_micros": client_reported_total,
            "client_reported_cost_currency": "USD",
            "observed_usage_totals": usage_totals,
            "billed_cost_total_micros": None,
            "reconciled_cost_total_micros": None,
            "coverage_note": "client-reported totals do not establish billed or reconciled cost",
        },
        "records": records,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DEFAULT_DB),
                        help="path to opencode.db (opened read-only)")
    parser.add_argument("--output", default="-",
                        help="JSON output path, or - for stdout")
    parser.add_argument("--compact", action="store_true",
                        help="emit compact JSON instead of indented JSON")
    args = parser.parse_args(argv)
    try:
        document = export(args.db)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(document, ensure_ascii=False, indent=None if args.compact else 2,
                      sort_keys=False) + "\n"
    if args.output == "-":
        sys.stdout.write(text)
    else:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
