import importlib
import os
import sys
import unittest
from unittest.mock import patch

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from cleanarr import webhook_app


class WebhookEnvIntTests(unittest.TestCase):
    def tearDown(self):
        importlib.reload(webhook_app)

    def test_invalid_int_env_falls_back_to_defaults(self):
        bad = {
            'CLEANARR_TRANSMISSION_PORT': 'abc',
            'CLEANARR_STALE_TORRENT_HOURS': '8h',
            'NTFY_HEALTH_INTERVAL': '1m',
            'NTFY_COOLDOWN': '1h',
            'PLEX_SYNC_PROGRESS_MIN_ADVANCE_MS': 'fast',
        }
        with patch.dict(os.environ, bad):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.CLEANARR_DEFAULTS['transmission']['port'], 9091)
        self.assertEqual(mod.CLEANARR_DEFAULTS['stale_torrent_hours'], 8)
        self.assertEqual(mod.NTFY_HEALTH_INTERVAL, 60)
        self.assertEqual(mod.NTFY_COOLDOWN, 3600)
        self.assertEqual(mod.SYNC_PROGRESS_MIN_ADVANCE_MS, 15000)

    def test_valid_int_env_is_used(self):
        with patch.dict(os.environ, {'NTFY_COOLDOWN': '120', 'CLEANARR_TRANSMISSION_PORT': '1234'}):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.NTFY_COOLDOWN, 120)
        self.assertEqual(mod.CLEANARR_DEFAULTS['transmission']['port'], 1234)

    def test_transmission_port_out_of_range_falls_back_to_default(self):
        from loguru import logger
        for bad_port in ('0', '-1', '65536', '70000'):
            with self.subTest(port=bad_port):
                with patch.object(logger, 'warning') as warn_mock:
                    with patch.dict(os.environ, {'CLEANARR_TRANSMISSION_PORT': bad_port}):
                        mod = importlib.reload(webhook_app)
                self.assertEqual(mod.CLEANARR_DEFAULTS['transmission']['port'], 9091)
                self.assertTrue(
                    any('CLEANARR_TRANSMISSION_PORT' in str(call.args[0]) for call in warn_mock.call_args_list if call.args),
                    f"Expected warning for port={bad_port}, got {warn_mock.call_args_list!r}",
                )

    def test_transmission_port_boundary_values_parse(self):
        for good_port in (1, 65535):
            with self.subTest(port=good_port):
                with patch.dict(os.environ, {'CLEANARR_TRANSMISSION_PORT': str(good_port)}):
                    mod = importlib.reload(webhook_app)
                self.assertEqual(mod.CLEANARR_DEFAULTS['transmission']['port'], good_port)


if __name__ == '__main__':
    unittest.main()
