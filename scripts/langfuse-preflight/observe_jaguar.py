#!/usr/bin/env python3
"""Bounded root-side observer; socket catalog reads run as postgres, no user data."""
from datetime import datetime, timezone
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

SAMPLE_INTERVAL_SECONDS = 10
# Leave one second of margin above the guard's five-second minimum.
MINIMUM_AFTER_EMISSION_SECONDS = 6

DATABASE_READER = r'''
import json,time
import psycopg2
started=time.monotonic()
try:
    conn=psycopg2.connect(host='/var/run/postgresql',port=5432,dbname='postgres',
        user='postgres',connect_timeout=3,application_name='rbx-infra-baseline',
        options='-c default_transaction_read_only=on -c statement_timeout=1000 -c lock_timeout=200 -c idle_in_transaction_session_timeout=2000 -c search_path=pg_catalog')
    connected=time.monotonic();conn.autocommit=True
    cur=conn.cursor();cur.execute('BEGIN READ ONLY')
    cur.execute("SELECT current_setting('transaction_read_only'),current_setting('server_version_num')")
    readonly,version=cur.fetchone()
    if readonly!='on' or int(version)//10000!=16:raise ValueError('read_only_or_version_guard')
    begin=time.monotonic();cur.execute('SELECT 1');assert cur.fetchone()==(1,)
    probe_ms=(time.monotonic()-begin)*1000
    cur.execute("SELECT current_setting('max_connections')::int,current_setting('track_io_timing'),pg_postmaster_start_time()::text")
    maximum,io_timing,postmaster=cur.fetchone()
    cur.execute("""SELECT count(*)::int,
        count(*) FILTER (WHERE state='active')::int,
        count(*) FILTER (WHERE state='active' AND wait_event_type='Lock')::int,
        count(*) FILTER (WHERE state='idle in transaction')::int,
        count(*) FILTER (WHERE usename='langfuse')::int,
        count(*) FILTER (WHERE usename IS DISTINCT FROM 'langfuse')::int,
        count(*) FILTER (WHERE xact_start<clock_timestamp()-interval '5 minutes')::int
        FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid()""")
    activity=dict(zip(('connections','active','active_lock_waiters','idle_in_transaction',
        'langfuse_login_connections','non_langfuse_connections','transactions_over_5min'),cur.fetchone()))
    cur.execute('SELECT count(*)::int FROM pg_locks WHERE NOT granted')
    ungranted=cur.fetchone()[0]
    cur.execute("""SELECT datname,numbackends,xact_commit,xact_rollback,blks_read,blks_hit,
        deadlocks,temp_files,temp_bytes,blk_read_time,blk_write_time,stats_reset::text
        FROM pg_stat_database WHERE datname IS NOT NULL ORDER BY datname""")
    names=('database','backends','commits','rollbacks','blocks_read','blocks_hit','deadlocks','temp_files','temp_bytes','read_ms','write_ms','stats_reset')
    databases=[dict(zip(names,row)) for row in cur.fetchall()]
    cur.execute('ROLLBACK');conn.close()
    print(json.dumps({'ok':True,'connection_ms':round((connected-started)*1000,3),
        'select1_ms':round(probe_ms,3),'read_only_verified':True,'rollback_completed':True,
        'max_connections':maximum,'track_io_timing':io_timing,'postmaster_start':postmaster,
        'activity':activity,'ungranted_locks':ungranted,'databases':databases}))
except Exception as error:
    print(json.dumps({'ok':False,'error_type':type(error).__name__,
        'sqlstate':getattr(error,'pgcode',None)}))
    raise SystemExit(1)
'''


def pressure():
    result = {}
    for kind in ('cpu', 'memory', 'io'):
        entries = {}
        for line in (Path('/proc/pressure')/kind).read_text().splitlines():
            row = line.split()
            entries[row[0]] = {k: float(v) for k, v in (x.split('=') for x in row[1:])}
        result[kind] = entries
    return result


