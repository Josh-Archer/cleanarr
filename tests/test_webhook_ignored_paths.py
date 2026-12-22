"""CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES matching (cleanarr#137)."""

import io
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import cleanarr.webhook.proxy as proxy_module
from cleanarr import webhook_app
from cleanarr.webhook.paths import matching_prefix, normalize_path, parse_ignored_prefixes

WINDOWS_PREFIX = "D:\\Media\\Kids"
WINDOWS_EVENT_PATH = "D:\\Media\\Kids\\Bluey\\S01E01.mkv"


class TestPathHelpers(unittest.TestCase):
    def test_normalize_path(self):
        self.assertEqual(normalize_path("D:\\Media\\Kids\\"), "d:/media/kids")
        self.assertEqual(normalize_path("\\\\NAS\\Media\\"), "//nas/media")
        self.assertEqual(normalize_path(" /Media/Protected/ "), "/media/protected")
        self.assertEqual(normalize_path("/"), "/")
        self.assertEqual(normalize_path("\\"), "/")
        self.assertEqual(normalize_path("   "), "")
        self.assertEqual(normalize_path(None), "")
        self.assertEqual(normalize_path(42), "")

    def test_parse_prefixes_normalizes_and_dedupes(self):
        self.assertEqual(
            parse_ignored_prefixes("D:\\Media\\Kids, d:/media/kids/ ,/media/protected/,, /"),
            ("d:/media/kids", "/media/protected", "/"),
        )
        self.assertEqual(parse_ignored_prefixes(""), ())
        self.assertEqual(parse_ignored_prefixes(None), ())

    def test_windows_and_unc_prefixes_match_either_separator(self):
        prefixes = parse_ignored_prefixes(f"{WINDOWS_PREFIX},\\\\nas\\media\\kids")
        self.assertEqual(matching_prefix(WINDOWS_EVENT_PATH, prefixes), "d:/media/kids")
        self.assertEqual(matching_prefix("d:/media/kids/x.mkv", prefixes), "d:/media/kids")
        self.assertEqual(matching_prefix("\\\\NAS\\Media\\Kids\\x.mkv", prefixes), "//nas/media/kids")
        self.assertEqual(matching_prefix("D:\\Media\\KidsExtra\\x.mkv", prefixes), "")
        self.assertEqual(matching_prefix("D:\\Media\\Movies\\x.mkv", prefixes), "")

    def test_root_prefix_covers_absolute_paths_and_is_truthy(self):
        prefixes = parse_ignored_prefixes("/")
        self.assertEqual(matching_prefix("/media/movies/x.mkv", prefixes), "/")
        self.assertEqual(matching_prefix("relative/x.mkv", prefixes), "")

    def test_segment_boundaries_and_blank_paths(self):
        prefixes = ("/media/protected",)
        self.assertEqual(matching_prefix("/media/protected", prefixes), "/media/protected")
        self.assertEqual(matching_prefix("/media/protected/", prefixes), "/media/protected")
        self.assertEqual(matching_prefix("/media/protectedfoo/x", prefixes), "")
        self.assertEqual(matching_prefix("", prefixes), "")
        self.assertEqual(matching_prefix(None, prefixes), "")


class TestWebhookAppIgnoredPaths(unittest.TestCase):
    def test_windows_prefix_from_env_ignores_jellyfin_event(self):
        client = webhook_app.APP.test_client()
        prefixes = parse_ignored_prefixes(WINDOWS_PREFIX)
        payload = {
            "NotificationType": "ItemMarkPlayed",
            "ItemType": "Episode",
            "NotificationUsername": "alice",
            "ItemName": "Bluey",
            "Path": WINDOWS_EVENT_PATH,
        }
        with patch.object(webhook_app, "JELLYFIN_WEBHOOK_SECRET", None), \
             patch.object(webhook_app, "JELLYFIN_WEBHOOK_SECRET_PREVIOUS", None), \
             patch.object(webhook_app, "WEBHOOK_IGNORED_PATH_PREFIXES", prefixes), \
             patch.object(webhook_app, "_start_background_threads"), \
             patch.object(webhook_app, "_enqueue_webhook_event") as enqueue, \
             patch.object(webhook_app, "_process_webhook_event_actions") as process_actions:
            response = client.post("/jellyfin/webhook", json=payload)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json(), {"status": "ignored", "reason": "ignored_path"})
        enqueue.assert_not_called()
        process_actions.assert_not_called()

    def test_root_prefix_ignores_event(self):
        with patch.object(webhook_app, "WEBHOOK_IGNORED_PATH_PREFIXES", parse_ignored_prefixes("/")):
            self.assertEqual(
                webhook_app._ignored_path_for_event({"metadata": {"path": "/media/x.mkv"}}),
                "/",
            )


class TestProxyIgnoredPaths(unittest.TestCase):
    def _handler(self, body):
        server = MagicMock()
        server.server_address = ("0.0.0.0", 8000)
        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(MagicMock(), ("127.0.0.1", 12345), server)
        handler.path = "/jellyfin/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)
        return handler

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    def test_windows_prefix_ignores_real_jellyfin_payload(self, mock_publish, mock_forward):
        body = json.dumps({
            "NotificationType": "ItemMarkPlayed",
            "ItemType": "Episode",
            "NotificationUsername": "alice",
            "ItemName": "Bluey",
            "Path": WINDOWS_EVENT_PATH,
        }).encode("utf-8")
        handler = self._handler(body)
        env = {
            "CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/000000000000/cleanarr-webhook-events",
            "CLEANARR_WEBHOOK_QUEUE_REGION": "us-east-1",
            "CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES": WINDOWS_PREFIX,
        }
        with patch.dict(os.environ, env):
            handler.do_POST()

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "ignored")
        self.assertEqual(payload["reason"], "ignored_path")
        self.assertEqual(payload["path_prefix"], "d:/media/kids")
        handler.send_response.assert_called_with(202)
        mock_publish.assert_not_called()
        mock_forward.assert_not_called()

    def test_root_prefix_is_kept(self):
        with patch.dict(os.environ, {"CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES": "/"}):
            self.assertEqual(proxy_module._ignored_path_prefixes(), ("/",))
            self.assertEqual(
                proxy_module._ignored_path_for_event({"metadata": {"path": "/media/x.mkv"}}),
                "/",
            )


if __name__ == "__main__":
    unittest.main()
