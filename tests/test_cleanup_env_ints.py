import importlib
import os
import sys
import tempfile
import unittest
from unittest import mock

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.append(repo_root)

os.environ.setdefault('CLEANARR_LOG_FILE', os.path.join(tempfile.gettempdir(), 'cleanarr_test.log'))

VARS = {
    "CLEANARR_TRANSMISSION_PORT": ("transmission", "port", 9091),
    "CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS": ("transmission", "rpc_timeout_seconds", 90),
    "CLEANARR_STALE_TORRENT_HOURS": (None, "stale_torrent_hours", 8),
    "CLEANARR_TRANSMISSION_IO_ERROR_THRESHOLD": (None, "transmission_io_error_threshold", 3),
    "CLEANARR_GRACE_DAYS": (None, "grace_days", 0),
    "CLEANARR_SEERR_WINDOW_DAYS": ("seerr", "window_days", 30),
}
# Every env name the CONFIG reads for these settings, cleared so the host env
# cannot leak into the defaults under test.
ALL_KEYS = list(VARS) + [
    "CLEANARR_SEERR_REQUEST_WINDOW_DAYS",
    "CLEANARR_OVERSEERR_WINDOW_DAYS",
]


def _load():
    sys.modules.pop("cleanarr.cleanup", None)
    return importlib.import_module("cleanarr.cleanup")


