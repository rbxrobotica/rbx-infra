#!/usr/bin/env python3
"""Publish a bounded localhost etcd observation through node-exporter's textfile collector."""
import http.client
import math
from pathlib import Path
import os
import re
import tempfile
import time


OUTPUT = Path('/var/lib/rbx-etcd-textfiles/rbx-etcd-local.prom')
BODY_LIMIT = 2 * 1024 * 1024
LEADER = b'etcd_server_has_leader'
SOURCES = {
    ('etcd_' + name).encode(): 'rbx_etcd_local_' + name
    for name in (
        'server_slow_read_indexes_total',
        'server_read_indexes_failed_total',
        'server_leader_changes_seen_total',
        'server_proposals_failed_total',
        'disk_wal_fsync_duration_seconds_count',
        'disk_wal_fsync_duration_seconds_sum',
        'disk_backend_commit_duration_seconds_count',
        'disk_backend_commit_duration_seconds_sum',
    )
}
PEER_SERIES = re.compile(
    rb'etcd_network_peer_round_trip_time_seconds_(count|sum)\{To="([0-9a-f]{1,16})"\}'
)
MAX_PEERS = 8


def parse_observation(body):
    values = {}
    rejected = set()
    peer_ids = set()
    for line in body.splitlines():
        fields = line.split()
        if not fields:
            continue
        source = fields[0]
        if source == LEADER:
            target = 'rbx_etcd_local_has_leader'
        elif source in SOURCES:
            target = SOURCES[source]
        else:
            peer = PEER_SERIES.fullmatch(source)
            if not peer:
                continue
            suffix, peer_id = (part.decode('ascii') for part in peer.groups())
            peer_ids.add(peer_id)
            target = f'rbx_etcd_local_network_peer_round_trip_time_seconds_{suffix}{{peer="{peer_id}"}}'
        if target in rejected or target in values or len(fields) != 2:
            values.pop(target, None)
            rejected.add(target)
            continue
        token = fields[1]
        if source == LEADER and token not in (b'0', b'1'):
            rejected.add(target)
            continue
        try:
            value = float(token)
        except ValueError:
            rejected.add(target)
            continue
        if math.isfinite(value) and value >= 0:
            values[target] = int(token) if source == LEADER else value
        else:
            rejected.add(target)
    if 'rbx_etcd_local_has_leader' not in values:
        return None
    if len(peer_ids) > MAX_PEERS:
        values = {k: v for k, v in values.items() if '{peer=' not in k}
    return values


def read_observation():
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
    return parse_observation(body)


def publish(output):
    started = time.monotonic()
    observation = read_observation()
    metrics = {
        'rbx_etcd_local_probe_timestamp_seconds': int(time.time()),
        'rbx_etcd_local_probe_success': int(observation is not None),
        'rbx_etcd_local_probe_duration_seconds': round(time.monotonic() - started, 3),
    }
    if observation is not None:
        metrics.update(observation)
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
