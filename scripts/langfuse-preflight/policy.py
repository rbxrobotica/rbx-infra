#!/usr/bin/env python3
"""Derive conservative operational stop limits from a complete read-only sample."""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import selectors
import sys
import time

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


def numeric(value, low=0, high=None, integer=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or value < low or (high is not None and value > high)
            or (integer and int(value) != value)):
        raise ValueError('invalid_metric')


def validate_sample(row, summary):
    try:
        if row.get('ok') is not True:
            return ['telemetry_or_database_probe_failed']
        host, db = row['host'], row['postgresql']
        if db['postmaster_start'] != summary['postmaster_start']:
            return ['database_restarted']
        if db['read_only_verified'] is not True or db['rollback_completed'] is not True:
            return ['read_only_probe_not_verified']
        stamp = dt.datetime.fromisoformat(row['recorded_at_utc'])
        if stamp.tzinfo is None:
            return ['sample_clock_invalid']
        numeric(host['memory_bytes']['MemAvailable'])
        numeric(host['memory_bytes']['MemTotal'], low=GIB)
        if host['memory_bytes']['MemAvailable'] > host['memory_bytes']['MemTotal']:
            return ['required_metric_invalid']
        for kind, category in [('memory', 'full'), ('io', 'full'), ('cpu', 'some')]:
            numeric(host['pressure'][kind][category]['avg10'], high=100)
        numeric(host['cpu_pct']['idle'], high=100)
        for key in ('select1_ms', 'connection_ms'):
            numeric(db[key], high=60000)
        numeric(db['activity']['connections'], high=summary.get('max_connections', 200), integer=True)
        numeric(db['activity']['active_lock_waiters'], integer=True)
        numeric(db['ungranted_locks'], integer=True)
        disk = next((d for d in host['disks'] if d['device'] == 'sda'), None)
        if disk is None or 'await_ms' not in disk:
            return ['disk_metric_missing']
        if disk['await_ms'] is None:
            # This observer reports null latency only for an interval with no I/O.
            if disk.get('read_MiB_s') != 0 or disk.get('write_MiB_s') != 0:
                return ['disk_metric_missing']
        else:
            numeric(disk['await_ms'])
        return []
    except KeyError:
        return ['required_metric_missing']
    except (TypeError, ValueError, AttributeError):
        return ['required_metric_invalid']