class CleanupEnvIntTests(unittest.TestCase):
    def setUp(self):
        self.original = sys.modules.get("cleanarr.cleanup")
        cleared = {k: v for k, v in os.environ.items() if k not in ALL_KEYS}
        patcher = mock.patch.dict(os.environ, cleared, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._restore)

    def _restore(self):
        if self.original is not None:
            sys.modules["cleanarr.cleanup"] = self.original
            import cleanarr
            cleanarr.cleanup = self.original
        else:
            sys.modules.pop("cleanarr.cleanup", None)
            _load()

    def test_non_numeric_falls_back_to_default(self):
        for name, (section, key, default) in VARS.items():
            with self.subTest(name=name):
                with mock.patch.dict(os.environ, {name: "abc"}):
                    mod = _load()
                    cfg = mod.CONFIG[section] if section else mod.CONFIG
                    self.assertEqual(cfg[key], default)

    def test_unset_uses_default(self):
        mod = _load()
        for name, (section, key, default) in VARS.items():
            with self.subTest(name=name):
                cfg = mod.CONFIG[section] if section else mod.CONFIG
                self.assertEqual(cfg[key], default)

    def test_valid_values_still_parse(self):
        with mock.patch.dict(os.environ, {
            "CLEANARR_TRANSMISSION_PORT": "1234",
            "CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS": "45",
            "CLEANARR_GRACE_DAYS": "-5",
            "CLEANARR_STALE_TORRENT_HOURS": "12",
        }):
            mod = _load()
            self.assertEqual(mod.CONFIG["transmission"]["port"], 1234)
            self.assertEqual(mod.CONFIG["transmission"]["rpc_timeout_seconds"], 45)
            self.assertEqual(mod.CONFIG["grace_days"], 0)
            self.assertEqual(mod.CONFIG["stale_torrent_hours"], 12)

    def test_stale_torrent_hours_negative_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"CLEANARR_STALE_TORRENT_HOURS": "-5"}):
            mod = _load()
            self.assertEqual(mod.CONFIG["stale_torrent_hours"], 8)

    def test_stale_torrent_hours_huge_is_capped_without_overflow(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace

        with mock.patch.dict(os.environ, {"CLEANARR_STALE_TORRENT_HOURS": "100000000000"}):
            mod = _load()
            self.assertEqual(mod.CONFIG["stale_torrent_hours"], mod.MAX_STALE_TORRENT_HOURS)

            now = datetime.now(timezone.utc)
            torrents = [
                SimpleNamespace(
                    id=1, name="fresh-incomplete-stalled", percent_done=0.4, status=0,
                    rate_download=0, peers_connected=3, added_date=now - timedelta(hours=1),
                    labels=[], download_dir="/downloads",
                ),
                SimpleNamespace(
                    id=2, name="fresh-complete-stopped", percent_done=1.0, status=0,
                    rate_download=0, peers_connected=2, added_date=now - timedelta(hours=2),
                    labels=[], download_dir="/downloads",
                ),
                SimpleNamespace(
                    id=3, name="old-incomplete", percent_done=0.2, status=0,
                    rate_download=0, peers_connected=1, added_date=now - timedelta(hours=20),
                    labels=[], download_dir="/downloads",
                ),
            ]
            removed = []

            class FakeTransmission:
                def get_torrents(self):
                    return list(torrents)

                def remove_torrent(self, tid, delete_data=False):
                    removed.append((tid, delete_data))

            mc = object.__new__(mod.MediaCleanup)
            mc.transmission = FakeTransmission()
            mc.run_summary = {}
            mc.remove_stale_torrents()
            self.assertEqual(removed, [])
            self.assertEqual(mc.run_summary, {})

    def test_remove_stale_torrents_guards_negative_and_huge_config_directly(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace

        mod = _load()
        now = datetime.now(timezone.utc)

        def make_torrents():
            return [
                SimpleNamespace(
                    id=1, name="fresh-incomplete-stalled", percent_done=0.4, status=0,
                    rate_download=0, peers_connected=3, added_date=now - timedelta(hours=1),
                    labels=[], download_dir="/downloads",
                ),
                SimpleNamespace(
                    id=2, name="fresh-complete-stopped", percent_done=1.0, status=0,
                    rate_download=0, peers_connected=2, added_date=now - timedelta(hours=2),
                    labels=[], download_dir="/downloads",
                ),
                SimpleNamespace(
                    id=3, name="old-incomplete", percent_done=0.2, status=0,
                    rate_download=0, peers_connected=1, added_date=now - timedelta(hours=20),
                    labels=[], download_dir="/downloads",
                ),
            ]

        class FakeTransmission:
            def __init__(self, items):
                self._items = items
                self.removed = []

            def get_torrents(self):
                return list(self._items)

            def remove_torrent(self, tid, delete_data=False):
                self.removed.append((tid, delete_data))

        with mock.patch.dict(mod.CONFIG, {"stale_torrent_hours": -5, "dry_run": False, "disable_torrent_cleanup": False, "remove_stale_torrents": True, "stale_torrent_require_import": False}):
            fake = FakeTransmission(make_torrents())
            mc = object.__new__(mod.MediaCleanup)
            mc.transmission = fake
            mc.run_summary = {}
            mc.remove_stale_torrents()
            self.assertEqual(fake.removed, [(3, True)])

        with mock.patch.dict(mod.CONFIG, {"stale_torrent_hours": 100000000000, "dry_run": False, "disable_torrent_cleanup": False, "remove_stale_torrents": True, "stale_torrent_require_import": False}):
            fake = FakeTransmission(make_torrents())
            mc = object.__new__(mod.MediaCleanup)
            mc.transmission = fake
            mc.run_summary = {}
            mc.remove_stale_torrents()
            self.assertEqual(fake.removed, [])
            self.assertEqual(mc.run_summary, {})

    def test_transmission_port_out_of_range_falls_back_to_default(self):
        from loguru import logger
        for bad_port in ("0", "-1", "65536", "70000"):
            with self.subTest(port=bad_port):
                with mock.patch.object(logger, "warning") as warn_mock:
                    with mock.patch.dict(os.environ, {"CLEANARR_TRANSMISSION_PORT": bad_port}):
                        mod = _load()
                self.assertEqual(mod.CONFIG["transmission"]["port"], 9091)
                self.assertTrue(
                    any("CLEANARR_TRANSMISSION_PORT" in str(call.args[0]) for call in warn_mock.call_args_list if call.args),
                    f"Expected warning for port={bad_port}, got {warn_mock.call_args_list!r}",
                )

    def test_transmission_port_boundary_values_parse(self):
        for good_port in (1, 65535):
            with self.subTest(port=good_port):
                with mock.patch.dict(os.environ, {"CLEANARR_TRANSMISSION_PORT": str(good_port)}):
                    mod = _load()
                    self.assertEqual(mod.CONFIG["transmission"]["port"], good_port)

    def test_transmission_rpc_timeout_zero_and_negative_fall_back_to_default(self):
        for raw in ("0", "-5"):
            with self.subTest(raw=raw):
                with mock.patch("loguru.logger.warning") as mock_warning:
                    with mock.patch.dict(
                        os.environ,
                        {"CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS": raw},
                    ):
                        mod = _load()

                self.assertEqual(mod.CONFIG["transmission"]["rpc_timeout_seconds"], 90)
                messages = [
                    str(call.args[0]) for call in mock_warning.call_args_list if call.args
                ]
                self.assertTrue(
                    any("CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS" in m for m in messages),
                    f"Expected warning for CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS={raw!r}, got {messages!r}",
                )

    def test_huge_grace_days_clamped_to_max(self):
        for raw in ("3000000", "1000000000"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"CLEANARR_GRACE_DAYS": raw}):
                    mod = _load()
                    self.assertEqual(mod.CONFIG["grace_days"], mod.MAX_GRACE_DAYS)


if __name__ == "__main__":
    unittest.main()
