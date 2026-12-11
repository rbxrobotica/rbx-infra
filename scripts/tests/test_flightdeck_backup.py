import hashlib
import http.client
import io
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from comms.backup_runner import Config, BackupError
from flightdeck import upload_full_backup
from plausible.s3_archive import Config as ArchiveConfig, RequestError, validate_key, ArchiveError


class FlightDeckBackupScope(unittest.TestCase):
    def test_scope_cannot_redirect_other_apps_or_admit_another_database(self):
        with tempfile.TemporaryDirectory() as directory:
            public_key=Path(directory)/'recipient.asc'
            public_key.write_text('test fixture, not a real key')
            env={'DATABASE_URL':'postgres://reader:fixture@localhost/flightdeck',
                 'S3_ARCHIVE_ENDPOINT':'https://example.com','S3_ARCHIVE_BUCKET':'test-bucket',
                 'AWS_ACCESS_KEY_ID':'fixture','AWS_SECRET_ACCESS_KEY':'fixture',
                 'BACKUP_RECIPIENT_FINGERPRINT':'1'*40,'BACKUP_PUBLIC_KEY_FILE':str(public_key)}
            config=Config(env,scope='flightdeck')
            self.assertEqual(config.database,'flightdeck')
            self.assertEqual(config.pg_env['PGOPTIONS'],'-c default_transaction_read_only=on')
            self.assertEqual(config.archive_script.parent.name,'flightdeck')
            self.assertEqual(config.archive_script.name, 'upload_full_backup.py')
            with self.assertRaises(BackupError): Config(env,scope='comms')
            with self.assertRaises(BackupError): Config({**env,'DATABASE_URL':'postgres://reader:fixture@localhost/rbx_comms'},scope='flightdeck')
            with self.assertRaises(BackupError): Config({**env,'AWS_ACCESS_KEY_ID':''},scope='flightdeck')

    def test_archive_collection_is_separate(self):
        self.assertEqual(validate_key('flightdeck/backups/full/2026-11-16/test.gpg',scope='flightdeck'),
                         'flightdeck/backups/full/2026-11-16/test.gpg')
        for scope in ('comms','plausible','public-presence'):
            with self.assertRaises(ArchiveError): validate_key('flightdeck/backups/full/test.gpg',scope=scope)
        with self.assertRaises(ArchiveError): validate_key('comms/backups/full/test.gpg',scope='flightdeck')


class FlightDeckReadback(unittest.TestCase):
    payload = b"encrypted backup fixture"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "archive.gpg"
        self.path.write_bytes(self.payload)
        self.client = upload_full_backup.FullBackupUpload(ArchiveConfig(
            "https://storage.example.test", "test-bucket", "eu-central-1", "fixture", "fixture", scope="flightdeck"))

    def response(self, body=b"", *, version="v1"):
        response = io.BytesIO(body)
        response.headers = {"x-amz-version-id": version, "Content-Length": str(len(self.payload))}
        return response

    def test_ambiguous_upload_recovers_same_key_after_delayed_visibility_and_read(self):
        with mock.patch.object(self.client, "check_bucket") as bucket, \
                mock.patch.object(upload_full_backup.time, "sleep") as sleep, \
                mock.patch.object(self.client, "_request", side_effect=[
                    RequestError(None), RequestError(404, "NoSuchKey"), self.response(),
                    RequestError(503, "SlowDown"), self.response(self.payload)]) as request:
            receipt = self.client.upload(self.path)
        bucket.assert_called_once_with()
        calls = request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["PUT", "HEAD", "HEAD", "GET", "GET"])
        self.assertEqual(len({call.kwargs["key"] for call in calls}), 1)
        self.assertEqual(calls[0].kwargs["headers"]["If-None-Match"], "*")
        self.assertEqual([call.kwargs["query"] for call in calls[-2:]], [{"versionId": "v1"}] * 2)
        self.assertEqual(sleep.call_args_list, [mock.call(15), mock.call(45)])
        self.assertTrue(receipt["recovered_after_ambiguous_put"])
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.payload).hexdigest())

    def test_interrupted_response_body_restarts_digest_and_transport_failure_is_bounded(self):
        interrupted = self.response(self.payload)
        interrupted.read = mock.Mock(side_effect=[self.payload[:2], http.client.IncompleteRead(b"fixture")])
        with mock.patch.object(self.client, "check_bucket"), \
                mock.patch.object(upload_full_backup.time, "sleep") as sleep, \
                mock.patch.object(self.client, "_request", side_effect=[self.response(), self.response(),
                    interrupted, RequestError(None), self.response(self.payload)]) as request:
            receipt = self.client.upload(self.path)
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual([call.args[0] for call in request.call_args_list], ["PUT", "HEAD", "GET", "GET", "GET"])
        self.assertEqual(sleep.call_count, 2)
        with mock.patch.object(self.client, "_request", side_effect=RequestError(None)) as head, \
                mock.patch.object(upload_full_backup.time, "sleep") as sleep, self.assertRaises(RequestError):
            self.client.head(receipt["key"], receipt["version_id"])
        head.assert_called_once()
        sleep.assert_not_called()

    def test_readback_fails_closed_on_hash_version_or_permissions(self):
        bad_responses = (
            (self.response(b"x" * len(self.payload)), "SHA-256"),
            (self.response(self.payload, version="v2"), "different object version"),
            (RequestError(403, "AccessDenied"), "HTTP 403"),
        )
        for bad_body, error in bad_responses:
            with self.subTest(error=error), mock.patch.object(self.client, "check_bucket"), \
                    mock.patch.object(upload_full_backup.time, "sleep") as sleep, \
                    mock.patch.object(self.client, "_request", side_effect=[
                        self.response(), self.response(), bad_body]) as request:
                with self.assertRaisesRegex(ArchiveError, error):
                    self.client.upload(self.path)
                self.assertEqual(request.call_count, 3)
                sleep.assert_not_called()


if __name__ == '__main__': unittest.main()
