"""An external bootstrap restore binds the exact version, bundle and isolated target."""
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from presence import verify_external_bootstrap as tool

RECIPIENT = "A" * 40
RUN_ID = "20261210T100000Z_" + "b" * 32


def json_bytes(data):
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()


def bundle_for(dump, recipient, change=None, extra_member=False):
    manifest = {"schema": "rbx.public-presence.backup-manifest.v1", "id": RUN_ID,
                "consistency": "single_database_snapshot",
                "sources": {"postgres": {"database": "public_presence", "major_version": 16,
                                         "format": "pg_dump_custom"}},
                "encryption": {"format": "OpenPGP", "recipient_fingerprint": recipient},
                "files": {"postgres.dump": {"size_bytes": len(dump), "sha256": tool.digest(dump)}}}
    if change:
        change(manifest)
    raw = json_bytes(manifest)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as bundle:
        members = [("manifest.json", raw), ("postgres.dump", dump)]
        if extra_member:
            members.append(("postgres.dump", dump))
        for name, data in members:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            bundle.addfile(member, io.BytesIO(data))
    return stream.getvalue(), tool.digest(raw)


def receipts_for(ciphertext, manifest_hash, recipient):
    archive = {"schema": "rbx.public-presence.archive-receipt.v1", "sha256": tool.digest(ciphertext),
               "size_bytes": len(ciphertext), "bucket": "fixture-bucket",
               "key": "public-presence/backups/full/fixture.gpg", "version_id": "fixture-version",
               "verified_at": "2026-12-10T10:00:00Z"}
    download = {k: archive[k] for k in ("bucket", "key", "version_id", "sha256", "size_bytes")}
    download["verified"] = True
    receipt = {"schema": "rbx.public-presence.backup-receipt.v1", "id": RUN_ID,
               "archive": archive, "location": f"s3://{archive['bucket']}/{archive['key']}",
               "verified_at": archive["verified_at"], "manifest_sha256": manifest_hash,
               "encryption_recipient": recipient}
    return receipt, download


def save_inputs(base, ciphertext, receipt, download):
    files = [base / name for name in ("object.gpg", "backup.json", "download.json")]
    for path, data in zip(files, (ciphertext, json_bytes(receipt), json_bytes(download))):
        path.write_bytes(data)
    return files


class ExternalBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.cipher = b"synthetic encrypted payload"
        self.dump = b"PGDMP synthetic content"
        self.bundle, manifest_hash = bundle_for(self.dump, RECIPIENT)
        self.receipt, self.download = receipts_for(self.cipher, manifest_hash, RECIPIENT)

    def test_binds_download_to_ciphertext_version_scope_and_recipient_before_decryption(self):
        for field, value in (("version_id", "another"), ("key", "other.gpg"), ("bucket", "other"),
                             ("sha256", "0"*64), ("size_bytes", 9), ("verified", False)):
            with self.subTest(field=field), self.assertRaises(tool.drill.DrillError):
                tool.check_receipts(self.receipt, {**self.download, field: value}, self.cipher, RECIPIENT)
        for field, value in (("key", "comms/backups/full/o.gpg"), ("version_id", "null")):
            receipt = copy.deepcopy(self.receipt)
            receipt["archive"][field] = value
            with self.subTest(field=field), self.assertRaises(tool.BackupError):
                tool.check_receipts(receipt, self.download, self.cipher, RECIPIENT)
        with self.assertRaises(tool.BackupError):
            tool.check_receipts(self.receipt, self.download, self.cipher + b"x", RECIPIENT)
        with self.assertRaises(tool.drill.DrillError):
            tool.check_receipts(self.receipt, self.download, self.cipher, "F" * 40)

    def test_requires_gpg_to_attest_the_expected_primary_fingerprint(self):
        expected_status = ("[GNUPG:] DECRYPTION_KEY " + "C" * 40 + " " + RECIPIENT + " u").encode()
        for status in (b"", expected_status.replace(RECIPIENT.encode(), b"B" * 40),
                       expected_status + b"\n" + expected_status):
            completed = subprocess.CompletedProcess([], 0, self.bundle, status)
            with patch.object(tool.subprocess, "run", return_value=completed), \
                    self.assertRaisesRegex(tool.drill.DrillError, "actual_decryption_recipient_mismatch"):
                tool.decrypt(self.cipher, RECIPIENT)
        completed = subprocess.CompletedProcess([], 0, self.bundle, expected_status)
        with patch.object(tool.subprocess, "run", return_value=completed):
            self.assertEqual(tool.decrypt(self.cipher, RECIPIENT), self.bundle)

    def test_rejects_wrong_manifest_dump_or_extra_members(self):
        for change in (lambda m: m.update(id="wrong"),
                       lambda m: m["sources"]["postgres"].update(database="comms"),
                       lambda m: m["sources"]["postgres"].update(major_version=15),
                       lambda m: m["encryption"].update(recipient_fingerprint="F" * 40),
                       lambda m: m["files"]["postgres.dump"].update(size_bytes=4),
                       lambda m: m["files"]["postgres.dump"].update(sha256="a" * 64)):
            data, manifest_hash = bundle_for(self.dump, RECIPIENT, change)
            with self.assertRaises(tool.drill.DrillError):
                tool.unpack(data, {**self.receipt, "manifest_sha256": manifest_hash})
        for data, expected_hash in ((self.bundle, "a" * 64),
                                    bundle_for(self.dump, RECIPIENT, extra_member=True)):
            with self.assertRaises(tool.drill.DrillError):
                tool.unpack(data, {**self.receipt, "manifest_sha256": expected_hash})

    def test_restore_only_verified_dump_and_keep_existing_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            files = save_inputs(base, self.cipher, self.receipt, self.download)
            with patch.object(tool, "decrypt", return_value=self.bundle) as decrypt, \
                    patch.object(tool.drill, "restore_empty_database") as restore:
                result = tool.verify(*files, RECIPIENT)
                decrypt.assert_called_once_with(self.cipher, RECIPIENT)
                restore.assert_called_once_with(self.dump)
            self.assertEqual(result["archive"]["version_id"], "fixture-version")
            output = base / "proof.json"
            tool.save_proof(result, output)
            self.assertEqual(output.stat().st_mode & 0o077, 0)
            with self.assertRaises(FileExistsError):
                tool.save_proof({"other": True}, output)
            self.assertEqual(json.loads(output.read_bytes()), result)
            with patch.object(tool, "decrypt", side_effect=tool.drill.DrillError("decryption_failed")), \
                    patch.object(tool.drill, "restore_empty_database") as restore:
                with self.assertRaises(tool.drill.DrillError):
                    tool.verify(*files, RECIPIENT)
                restore.assert_not_called()

    @unittest.skipUnless(os.getenv("PRESENCE_SYNTHETIC_PODMAN_TEST") == "1",
                         "requires the cached PostgreSQL 16 image and rootless Podman")
    def test_real_gpg_and_network_isolated_postgres(self):
        # Only the two S3 transport receipts are fixtures. No production keyring is consulted.
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            keyring = base / "gnupg"
            keyring.mkdir(mode=0o700)
            with patch.dict(os.environ, {"GNUPGHOME": str(keyring)}):
                gpg = ["gpg", "--no-options", "--batch", "--no-tty"]
                try:
                    subprocess.run(gpg + ["--passphrase", "", "--quick-gen-key", "Temporary test",
                                          "rsa2048", "encr", "1d"], check=True, capture_output=True)
                    listing = subprocess.check_output(gpg + ["--with-colons", "--list-keys"])
                    recipient = next(line.split(":")[9] for line in listing.decode().splitlines()
                                     if line.startswith("fpr:"))
                    dump = subprocess.check_output([
                        "podman", "run", "--pull=never", "--rm", "--network", "none", "--read-only",
                        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                        "--tmpfs", tool.drill.CONTAINER_TMPFS, "--entrypoint", "sh", tool.drill.IMAGE,
                        "-ec", "initdb -A trust -D /tmp/source >/dev/null; "
                               "pg_ctl -D /tmp/source -l /tmp/source.log -o '-h 127.0.0.1 -k /tmp' -w start >/dev/null; "
                               "createdb -h /tmp public_presence; "
                               "pg_dump -h /tmp -d public_presence --format=custom --no-owner --no-privileges"])
                    bundle, manifest_hash = bundle_for(dump, recipient)
                    cipher = subprocess.check_output(gpg + ["--trust-model", "always", "--recipient",
                                                           recipient, "--encrypt"], input=bundle)
                    subprocess.run(gpg + ["--passphrase", "", "--quick-gen-key", "Other test recipient",
                                          "rsa2048", "encr", "1d"], check=True, capture_output=True)
                    other_cipher = subprocess.check_output(gpg + ["--trust-model", "always", "--recipient",
                                                                 "Other test recipient", "--encrypt"], input=bundle)
                    other_receipt, other_download = receipts_for(other_cipher, manifest_hash, recipient)
                    other_files = save_inputs(base, other_cipher, other_receipt, other_download)
                    with patch.object(tool.drill, "restore_empty_database") as restore:
                        with self.assertRaisesRegex(tool.drill.DrillError, "actual_decryption_recipient_mismatch"):
                            tool.verify(*other_files, recipient)
                        restore.assert_not_called()
                    receipt, download = receipts_for(cipher, manifest_hash, recipient)
                    result = tool.verify(*save_inputs(base, cipher, receipt, download), recipient)
                    self.assertEqual(result["dump_sha256"], tool.digest(dump))
                    self.assertEqual(result["restored_application_tables"], 0)
                finally:
                    subprocess.run(["gpgconf", "--homedir", str(keyring), "--kill", "gpg-agent"],
                                   check=False)


if __name__ == "__main__":
    unittest.main()
