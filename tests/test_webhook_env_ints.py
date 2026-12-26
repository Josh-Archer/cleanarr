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

    def test_stale_torrent_hours_negative_and_huge(self):
        with patch.dict(os.environ, {'CLEANARR_STALE_TORRENT_HOURS': '-5'}):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.CLEANARR_DEFAULTS['stale_torrent_hours'], 8)

        with patch.dict(os.environ, {'CLEANARR_STALE_TORRENT_HOURS': '100000000000'}):
            mod = importlib.reload(webhook_app)
        self.assertEqual(mod.CLEANARR_DEFAULTS['stale_torrent_hours'], 999999999 * 24)

    def test_invalid_port_env_falls_back_to_default(self):
        for raw in ('abc', '-1', '0', '65536', '70000'):
            with self.subTest(PORT=raw):
                with patch.dict(os.environ, {'PORT': raw}, clear=True):
                    self.assertEqual(webhook_app._resolve_listen_port(), 8000)

    def test_invalid_plex_webhook_port_falls_back_to_default(self):
        for raw in ('abc', '-1', '0', '65536', '70000'):
            with self.subTest(PLEX_WEBHOOK_PORT=raw):
                with patch.dict(os.environ, {'PLEX_WEBHOOK_PORT': raw}, clear=True):
                    self.assertEqual(webhook_app._resolve_listen_port(), 8000)

    def test_valid_port_and_fallback_precedence(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(webhook_app._resolve_listen_port(), 8000)
        with patch.dict(os.environ, {'PORT': '18080', 'PLEX_WEBHOOK_PORT': '9000'}, clear=True):
            self.assertEqual(webhook_app._resolve_listen_port(), 18080)
        with patch.dict(os.environ, {'PLEX_WEBHOOK_PORT': '18080'}, clear=True):
            self.assertEqual(webhook_app._resolve_listen_port(), 18080)
        with patch.dict(os.environ, {'PORT': '1'}, clear=True):
            self.assertEqual(webhook_app._resolve_listen_port(), 1)
        with patch.dict(os.environ, {'PORT': '65535'}, clear=True):
            self.assertEqual(webhook_app._resolve_listen_port(), 65535)

    def test_webhook_entrypoint_uses_resolved_port(self):
        from apps.webhook import main as webhook_main

        for env, expected_port in (
            ({'PORT': 'abc'}, 8000),
            ({'PORT': '70000'}, 8000),
            ({'PLEX_WEBHOOK_PORT': '-1'}, 8000),
            ({'PORT': '18080'}, 18080),
        ):
            with self.subTest(env=env):
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch.object(webhook_main, '_start_background_threads') as start_threads,
                    patch.object(webhook_main.APP, 'run') as app_run,
                ):
                    webhook_main.main()
                start_threads.assert_called_once()
                app_run.assert_called_once_with(host='0.0.0.0', port=expected_port)


if __name__ == '__main__':
    unittest.main()
