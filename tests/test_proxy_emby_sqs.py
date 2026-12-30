"""Emby proxy requests published to SQS must use the Emby mapping (cleanarr#159)."""

import http.client
import json
import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

from cleanarr import webhook_app
from cleanarr.webhook import proxy


class TestProxyEmbySQS(unittest.TestCase):
    def setUp(self):
        self.queue = MagicMock()
        patches = [
            patch.dict(os.environ, {
                "CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/000000000000/q",
                "CLEANARR_USER_ALIASES_JSON": json.dumps({
                    "canonical": {"emby": "emby-alice", "jellyfin": "jellyfin-alice"}
                }),
                "CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES": "/media/kids",
                "CLEANARR_WEBHOOK_IGNORED_LIBRARIES": "",
            }),
            patch.object(proxy, "_get_queue_client", return_value=self.queue),
            patch.object(proxy, "JELLYFIN_WEBHOOK_SECRET", "test-secret"),
            patch.object(proxy, "JELLYFIN_WEBHOOK_SECRET_PREVIOUS", ""),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.ProxyHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def post(self, path, payload, token="test-secret"):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-Webhook-Token"] = token
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def published(self):
        self.queue.send_message.assert_called_once()
        return json.loads(self.queue.send_message.call_args.kwargs["MessageBody"])

    @staticmethod
    def native(event="item.markplayed", path="/media/tv/Show/Special.mkv"):
        return {
            "Event": event,
            "User": {"Name": "emby-alice", "Id": "u1"},
            "Item": {
                "Name": "Special",
                "Type": "Episode",
                "Id": "e1",
                "SeriesName": "Show",
                "ParentIndexNumber": 0,
                "IndexNumber": 1,
                "Path": path,
                "ProviderIds": {"Tvdb": "123"},
            },
        }

    def test_native_emby_event_is_queued_and_recorded_by_consumer(self):
        status, response = self.post("/emby/webhook", self.native())
        self.assertEqual(status, 200)
        self.assertTrue(response["queued"])
        self.assertTrue(response["recorded"])
        event = self.published()
        self.assertEqual(event["platform"], "emby")
        self.assertEqual(event["event"], "item.markplayed")
        self.assertTrue(event["finished"])
        self.assertEqual(event["account"], {"id": "u1", "title": "canonical"})
        self.assertEqual(event["metadata"]["ratingKey"], "e1")
        self.assertEqual(event["metadata"]["guid"], "tvdb://123")
        self.assertEqual(event["metadata"]["parentIndex"], 0)
        self.assertEqual(event["metadata"]["index"], 1)

        with patch.object(webhook_app, "ENABLE_WEBHOOK_DELETIONS", False), \
             patch.object(webhook_app, "TARGET_PLEX_BASEURL", ""), \
             patch.object(webhook_app, "_is_dry_run", return_value=False), \
             patch.object(webhook_app, "_append_event") as append:
            summary = webhook_app.process_sqs_event_records([{
                "messageId": "m1",
                "body": self.queue.send_message.call_args.kwargs["MessageBody"],
            }])
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["processed"], 1)
        append.assert_called_once()
        recorded = append.call_args.args[0]
        self.assertEqual(recorded["platform"], "emby")
        self.assertTrue(recorded["finished"])

    def test_emby_mid_playback_stop_is_not_finished(self):
        payload = self.native("playback.stop")
        payload["PlaybackInfo"] = {"PlayedToCompletion": False}
        status, response = self.post("/emby/webhook", payload)
        self.assertEqual(status, 200)
        self.assertFalse(response["recorded"])
        event = self.published()
        self.assertEqual(event["platform"], "emby")
        self.assertTrue(event["stopped"])
        self.assertFalse(event["finished"])

    def test_emby_flat_plugin_payload(self):
        status, _ = self.post("/emby/webhook", {
            "NotificationType": "ItemMarkPlayed",
            "NotificationUsername": "emby-alice",
            "ItemType": "Movie",
            "ItemName": "Movie",
            "ItemId": "m1",
        })
        self.assertEqual(status, 200)
        event = self.published()
        self.assertEqual(event["platform"], "emby")
        self.assertTrue(event["finished"])
        self.assertEqual(event["account"]["title"], "canonical")
        self.assertEqual(event["metadata"]["type"], "movie")

    def test_protected_emby_path_is_ignored(self):
        status, response = self.post(
            "/emby/webhook", self.native(path="/media/kids/Movie.mkv")
        )
        self.assertEqual(status, 202)
        self.assertEqual(response["status"], "ignored")
        self.queue.send_message.assert_not_called()

    def test_emby_requires_authentication(self):
        status, _ = self.post("/emby/webhook", self.native(), token="wrong")
        self.assertEqual(status, 401)
        self.queue.send_message.assert_not_called()

    def test_invalid_emby_payload_keeps_error_marker(self):
        status, _ = self.post("/emby/webhook", b"[]")
        self.assertEqual(status, 200)
        event = self.published()
        self.assertEqual(event["platform"], "emby")
        self.assertEqual(event["error"], "invalid_payload")

    def test_jellyfin_route_still_uses_jellyfin_mapping(self):
        status, _ = self.post("/jellyfin/webhook", {
            "NotificationType": "ItemMarkPlayed",
            "NotificationUsername": "jellyfin-alice",
            "ItemType": "Movie",
            "ItemName": "Movie",
        })
        self.assertEqual(status, 200)
        event = self.published()
        self.assertEqual(event["platform"], "jellyfin")
        self.assertTrue(event["finished"])
        self.assertEqual(event["account"]["title"], "canonical")


if __name__ == "__main__":
    unittest.main()
