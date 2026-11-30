import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch


source = Path(__file__).resolve().parents[1] / 'etcd-local-textfile.py'
spec = importlib.util.spec_from_file_location('etcd_local_textfile', source)
etcd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(etcd)


class LocalEtcdTextfileTests(unittest.TestCase):
    def test_native_metric_and_failure_are_distinct(self):
        for status, body, expected in (
            (200, b'etcd_server_has_leader 1\n', 1),
            (200, b'etcd_server_has_leader 0\n', 0),
            (200, b'# missing gauge\n', None),
            (200, b'etcd_server_has_leader 1\netcd_server_has_leader 0\n', None),
            (503, b'etcd_server_has_leader 1\n', None),
        ):
            with self.subTest(status=status, body=body):
                connection = MagicMock()
                response = connection.getresponse.return_value.__enter__.return_value
                response.status = status
                response.read.return_value = body
                with patch.object(etcd.http.client, 'HTTPConnection', return_value=connection) as factory:
                    self.assertEqual(etcd.read_leader(), expected)
                factory.assert_called_once_with('127.0.0.1', 2381, timeout=3)
                connection.request.assert_called_once_with('GET', '/metrics')
                connection.close.assert_called_once()

    def test_failed_probe_replaces_old_leader_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'native.prom'
            with patch.object(etcd, 'read_leader', side_effect=[1, None]):
                etcd.publish(output)
                self.assertIn('rbx_etcd_local_has_leader 1', output.read_text())
                etcd.publish(output)
            self.assertIn('rbx_etcd_local_probe_success 0', output.read_text())
            self.assertNotIn('rbx_etcd_local_has_leader', output.read_text())
            self.assertEqual(output.stat().st_mode & 0o777, 0o644)
            self.assertEqual(list(Path(directory).iterdir()), [output])
