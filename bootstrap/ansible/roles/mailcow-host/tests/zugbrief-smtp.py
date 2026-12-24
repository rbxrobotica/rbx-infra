"""Exercise real Postfix client authentication in a network-disabled container."""

import base64
import json
import os
import pathlib
import socketserver
import ssl
import subprocess as sp
import threading
import time
import uuid

if (
    not pathlib.Path("/run/.containerenv").exists()
    or os.getcwd() != "/opt/postfix/conf"
):
    raise SystemExit("Requires a disposable Podman container")
if (
    not __debug__
    or os.listdir("/sys/class/net") != ["lo"]
    or not pathlib.Path("/tmp/zugbrief-offline").is_file()
):
    raise SystemExit("Expected isolated test filesystem with loopback only")


def call(*argv, stdin="", check=True):
    p = sp.run(
        argv, text=True, input=stdin, capture_output=True, check=False, timeout=15
    )
    if check and p.returncode:
        print(p.stderr[-480:].replace(shared, "x").replace(dedicated, "y"), flush=True)
        p.check_returncode()
    return p


def install(mode, value, check=True):
    return call("/bin/sh", "/tmp/install.sh", mode, stdin=value + "\n", check=check)


shared, dedicated = str(uuid.uuid4()), str(uuid.uuid4())
db = pathlib.Path("zugbrief_sasl.db")
assert install("check", dedicated).stdout.strip() == "pending" and not db.exists()
assert install("install", "bad", False).returncode and not db.exists()
assert install("install", str(uuid.uuid4())).stdout.strip() == "installed"
assert install("install", dedicated).stdout.strip() == "installed"
assert install("install", dedicated).stdout.strip() == "current"
assert db.stat().st_mode & 0o777 == 0o600 and not pathlib.Path("zugbrief_sasl").exists()
call(
    "postmap",
    "-i",
    "hash:/opt/postfix/conf/sasl_passwd",
    stdin=f"[127.0.0.1]:1587 {shared}:{shared}\n",
)
maps = call("postconf", "-xh", "smtp_sasl_password_maps").stdout.strip()
parts = maps.split(" }, pipemap:")
assert len(parts) == 2 and "fail:zugbrief" in maps
print("Install, check, rotation, mode and idempotence passed", flush=True)

seen = []
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain("/tmp/test.crt", "/tmp/test.key")


class Capture(socketserver.StreamRequestHandler):
    def handle(self):
        sock = self.request
        sock.settimeout(8)
        stream = sock.makefile("rb")
        secure = False
        sock.sendall(b"220 test.invalid ESMTP\r\n")
        while True:
            line = stream.readline(4096)
            if not line:
                break
            cmd = line.split()[0].upper()
            if cmd == b"EHLO":
                sock.sendall(
                    b"250-test.invalid\r\n"
                    + (b"250 AUTH PLAIN\r\n" if secure else b"250 STARTTLS\r\n")
                )
            elif cmd == b"STARTTLS":
                sock.sendall(b"220 ready\r\n")
                sock = tls.wrap_socket(sock, server_side=True)
                stream = sock.makefile("rb")
                secure = True
            elif cmd == b"AUTH":
                assert secure
                auth = base64.b64decode(line.split()[-1]).split(b"\0")
                seen.append(
                    next(
                        (
                            name
                            for key, name in [
                                (shared, "shared"),
                                (dedicated, "dedicated"),
                            ]
                            if auth[-2:] == [key.encode(), key.encode()]
                        ),
                        "unknown",
                    )
                )
                sock.sendall(b"454 test complete\r\n")
            elif cmd == b"QUIT":
                sock.sendall(b"221 bye\r\n")
                break
            else:
                seen.append("unexpected")
                sock.sendall(b"451 no delivery\r\n")


def probe(sender, expected):
    seen.clear()
    status = ""
    call("postfix", "start")
    try:
        call(
            "sendmail",
            "-i",
            "-f",
            sender,
            "recipient@example.invalid",
            stdin="Subject: local authentication only\n\nfixture\n",
        )
        for _ in range(60):
            time.sleep(0.2)
            status = call("postqueue", "-j").stdout
            if "delay_reason" in status:
                break
        print(
            "SMTP",
            expected,
            "observed",
            seen,
            "deferred",
            "delay_reason" in status,
            flush=True,
        )
        assert "delay_reason" in status
        if seen != ([expected] if expected else []):
            print(status.replace(shared, "x").replace(dedicated, "y")[:540])
        assert seen == ([expected] if expected else [])
    finally:
        call("postfix", "stop")
        # The queue exists only inside this isolated test container.
        items = [json.loads(r) for r in status.splitlines()]
        assert len(items) == 1 and items[0]["sender"] == sender
        call("postsuper", "-d", items[0]["queue_id"])


with socketserver.ThreadingTCPServer(("127.0.0.1", 1587), Capture) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    probe("info@zugbrief.com", "dedicated")
    probe("user@other.invalid", "shared")
    probe("user@notzugbrief.com", "shared")
    probe("user@sub.zugbrief.com", "shared")
    probe("info+test@zugbrief.com", "dedicated")
    db.unlink()
    call(
        "postmap", "-i", "hash:/opt/postfix/conf/zugbrief_sasl", stdin="absent dummy\n"
    )
    probe("info@zugbrief.com", None)
    probe("user@other.invalid", "shared")
    db.unlink()
    probe("info@zugbrief.com", None)
    probe("user@other.invalid", "shared")
    server.shutdown()
