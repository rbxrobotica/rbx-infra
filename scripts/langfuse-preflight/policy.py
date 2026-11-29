#!/usr/bin/env python3
"""Derive conservative operational stop limits from a complete read-only sample."""
import argparse
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import statistics

GIB = 1024**3


def distribution(values):
    values = sorted(values)
    if not values:
        raise ValueError('missing_metric')
    return {'min': round(values[0], 3), 'median': round(statistics.median(values), 3),
            'p95': round(values[math.ceil(.95*len(values))-1], 3), 'max': round(values[-1], 3)}


def summarize(rows):
    samples = [r for r in rows if 'sample_index' in r]
    if (len(samples) != 31 or [r['sample_index'] for r in samples] != list(range(31))
            or not rows[-1].get('baseline_completed') or rows[-1]['elapsed_seconds'] < 300
            or not all(r.get('ok') and r['postgresql'].get('read_only_verified')
                       and r['postgresql'].get('rollback_completed') for r in samples)):
        raise ValueError('incomplete_or_failed_baseline')
    starts = {r['postgresql']['postmaster_start'] for r in samples}
    if len(starts) != 1:
        raise ValueError('database_restarted_during_baseline')
    before = {r['database']: r for r in samples[0]['postgresql']['databases']}
    after = {r['database']: r for r in samples[-1]['postgresql']['databases']}
    if before.keys() != after.keys() or any(before[n]['stats_reset'] != after[n]['stats_reset'] for n in before):
        raise ValueError('database_statistics_changed_identity')
    databases = []
    for name, a in before.items():
        b = after[name]
        fields = ('commits', 'rollbacks', 'blocks_read', 'blocks_hit', 'deadlocks', 'temp_files', 'temp_bytes')
        delta = {key: b[key]-a[key] for key in fields}
        if any(v < 0 for v in delta.values()):
            raise ValueError('counter_reset')
        databases.append({'database_id': 'db-'+hashlib.sha256(name.encode()).hexdigest()[:12],
                          'observer_database': name == 'postgres', 'delta': delta,
                          'max_backends': max(next(d['backends'] for d in r['postgresql']['databases']
                                                   if d['database'] == name) for r in samples)})
    connections = distribution([r['postgresql']['activity']['connections'] for r in samples])
    max_connections = samples[0]['postgresql']['max_connections']
    latency = distribution([r['postgresql']['select1_ms'] for r in samples])
    connect = distribution([r['postgresql']['connection_ms'] for r in samples])
    return {'samples': 31, 'start_utc': samples[0]['recorded_at_utc'],
            'postmaster_start': next(iter(starts)),
            'end_utc': samples[-1]['recorded_at_utc'], 'elapsed_seconds': rows[-1]['elapsed_seconds'],
            'available_memory_GiB': distribution([r['host']['memory_bytes']['MemAvailable']/GIB for r in samples]),
            'cpu_busy_pct': distribution([100-r['host']['cpu_pct']['idle'] for r in samples if 'cpu_pct' in r['host']]),
            'select1_ms': latency, 'connection_ms': connect, 'connections': connections,
            'max_connections': max_connections,
            'track_io_timing': samples[0]['postgresql']['track_io_timing'],
            'max_memory_full_psi_pct': max(r['host']['pressure']['memory']['full']['avg10'] for r in samples),
            'max_io_full_psi_pct': max(r['host']['pressure']['io']['full']['avg10'] for r in samples),
            'max_cpu_some_psi_pct': max(r['host']['pressure']['cpu']['some']['avg10'] for r in samples),
            'max_active_lock_waiters': max(r['postgresql']['activity']['active_lock_waiters'] for r in samples),
            'max_ungranted_locks': max(r['postgresql']['ungranted_locks'] for r in samples),
            'database_counters': databases,
            'limits': {'memory_margin_GiB': 8, 'new_application_peak_MiB': 2560,
                       'one_diagnostic_peak_MiB': 128, 'additional_backup_peak_MiB': 512,
                       'pre_stage_memory_required_GiB': 11.125,
                       'local_select1_ms': min(250, max(50, math.ceil(latency['p95']*3))),
                       'local_connection_ms': min(500, max(100, math.ceil(connect['p95']*3))),
                       'connections_sustained': math.floor(max_connections*.75),
                       'connections_immediate': math.floor(max_connections*.85),
                       'memory_full_psi_pct': 1, 'io_full_psi_pct': 5,
                       'cpu_some_psi_pct': 50, 'cpu_busy_pct': 85,
                       'disk_await_ms': 25, 'sustained_samples': 3,
                       'sample_interval_seconds': 10, 'baseline_valid_seconds': 900},
            'interpretation': 'RBX operational abort guards, not application SLAs or proof of peak capacity'}


