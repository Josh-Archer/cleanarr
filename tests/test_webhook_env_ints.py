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
        with patch.dict(os.environ, {'NTFY_COOLDOWN': '120'}):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.NTFY_COOLDOWN, 120)

    def test_stale_torrent_hours_negative_and_huge(self):
        with patch.dict(os.environ, {'CLEANARR_STALE_TORRENT_HOURS': '-5'}):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.CLEANARR_DEFAULTS['stale_torrent_hours'], 8)

        with patch.dict(os.environ, {'CLEANARR_STALE_TORRENT_HOURS': '100000000000'}):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.CLEANARR_DEFAULTS['stale_torrent_hours'], 999999999 * 24)


if __name__ == '__main__':
    unittest.main()
