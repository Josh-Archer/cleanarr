"""Season/episode 0 (Specials) must survive webhook mapping (cleanarr#119)."""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.append(repo_root)

os.environ.setdefault(
    "CLEANARR_LOG_FILE",
    os.path.join(tempfile.gettempdir(), "cleanarr_zero_index_test.log"),
)

from cleanarr import emby_client  # noqa: E402
from cleanarr import webhook_app  # noqa: E402


class FirstPresentTests(unittest.TestCase):
    def test_keeps_zero(self):
        self.assertEqual(emby_client.first_present(0, 5), 0)
        self.assertEqual(emby_client.first_present(None, 0, 5), 0)

    def test_skips_none_and_blank(self):
        self.assertEqual(emby_client.first_present(None, "  ", 3), 3)
        self.assertIsNone(emby_client.first_present(None, ""))
        self.assertIsNone(emby_client.first_present())


class EmbyZeroIndexTests(unittest.TestCase):
    def test_native_payload_season_zero(self):
        payload = {
            "Event": "item.markplayed",
            "User": {"Name": "alice", "Id": "u1"},
            "Item": {
                "Name": "Special",
                "Type": "Episode",
                "Id": "e1",
                "SeriesName": "Show",
                "ParentIndexNumber": 0,
                "IndexNumber": 0,
            },
        }
        meta = emby_client.map_emby_webhook_payload(payload)["metadata"]
        self.assertEqual(meta["parentIndex"], 0)
        self.assertEqual(meta["index"], 0)

    def test_flat_plugin_payload_season_zero(self):
        payload = {
            "NotificationType": "ItemMarkPlayed",
            "ItemType": "Episode",
            "SeasonNumber": 0,
            "EpisodeNumber": 3,
        }
        meta = emby_client.map_emby_webhook_payload(payload)["metadata"]
        self.assertEqual(meta["parentIndex"], 0)
        self.assertEqual(meta["index"], 3)

    def test_item_zero_wins_over_payload_fallback(self):
        payload = {
            "Event": "item.markplayed",
            "Item": {"Type": "Episode", "ParentIndexNumber": 0, "IndexNumber": 2},
            "SeasonNumber": 4,
        }
        meta = emby_client.map_emby_webhook_payload(payload)["metadata"]
        self.assertEqual(meta["parentIndex"], 0)

    def test_list_users_null_policy(self):
        data = [
            {"Id": "1", "Name": "alice", "Policy": None},
            {"Id": "2", "Name": "bob", "Policy": {"IsDisabled": True}},
            {"Id": "3", "Name": "cara", "Policy": {"IsDisabled": False}},
            {"Id": "4", "Name": "dan"},
        ]
        with patch.object(emby_client, "emby_get", return_value=data):
            users = emby_client.list_users(MagicMock(), "http://x", "key")
        self.assertEqual([u["name"] for u in users], ["alice", "cara", "dan"])


class JellyfinRouteZeroIndexTests(unittest.TestCase):
    def test_jellyfin_route_preserves_season_zero(self):
        client = webhook_app.APP.test_client()
        payload = {
            "NotificationType": "ItemMarkPlayed",
            "NotificationUsername": "alice",
            "ItemType": "Episode",
            "ItemName": "Special",
            "SeriesName": "Show",
            "ParentIndexNumber": 0,
            "IndexNumber": 0,
        }
        with patch.object(webhook_app, "WEBHOOK_SECRET", None), patch.object(
            webhook_app, "WEBHOOK_SECRET_PREVIOUS", None
        ), patch.object(webhook_app, "_start_background_threads"), patch.object(
            webhook_app, "_queue_enqueuing_enabled", return_value=False
        ), patch.object(
            webhook_app, "_process_webhook_event_actions", return_value={}
        ) as process_actions:
            response = client.post("/jellyfin/webhook", json=payload)
        self.assertEqual(response.status_code, 200)
        meta = process_actions.call_args.args[0]["metadata"]
        self.assertEqual(meta["parentIndex"], 0)
        self.assertEqual(meta["index"], 0)


if __name__ == "__main__":
    unittest.main()
