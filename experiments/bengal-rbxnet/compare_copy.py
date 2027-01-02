"""Compare two trusted, quiescent offline trees. Never connect to IRC or a database."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys


REQUIRED = {
    "ergo": {"compose.yaml", ".env", "config/ircd.yaml", "config/ircd.db",
             "config/ergo_history.db", "config/tls/fullchain.pem", "config/tls/privkey.pem"},
    "znc": {"compose.yaml", ".env", "config/configs/znc.conf", "config/znc.pem"},
}
PRIVATE = {".env", "config/ircd.yaml", "config/ircd.db", "config/ergo_history.db",
           "config/ergo_history.db-wal", "config/ergo_history.db-shm", "config/tls/privkey.pem",
           "config/configs/znc.conf", "config/znc.pem"}


def require(condition):
    if not condition:
        raise ValueError("invalid staged copy")


def fingerprint(meta):
    return (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)


def inventory(component, root):
    files = set()
    records = {}
    size = 0

    def visit(path):
        nonlocal size
        info = path.lstat()
        key = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(info.st_mode)
        require(not mode & 0o7000)
        if stat.S_ISDIR(info.st_mode):
            records[key] = ("directory", mode, info.st_uid, info.st_gid)
            for child in path.iterdir():
                visit(child)
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            if key in PRIVATE:
                require(not mode & 0o077)
            if key in REQUIRED[component]:
                require(info.st_size > 0)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                require(fingerprint(os.fstat(fd)) == fingerprint(info))
                digest = hashlib.file_digest(stream, "sha256").digest()
            records[key] = ("file", mode, info.st_uid, info.st_gid, info.st_size, digest)
            files.add(key)
            size += info.st_size
        require(fingerprint(path.lstat()) == fingerprint(info))

    visit(root)
    require(REQUIRED[component] <= files)
    if component == "znc":
        for folder in ("config/users", "config/moddata"):
            require(folder in records and records[folder][0] == "directory")
    return records, len(files), size


def compare(component, source, restored):
    # Use only controlled offline staging. Never follow links, even in the parent path.
    for root in (source, restored):
        require(root.is_absolute() and root.resolve(strict=True) == root)
        require(root.is_dir() and not root.is_relative_to("/srv/rbx/irc"))
    require(not source.samefile(restored))
    require(not source.is_relative_to(restored) and not restored.is_relative_to(source))
    before, count, size = inventory(component, source)
    after, _, _ = inventory(component, restored)
    require(before == after)
    return {"component": component, "file_count": count, "bytes": size,
            "copy_matches": True, "application_restore_proven": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=REQUIRED)
    parser.add_argument("source", type=Path)
    parser.add_argument("restored", type=Path)
    args = parser.parse_args()
    try:
        result = compare(args.component, args.source, args.restored)
    except (OSError, RuntimeError, ValueError):
        print('{"copy_matches":false,"application_restore_proven":false}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
