"""SeerrClient retry policy: no retries for permanent HTTP errors, Retry-After honored.

tests/test_cleanup_feature.py replaces sys.modules["requests"] with a MagicMock, so
this module takes the real exception classes from requests.exceptions directly.
"""

import datetime
import json
import os
import sys
import unittest
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import importlib

requests_exceptions = importlib.import_module("requests.exceptions")

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.append(repo_root)

from cleanarr.adapters.seerr import SeerrClient, SeerrError, _retry_after_seconds  # noqa: E402


class _FakeResponse:
    """Minimal response; avoids requests.Response, which other tests patch globally."""

    def __init__(self, status_code, headers=None, body='{"results": []}'):
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.text = body

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests_exceptions.HTTPError(f"{self.status_code} error", response=self)


def _response(status, headers=None, body='{"results": []}'):
    return _FakeResponse(status, headers, body)


def _client(*responses, max_retries=3):
    session = MagicMock()
    session.headers = {}
    session.request.side_effect = list(responses)
    return SeerrClient(baseurl="http://seerr:5055", apikey="key", session=session, max_retries=max_retries), session


class SeerrRetryPolicyTests(unittest.TestCase):
    def test_permanent_http_errors_are_not_retried(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status), patch("cleanarr.adapters.seerr.time.sleep") as sleep:
                client, session = _client(_response(status), _response(200))
                with self.assertRaises(SeerrError):
                    client.get_requests()
                self.assertEqual(session.request.call_count, 1)
                sleep.assert_not_called()

    def test_429_waits_for_retry_after_then_succeeds(self):
        with patch("cleanarr.adapters.seerr.time.sleep") as sleep:
            client, session = _client(_response(429, {"Retry-After": "7"}), _response(200))
            self.assertEqual(client.get_requests(), {"results": []})
        self.assertEqual(session.request.call_count, 2)
        sleep.assert_called_once_with(7.0)

    def test_retry_after_is_capped(self):
        with patch("cleanarr.adapters.seerr.time.sleep") as sleep:
            client, _session = _client(_response(503, {"Retry-After": "3600"}), _response(200))
            client.get_requests()
        sleep.assert_called_once_with(30.0)

    def test_transient_without_retry_after_keeps_short_backoff(self):
        with patch("cleanarr.adapters.seerr.time.sleep") as sleep:
            client, session = _client(_response(502), _response(200))
            client.get_requests()
        self.assertEqual(session.request.call_count, 2)
        sleep.assert_called_once_with(0.05)

    def test_transient_exhausts_attempts_then_raises(self):
        with patch("cleanarr.adapters.seerr.time.sleep"):
            client, session = _client(_response(503), _response(503), _response(503))
            with self.assertRaises(SeerrError):
                client.get_requests()
        self.assertEqual(session.request.call_count, 3)

    def test_connection_errors_are_still_retried(self):
        with patch("cleanarr.adapters.seerr.time.sleep"):
            client, session = _client(requests_exceptions.ConnectionError("boom"), _response(200))
            client.get_requests()
        self.assertEqual(session.request.call_count, 2)

    def test_retry_after_parsing(self):
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=20)
        parsed = _retry_after_seconds(_response(429, {"Retry-After": format_datetime(future, usegmt=True)}))
        self.assertIsNotNone(parsed)
        self.assertTrue(0 < parsed <= 20)
        self.assertIsNone(_retry_after_seconds(_response(429)))
        self.assertIsNone(_retry_after_seconds(_response(429, {"Retry-After": "soon"})))
        self.assertIsNone(_retry_after_seconds(_response(429, {"Retry-After": "-5"})))
        self.assertIsNone(_retry_after_seconds(MagicMock()))


if __name__ == "__main__":
    unittest.main()
