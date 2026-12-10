#!/usr/bin/env python3
"""Verify a downloaded Public Presence bootstrap backup on the recovery host."""
import argparse
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from comms.backup_runner import BackupError, MAX_METADATA_BYTES, one_json, validate_receipt
from presence import bootstrap_restore_drill as drill


def read_bounded(path, limit):
    if path.is_symlink() or not path.is_file():
        raise drill.DrillError("regular_input_file_required")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise drill.DrillError("input_size_out_of_bounds")
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_receipts(receipt, download, ciphertext, recipient):
    if (not re.fullmatch(r"(?:[A-F0-9]{40}|[A-F0-9]{64})", recipient)
            or receipt.get("schema") != "rbx.public-presence.backup-receipt.v1"
            or receipt.get("encryption_recipient") != recipient
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z_[0-9a-f]{32}", receipt.get("id", ""))
            or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("manifest_sha256", ""))):
        raise drill.DrillError("invalid_presence_backup_receipt")
    integrity = {"sha256": digest(ciphertext), "size_bytes": len(ciphertext)}
    archive = validate_receipt(json.dumps(receipt.get("archive")).encode(), integrity,
                               scope="public-presence")
    if (receipt.get("location") != f"s3://{archive['bucket']}/{archive['key']}"
            or receipt.get("verified_at") != archive["verified_at"]
            or download.get("verified") is not True
            or any(download.get(key) != archive[key] for key in
                   ("bucket", "key", "version_id", "size_bytes", "sha256"))):
        raise drill.DrillError("versioned_download_differs_from_backup_receipt")
    return archive


def unpack(plaintext, receipt):
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:") as bundle:
        members = bundle.getmembers()
        if (len(members) != 2 or {m.name for m in members} != {"postgres.dump", "manifest.json"}
                or any(not m.isfile() or not 0 < m.size <= drill.LIMIT for m in members)
                or bundle.getmember("manifest.json").size > MAX_METADATA_BYTES):
            raise drill.DrillError("unexpected_bundle_members")
        raw = bundle.extractfile("manifest.json").read()
        dump = bundle.extractfile("postgres.dump").read()
    if digest(raw) != receipt["manifest_sha256"]:
        raise drill.DrillError("manifest_hash_mismatch")
    manifest = one_json(raw, "manifest")
    source = manifest["sources"]["postgres"]
    if (manifest.get("schema") != "rbx.public-presence.backup-manifest.v1"
            or manifest.get("id") != receipt["id"]
            or manifest.get("consistency") != "single_database_snapshot"
            or manifest.get("encryption") != {"format": "OpenPGP",
                                              "recipient_fingerprint": receipt["encryption_recipient"]}
            or source.get("database") != "public_presence" or source.get("major_version") != 16
            or source.get("format") != "pg_dump_custom"):
        raise drill.DrillError("unexpected_backup_source")
    if (not dump.startswith(b"PGDMP") or manifest["files"] !=
            {"postgres.dump": {"sha256": digest(dump), "size_bytes": len(dump)}}):
        raise drill.DrillError("dump_integrity_mismatch")
    return dump


def decrypt(ciphertext, recipient):
    # GnuPG reports both the encryption subkey and its primary certificate.
    # Read machine status separately from plaintext; never emit it or stderr.
    gpg = ["gpg", "--no-options", "--batch", "--no-tty", "--pinentry-mode", "error",
           "--no-auto-key-retrieve", "--max-output", str(drill.LIMIT), "--status-fd", "2",
           "--logger-file", os.devnull, "--output", "-", "--decrypt"]
    result = subprocess.run(gpg, input=ciphertext, capture_output=True, timeout=120, check=False)
    if result.returncode or not 0 < len(result.stdout) <= drill.LIMIT:
        raise drill.DrillError("decryption_failed")
    primary_keys = [fields[3] for line in result.stderr.splitlines() if
                    (fields := line.split())[:2] == [b"[GNUPG:]", b"DECRYPTION_KEY"] and len(fields) == 5]
    if primary_keys != [recipient.encode("ascii")]:
        raise drill.DrillError("actual_decryption_recipient_mismatch")
    return result.stdout


def verify(archive_file, receipt_file, download_file, recipient):
    ciphertext = read_bounded(archive_file, drill.LIMIT)
    receipt = one_json(read_bounded(receipt_file, MAX_METADATA_BYTES), "backup receipt")
    download = one_json(read_bounded(download_file, MAX_METADATA_BYTES), "versioned download")
    archive = check_receipts(receipt, download, ciphertext, recipient)
    started = time.monotonic()
    plaintext = decrypt(ciphertext, recipient)
    dump = unpack(plaintext, receipt)
    drill.restore_empty_database(dump)
    return {"schema": "rbx.public-presence.external-bootstrap-restore.v1", "id": receipt["id"],
            "restored_at": dt.datetime.now(dt.timezone.utc).isoformat(), "archive": archive,
            "recipient_fingerprint": recipient, "manifest_sha256": receipt["manifest_sha256"],
            "dump_sha256": digest(dump),
            "database": "public_presence", "restored_application_tables": 0,
            "container_image": drill.IMAGE, "restore_network": "none", "storage": "tmpfs",
            "restore_seconds": round(time.monotonic() - started, 3),
            "key_custody": "outside_this_drill", "production_writes": False}


def save_proof(proof, path):
    if path.parent.stat().st_mode & 0o077:
        raise drill.DrillError("proof_directory_must_be_private")
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(proof, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--download-receipt", type=Path, required=True)
    parser.add_argument("--expected-recipient", required=True)
    parser.add_argument("--proof", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = verify(args.archive, args.receipt, args.download_receipt, args.expected_recipient)
        save_proof(report, args.proof)
        print(json.dumps({"status": "restored_in_isolation", "id": report["id"]}))
    except (drill.DrillError, BackupError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
            tarfile.TarError):
        print("External bootstrap verification failed; source details suppressed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
