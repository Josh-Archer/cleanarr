import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from cleanarr import cleanup
from cleanarr import webhook_app


class TestLeavingSoonState(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tempdir.name, "leaving-soon.json")
        self.config = patch.dict(cleanup.CONFIG, {
            "plex": {"baseurl": "http://plex", "token": "token"},
            "sonarr": {"baseurl": "http://sonarr", "apikey": "key"},
            "radarr": {"baseurl": "http://radarr", "apikey": "key"},
            "transmission": {
                "host": "transmission", "port": 9091,
                "username": "user", "password": "pass",
                "rpc_timeout_seconds": 90,
            },
            "grace_days": 2,
            "leaving_soon_collection": None,
            "leaving_soon_state_file": self.state_path,
            "dry_run": False,
        })
        self.config.start()
        self.plex_patch = patch("cleanarr.cleanup.PlexServer")
        self.transmission_patch = patch("cleanarr.cleanup.TransmissionClient")
        self.requests_patch = patch("cleanarr.cleanup.requests")
        self.plex_patch.start()
        self.transmission_patch.start()
        self.requests_patch.start()
        self.addCleanup(self.tempdir.cleanup)
        self.addCleanup(self.config.stop)
        self.addCleanup(self.plex_patch.stop)
        self.addCleanup(self.transmission_patch.stop)
        self.addCleanup(self.requests_patch.stop)
        self.cleaner = cleanup.MediaCleanup()
        self.cleaner.plex_source = MagicMock()

    def test_new_pending_expired_and_removed_transitions(self):
        key = "plex:123"
        self.assertFalse(self.cleaner.leaving_soon_allows_delete(key, "Example", 123))
        with open(self.state_path, encoding="utf-8") as state_file:
            state = json.load(state_file)
        datetime.fromisoformat(state[key])
        self.assertFalse(self.cleaner.leaving_soon_allows_delete(key, "Example", 123))

        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        state[key] = old
        with open(self.state_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)
        self.assertTrue(self.cleaner.leaving_soon_allows_delete(key, "Example", 123))

        self.cleaner._leaving_soon_eligible.clear()
        self.cleaner._sync_leaving_soon()
        with open(self.state_path, encoding="utf-8") as state_file:
            self.assertEqual(json.load(state_file), {})

    def test_huge_grace_days_does_not_overflow(self):
        key = "plex:123"
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        for huge in (3000000, 1000000000):
            with self.subTest(grace_days=huge):
                with open(self.state_path, "w", encoding="utf-8") as state_file:
                    json.dump({
                        key: old,
                        "removed:1": {
                            "first_eligible": old,
                            "source": "removed_event",
                            "media_type": "movie",
                            "arr_id": 1,
                        },
                    }, state_file)
                cleanup.CONFIG["grace_days"] = huge
                self.assertFalse(
                    self.cleaner.leaving_soon_allows_delete(key, "Example", 123)
                )
                self.cleaner._finalize_removed_events()
                with open(self.state_path, encoding="utf-8") as state_file:
                    self.assertIn("removed:1", json.load(state_file))

    def test_zero_grace_preserves_immediate_delete_without_state(self):
        cleanup.CONFIG["grace_days"] = 0
        self.assertTrue(self.cleaner.leaving_soon_allows_delete("plex:123", "Example", 123))
        self.assertFalse(os.path.exists(self.state_path))

    def test_collection_sync_runs_during_dry_run(self):
        cleanup.CONFIG["dry_run"] = True
        cleanup.CONFIG["leaving_soon_collection"] = "Leaving Soon"
        self.cleaner.media_source = "plex"
        self.assertFalse(self.cleaner.leaving_soon_allows_delete("plex:123", "Example", 123))
        self.cleaner.plex_source.sync_leaving_soon_collection.assert_called_once_with(
            "Leaving Soon", ["123"], dry_run=True
        )

    def test_webhook_finished_movie_obeys_grace_period(self):
        item = MagicMock()
        item.type = "movie"
        item.title = "Example"
        item.year = 2024
        item.locations = ["/movies/example.mkv"]
        item.guid = "tmdb://1234"
        item.ratingKey = 123
        self.cleaner.plex.fetchItem.return_value = item
        match = {"movie": {"id": 44, "tags": []}, "file_id": 55}
        with patch.object(webhook_app, "_get_media_cleanup", return_value=self.cleaner), \
             patch.object(webhook_app, "_record_webhook_decision"), \
             patch.object(webhook_app.time, "sleep"), \
             patch.object(self.cleaner, "_get_watch_status", return_value={"alice": True}), \
             patch.object(self.cleaner, "match_movie_to_radarr", return_value=match), \
             patch.object(self.cleaner, "get_radarr_tags", return_value=[]), \
             patch.object(self.cleaner, "get_user_tags", return_value=[]), \
             patch.object(self.cleaner, "should_delete_media", return_value=True), \
             patch.object(self.cleaner, "delete_radarr_movie_file") as delete_file:
            webhook_app._background_process_finished({
                "event": "media.scrobble",
                "metadata": {"type": "movie", "ratingKey": "123"},
            })

        delete_file.assert_not_called()
        with open(self.state_path, encoding="utf-8") as state_file:
            self.assertIn("plex:123", json.load(state_file))

    def test_removed_movie_with_existing_file_is_not_deleted(self):
        cleanup.CONFIG["grace_days"] = 0
        movie_path = os.path.join(self.tempdir.name, "example.mkv")
        with open(movie_path, "w", encoding="utf-8") as media_file:
            media_file.write("media")
        movie = {
            "id": 44, "title": "Example", "year": 2024, "tags": [],
            "movieFile": {"id": 55, "path": movie_path},
        }
        with patch.object(webhook_app, "_get_media_cleanup", return_value=self.cleaner), \
             patch.object(webhook_app, "_record_webhook_decision"), \
             patch.object(webhook_app, "_log_webhook_cleanup_outcome"), \
             patch.object(self.cleaner, "_radarr_request", return_value=[]), \
             patch.object(self.cleaner, "get_radarr_movies", return_value=[movie]), \
             patch.object(self.cleaner, "get_radarr_tags", return_value=[]), \
             patch.object(self.cleaner, "delete_radarr_movie", return_value=True) as delete_movie, \
             patch.object(self.cleaner, "delete_radarr_movie_file", return_value=True) as delete_file:
            webhook_app._background_process_removed({
                "event": "library.deleted",
                "metadata": {"type": "movie", "title": "Example", "year": 2024,
                             "ratingKey": "123", "guid": "tmdb://1"},
            })
        delete_movie.assert_not_called()
        delete_file.assert_not_called()

    def test_webhook_removed_movie_honors_grace_and_persists_removed_marker(self):
        movie = {"id": 44, "title": "Example", "year": 2024, "tags": []}
        with patch.object(webhook_app, "_get_media_cleanup", return_value=self.cleaner), \
             patch.object(webhook_app, "_record_webhook_decision"), \
             patch.object(self.cleaner, "_radarr_request", return_value=[]), \
             patch.object(self.cleaner, "get_radarr_movies", return_value=[movie]), \
             patch.object(self.cleaner, "get_radarr_tags", return_value=[]), \
             patch.object(self.cleaner, "delete_radarr_movie", return_value=True) as delete_movie, \
             patch.object(self.cleaner, "delete_radarr_movie_file", return_value=True) as delete_file:
            webhook_app._background_process_removed({
                "event": "library.remove",
                "metadata": {"type": "movie", "title": "Example", "year": 2024,
                             "ratingKey": "123", "guid": "tmdb://1"},
            })
        delete_movie.assert_not_called()
        delete_file.assert_not_called()
        with open(self.state_path, encoding="utf-8") as state_file:
            state = json.load(state_file)
        self.assertEqual(state["plex:123"]["source"], "removed_event")
        self.assertEqual(state["plex:123"]["media_type"], "movie")
        self.cleaner._sync_leaving_soon()
        with open(self.state_path, encoding="utf-8") as state_file:
            self.assertIn("plex:123", json.load(state_file))

    def test_removed_episode_never_deletes_series(self):
        series = {"id": 99, "title": "Example Show", "tags": []}
        with patch.object(webhook_app, "_get_media_cleanup", return_value=self.cleaner), \
             patch.object(webhook_app, "_record_webhook_decision"), \
             patch.object(self.cleaner, "_sonarr_request", return_value=[]), \
             patch.object(self.cleaner, "get_sonarr_series", return_value=[series]), \
             patch.object(self.cleaner, "get_sonarr_tags", return_value=[]), \
             patch.object(self.cleaner, "delete_sonarr_series", return_value=True) as delete_series:
            webhook_app._background_process_removed({
                "event": "library.remove",
                "metadata": {"type": "episode", "grandparentTitle": "Example Show",
                             "title": "Episode 1", "ratingKey": "321", "guid": "tvdb://9"},
            })
        delete_series.assert_not_called()

    def test_dry_run_does_not_write_state(self):
        cleanup.CONFIG["dry_run"] = True
        self.assertFalse(self.cleaner.leaving_soon_allows_delete("plex:123", "Example", 123))
        self.assertFalse(os.path.exists(self.state_path))
        self.cleaner._sync_leaving_soon()
        self.assertFalse(os.path.exists(self.state_path))

    def test_prune_skipped_after_abort_or_partial_failure(self):
        for outcome in (cleanup.OUTCOME_ABORTED, cleanup.OUTCOME_PARTIAL_FAILURE):
            with self.subTest(outcome=outcome):
                state = {"plex:123": datetime.now(timezone.utc).isoformat()}
                with open(self.state_path, "w", encoding="utf-8") as state_file:
                    json.dump(state, state_file)
                self.cleaner.run_outcome = outcome
                self.cleaner._leaving_soon_eligible.clear()
                self.cleaner._sync_leaving_soon()
                with open(self.state_path, encoding="utf-8") as state_file:
                    self.assertEqual(json.load(state_file), state)

    def test_expired_removed_movie_and_episode_finish_run_and_save_state(self):
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        state = {
            "plex:movie": {
                "first_eligible": old, "source": "removed_event",
                "media_type": "movie", "arr_id": 44,
            },
            "plex:episode": {
                "first_eligible": old, "source": "removed_event",
                "media_type": "episode", "arr_id": 99,
                "season": 1, "episode": 2,
            },
        }
        with open(self.state_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)

        no_op_methods = (
            "process_watched_episodes", "process_watched_movies",
            "process_played_tracks", "clean_repeated_io_error_torrents",
            "clean_sonarr_executable_downloads", "clean_failed_downloads",
            "remove_stale_torrents", "_flush_run_summary",
        )
        patches = [patch.object(self.cleaner, name) for name in no_op_methods]
        for method_patch in patches:
            method_patch.start()
            self.addCleanup(method_patch.stop)

        with patch.object(self.cleaner, "_radarr_request", return_value={
            "id": 44, "movieFile": None, "hasFile": False,
        }), patch.object(self.cleaner, "_sonarr_request", return_value=[]), \
             patch.object(self.cleaner, "delete_radarr_movie", return_value=True) as delete_movie, \
             patch.object(self.cleaner, "delete_sonarr_series", return_value=True) as delete_series:
            first_run = self.cleaner.run()
            self.assertEqual(first_run.outcome, cleanup.OUTCOME_SUCCESS)
            with open(self.state_path, encoding="utf-8") as state_file:
                after_first_run = json.load(state_file)
            self.assertTrue(after_first_run["plex:movie"].get("no_file_seen_at"))
            self.assertTrue(after_first_run["plex:episode"].get("no_file_seen_at"))
            delete_movie.assert_not_called()
            delete_series.assert_not_called()

            second_run = self.cleaner.run()

        self.assertEqual(second_run.outcome, cleanup.OUTCOME_SUCCESS)
        delete_movie.assert_called_once_with(44, delete_files=False)
        delete_series.assert_not_called()
        with open(self.state_path, encoding="utf-8") as state_file:
            self.assertEqual(json.load(state_file), {})

    def test_arr_file_reappearance_resets_no_file_confirmation(self):
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        state = {"plex:movie": {
            "first_eligible": old, "source": "removed_event",
            "media_type": "movie", "arr_id": 44,
        }}
        with open(self.state_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)

        with patch.object(self.cleaner, "_radarr_request", side_effect=[
            {"id": 44, "movieFile": None, "hasFile": False},
            {"id": 44, "movieFile": {"id": 55}, "hasFile": True},
            {"id": 44, "movieFile": None, "hasFile": False},
            {"id": 44, "movieFile": None, "hasFile": False},
        ]), patch.object(self.cleaner, "delete_radarr_movie", return_value=True) as delete_movie:
            self.cleaner._finalize_removed_events()
            with open(self.state_path, encoding="utf-8") as state_file:
                self.assertIn("no_file_seen_at", json.load(state_file)["plex:movie"])
            self.cleaner._finalize_removed_events()
            with open(self.state_path, encoding="utf-8") as state_file:
                self.assertNotIn("no_file_seen_at", json.load(state_file)["plex:movie"])
            self.cleaner._finalize_removed_events()
            delete_movie.assert_not_called()
            self.cleaner._finalize_removed_events()

        delete_movie.assert_called_once_with(44, delete_files=False)
        with open(self.state_path, encoding="utf-8") as state_file:
            self.assertEqual(json.load(state_file), {})


    # --- issue #133: an unreadable state file must not be overwritten ---

    def _existing_state(self):
        return {
            "plex:1": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(),
            "plex:2": {
                "first_eligible": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                "source": "removed_event",
                "media_type": "movie",
                "arr_id": 42,
            },
        }

    def _write_raw(self, text):
        with open(self.state_path, "w", encoding="utf-8") as state_file:
            state_file.write(text)

    def _read_raw(self):
        with open(self.state_path, encoding="utf-8") as state_file:
            return state_file.read()

    def test_corrupt_state_blocks_delete_and_is_not_overwritten(self):
        truncated = json.dumps(self._existing_state())[:40]
        self._write_raw(truncated)

        # Even an item whose clock had long expired must not delete now.
        self.assertFalse(self.cleaner.leaving_soon_allows_delete("plex:1", "Old", 1))
        self.assertFalse(self.cleaner.leaving_soon_allows_delete("plex:999", "New", 999))

        self.assertEqual(self._read_raw(), truncated)
        self.assertEqual(self.cleaner.run_outcome, cleanup.OUTCOME_PARTIAL_FAILURE)
        self.assertTrue(any(
            "Leaving Soon state load failed" in error
            for error in self.cleaner.run_summary.get("errors", [])
        ))
        self.assertNotIn("plex:999", self.cleaner._leaving_soon_eligible)

    def test_non_object_state_is_treated_as_unreadable(self):
        self._write_raw("[]\n")
        self.assertFalse(self.cleaner.leaving_soon_allows_delete("plex:999", "New", 999))
        self.assertEqual(self._read_raw(), "[]\n")
        self.assertTrue(any(
            "expected a JSON object" in error
            for error in self.cleaner.run_summary.get("errors", [])
        ))

    def test_record_removed_event_does_not_clobber_unreadable_state(self):
        truncated = json.dumps(self._existing_state())[:40]
        self._write_raw(truncated)
        self.cleaner.record_removed_event("plex:3", "Removed", "movie", 7, rating_key=3)
        self.assertEqual(self._read_raw(), truncated)
        self.assertNotIn("plex:3", self.cleaner._leaving_soon_eligible)

    def test_prune_leaves_unreadable_state_untouched(self):
        truncated = json.dumps(self._existing_state())[:40]
        self._write_raw(truncated)
        # Force a clean outcome so only the read guard can stop the prune.
        self.cleaner.run_outcome = cleanup.OUTCOME_SUCCESS
        with patch.object(self.cleaner, "_save_leaving_soon_state") as save:
            self.cleaner._sync_leaving_soon()
        save.assert_not_called()
        self.assertEqual(self._read_raw(), truncated)

    def test_valid_state_keeps_other_records_when_adding_new_item(self):
        existing = self._existing_state()
        with open(self.state_path, "w", encoding="utf-8") as state_file:
            json.dump(existing, state_file)
        self.assertFalse(self.cleaner.leaving_soon_allows_delete("plex:999", "New", 999))
        with open(self.state_path, encoding="utf-8") as state_file:
            saved = json.load(state_file)
        self.assertEqual(saved["plex:1"], existing["plex:1"])
        self.assertEqual(saved["plex:2"], existing["plex:2"])
        self.assertIn("plex:999", saved)
        self.assertEqual(self.cleaner.run_outcome, cleanup.OUTCOME_SUCCESS)


