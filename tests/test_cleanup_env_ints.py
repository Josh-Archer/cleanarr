import importlib
import sys

import pytest

VARS = {
    "CLEANARR_TRANSMISSION_PORT": ("transmission", "port", 9091),
    "CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS": ("transmission", "rpc_timeout_seconds", 90),
    "CLEANARR_STALE_TORRENT_HOURS": (None, "stale_torrent_hours", 8),
    "CLEANARR_TRANSMISSION_IO_ERROR_THRESHOLD": (None, "transmission_io_error_threshold", 3),
    "CLEANARR_GRACE_DAYS": (None, "grace_days", 0),
    "CLEANARR_SEERR_WINDOW_DAYS": ("seerr", "window_days", 30),
}


def _load():
    sys.modules.pop("cleanarr.cleanup", None)
    return importlib.import_module("cleanarr.cleanup")


@pytest.fixture(autouse=True)
def _restore():
    original = sys.modules.get("cleanarr.cleanup")
    yield
    if original is not None:
        sys.modules["cleanarr.cleanup"] = original
        import cleanarr
        cleanarr.cleanup = original
    else:
        sys.modules.pop("cleanarr.cleanup", None)


@pytest.mark.parametrize("name", list(VARS))
def test_non_numeric_falls_back_to_default(monkeypatch, name):
    monkeypatch.setenv(name, "abc")
    mod = _load()
    section, key, default = VARS[name]
    cfg = mod.CONFIG[section] if section else mod.CONFIG
    assert cfg[key] == default


def test_valid_values_still_parse(monkeypatch):
    monkeypatch.setenv("CLEANARR_TRANSMISSION_PORT", "1234")
    monkeypatch.setenv("CLEANARR_GRACE_DAYS", "-5")
    mod = _load()
    assert mod.CONFIG["transmission"]["port"] == 1234
    assert mod.CONFIG["grace_days"] == 0
