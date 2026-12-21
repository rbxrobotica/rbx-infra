#!/usr/bin/env python3
"""Stream only the fixed read-only observer over the existing administrative route."""
import argparse
import json
import os
from pathlib import Path
import shlex
import selectors
import signal
import subprocess
import sys
import time


class CollectorDeadline(Exception):
    pass


def records(stream, deadline, idle_seconds=20):
    pending = b''
    progress_deadline = time.monotonic()+idle_seconds
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while True:
            left = min(progress_deadline, deadline)-time.monotonic()
            if left <= 0 or not selector.select(left):
                raise CollectorDeadline()
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                if pending:
                    raise ValueError('truncated_record')
                return
            pending += chunk
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                if len(line) > 128*1024:
                    raise ValueError('record_limit')
                row = json.loads(line)
                progress_deadline = time.monotonic()+idle_seconds
                yield row
            if len(pending) > 128*1024:
                raise ValueError('record_limit')


def terminate_owned(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=31)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not 4 <= args.samples <= 91:
        raise SystemExit('Sample count must be 4..91')
    code = Path(__file__).with_name('observe_jaguar.py').read_text()
    ssh = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
           '-o', 'StrictHostKeyChecking=yes', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
           '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2']
    overall = (args.samples-1)*10+30
    remote = shlex.join(ssh+['-o', 'User=root', 'jaguar',
                             shlex.join(['/usr/bin/timeout', '--kill-after=5s', str(overall)+'s',
                                         'python3', '-I', '-B', '-u', '-c', code,
                                         '--samples', str(args.samples)])])
    # Prepare the private evidence destination before opening the remote route.
    capture = (os.fdopen(os.open(args.output, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w')
               if args.output else None)
    process = None

    def emit(row, console=True):
        line = json.dumps(row)+'\n'
        if capture:
            capture.write(line)
            capture.flush()
        if console:
            sys.stdout.write(line)
            sys.stdout.flush()

    def expired(signum, frame):
        raise CollectorDeadline()

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(overall+10)
    try:
        process = subprocess.Popen(ssh+['thinkcentre', remote], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
        completion, count = None, 0
        for row in records(process.stdout, time.monotonic()+overall):
            if not isinstance(row, dict) or completion is not None:
                raise ValueError('invalid_record')
            if row.get('baseline_completed'):
                completion = row
                continue
            emit(row)
            if row.get('ok') is not True:
                return 78
            if row.get('sample_index') != count:
                raise ValueError('observer_sequence')
            count += 1
        if (process.wait(timeout=3) != 0 or completion is None
                or completion.get('samples') != count or count != args.samples):
            raise ValueError('collector_completion_missing')
        emit({**completion, 'collector_completed': True})
        return 0
    except (OSError, ValueError, subprocess.SubprocessError, CollectorDeadline, KeyboardInterrupt):
        try:
            emit({'ok': False, 'error_type': 'CollectorFailedOrTimedOut'})
        except OSError:
            pass
        return 78
    finally:
        signal.alarm(0)
        terminate_owned(process)
        if capture:
            capture.close()


if __name__ == '__main__':
    raise SystemExit(main())
