#!/usr/bin/env python3
"""Stream only the fixed read-only observer over the existing administrative route."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=31)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not 4 <= args.samples <= 91:
        raise SystemExit('Sample count must be 4..91')
    code = Path(__file__).with_name('observe_jaguar.py').read_text()
    ssh = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
           '-o', 'StrictHostKeyChecking=yes', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes']
    remote = shlex.join(ssh+['-o', 'User=root', 'jaguar',
                             shlex.join(['python3', '-I', '-B', '-u', '-c', code,
                                         '--samples', str(args.samples)])])
    # Prepare the private evidence destination before opening the remote route.
    capture = (os.fdopen(os.open(args.output, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w')
               if args.output else None)
    process = None
    try:
        process = subprocess.Popen(ssh+['thinkcentre', remote], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True)
        for line in process.stdout:
            if len(line) > 128*1024:
                raise ValueError('row_limit')
            row = json.loads(line)
            if capture:
                capture.write(line)
                capture.flush()
            print(json.dumps(row), flush=True)
        result = process.wait(timeout=12)
        if result:
            print(json.dumps({'ok': False, 'error_type': 'AdministrativeRouteUnavailable'}), flush=True)
        return result
    except (OSError, ValueError, subprocess.SubprocessError):
        return 78
    finally:
        if process and process.poll() is None:
            process.terminate()
            process.wait(timeout=12)
        if capture:
            capture.close()


if __name__ == '__main__':
    raise SystemExit(main())