def host():
    memory = {x.split(':')[0]: int(x.split()[1])*1024
              for x in Path('/proc/meminfo').read_text().splitlines()
              if x.split(':')[0] in ('MemAvailable', 'MemTotal', 'SwapTotal')}
    disks = {}
    for line in Path('/proc/diskstats').read_text().splitlines():
        row = line.split()
        if len(row) >= 14 and not row[2].startswith(('loop', 'ram')):
            disks[row[2]] = list(map(int, row[3:14]))
    return {'monotonic': time.monotonic(), 'memory_bytes': memory,
            'cpu': list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:9])),
            'pressure': pressure(), 'disks': disks}


def sample(previous=None):
    current = host()
    child = subprocess.run(['/usr/sbin/runuser', '-u', 'postgres', '--',
                            '/usr/bin/python3', '-I', '-B', '-c', DATABASE_READER],
                           env={'PATH': '/usr/sbin:/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                           capture_output=True, text=True, timeout=9)
    try:
        database = json.loads(child.stdout) if len(child.stdout) <= 128*1024 else {}
    except ValueError:
        database = {}
    if child.returncode or not database.get('ok'):
        return {'ok': False, 'stage': 'read_only_database_observation',
                'error_type': database.get('error_type', 'ObserverUnavailable'),
                'sqlstate': database.get('sqlstate')}, current
    deltas = {}
    if previous:
        elapsed = current['monotonic']-previous['monotonic']
        ticks = [a-b for a, b in zip(current['cpu'], previous['cpu'])]
        total = sum(ticks)
        deltas['cpu_pct'] = dict(zip(('user', 'nice', 'system', 'idle', 'iowait', 'irq', 'softirq', 'steal'),
                                    [round(v/total*100, 3) for v in ticks]))
        disks = []
        for name, value in current['disks'].items():
            if name not in previous['disks']:
                continue
            delta = [a-b for a, b in zip(value, previous['disks'][name])]
            operations = delta[0]+delta[4]
            disks.append({'device': name, 'read_MiB_s': round(delta[2]*512/1048576/elapsed, 3),
                          'write_MiB_s': round(delta[6]*512/1048576/elapsed, 3),
                          'await_ms': round((delta[3]+delta[7])/operations, 3) if operations else None})
        deltas['disks'] = disks
    return {'ok': True, 'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
            'host': {'memory_bytes': current['memory_bytes'], 'pressure': current['pressure'], **deltas},
            'postgresql': database}, current


def main():
    if os.geteuid() != 0:
        raise SystemExit('Run through the reviewed administrative route')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=31)
    args = parser.parse_args()
    if not 4 <= args.samples <= 91:
        raise ValueError('sample_count_out_of_bounds')
    previous = host()
    time.sleep(1)
    started = time.monotonic()
    next_sample = started
    for index in range(args.samples):
        delay = next_sample-time.monotonic()
        if delay > 0:
            time.sleep(delay)
        row, previous = sample(previous)
        row['sample_index'] = index
        print(json.dumps(row), flush=True)
        if not row['ok']:
            return 1
        next_sample = max(started + (index + 1)*SAMPLE_INTERVAL_SECONDS,
                          time.monotonic() + MINIMUM_AFTER_EMISSION_SECONDS)
        if row['host']['memory_bytes']['MemAvailable'] < 8*1024**3:
            print(json.dumps({'ok': False, 'stage': 'baseline_admission',
                              'error_type': 'HostMemoryBelowGuard'}), flush=True)
            return 1
    print(json.dumps({'baseline_completed': True, 'samples': args.samples,
                      'elapsed_seconds': round(time.monotonic()-started, 3),
                      'production_mutation_requested': False}), flush=True)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(json.dumps({'ok': False, 'error_type': type(error).__name__}), flush=True)
        raise SystemExit(1)