def evaluate(sample, summary, recent=(), now=None):
    """Return stop reasons only. No automatic workload or database changes."""
    now = now or dt.datetime.now(dt.timezone.utc)
    end = dt.datetime.fromisoformat(summary['end_utc'])
    if not 0 <= (now-end).total_seconds() <= summary['limits']['baseline_valid_seconds']:
        return ['baseline_stale_or_clock_invalid']
    if not sample.get('ok'):
        return ['telemetry_or_database_probe_failed']
    limits = summary['limits']
    try:
        host, database = sample['host'], sample['postgresql']
        age = (now-dt.datetime.fromisoformat(sample['recorded_at_utc'])).total_seconds()
        if not 0 <= age <= 20:
            return ['sample_stale_or_clock_invalid']
        if database['postmaster_start'] != summary['postmaster_start']:
            return ['database_restarted']
        if not database['read_only_verified'] or not database['rollback_completed']:
            return ['read_only_probe_not_verified']
        # A missing metric is never treated as zero or a successful sample.
        for kind, category in [('memory', 'full'), ('io', 'full'), ('cpu', 'some')]:
            value = float(host['pressure'][kind][category]['avg10'])
            if not math.isfinite(value) or not 0 <= value <= 100:
                return ['required_metric_invalid']
        if not math.isfinite(float(host['cpu_pct']['idle'])) or not 0 <= host['cpu_pct']['idle'] <= 100:
            return ['required_metric_invalid']
        for value in (database['select1_ms'], database['connection_ms'], host['memory_bytes']['MemAvailable']):
            if not math.isfinite(float(value)) or value < 0:
                return ['required_metric_invalid']
        if not any(d['device'] == 'sda' and d['await_ms'] is not None for d in host['disks']):
            return ['disk_metric_missing']
        if sample['host']['memory_bytes']['MemAvailable']/GIB < limits['memory_margin_GiB']:
            return ['database_memory_margin_lost']
        if sample['postgresql']['activity']['connections'] >= limits['connections_immediate']:
            return ['database_connections_immediate_limit']
        seq = [*recent, sample][-limits['sustained_samples']:]
        if len(seq) < limits['sustained_samples']:
            return ['stability_history_incomplete']
        times = [dt.datetime.fromisoformat(r['recorded_at_utc']) for r in seq]
        if any(not 5 <= (b-a).total_seconds() <= 20 for a, b in zip(times, times[1:])):
            return ['sample_cadence_invalid']
        checks = {
            'local_read_latency': lambda r: r['postgresql']['select1_ms'] > limits['local_select1_ms'],
            'local_connect_latency': lambda r: r['postgresql']['connection_ms'] > limits['local_connection_ms'],
            'database_connection_pressure': lambda r: r['postgresql']['activity']['connections'] >= limits['connections_sustained'],
            'memory_stalls': lambda r: r['host']['pressure']['memory']['full']['avg10'] >= limits['memory_full_psi_pct'],
            'io_stalls': lambda r: r['host']['pressure']['io']['full']['avg10'] >= limits['io_full_psi_pct'],
            'cpu_contention': lambda r: r['host']['pressure']['cpu']['some']['avg10'] >= limits['cpu_some_psi_pct'],
            'cpu_saturation': lambda r: 100-r['host']['cpu_pct']['idle'] >= limits['cpu_busy_pct'],
            'disk_latency': lambda r: any(d['await_ms'] is not None and d['await_ms'] >= limits['disk_await_ms']
                                         for d in r['host']['disks'] if d['device'] == 'sda'),
            'blocking_activity': lambda r: r['postgresql']['activity']['active_lock_waiters'] > 0
                                          or r['postgresql']['ungranted_locks'] > 0,
        }
        return [name for name, test in checks.items() if all(test(r) for r in seq)]
    except (KeyError, TypeError, ValueError):
        return ['required_metric_missing']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.input.read_text().splitlines()]
    result = summarize(rows)
    result['raw_sha256'] = hashlib.sha256(args.input.read_bytes()).hexdigest()
    args.output.write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps({k: result[k] for k in ('samples', 'select1_ms', 'connections', 'limits')}))


if __name__ == '__main__':
    main()