def evaluate(sample, summary, recent=(), now=None):
    """Validate every sample before comparing thresholds. Never mutates a workload."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        end = dt.datetime.fromisoformat(summary['end_utc'])
        limits = summary['limits']
        if not 0 <= (now-end).total_seconds() <= limits['baseline_valid_seconds']:
            return ['baseline_stale_or_clock_invalid']
        seq = [*recent, sample][-limits['sustained_samples']:]
        for row in seq:
            invalid = validate_sample(row, summary)
            if invalid:
                return invalid
        if not 0 <= (now-dt.datetime.fromisoformat(sample['recorded_at_utc'])).total_seconds() <= 20:
            return ['sample_stale_or_clock_invalid']
        # A hard fault anywhere in the retained window is still actionable.
        if any(r['host']['memory_bytes']['MemAvailable']/GIB < limits['memory_margin_GiB'] for r in seq):
            return ['database_memory_margin_lost']
        if any(r['postgresql']['activity']['connections'] >= limits['connections_immediate'] for r in seq):
            return ['database_connections_immediate_limit']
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
        return ['policy_or_clock_invalid']


def projected_reasons(sample, summary, stage, additional_connections):
    """Admission budget only; do not subtract the full increment again at runtime."""
    try:
        numeric(additional_connections, low=1, integer=True)
        limits = summary['limits']
        peak = limits['one_diagnostic_peak_MiB']+limits['additional_backup_peak_MiB']
        if stage == 'deployment':
            peak += limits['new_application_peak_MiB']
        elif stage != 'diagnostic':
            return ['stage_invalid']
        reasons = []
        if sample['host']['memory_bytes']['MemAvailable']-peak*1024**2 < limits['memory_margin_GiB']*GIB:
            reasons.append('projected_database_memory_margin_lost')
        if sample['postgresql']['activity']['connections']+additional_connections >= limits['connections_sustained']:
            reasons.append('projected_database_connection_limit')
        return reasons
    except (KeyError, TypeError, ValueError):
        return ['stage_peak_budget_missing_or_invalid']


def stream_records(fd, timeout=20):
    """Bound line size and detect a stalled/ended producer without waiting forever."""
    pending = b''
    progress_deadline = time.monotonic()+timeout
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            left = progress_deadline-time.monotonic()
            if left <= 0 or not selector.select(left):
                yield {'ok': False, 'error_type': 'TelemetryTimeout'}
                return
            chunk = os.read(fd, 65536)
            if not chunk:
                if pending:
                    yield {'ok': False, 'error_type': 'TruncatedTelemetry'}
                return
            pending += chunk
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                if len(line) > 128*1024:
                    yield {'ok': False, 'error_type': 'TelemetrySizeLimit'}
                    return
                try:
                    row = json.loads(line)
                    progress_deadline = time.monotonic()+timeout
                    yield row
                except ValueError:
                    yield {'ok': False, 'error_type': 'InvalidTelemetry'}
                    return
            if len(pending) > 128*1024:
                yield {'ok': False, 'error_type': 'TelemetrySizeLimit'}
                return


def supervise(records, summary, stage, additional_connections, stop_file, emit, now=None, expected_samples=31):
    """Latch failures to a local file and exit 78. No Kubernetes/database action."""
    now = now or (lambda: dt.datetime.now(dt.timezone.utc))
    stop_file = Path(stop_file)
    if stop_file.exists():
        emit({'state': 'stop', 'latched': True, 'reasons': ['existing_stop_latch']})
        return 78
    recent, admitted, seen, completed = [], False, 0, False

    def stop(reasons):
        receipt = {'state': 'stop', 'latched': True, 'reasons': reasons, 'do_not_advance': True}
        with os.fdopen(os.open(stop_file, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w') as handle:
            json.dump(receipt, handle)
        emit(receipt)
        return 78

    for row in records:
        if completed:
            return stop(['telemetry_after_completion'])
        if not isinstance(row, dict):
            return stop(['invalid_telemetry_record'])
        if row.get('baseline_completed'):
            if admitted and row.get('collector_completed') is True and row.get('samples') == seen == expected_samples:
                completed = True
                continue
            return stop(['producer_completed_without_admission'])
        if row.get('sample_index') != seen:
            return stop(['telemetry_sequence_invalid'])
        seen += 1
        reasons = evaluate(row, summary, recent, now=now())
        if not admitted and reasons in ([], ['stability_history_incomplete']):
            reasons = [*projected_reasons(row, summary, stage, additional_connections), *reasons]
        if reasons and reasons != ['stability_history_incomplete']:
            return stop(reasons)
        if not reasons and not admitted:
            admitted = True
            emit({'state': 'ready', 'stage': stage, 'admission_valid_seconds': 20,
                  'recorded_at_utc': row['recorded_at_utc'],
                  'no_automatic_production_action': True})
        else:
            emit({'state': 'watching' if admitted else 'hold', 'reasons': reasons})
        recent = [*recent, row][-2:]
    if completed:
        emit({'state': 'complete', 'no_automatic_production_action': True})
        return 0
    return stop(['telemetry_ended_without_completion'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    summary_command = commands.add_parser('summary')
    summary_command.add_argument('input', type=Path)
    summary_command.add_argument('output', type=Path)
    for name in ('check', 'watch'):
        command = commands.add_parser(name)
        command.add_argument('--baseline', required=True, type=Path)
        command.add_argument('--stage', required=True, choices=('diagnostic', 'deployment'))
        command.add_argument('--additional-connections', required=True, type=int)
        command.add_argument('--stop-file', required=True, type=Path)
        if name == 'check':
            command.add_argument('--input', required=True, type=Path)
        else:
            command.add_argument('--expected-samples', type=int, default=31)
    args = parser.parse_args()
    if args.mode == 'watch' and not 4 <= args.expected_samples <= 91:
        parser.error('Expected sample count must be 4..91')
    if args.mode == 'summary':
        rows = [json.loads(line) for line in args.input.read_text().splitlines()]
        result = summarize(rows)
        result['raw_sha256'] = hashlib.sha256(args.input.read_bytes()).hexdigest()
        args.output.write_text(json.dumps(result, indent=2)+'\n')
        print(json.dumps({k: result[k] for k in ('samples', 'select1_ms', 'connections', 'limits')}))
        return 0
    emit = lambda row: print(json.dumps(row), flush=True)
    try:
        baseline = json.loads(args.baseline.read_text())
        if args.mode == 'watch':
            return supervise(stream_records(sys.stdin.fileno()), baseline, args.stage,
                             args.additional_connections, args.stop_file, emit,
                             expected_samples=args.expected_samples)
        stream = [json.loads(line) for line in args.input.read_text().splitlines()]
        if any(not isinstance(r, dict) or r.get('ok') is False for r in stream):
            reasons = ['collector_or_telemetry_failure']
            rows = []
        elif (not stream or stream[-1].get('collector_completed') is not True
              or stream[-1].get('baseline_completed') is not True):
            reasons = ['collector_completion_missing']
            rows = []
        else:
            rows = stream[:-1]
            if (len(rows) < 3 or stream[-1].get('samples') != len(rows)
                    or any(r.get('sample_index') != i for i, r in enumerate(rows))):
                reasons = ['collector_sequence_invalid']
            else:
                reasons = next((invalid for r in rows if (invalid := validate_sample(r, baseline))), [])
                if not reasons:
                    reasons = evaluate(rows[-1], baseline, rows[-3:-1])
                if not reasons:
                    reasons = projected_reasons(rows[-1], baseline, args.stage, args.additional_connections)
        if args.stop_file.exists():
            reasons = ['existing_stop_latch']
        if reasons:
            if not args.stop_file.exists():
                with os.fdopen(os.open(args.stop_file, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w') as handle:
                    json.dump({'state': 'stop', 'reasons': reasons, 'latched': True}, handle)
            emit({'state': 'stop', 'reasons': reasons, 'latched': True})
            return 78
        emit({'state': 'ready', 'stage': args.stage, 'admission_valid_seconds': 20,
              'recorded_at_utc': rows[-1]['recorded_at_utc'], 'no_automatic_production_action': True})
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        emit({'state': 'stop', 'reasons': ['guard_input_or_io_unavailable'], 'do_not_advance': True})
        return 78


if __name__ == '__main__':
    raise SystemExit(main())
