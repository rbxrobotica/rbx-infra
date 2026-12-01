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
            (200, b'etcd_server_has_leader 1\n', {'rbx_etcd_local_has_leader': 1}),
            (200, b'etcd_server_has_leader 0\n', {'rbx_etcd_local_has_leader': 0}),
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
                    self.assertEqual(etcd.read_observation(), expected)
                factory.assert_called_once_with('127.0.0.1', 2381, timeout=3)
                connection.request.assert_called_once_with('GET', '/metrics')
                connection.close.assert_called_once()

    def test_failed_probe_replaces_old_leader_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'native.prom'
            valid = {
                'rbx_etcd_local_has_leader': 1,
                'rbx_etcd_local_disk_wal_fsync_duration_seconds_count': 14.0,
            }
            with patch.object(etcd, 'read_observation', side_effect=[valid, None]):
                etcd.publish(output)
                self.assertIn('rbx_etcd_local_has_leader 1', output.read_text())
                self.assertIn('rbx_etcd_local_disk_wal_fsync_duration_seconds_count 14.0', output.read_text())
                etcd.publish(output)
            self.assertIn('rbx_etcd_local_probe_success 0', output.read_text())
            self.assertNotIn('rbx_etcd_local_has_leader', output.read_text())
            self.assertNotIn('rbx_etcd_local_disk_wal_fsync_duration_seconds_count', output.read_text())
            self.assertEqual(output.stat().st_mode & 0o777, 0o644)
            self.assertEqual(list(Path(directory).iterdir()), [output])

    def test_allowlisted_diagnostics_do_not_emit_invalid_or_missing_series(self):
        body = (
            b'etcd_server_has_leader 1\n'
            b'etcd_server_slow_read_indexes_total 7\n'
            b'etcd_disk_wal_fsync_duration_seconds_count 4\n'
            b'etcd_disk_wal_fsync_duration_seconds_sum 0.24\n'
            b'etcd_disk_backend_commit_duration_seconds_sum NaN\n'
            b'etcd_server_read_indexes_failed_total 4\n'
            b'etcd_server_read_indexes_failed_total 8\n'
            b'etcd_network_peer_round_trip_time_seconds_count{To="9fe1"} 10\n'
            b'etcd_network_peer_round_trip_time_seconds_sum{To="9fe1"} 0.15\n'
            b'etcd_network_peer_round_trip_time_seconds_sum{To="unexpected-label"} 0.4\n'
            b'etcd_arbitrary_metric 3\n'
        )
        self.assertEqual(etcd.parse_observation(body), {
            'rbx_etcd_local_has_leader': 1,
            'rbx_etcd_local_server_slow_read_indexes_total': 7.0,
            'rbx_etcd_local_disk_wal_fsync_duration_seconds_count': 4.0,
            'rbx_etcd_local_disk_wal_fsync_duration_seconds_sum': 0.24,
            'rbx_etcd_local_network_peer_round_trip_time_seconds_count{peer="9fe1"}': 10.0,
            'rbx_etcd_local_network_peer_round_trip_time_seconds_sum{peer="9fe1"}': 0.15,
        })

    def test_peer_cardinality_limit_keeps_unlabelled_observations(self):
        peers = ''.join(
            f'etcd_network_peer_round_trip_time_seconds_count{{To="{i:x}"}} 1\n'
            for i in range(etcd.MAX_PEERS + 1)
        )
        self.assertEqual(
            etcd.parse_observation(b'etcd_server_has_leader 1\n' + peers.encode()),
            {'rbx_etcd_local_has_leader': 1},
        )
