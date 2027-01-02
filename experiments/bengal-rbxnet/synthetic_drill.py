"""Encrypt and recover two generated file trees. Accept no real data or credentials."""
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time

SPEC = importlib.util.spec_from_file_location("fixtures", Path(__file__).with_name("test_offline.py"))
FIXTURES = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURES)


def roundtrip(workspace, component):
    started = time.monotonic()
    source = FIXTURES.fixture(workspace, component)
    bundle = workspace / "generated.tar"
    encrypted = workspace / "generated.tar.gpg"
    restore = workspace / "restore"
    restore.mkdir(mode=0o700)
    with tarfile.open(bundle, mode="x") as archive:
        archive.add(source, arcname=component)
    phrase = (secrets.token_urlsafe(48) + "\n").encode("ascii")

    def isolated(home, *args):
        home.mkdir(mode=0o700)
        try:
            return subprocess.run(
                ["gpg", "--homedir", str(home), "--no-options", "--batch", "--no-tty",
                 "--no-symkey-cache", "--pinentry-mode", "loopback", "--passphrase-fd", "0", *args],
                input=phrase, capture_output=True, check=True, timeout=30).stdout
        finally:
            subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"],
                           capture_output=True, check=True, timeout=10)

    isolated(workspace / "writer", "--symmetric", "--cipher-algo", "AES256",
             "--output", str(encrypted), str(bundle))
    clear = isolated(workspace / "reader", "--decrypt", str(encrypted))
    if clear != bundle.read_bytes():
        raise ValueError("synthetic archive mismatch")
    # Only extract our own byte-identical generated fixture.
    with tarfile.open(fileobj=io.BytesIO(clear), mode="r:") as archive:
        archive.extractall(restore, filter="data")
    result = FIXTURES.CHECK.compare(component, source, restore / component)
    result.update(synthetic=True, encrypted_bytes=encrypted.stat().st_size,
                  elapsed_ms=round((time.monotonic() - started) * 1000))
    return result


if __name__ == "__main__":
    if len(sys.argv) != 1:
        sys.exit("This drill accepts no arguments")
    # tarfile data_filter recreates directories using the process umask.
    os.umask(0o077)
    for part in ("ergo", "znc"):
        with tempfile.TemporaryDirectory() as temp:
            print(json.dumps(roundtrip(Path(temp).resolve(), part)))
