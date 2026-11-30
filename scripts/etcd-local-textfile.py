#!/usr/bin/env python3
"""Publish a bounded localhost etcd observation through node-exporter's textfile collector."""
import http.client
from pathlib import Path
import os
import tempfile
import time


OUTPUT = Path('/var/lib/rbx-etcd-textfiles/rbx-etcd-local.prom')
BODY_LIMIT = 2 * 1024 * 1024
SOURCE_METRIC = 'etcd_server_has_leader'


def read_leader():
    connection = http.client.HTTPConnection('127.0.0.1', 2381, timeout=3)
    try:
        connection.request('GET', '/metrics')
        with connection.getresponse() as response:
            if response.status != 200:
                return None
            body = response.read(BODY_LIMIT + 1)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()
    if len(body) > BODY_LIMIT:
        return None
    samples = [line.split() for line in body.splitlines()
               if line.startswith(SOURCE_METRIC.encode() + b' ')]
    if len(samples) != 1 or len(samples[0]) != 2 or samples[0][1] not in (b'0', b'1'):
        return None
    return int(samples[0][1])


def publish(output):
    started = time.monotonic()
    leader = read_leader()
    metrics = {
        'rbx_etcd_local_probe_timestamp_seconds': int(time.time()),
        'rbx_etcd_local_probe_success': int(leader is not None),
        'rbx_etcd_local_probe_duration_seconds': round(time.monotonic() - started, 3),
    }
    if leader is not None:
        metrics['rbx_etcd_local_has_leader'] = leader
    with tempfile.NamedTemporaryFile(mode='w', dir=output.parent, delete=False) as staged:
        pending = Path(staged.name)
        try:
            for name, value in metrics.items():
                staged.write(f'{name} {value}\n')
            staged.flush()
            os.fchmod(staged.fileno(), 0o644)
            pending.replace(output)
        finally:
            pending.unlink(missing_ok=True)


if __name__ == '__main__':
    publish(OUTPUT)
