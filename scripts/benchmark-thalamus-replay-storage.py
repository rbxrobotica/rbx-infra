#!/usr/bin/env python3
"""Benchmark synthetic replay payload compression and object-storage costs.

Synthetic data only (no provider calls/real prompts); intended to inform the
ADR-0506 replay-blob storage design. Production responses must be re-benchmarked
on an approved sanitized sample before enabling gateway compression or an
object-store backend.
"""
import argparse
import gzip
import json
import os
import secrets
import time


def samples(size=2_200_000):
    row = {"id": "msg_123", "type": "message", "role": "assistant",
           "content": [{"type": "output_text", "text": "analysis result " * 40}]}
    json_doc = json.dumps({"id": "resp_synthetic", "object": "response",
                           "status": "completed", "output": [row] * 100,
                           "usage": {"input_tokens": 120000, "output_tokens": 2500}}
                          ).encode()
    json_doc = (json_doc * (size // max(1, len(json_doc)) + 1))[:size]
    events = []
    i = 0
    while sum(len(x) for x in events) < size:
        events.append((f"event: response.output_text.delta\ndata: "
                       f'{{"type":"response.output_text.delta","delta":"token-{i%97} "}}\n\n').encode())
        i += 1
    sse = b"".join(events)[:size]
    # Simulates high-entropy base64/media/encrypted-reasoning blocks.
    random_blob = json.dumps({
        "id": "resp_high_entropy", "output": [
            {"type": "reasoning", "encrypted_content": secrets.token_urlsafe(size // 2)}]
    }).encode()[:size]
    return {"json_repetitive": json_doc, "sse_repetitive": sse,
            "high_entropy": random_blob}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=2_200_000)
    parser.add_argument("--output")
    args = parser.parse_args()
    data = samples(args.size)
    results = {}
    for name, payload in data.items():
        started = time.monotonic()
        compressed = gzip.compress(payload, compresslevel=6)
        elapsed_ms = round((time.monotonic() - started) * 1000, 2)
        results[name] = {
            "raw_bytes": len(payload), "gzip_bytes": len(compressed),
            "ratio": round(len(compressed) / len(payload), 4),
            "saved_percent": round(100 * (1 - len(compressed) / len(payload)), 2),
            "gzip_ms": elapsed_ms,
        }
    # Cost model: observed production peak cap 128 MiB and ~30 MiB active.
    costs = {}
    for provider, usd_per_gb_month in (("s3_standard_reference", 0.023),
                                       ("b2_reference", 0.006)):
        costs[provider] = {
            "usd_per_gb_month": usd_per_gb_month,
            "active_30MiB_usd_month": round(0.03 * usd_per_gb_month, 6),
            "cap_128MiB_usd_month": round(0.128 * usd_per_gb_month, 6),
            "put_get_1000_requests_usd_assumed_0.005_per_1000": 0.010,
        }
    report = {
        "schema": "rbx.thalamus.replay-storage-benchmark.v1",
        "synthetic_only": True,
        "size_target_bytes": args.size,
        "compression": results,
        "object_storage_cost_reference": costs,
        "notes": [
            "Compression must happen before encryption; ciphertext is incompressible.",
            "AES-GCM overhead is 30 bytes per response (version+nonce+tag).",
            "Production payloads include provider SSE/JSON; benchmark a sanitized captured sample before enabling.",
            "Object-store cost is dominated by requests/latency/dependency at 128MiB retention, not storage bytes.",
        ],
    }
    text = json.dumps(report, indent=2) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