class TestJellyfinLeavingSoonState(unittest.TestCase):
    """Issue #75: Jellyfin mirrors the Plex Leaving Soon grace behavior."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tempdir.name, "leaving-soon.json")
        self.config = patch.dict(cleanup.CONFIG, {
            "media_source": "jellyfin",
            "plex": {"baseurl": "http://plex", "token": "token"},
            "jellyfin": {"baseurl": "http://jellyfin", "apikey": "key", "users": set()},
            "emby": {"baseurl": "http://emby", "apikey": "key", "users": set()},
            "sonarr": {"baseurl": "http://sonarr", "apikey": "key"},
            "radarr": {"baseurl": "http://radarr", "apikey": "key"},
            "transmission": {
                "host": "transmission", "port": 9091,
                "username": "user", "password": "pass",
                "rpc_timeout_seconds": 90,
            },
            "grace_days": 2,
            "leaving_soon_collection": "Leaving Soon",
            "leaving_soon_state_file": self.state_path,
            "dry_run": False,
            "disable_torrent_cleanup": True,
            "transmission_io_error_cleanup_enabled": False,
        })
        self.config.start()
        self.plex_patch = patch("cleanarr.cleanup.PlexServer")
        self.transmission_patch = patch("cleanarr.cleanup.TransmissionClient")
        self.plex_patch.start()
        self.transmission_patch.start()
        self.addCleanup(self.tempdir.cleanup)
        self.addCleanup(self.config.stop)
        self.addCleanup(self.plex_patch.stop)
        self.addCleanup(self.transmission_patch.stop)
        self.cleaner = cleanup.MediaCleanup()
        self.cleaner.jellyfin = MagicMock()

    def test_leaving_soon_key_namespaces_by_source(self):
        cleaner = self.cleaner
        self.assertEqual(
            cleaner.leaving_soon_key({"rating_key": "jf-1", "source": "emby"}),
            "jellyfin:jf-1",
        )
        self.assertEqual(
            cleaner.leaving_soon_key(
                {"rating_key": None, "item_id": "jf-2", "source": "jellyfin"}
            ),
            "jellyfin:jf-2",
        )
        self.assertEqual(cleaner.leaving_soon_key({"rating_key": "9"}), "plex:9")
        self.assertEqual(cleaner.leaving_soon_key({"guid": "tmdb://9"}), "guid:tmdb://9")
        self.assertIsNone(cleaner.leaving_soon_key({}))

    def test_new_pending_expired_and_removed_transitions(self):
        key = "jellyfin:jf-1"
        self.assertFalse(self.cleaner.leaving_soon_allows_delete(key, "Example", None))
        # Entering the grace window mirrors the item into the Jellyfin collection.
        self.cleaner.jellyfin.sync_leaving_soon_collection.assert_called_once_with(
            "Leaving Soon", ["jf-1"], dry_run=False
        )
        with open(self.state_path, encoding="utf-8") as state_file:
            state = json.load(state_file)
        datetime.fromisoformat(state[key])

        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        state[key] = old
        with open(self.state_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)
        self.assertTrue(self.cleaner.leaving_soon_allows_delete(key, "Example", None))

        # No longer eligible: pruned from state and from the collection.
        self.cleaner.jellyfin.reset_mock()
        self.cleaner._leaving_soon_eligible.clear()
        self.cleaner._sync_leaving_soon()
        with open(self.state_path, encoding="utf-8") as state_file:
            self.assertEqual(json.load(state_file), {})
        self.cleaner.jellyfin.sync_leaving_soon_collection.assert_called_once_with(
            "Leaving Soon", [], dry_run=False
        )

    def test_collection_sync_runs_during_dry_run(self):
        cleanup.CONFIG["dry_run"] = True
        self.assertFalse(
            self.cleaner.leaving_soon_allows_delete("jellyfin:jf-1", "Example", None)
        )
        self.cleaner.jellyfin.sync_leaving_soon_collection.assert_called_once_with(
            "Leaving Soon", ["jf-1"], dry_run=True
        )
        self.assertFalse(os.path.exists(self.state_path))

    def test_zero_grace_preserves_immediate_delete_without_state(self):
        cleanup.CONFIG["grace_days"] = 0
        self.assertTrue(
            self.cleaner.leaving_soon_allows_delete("jellyfin:jf-1", "Example", None)
        )
        self.assertFalse(os.path.exists(self.state_path))
        self.cleaner.jellyfin.sync_leaving_soon_collection.assert_not_called()


class _FakeJellyfinResponse:
    def __init__(self, payload=None):
        self.status_code = 200
        self._payload = payload
        self.content = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.headers = {"Content-Type": "application/json"}
        self.url = ""
        self.history = []

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload

    def raise_for_status(self):
        return None


class _FakeJellyfinSession:
    """In-memory Jellyfin session recording every mutating request."""

    def __init__(self, collections=None, items_by_collection=None):
        self.collections = collections or []
        self.items = items_by_collection or {}
        self.mutations = []
        self.headers = {}

    def get(self, url, headers=None, params=None, timeout=None):
        params = params or {}
        if params.get("IncludeItemTypes") == "BoxSet":
            return _FakeJellyfinResponse({"Items": list(self.collections)})
        parent = params.get("ParentId")
        return _FakeJellyfinResponse({"Items": list(self.items.get(parent, []))})

    def request(self, method, url, headers=None, params=None, timeout=None):
        self.mutations.append((method, url, params or {}))
        if method == "POST" and url.rstrip("/").endswith("/Collections"):
            return _FakeJellyfinResponse({"Id": "created-1"})
        return _FakeJellyfinResponse(None)


class TestJellyfinLeavingSoonCollectionSync(unittest.TestCase):
    def _source(self, session):
        from cleanarr.adapters.jellyfin import JellyfinMediaSource
        return JellyfinMediaSource(session, {
            "baseurl": "http://jellyfin:8096", "apikey": "key", "users": set(),
        })

    def test_creates_collection_with_pending_items(self):
        session = _FakeJellyfinSession()
        self._source(session).sync_leaving_soon_collection("Leaving Soon", ["b", "a"])
        self.assertEqual(len(session.mutations), 1)
        method, url, params = session.mutations[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/Collections"))
        self.assertEqual(params, {"Name": "Leaving Soon", "Ids": "a,b"})

    def test_maintains_existing_collection(self):
        session = _FakeJellyfinSession(
            collections=[{"Id": "c1", "Name": "Leaving Soon"}],
            items_by_collection={"c1": [{"Id": "a"}, {"Id": "b"}]},
        )
        self._source(session).sync_leaving_soon_collection("Leaving Soon", ["b", "c"])
        deletes = [m for m in session.mutations if m[0] == "DELETE"]
        posts = [m for m in session.mutations if m[0] == "POST"]
        self.assertEqual(len(deletes), 1)
        self.assertTrue(deletes[0][1].endswith("/Collections/c1/Items"))
        self.assertEqual(deletes[0][2], {"Ids": "a"})
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/Collections/c1/Items"))
        self.assertEqual(posts[0][2], {"Ids": "c"})

    def test_clears_collection_when_nothing_pending(self):
        session = _FakeJellyfinSession(
            collections=[{"Id": "c1", "Name": "Leaving Soon"}],
            items_by_collection={"c1": [{"Id": "a"}]},
        )
        self._source(session).sync_leaving_soon_collection("Leaving Soon", [])
        self.assertEqual(len(session.mutations), 1)
        method, url, params = session.mutations[0]
        self.assertEqual(method, "DELETE")
        self.assertEqual(params, {"Ids": "a"})

    def test_no_collection_and_nothing_pending_is_a_noop(self):
        session = _FakeJellyfinSession()
        self._source(session).sync_leaving_soon_collection("Leaving Soon", [])
        self.assertEqual(session.mutations, [])

    def test_dry_run_makes_no_jellyfin_mutations(self):
        for collections in ([], [{"Id": "c1", "Name": "Leaving Soon"}]):
            session = _FakeJellyfinSession(
                collections=collections,
                items_by_collection={"c1": [{"Id": "a"}]},
            )
            self._source(session).sync_leaving_soon_collection(
                "Leaving Soon", ["b"], dry_run=True
            )
            self.assertEqual(session.mutations, [])


class TestPlexLeavingSoonDryRun(unittest.TestCase):
    def test_dry_run_makes_no_plex_mutations(self):
        from cleanarr.adapters.plex import PlexMediaSource
        server = MagicMock()
        item = MagicMock(ratingKey=1)
        section = MagicMock()
        item.section.return_value = section
        server.fetchItem.return_value = item
        server.library.sections.return_value = [section]
        existing = MagicMock(title="Leaving Soon")
        existing.items.return_value = []
        for collections in ([], [existing]):
            section.collections.return_value = collections
            PlexMediaSource(server, {}).sync_leaving_soon_collection(
                "Leaving Soon", ["1"], dry_run=True
            )
        section.createCollection.assert_not_called()
        for method in ("addItems", "removeItems", "modeUpdate", "visibility"):
            getattr(existing, method).assert_not_called()


if __name__ == "__main__":
    unittest.main()
