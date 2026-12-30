import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
import sys
import os
import tempfile
import json
import requests
from transmission_rpc import Status as RpcStatus, Torrent as RpcTorrent

# Ensure we can import the local package
repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.append(repo_root)

# Set env var for log file to avoid permission error
os.environ['CLEANARR_LOG_FILE'] = os.path.join(tempfile.gettempdir(), 'cleanarr_test.log')

from cleanarr import cleanup as cleanarr


class RecordingSession(requests.Session):
    """Session that records HTTP requests and returns stubbed responses."""

    def __init__(self, response=None):
        super().__init__()
        self.recorded_requests = []
        self._default_response = response
        self.request_calls = []

    def _make_response(self):
        if self._default_response is not None:
            return self._default_response
        res = requests.Response()
        res.status_code = 200
        res._content = b"{}"
        return res

    def get(self, url, **kwargs):
        self.recorded_requests.append(("GET", url, kwargs))
        return self._make_response()

    def delete(self, url, **kwargs):
        self.recorded_requests.append(("DELETE", url, kwargs))
        return self._make_response()

    def post(self, url, **kwargs):
        self.recorded_requests.append(("POST", url, kwargs))
        return self._make_response()

    def put(self, url, **kwargs):
        self.recorded_requests.append(("PUT", url, kwargs))
        return self._make_response()

    def patch(self, url, **kwargs):
        self.recorded_requests.append(("PATCH", url, kwargs))
        return self._make_response()

    def request(self, method, url, **kwargs):
        method_upper = method.upper()
        self.request_calls.append((method_upper, url, kwargs))
        self.recorded_requests.append((method_upper, url, kwargs))
        return self._make_response()


class TestMediaCleanup(unittest.TestCase):

    def setUp(self):
        # Mock configuration
        self.config_patcher = patch.dict(cleanarr.CONFIG, {
            "plex": {"baseurl": "http://mock-plex:32400", "token": "mock-token"},
            "sonarr": {"baseurl": "http://mock-sonarr:8989", "apikey": "mock-api"},
            "radarr": {"baseurl": "http://mock-radarr:7878", "apikey": "mock-api"},
            "transmission": {
                "host": "mock-transmission",
                "port": 9091,
                "username": "user",
                "password": "pass",
                "rpc_timeout_seconds": 90,
            },
            "debug": True,
            "dry_run": False,
            "disable_torrent_cleanup": False,
            "remove_orphan_incomplete_downloads": True,
            "remove_stale_torrents": True,
            "torrent_cleanup_allowed_categories": set(),
            "transmission_io_error_cleanup_enabled": True,
            "transmission_io_error_threshold": 2,
            "transmission_io_error_state_file": os.path.join(
                tempfile.gettempdir(), "cleanarr-io-error-test.json"
            ),
        })
        self.config_patcher.start()

        # Mock external libraries
        self.plex_patcher = patch('cleanarr.cleanup.PlexServer')
        self.MockPlex = self.plex_patcher.start()

        self.trans_patcher = patch('cleanarr.cleanup.TransmissionClient')
        self.MockTransmission = self.trans_patcher.start()

        self.requests_patcher = patch('cleanarr.cleanup.requests')
        self.MockRequests = self.requests_patcher.start()
        
        # Mock Session and its methods
        self.mock_session = MagicMock()
        self.MockRequests.Session.return_value = self.mock_session

        # Instantiate MediaCleanup
        self.cleanup = cleanarr.MediaCleanup()
        self.MockTransmission.assert_called_with(
            host="mock-transmission",
            port=9091,
            username="user",
            password="pass",
            timeout=90,
        )

    def tearDown(self):
        self.config_patcher.stop()
        self.plex_patcher.stop()
        self.trans_patcher.stop()
        self.requests_patcher.stop()

    def test_should_delete_media_no_tags(self):
        """Test deletion logic when no user tags are present."""
        media = {'title': 'Test Movie', 'show_title': 'Test Show', 'season': 1, 'episode': 1}
        user_tags = []
        watched_by = {'user1': True}

        # Should delete if no user tags are restricting it
        self.assertTrue(self.cleanup.should_delete_media(media, user_tags, watched_by))

    def test_should_delete_media_tags_all_watched(self):
        """Test deletion when tags exist and all tagged users watched."""
        media = {'title': 'Test Movie'}
        user_tags = ['user1', 'user2']
        watched_by = {'user1': True, 'user2': True, 'user3': False}

        self.assertTrue(self.cleanup.should_delete_media(media, user_tags, watched_by))

    def test_should_delete_media_tags_not_all_watched(self):
        """Test deletion prevention when a tagged user hasn't watched."""
        media = {'title': 'Test Movie'}
        user_tags = ['user1', 'user2']
        watched_by = {'user1': True, 'user2': False}

        self.assertFalse(self.cleanup.should_delete_media(media, user_tags, watched_by))

    def test_should_delete_media_case_insensitive(self):
        """Test that user tag matching is case-insensitive."""
        media = {'title': 'Test Movie'}
        # get_user_tags returns lowercase
        user_tags = ['user1', 'user2']
        # Plex might return mixed case usernames
        watched_by = {'User1': True, 'User2': True}

        self.assertTrue(self.cleanup.should_delete_media(media, user_tags, watched_by))

    def test_should_delete_media_accepts_iswatched_fallback_untagged(self):
        """isWatched_fallback is valid exact-item evidence when history is empty."""
        media = {
            'title': 'Crime 101',
            'watched_by': {'josharcher354': True},
            'watch_evidence': {'josharcher354': 'isWatched_fallback'},
        }
        self.assertTrue(self.cleanup.should_delete_media(media, [], media['watched_by']))

    def test_should_delete_media_accepts_iswatched_fallback_tagged(self):
        """Dutton Ranch S1E9 regression: tagged user + isWatched_fallback deletes."""
        media = {
            'show_title': 'Dutton Ranch',
            'season': 1,
            'episode': 9,
            'title': 'El Padrino',
            'watched_by': {'josharcher354': True, 'Erin': False, 'Kids': False},
            'watch_evidence': {
                'josharcher354': 'isWatched_fallback',
                'Erin': 'not_watched',
                'Kids': 'not_watched',
            },
        }
        self.assertTrue(
            self.cleanup.should_delete_media(media, ['josharcher354'], media['watched_by'])
        )

    def test_should_delete_media_no_watched_users(self):
        media = {
            'title': 'Unwatched',
            'watched_by': {'josharcher354': False},
            'watch_evidence': {'josharcher354': 'not_watched'},
        }
        self.assertFalse(self.cleanup.should_delete_media(media, [], media['watched_by']))

    def test_multi_user_require_all_blocks_when_second_user_mid_season(self):
        """Issue #20: one user's watched state must not delete for another mid-season."""
        media = {
            'show_title': 'Shared Show',
            'season': 1,
            'episode': 3,
            'title': 'Episode 3',
            'watched_by': {'alice': True, 'bob': False},
            'watch_evidence': {'alice': 'history', 'bob': 'not_watched'},
        }
        # Default policy is require_all_users; no tags => household is all watched_by keys.
        self.assertFalse(self.cleanup.should_delete_media(media, [], media['watched_by']))

    def test_multi_user_require_all_allows_when_all_household_watched(self):
        media = {
            'show_title': 'Shared Show',
            'season': 1,
            'episode': 3,
            'title': 'Episode 3',
            'watched_by': {'alice': True, 'bob': True},
            'watch_evidence': {'alice': 'history', 'bob': 'history'},
        }
        self.assertTrue(self.cleanup.should_delete_media(media, [], media['watched_by']))

    def test_multi_user_majority_allows_when_more_than_half_watched(self):
        media = {
            'title': 'Shared Movie',
            'watched_by': {'alice': True, 'bob': True, 'carol': False},
            'watch_evidence': {
                'alice': 'history',
                'bob': 'history',
                'carol': 'not_watched',
            },
        }
        with patch.dict(cleanarr.CONFIG, {
            "multi_user_delete_policy": "majority",
            "household_users": set(),
            "primary_user": "",
        }):
            self.assertTrue(
                self.cleanup.should_delete_media(media, [], media['watched_by'])
            )

    def test_multi_user_majority_blocks_when_half_or_fewer_watched(self):
        media = {
            'title': 'Shared Movie',
            'watched_by': {'alice': True, 'bob': False},
            'watch_evidence': {'alice': 'history', 'bob': 'not_watched'},
        }
        with patch.dict(cleanarr.CONFIG, {
            "multi_user_delete_policy": "majority",
            "household_users": set(),
            "primary_user": "",
        }):
            self.assertFalse(
                self.cleanup.should_delete_media(media, [], media['watched_by'])
            )

    def test_multi_user_primary_user_only_ignores_other_household_members(self):
        media = {
            'show_title': 'Shared Show',
            'season': 2,
            'episode': 1,
            'title': 'Episode 1',
            'watched_by': {'alice': True, 'bob': False},
            'watch_evidence': {'alice': 'history', 'bob': 'not_watched'},
        }
        with patch.dict(cleanarr.CONFIG, {
            "multi_user_delete_policy": "primary_user_only",
            "primary_user": "alice",
            "household_users": set(),
        }):
            self.assertTrue(
                self.cleanup.should_delete_media(media, [], media['watched_by'])
            )

    def test_multi_user_primary_user_only_blocks_when_primary_has_not_watched(self):
        media = {
            'title': 'Shared Movie',
            'watched_by': {'alice': False, 'bob': True},
            'watch_evidence': {'alice': 'not_watched', 'bob': 'history'},
        }
        with patch.dict(cleanarr.CONFIG, {
            "multi_user_delete_policy": "primary_user_only",
            "primary_user": "alice",
            "household_users": set(),
        }):
            self.assertFalse(
                self.cleanup.should_delete_media(media, [], media['watched_by'])
            )

    def test_multi_user_explicit_household_users_override_watched_by_keys(self):
        """CLEANARR_HOUSEHOLD_USERS defines the constituency when set."""
        media = {
            'title': 'Shared Movie',
            # guest is present in Plex status but not part of the household config
            'watched_by': {'alice': True, 'bob': True, 'guest': False},
            'watch_evidence': {
                'alice': 'history',
                'bob': 'history',
                'guest': 'not_watched',
            },
        }
        with patch.dict(cleanarr.CONFIG, {
            "multi_user_delete_policy": "require_all_users",
            "household_users": {"alice", "bob"},
            "primary_user": "",
        }):
            self.assertTrue(
                self.cleanup.should_delete_media(media, [], media['watched_by'])
            )

    def test_multi_user_user_tags_define_household_over_other_watchers(self):
        """Tagged ownership still scopes the household when household_users is unset."""
        media = {
            'title': 'Tagged Movie',
            'watched_by': {'alice': True, 'bob': False, 'carol': False},
            'watch_evidence': {
                'alice': 'history',
                'bob': 'not_watched',
                'carol': 'not_watched',
            },
        }
        # Only alice is tagged: bob/carol mid-season must not block alice-tagged titles.
        self.assertTrue(
            self.cleanup.should_delete_media(media, ['alice'], media['watched_by'])
        )

    def test_household_policy_allows_delete_helpers(self):
        """Direct unit coverage for policy edge cases."""
        allowed, _ = cleanarr.household_policy_allows_delete(
            ["alice", "bob"], ["alice"], policy="require_all_users"
        )
        self.assertFalse(allowed)

        allowed, _ = cleanarr.household_policy_allows_delete(
            ["alice", "bob", "carol"], ["alice", "bob"], policy="majority"
        )
        self.assertTrue(allowed)

        allowed, detail = cleanarr.household_policy_allows_delete(
            ["alice", "bob"], ["bob"], policy="primary_user_only", primary_user="alice"
        )
        self.assertFalse(allowed)
        self.assertIn("primary_user_only", detail)

        # Missing primary falls back to require_all_users (safe).
        allowed, _ = cleanarr.household_policy_allows_delete(
            ["alice", "bob"], ["alice"], policy="primary_user_only", primary_user=""
        )
        self.assertFalse(allowed)

    def test_normalize_multi_user_delete_policy_aliases(self):
        self.assertEqual(
            cleanarr._normalize_multi_user_delete_policy("require-all-users"),
            "require_all_users",
        )
        self.assertEqual(
            cleanarr._normalize_multi_user_delete_policy("majority"),
            "majority",
        )
        self.assertEqual(
            cleanarr._normalize_multi_user_delete_policy("primary-user-only"),
            "primary_user_only",
        )
        self.assertEqual(
            cleanarr._normalize_multi_user_delete_policy("not-a-real-policy"),
            "require_all_users",
        )

    def test_process_watched_episodes_watch_ahead_respects_multi_user_conflict(self):
        """Watched-ahead must not delete while another household user is mid-season."""
        # Alice finished far ahead via real history; Bob has no history on the show.
        watched_episode = {
            "show_title": "Shared Show",
            "season": 1,
            "episode": 5,
            "title": "Five",
            "file": "/tv/Shared Show/S01E05.mkv",
            "rating_key": "rk-5",
            "watched_by": {"alice": True, "bob": False},
            "watch_evidence": {"alice": "history", "bob": "not_watched"},
        }
        sonarr_series = [{"id": 10, "title": "Shared Show", "tags": []}]
        sonarr_episodes = [
            {"id": 101, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 1001, "tags": []},
            {"id": 102, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 1002, "tags": []},
            {"id": 105, "seasonNumber": 1, "episodeNumber": 5, "episodeFileId": 1005, "tags": []},
        ]

        with patch.object(self.cleanup, "get_watched_episodes", return_value=[watched_episode]), \
             patch.object(self.cleanup, "get_sonarr_tags", return_value=[]), \
             patch.object(self.cleanup, "get_sonarr_series", return_value=sonarr_series), \
             patch.object(self.cleanup, "get_sonarr_episodes_for_series", return_value=sonarr_episodes), \
             patch.object(self.cleanup, "match_episode_to_sonarr", return_value=None), \
             patch.object(self.cleanup, "delete_sonarr_episode_file") as mock_delete, \
             patch.dict(cleanarr.CONFIG, {
                 "multi_user_delete_policy": "require_all_users",
                 "household_users": set(),
                 "primary_user": "",
             }):
            self.cleanup.process_watched_episodes()

        mock_delete.assert_not_called()

    def test_process_watched_episodes_watch_ahead_allows_when_all_users_ahead(self):
        """Watched-ahead may delete once every household member has progressed past it."""
        watched_episodes = [
            {
                "show_title": "Shared Show",
                "season": 1,
                "episode": 5,
                "title": "Five",
                "file": "/tv/Shared Show/S01E05.mkv",
                "rating_key": "rk-5",
                "watched_by": {"alice": True, "bob": True},
                "watch_evidence": {"alice": "history", "bob": "history"},
            },
        ]
        sonarr_series = [{"id": 10, "title": "Shared Show", "tags": []}]
        sonarr_episodes = [
            {"id": 101, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 1001, "tags": []},
            {"id": 105, "seasonNumber": 1, "episodeNumber": 5, "episodeFileId": 1005, "tags": []},
        ]

        with patch.object(self.cleanup, "get_watched_episodes", return_value=watched_episodes), \
             patch.object(self.cleanup, "get_sonarr_tags", return_value=[]), \
             patch.object(self.cleanup, "get_sonarr_series", return_value=sonarr_series), \
             patch.object(self.cleanup, "get_sonarr_episodes_for_series", return_value=sonarr_episodes), \
             patch.object(self.cleanup, "match_episode_to_sonarr", return_value=None), \
             patch.object(self.cleanup, "delete_sonarr_episode_file", return_value=True) as mock_delete, \
             patch.object(self.cleanup, "unmonitor_sonarr_episode"), \
             patch.object(self.cleanup, "remove_torrent_by_file_path"), \
             patch.object(self.cleanup, "remove_from_plex_watchlist"), \
             patch.dict(cleanarr.CONFIG, {
                 "multi_user_delete_policy": "require_all_users",
                 "household_users": set(),
                 "primary_user": "",
             }):
            self.cleanup.process_watched_episodes()

        mock_delete.assert_called_once_with(1001)

    def test_sonarr_request_success(self):
        """Test successful Sonarr API call."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = '{"data":"test"}'
        mock_response.json.return_value = {'data': 'test'}
        self.mock_session.get.return_value = mock_response

        result = self.cleanup._sonarr_request('test-endpoint')
        self.assertEqual(result, {'data': 'test'})
        self.mock_session.get.assert_called_with('http://mock-sonarr:8989/test-endpoint', timeout=30)

    def test_arr_request_retries_transient_http_error(self):
        """Transient 5xx errors should retry before failing the request."""
        error_response = MagicMock()
        error_response.status_code = 502
        error_response.text = "<html>bad gateway</html>"
        error_response.raise_for_status.side_effect = requests.exceptions.HTTPError(response=error_response)

        success_response = MagicMock()
        success_response.status_code = 200
        success_response.text = '{"ok":true}'
        success_response.raise_for_status.return_value = None
        success_response.json.return_value = {"ok": True}

        self.mock_session.get.side_effect = [error_response, success_response]

        with patch("cleanarr.cleanup.time.sleep") as mock_sleep:
            result = self.cleanup._radarr_request("tag")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(self.mock_session.get.call_count, 2)
        mock_sleep.assert_called_once()

    def test_arr_request_treats_empty_delete_response_as_success(self):
        """DELETE endpoints with empty 2xx bodies should still count as success."""
        empty_success = MagicMock()
        empty_success.status_code = 202
        empty_success.text = ""
        empty_success.raise_for_status.return_value = None

        self.mock_session.delete.return_value = empty_success

        result = self.cleanup._sonarr_request("episodefile/123", method="DELETE")

        self.assertEqual(result, {})

    def test_unmonitor_sonarr_episode_updates_episode_specific_endpoint(self):
        """Sonarr unmonitor should target the episode-specific PUT route."""
        episode_payload = {"id": 16823, "seriesId": 169, "episodeFileId": 6602, "monitored": True}

        with patch.object(self.cleanup, "_sonarr_request", side_effect=[episode_payload.copy(), {}]) as mock_sonarr:
            self.cleanup.unmonitor_sonarr_episode(16823)

        self.assertEqual(mock_sonarr.call_args_list[0].args[0], "episode/16823")
        self.assertEqual(mock_sonarr.call_args_list[1].args[0], "episode/16823")
        self.assertEqual(mock_sonarr.call_args_list[1].kwargs["method"], "PUT")
        self.assertFalse(mock_sonarr.call_args_list[1].kwargs["data"]["monitored"])
        self.assertEqual(mock_sonarr.call_args_list[1].kwargs["data"]["id"], 16823)

    def test_match_episode_to_sonarr(self):
        """Test matching Plex episode to Sonarr episode."""
        # Mock Sonarr series list
        self.mock_session.get.side_effect = [
            # First call: get series
            MagicMock(status_code=200, json=lambda: [{'title': 'Test Show', 'id': 100}]),
            # Second call: get episodes for series 100
            MagicMock(status_code=200, json=lambda: [
                {'seasonNumber': 1, 'episodeNumber': 1, 'id': 500, 'episodeFileId': 999}
            ])
        ]

        plex_episode = {
            'show_title': 'Test Show',
            'season': 1,
            'episode': 1
        }

        match = self.cleanup.match_episode_to_sonarr(plex_episode)

        self.assertIsNotNone(match)
        self.assertEqual(match['series']['id'], 100)
        self.assertEqual(match['episode']['id'], 500)
        self.assertEqual(match['file_id'], 999)

    def test_match_movie_to_radarr_fuzzy(self):
        """Test fuzzy matching for movies."""
        # Mock Radarr movie list
        self.mock_session.get.return_value = MagicMock(
            status_code=200,
            text='[{"title":"The Avengers","year":2012,"id":1,"movieFile":{"id":10}}]',
            json=lambda: [
                {'title': 'The Avengers', 'year': 2012, 'id': 1, 'movieFile': {'id': 10}}
            ]
        )

        plex_movie = {'title': 'Avengers', 'year': 2012}
        match = self.cleanup.match_movie_to_radarr(plex_movie)

        self.assertIsNotNone(match)
        self.assertEqual(match['movie']['title'], 'The Avengers')

    def test_match_movie_to_radarr_token_subset_fallback(self):
        """Longer premiere titles should still match when meaningful tokens align."""
        self.mock_session.get.return_value = MagicMock(
            status_code=200,
            text="ok",
            json=lambda: [
                {
                    "title": "Marvel Studios' The Fantastic Four: First Steps - World Premiere",
                    "year": 2025,
                    "id": 2,
                    "tmdbId": "12345",
                    "movieFile": {"id": 12},
                }
            ],
        )

        plex_movie = {
            'title': 'The Fantastic Four: First Steps',
            'year': 2025,
            'guid': 'tmdb://12345',
        }
        match = self.cleanup.match_movie_to_radarr(plex_movie)

        self.assertIsNotNone(match)
        self.assertEqual(match['movie']['id'], 2)

    def test_match_movie_to_radarr_rejects_world_premiere_variant_without_external_id_match(self):
        """Token-subset fallback should not match title variants with no shared external IDs."""
        self.mock_session.get.return_value = MagicMock(
            status_code=200,
            text="ok",
            json=lambda: [
                {
                    "title": "Marvel Studios' The Fantastic Four: First Steps - World Premiere",
                    "year": 2025,
                    "id": 3,
                    "tmdbId": "99999",
                    "movieFile": {"id": 13},
                }
            ],
        )

        plex_movie = {
            'title': 'The Fantastic Four: First Steps',
            'year': 2025,
            'guid': 'tmdb://12345',
        }
        match = self.cleanup.match_movie_to_radarr(plex_movie)

        self.assertIsNone(match)

    def test_match_movie_to_radarr_ignores_generic_single_word_candidate(self):
        """Single-word candidates should not match unrelated long Plex titles."""
        self.mock_session.get.return_value = MagicMock(
            status_code=200,
            text="ok",
            json=lambda: [
                {'title': 'Normal', 'year': 2026, 'id': 3, 'movieFile': {}}
            ],
        )

        plex_movie = {
            'title': 'Octokuro - [VirtualTaboo-VR2Normal] - [2023] - Moo Means Fuck Me In The Ass [x265]',
            'year': 2026,
        }
        match = self.cleanup.match_movie_to_radarr(plex_movie)

        self.assertIsNone(match)

    def test_get_user_tags(self):
        """Test extracting user tags from Sonarr/Radarr tags."""
        tags = [
            {'id': 1, 'label': 'safe'},
            {'id': 2, 'label': 'kids'},
            {'id': 3, 'label': 'user1'},
            {'id': 4, 'label': ' 10 - user2 '}, # Cleanarr cleans this format
        ]
        tag_ids = {3, 4}

        user_tags = self.cleanup.get_user_tags(tags, tag_ids)
        self.assertIn('user1', user_tags)
        self.assertIn('user2', user_tags)
        self.assertNotIn('safe', user_tags)

    def test_radarr_movie_delete_empty_body_is_success(self):
        """Delete responses with empty body from Radarr should count as success."""
        with patch.object(self.cleanup, '_radarr_request', return_value={}) as mock_request:
            result = self.cleanup.delete_radarr_movie_file(321)

        self.assertTrue(result)
        mock_request.assert_called_once_with("moviefile/321", method="DELETE")

    def test_sonarr_tags_cached_for_single_run(self):
        """Sonarr tags should be fetched once per run and then reused."""
        with patch.object(self.cleanup, "_sonarr_request", return_value=[{"id": 1, "label": "safe"}]) as mock_request:
            first = self.cleanup.get_sonarr_tags()
            second = self.cleanup.get_sonarr_tags()

        self.assertEqual(first, second)
        mock_request.assert_called_once_with("tag")

    def test_radarr_tags_cached_for_single_run(self):
        """Radarr tags should be fetched once per run and then reused."""
        with patch.object(self.cleanup, "_radarr_request", return_value=[{"id": 1, "label": "safe"}]) as mock_request:
            first = self.cleanup.get_radarr_tags()
            second = self.cleanup.get_radarr_tags()

        self.assertEqual(first, second)
        mock_request.assert_called_once_with("tag")

    def test_sonarr_series_cached_for_single_run(self):
        """Sonarr series list should be fetched once per run and then reused."""
        with patch.object(self.cleanup, "_sonarr_request", return_value=[{"id": 10, "title": "Test"}]) as mock_request:
            first = self.cleanup.get_sonarr_series()
            second = self.cleanup.get_sonarr_series()

        self.assertEqual(first, second)
        mock_request.assert_called_once_with("series")

    def test_radarr_movies_cached_for_single_run(self):
        """Radarr movie catalog should be fetched once per run and then reused."""
        with patch.object(self.cleanup, "_radarr_request", return_value=[{"id": 5, "title": "Movie", "year": 2024, "path": "/media/movies"}]) as mock_request:
            first = self.cleanup.get_radarr_movies()
            second = self.cleanup.get_radarr_movies()

        self.assertEqual(first, second)
        mock_request.assert_called_once_with("movie")

    def test_sonarr_episodes_cached_per_series_id_for_single_run(self):
        """Sonarr episode lists should be cached per series ID."""
        episodes = [
            {"seasonNumber": 1, "episodeNumber": 1},
            {"seasonNumber": 1, "episodeNumber": 2},
        ]
        with patch.object(self.cleanup, "_sonarr_request", return_value=episodes) as mock_request:
            first = self.cleanup.get_sonarr_episodes_for_series(7)
            second = self.cleanup.get_sonarr_episodes_for_series(7)

        self.assertEqual(first, second)
        mock_request.assert_called_once_with("episode?seriesId=7")

    def test_process_watched_movies_skips_matched_items_without_movie_file_id(self):
        """Matched Radarr entries without a movie file should not attempt deletion."""
        movie = {
            'title': 'Example Movie',
            'year': 2024,
            'file': '/movies/Example Movie (2024).mkv',
            'watched_by': {'user1': True},
            'rating_key': '123',
        }

        with patch.object(self.cleanup, 'get_watched_movies', return_value=[movie]), \
             patch.object(self.cleanup, 'get_radarr_tags', return_value=[]), \
             patch.object(
                 self.cleanup,
                 'match_movie_to_radarr',
                 return_value={'movie': {'id': 10, 'title': 'Example Movie', 'tags': []}, 'file_id': None},
             ), \
             patch.object(self.cleanup, 'delete_radarr_movie_file') as mock_delete:
            self.cleanup.process_watched_movies()

        mock_delete.assert_not_called()

    def test_process_watched_movies_unmanaged_path_skips_without_warning(self):
        """Watched movies outside Radarr-managed paths should log info instead of warning."""
        movie = {
            'title': 'External Movie',
            'year': 2025,
            'file': '/external/plex/External Movie (2025).mkv',
            'watched_by': {'owner-user': True},
            'rating_key': '999',
            'guid': 'tmdb://98765',
        }

        with patch.object(self.cleanup, 'get_watched_movies', return_value=[movie]), \
             patch.object(self.cleanup, 'get_radarr_tags', return_value=[]), \
             patch.object(
                 self.cleanup,
                 'get_radarr_movies',
                 return_value=[{'title': 'Managed Movie', 'year': 2025, 'path': '/radarr/movies/Managed Movie'}],
             ), \
             patch.object(cleanarr.logger, 'warning') as mock_warning, \
             patch.object(cleanarr.logger, 'info') as mock_info:
            self.cleanup.process_watched_movies()

        self.assertEqual(mock_warning.call_count, 0)
        self.assertTrue(
            any(
                "outside Radarr-managed paths" in str(call.args[0])
                for call in mock_info.call_args_list
            )
        )

    def test_delete_episode_and_cleanup_records_tv_deletion_only_on_success(self):
        """Episode summaries should not report both deletion and failure for one delete."""
        with patch.object(self.cleanup, 'delete_sonarr_episode_file', return_value=True), \
             patch.object(self.cleanup, 'unmonitor_sonarr_episode') as mock_unmonitor, \
             patch.object(self.cleanup, 'remove_torrent_by_file_path') as mock_remove_torrent, \
             patch.object(self.cleanup, 'remove_from_plex_watchlist') as mock_remove_watchlist:
            result = self.cleanup._delete_episode_and_cleanup(
                "Memory of a Killer S1E9",
                "standard watched",
                6864,
                16728,
                file_path="/media/tv/Memory of a Killer/Season 1/Memory of a Killer - S01E09 - Shoot the Piano Player WEBDL-2160p.mkv",
                rating_key="12345",
            )

        self.assertTrue(result)
        self.assertEqual(
            self.cleanup.run_summary["tv_deletions"],
            ["Memory of a Killer S1E9 [standard watched]"],
        )
        self.assertEqual(self.cleanup.run_summary["errors"], [])
        mock_unmonitor.assert_called_once_with(16728)
        mock_remove_torrent.assert_called_once()
        mock_remove_watchlist.assert_called_once_with("12345")

    def test_delete_episode_and_cleanup_records_error_without_tv_deletion_on_failure(self):
        """Episode summaries should only report an error when the Sonarr delete fails."""
        with patch.object(self.cleanup, 'delete_sonarr_episode_file', return_value=False), \
             patch.object(self.cleanup, 'unmonitor_sonarr_episode') as mock_unmonitor, \
             patch.object(self.cleanup, 'remove_torrent_by_file_path') as mock_remove_torrent, \
             patch.object(self.cleanup, 'remove_from_plex_watchlist') as mock_remove_watchlist:
            result = self.cleanup._delete_episode_and_cleanup(
                "Memory of a Killer S1E9",
                "standard watched",
                6864,
                16728,
                file_path="/media/tv/Memory of a Killer/Season 1/Memory of a Killer - S01E09 - Shoot the Piano Player WEBDL-2160p.mkv",
                rating_key="12345",
            )

        self.assertFalse(result)
        self.assertEqual(self.cleanup.run_summary["tv_deletions"], [])
        self.assertEqual(
            self.cleanup.run_summary["errors"],
            ["Memory of a Killer S1E9 delete failed [standard watched]"],
        )
        mock_unmonitor.assert_not_called()
        mock_remove_torrent.assert_not_called()
        mock_remove_watchlist.assert_not_called()

    def test_already_absent_episode_is_a_read_only_skip(self):
        with patch.object(self.cleanup, "_sonarr_request", return_value={
            "id": 16722, "hasFile": False, "episodeFileId": 0,
        }) as request, \
             patch.object(self.cleanup, "delete_sonarr_episode_file") as delete, \
             patch.object(self.cleanup, "unmonitor_sonarr_episode") as unmonitor, \
             patch.object(self.cleanup, "remove_torrent_by_file_path") as torrent, \
             patch.object(self.cleanup, "remove_from_plex_watchlist") as watchlist, \
             patch.object(self.cleanup, "_record_decision") as decision:
            self.assertFalse(self.cleanup._delete_episode_and_cleanup(
                "Test S1E5", "standard watched", 0, 16722,
                file_path="/media/test.mkv", rating_key="123",
            ))
        request.assert_called_once_with("episode/16722")
        for operation in (delete, unmonitor, torrent, watchlist):
            operation.assert_not_called()
        self.assertEqual(self.cleanup.run_summary["errors"], [])
        self.assertEqual(self.cleanup.run_summary["tv_deletions"], [])
        self.assertEqual(decision.call_args.kwargs["reason"], "sonarr_episode_file_already_absent")

    def test_missing_file_id_does_not_hide_uncertain_or_new_file(self):
        for current in (
            None, {}, {"id": 4, "hasFile": False, "episodeFileId": 0},
            {"id": 16722, "hasFile": False},
            {"id": 16722, "hasFile": True, "episodeFileId": 9},
            {"id": 16722, "hasFile": False, "episodeFileId": 9},
        ):
            with self.subTest(current=current):
                self.cleanup.run_summary["errors"] = []
                with patch.object(self.cleanup, "_sonarr_request", return_value=current) as request, \
                     patch.object(self.cleanup, "unmonitor_sonarr_episode") as unmonitor:
                    self.assertFalse(self.cleanup._delete_episode_and_cleanup(
                        "Test S1E5", "standard watched", 0, 16722,
                    ))
                request.assert_called_once_with("episode/16722")
                unmonitor.assert_not_called()
                self.assertEqual(len(self.cleanup.run_summary["errors"]), 1)
                self.assertEqual(self.cleanup.run_summary["tv_deletions"], [])

    @staticmethod
    def _rpc_torrent_for_path(torrent_id, path, rate=0, *, percent_done=1,
                              completed=41, sibling=None):
        files = [{"name": path, "bytesCompleted": completed, "length": 41}]
        if sibling is not None:
            files.append({"name": sibling, "bytesCompleted": 41, "length": 41})
        return RpcTorrent(fields={
            "id": torrent_id,
            "name": "Test.Torrent",
            "downloadDir": "/media/downloads/sonarr",
            "labels": ["sonarr"],
            "rateDownload": rate,
            "status": 6,
            "percentDone": percent_done,
            "files": files,
            "wanted": [1] * len(files),
            "priorities": [0] * len(files),
        })

    def test_remove_torrent_by_file_path(self):
        """Use a real v7 Torrent and File rather than a mock of the removed API."""
        torrent = self._rpc_torrent_for_path(123, "Test.Torrent/Test.Movie.mkv")
        self.cleanup.transmission.get_torrents.return_value = [torrent]
        self.assertTrue(self.cleanup.remove_torrent_by_file_path("/downloads/Test.Torrent/Test.Movie.mkv"))
        self.cleanup.transmission.remove_torrent.assert_called_once_with(123, delete_data=True)

    def test_remove_torrent_by_file_path_is_noop_when_torrent_is_already_gone(self):
        other = self._rpc_torrent_for_path(123, "Other.Release/Unwatched.Movie.mkv")
        self.cleanup.transmission.get_torrents.return_value = [other]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path("/downloads/Watched.Release/Watched.Movie.mkv"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_rejects_partial_filename_match(self):
        torrent = self._rpc_torrent_for_path(123, "Movie.mkv")
        self.cleanup.transmission.get_torrents.return_value = [torrent]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path("/downloads/Test.Movie.mkv"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_rejects_ambiguous_torrents(self):
        path = "Test.Torrent/Test.Movie.mkv"
        self.cleanup.transmission.get_torrents.return_value = [
            self._rpc_torrent_for_path(123, path),
            self._rpc_torrent_for_path(124, path),
        ]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path(f"/downloads/{path}"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_retains_active_download(self):
        path = "Test.Torrent/Test.Movie.mkv"
        self.cleanup.transmission.get_torrents.return_value = [self._rpc_torrent_for_path(123, path, rate=7)]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path(f"/downloads/{path}"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_keeps_pack_containing_unwatched_sibling(self):
        path = "Season.Pack/Watched.Episode.mkv"
        self.cleanup.transmission.get_torrents.return_value = [
            self._rpc_torrent_for_path(123, path, sibling="Season.Pack/Unwatched.Episode.mkv"),
        ]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path(f"/downloads/{path}"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_keeps_zero_rate_incomplete_download(self):
        path = "Test.Torrent/Test.Movie.mkv"
        self.cleanup.transmission.get_torrents.return_value = [
            self._rpc_torrent_for_path(123, path, rate=0, percent_done=0.5, completed=20),
        ]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path(f"/downloads/{path}"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_keeps_incomplete_file_even_if_torrent_reports_complete(self):
        path = "Test.Torrent/Test.Movie.mkv"
        self.cleanup.transmission.get_torrents.return_value = [
            self._rpc_torrent_for_path(123, path, rate=0, percent_done=1, completed=20),
        ]
        self.assertFalse(self.cleanup.remove_torrent_by_file_path(f"/downloads/{path}"))
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_skips_disallowed_category(self):
        """Torrent removal should skip torrents outside the configured category allowlist."""
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = {"sonarr"}

        mock_torrent = MagicMock()
        mock_torrent.id = 124
        mock_torrent.name = "Readarr.Torrent"
        mock_torrent.download_dir = "/media/downloads/readarr"
        mock_torrent.rate_download = 0
        mock_torrent.get_files.return_value = [SimpleNamespace(name="Readarr.Torrent/Book.epub")]

        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]

        result = self.cleanup.remove_torrent_by_file_path("/media/downloads/readarr/Readarr.Torrent/Book.epub")

        self.assertFalse(result)
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_normalize_tag_label(self):
        """Test the tag normalization helper."""
        self.assertEqual(cleanarr._normalize_tag_label("  User1 "), "user1")
        self.assertEqual(cleanarr._normalize_tag_label("10-User2"), "user2")
        self.assertEqual(cleanarr._normalize_tag_label("10 - User3"), "user3")

    def test_repeated_io_error_cleanup_waits_for_threshold(self):
        """I/O error cleanup should observe a torrent before removing it."""
        mock_torrent = MagicMock()
        mock_torrent.id = 10
        mock_torrent.name = "Broken Torrent"
        mock_torrent.error = 1
        mock_torrent.error_string = "Input/output error (5)"
        mock_torrent.hashString = "abc123"
        mock_torrent.download_dir = "/media/downloads"
        mock_torrent.rate_download = 0
        mock_torrent.rate_upload = 0
        mock_torrent.status = 0
        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]

        with patch.object(self.cleanup, "_load_io_error_state", return_value={}), \
             patch.object(self.cleanup, "_save_io_error_state") as mock_save_state:
            self.cleanup.clean_repeated_io_error_torrents()

        self.cleanup.transmission.remove_torrent.assert_not_called()
        mock_save_state.assert_called_once()
        saved_state = mock_save_state.call_args.args[0]
        self.assertEqual(saved_state["abc123"]["count"], 1)

    def test_repeated_io_error_cleanup_removes_metadata_only_after_threshold(self):
        """Repeated I/O failures should remove torrent metadata without deleting data."""
        mock_torrent = MagicMock()
        mock_torrent.id = 11
        mock_torrent.name = "Still Broken"
        mock_torrent.error = 1
        mock_torrent.error_string = "Input/output error (5)"
        mock_torrent.hashString = "def456"
        mock_torrent.download_dir = "/media/downloads"
        mock_torrent.rate_download = 0
        mock_torrent.rate_upload = 0
        mock_torrent.status = 0
        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]

        with patch.object(
            self.cleanup,
            "_load_io_error_state",
            return_value={"def456": {"count": 1, "first_seen": "2026-03-07T00:00:00+00:00"}},
        ), patch.object(self.cleanup, "_save_io_error_state") as mock_save_state:
            self.cleanup.clean_repeated_io_error_torrents()

        self.cleanup.transmission.remove_torrent.assert_called_once_with(11, delete_data=False)
        mock_save_state.assert_called_once_with({})

    def test_clean_failed_downloads_skips_disallowed_categories(self):
        """Errored torrents outside the allowlist should not be removed."""
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = {"sonarr"}

        mock_torrent = MagicMock()
        mock_torrent.id = 200
        mock_torrent.name = "Readarr broken"
        mock_torrent.download_dir = "/media/downloads/readarr"
        mock_torrent.error = 1
        mock_torrent.error_string = "broken"

        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]
        self.cleanup.clean_failed_downloads()

        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_stale_torrents_skips_disallowed_categories(self):
        """Stale torrent cleanup should only apply to allowed categories."""
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = {"sonarr"}

        mock_torrent = MagicMock()
        mock_torrent.id = 201
        mock_torrent.name = "Readarr stale"
        mock_torrent.download_dir = "/media/downloads/readarr"
        mock_torrent.added_date = datetime.now(timezone.utc) - timedelta(hours=24)
        mock_torrent.percent_done = 1.0
        mock_torrent.rate_download = 0
        mock_torrent.status = 0
        mock_torrent.peers_connected = 0

        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]
        self.cleanup.remove_stale_torrents()

        self.cleanup.transmission.remove_torrent.assert_not_called()

    # ------------------------------------------------------------------
    # Label-filter tests (CLEANARR_TORRENT_CLEANUP_REQUIRED_LABELS)
    # ------------------------------------------------------------------

    def _make_torrent(self, *, torrent_id, name, download_dir, labels=None,
                      error=0, error_string="", added_hours_ago=24,
                      percent_done=1.0, rate_download=0, status=0,
                      peers_connected=0):
        t = MagicMock()
        t.id = torrent_id
        t.name = name
        t.download_dir = download_dir
        t.labels = labels or []
        t.error = error
        t.error_string = error_string
        t.added_date = datetime.now(timezone.utc) - timedelta(hours=added_hours_ago)
        t.percent_done = percent_done
        t.rate_download = rate_download
        t.status = status
        t.peers_connected = peers_connected
        return t

    def test_torrent_cleanup_allowed_skips_unlabelled_when_labels_required(self):
        """Unlabelled torrents must be skipped when a required-labels set is configured."""
        cleanarr.CONFIG["torrent_cleanup_required_labels"] = {"sonarr", "radarr"}
        torrent = self._make_torrent(torrent_id=300, name="Adult Content.mp4",
                                     download_dir="/media/downloads", labels=[])
        self.assertFalse(self.cleanup._torrent_cleanup_allowed(torrent, "test"))

    def test_torrent_cleanup_allowed_passes_matching_label(self):
        """Torrents carrying a recognised label should be cleared for cleanup."""
        cleanarr.CONFIG["torrent_cleanup_required_labels"] = {"sonarr", "radarr"}
        torrent = self._make_torrent(torrent_id=301, name="Fargo S02E03.mkv",
                                     download_dir="/media/downloads/sonarr",
                                     labels=["sonarr"])
        self.assertTrue(self.cleanup._torrent_cleanup_allowed(torrent, "test"))

    def test_torrent_cleanup_allowed_passes_when_no_labels_required(self):
        """Without a required-labels filter every torrent is allowed (existing behaviour)."""
        cleanarr.CONFIG["torrent_cleanup_required_labels"] = set()
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = set()
        torrent = self._make_torrent(torrent_id=302, name="Unlabelled.mp4",
                                     download_dir="/media/downloads", labels=[])
        self.assertTrue(self.cleanup._torrent_cleanup_allowed(torrent, "test"))

    def test_remove_stale_torrents_skips_unlabelled_when_labels_required(self):
        """Stale torrent cleanup must not remove torrents that lack the required label."""
        cleanarr.CONFIG["torrent_cleanup_required_labels"] = {"sonarr", "radarr"}
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = set()

        mock_torrent = self._make_torrent(
            torrent_id=303, name="Adult Stale.mp4",
            download_dir="/media/downloads", labels=[],
            added_hours_ago=48, percent_done=1.0, rate_download=0,
            status=0, peers_connected=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]
        self.cleanup.remove_stale_torrents()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_import_verified_stale_cleanup_removes_only_matched_imports(self):
        cleanarr.CONFIG.update({
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"sonarr"},
            "torrent_cleanup_allowed_categories": {"sonarr"},
        })
        imported = self._make_torrent(
            torrent_id=305,
            name="Example.Show.S01E01.1080p",
            download_dir="/media/downloads/sonarr",
            labels=["sonarr"],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
            peers_connected=0,
        )
        unmatched = self._make_torrent(
            torrent_id=306,
            name="Never.Imported.Show.S01E01",
            download_dir="/media/downloads/sonarr",
            labels=["sonarr"],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
            peers_connected=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [imported, unmatched]

        with patch.object(
            self.cleanup,
            "_stale_torrent_has_arr_import",
            side_effect=lambda torrent, _added_date: torrent.id == imported.id,
        ):
            self.cleanup.remove_stale_torrents()

        self.cleanup.transmission.remove_torrent.assert_called_once_with(305, delete_data=False)

    def test_import_verified_readarr_category_removes_only_torrent_record(self):
        """Readarr category fallback authorizes removal after a confirmed import."""
        cleanarr.CONFIG.update({
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"readarr"},
            "torrent_cleanup_allowed_categories": {"readarr"},
        })
        book = self._make_torrent(
            torrent_id=310,
            name="Example.Audiobook",
            download_dir="/media/downloads/readarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [book]
        history = {"records": [{"eventType": 3, "sourceTitle": "Example.Audiobook"}]}

        with patch.object(self.cleanup, "_readarr_request", return_value=history) as request:
            self.cleanup.remove_stale_torrents()

        request.assert_called_once()
        self.cleanup.transmission.remove_torrent.assert_called_once_with(
            310, delete_data=False
        )

    def test_import_verified_readarr_dry_run_with_recording_session(self):
        """Dry-run verifies Readarr import without sending destructive HTTP methods or removing torrent."""
        cleanarr.CONFIG.update({
            "dry_run": True,
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"readarr"},
            "torrent_cleanup_allowed_categories": {"readarr"},
            "readarr": {
                "baseurl": "http://readarr:8787/api/v1/",
                "apikey": "mock-readarr-key",
            },
        })
        self.cleanup.readarr_client.config = cleanarr.CONFIG["readarr"]

        book = self._make_torrent(
            torrent_id=310,
            name="Example.Audiobook",
            download_dir="/media/downloads/readarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [book]

        history_payload = {
            "totalRecords": 1,
            "records": [{"eventType": 3, "sourceTitle": "Example.Audiobook"}],
        }
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(history_payload).encode("utf-8")

        recording_session = RecordingSession(response=mock_response)
        self.cleanup.readarr_client._session = recording_session

        with patch.object(self.cleanup, "_readarr_request", wraps=self.cleanup._readarr_request) as mock_req:
            self.cleanup.remove_stale_torrents()

        # Transmission torrent must not be removed in dry-run
        self.cleanup.transmission.remove_torrent.assert_not_called()

        # Every _readarr_request is a GET
        self.assertTrue(mock_req.called)
        for call_item in mock_req.call_args_list:
            self.assertEqual(call_item.kwargs.get("method", "GET"), "GET")

        # Recording HTTP session recorded requests
        self.assertTrue(recording_session.recorded_requests)
        sent_methods = [method for method, _, _ in recording_session.recorded_requests]
        self.assertTrue(all(method == "GET" for method in sent_methods))

        # Assert no DELETE, PUT, POST, or PATCH is sent
        for disallowed in ("DELETE", "PUT", "POST", "PATCH"):
            self.assertNotIn(disallowed, sent_methods)

        # requests.Session.request was never reached
        self.assertEqual(recording_session.request_calls, [])

    def test_import_verified_readarr_unverified_import_keeps_torrent(self):
        """Unverified Readarr import leaves the torrent in place without deletion."""
        cleanarr.CONFIG.update({
            "dry_run": False,
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"readarr"},
            "torrent_cleanup_allowed_categories": {"readarr"},
            "readarr": {
                "baseurl": "http://readarr:8787/api/v1/",
                "apikey": "mock-readarr-key",
            },
        })
        book = self._make_torrent(
            torrent_id=310,
            name="Unverified.Audiobook",
            download_dir="/media/downloads/readarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [book]
        history = {
            "totalRecords": 1,
            "records": [{"eventType": 3, "sourceTitle": "Different.Audiobook"}],
        }

        with patch.object(self.cleanup, "_readarr_request", return_value=history) as request:
            self.cleanup.remove_stale_torrents()

        request.assert_called_once()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_import_verified_readarr_api_failure_logs_error_and_does_not_remove(self):
        """Readarr API failure logs an error and leaves torrent untouched (fails closed)."""
        cleanarr.CONFIG.update({
            "dry_run": False,
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"readarr"},
            "torrent_cleanup_allowed_categories": {"readarr"},
            "readarr": {
                "baseurl": "http://readarr:8787/api/v1/",
                "apikey": "mock-readarr-key",
            },
        })
        self.cleanup.readarr_client.config = cleanarr.CONFIG["readarr"]

        book = self._make_torrent(
            torrent_id=310,
            name="Example.Audiobook",
            download_dir="/media/downloads/readarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [book]

        mock_session = MagicMock()
        mock_session.get.side_effect = requests.exceptions.RequestException("connection refused")
        self.cleanup.readarr_client._session = mock_session

        with patch("cleanarr.adapters.servarr.time.sleep"), \
             patch.object(cleanarr.logger, "error") as mock_error, \
             patch.object(cleanarr.logger, "warning") as mock_warning:
            self.cleanup.remove_stale_torrents()

        self.cleanup.transmission.remove_torrent.assert_not_called()
        mock_error.assert_called()
        self.assertTrue(
            any("Readarr API error" in str(arg) for call_args in mock_error.call_args_list for arg in call_args[0])
        )
        mock_warning.assert_called()
        self.assertTrue(
            any("Readarr import history unavailable" in str(arg) for call_args in mock_warning.call_args_list for arg in call_args[0])
        )

    def test_import_verified_readarr_history_unavailable_fails_closed(self):
        """Unavailable Readarr history (None) fails closed without removing torrents."""
        cleanarr.CONFIG.update({
            "dry_run": False,
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"readarr"},
            "torrent_cleanup_allowed_categories": {"readarr"},
        })
        book = self._make_torrent(
            torrent_id=310,
            name="Example.Audiobook",
            download_dir="/media/downloads/readarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [book]

        with patch.object(self.cleanup, "_readarr_request", return_value=None):
            self.cleanup.remove_stale_torrents()

        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_category_as_label_fallback_limited_to_readarr_only(self):
        """Directory category fallback applies only to Readarr; Sonarr and Radarr require labels."""
        cleanarr.CONFIG.update({
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"sonarr", "radarr", "readarr"},
            "torrent_cleanup_allowed_categories": {"sonarr", "radarr", "readarr"},
        })
        added_date = datetime.now(timezone.utc) - timedelta(hours=48)
        sonarr_torrent = self._make_torrent(
            torrent_id=401,
            name="Show.S01E01",
            download_dir="/media/downloads/sonarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        radarr_torrent = self._make_torrent(
            torrent_id=402,
            name="Movie.2025",
            download_dir="/media/downloads/radarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )
        readarr_torrent = self._make_torrent(
            torrent_id=403,
            name="Audiobook.Title",
            download_dir="/media/downloads/readarr",
            labels=[],
            added_hours_ago=48,
            percent_done=1.0,
            status=0,
        )

        with patch.object(self.cleanup, "_arr_import_history_contains", return_value=True) as mock_contains:
            # Sonarr and Radarr without labels must return False and never query import history
            self.assertFalse(self.cleanup._stale_torrent_has_arr_import(sonarr_torrent, added_date))
            self.assertFalse(self.cleanup._stale_torrent_has_arr_import(radarr_torrent, added_date))
            # Readarr with category fallback queries import history and returns True
            self.assertTrue(self.cleanup._stale_torrent_has_arr_import(readarr_torrent, added_date))
            self.assertEqual(mock_contains.call_count, 1)
            self.assertEqual(mock_contains.call_args[0][0], "readarr")

        # Check remove_stale_torrents end-to-end: unlabelled Sonarr/Radarr torrents are not removed
        self.cleanup.transmission.get_torrents.return_value = [sonarr_torrent, radarr_torrent]
        with patch.object(self.cleanup, "_sonarr_request") as mock_sonarr, \
             patch.object(self.cleanup, "_radarr_request") as mock_radarr:
            self.cleanup.remove_stale_torrents()

        mock_sonarr.assert_not_called()
        mock_radarr.assert_not_called()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_import_verified_cleanup_uses_real_transmission_status(self):
        cleanarr.CONFIG.update({
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"sonarr"},
            "torrent_cleanup_allowed_categories": {"sonarr"},
        })
        fields = {
            "id": 308, "name": "Example.Show.S01E01", "status": 0,
            "addedDate": int((datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()),
            "percentDone": 1.0, "rateDownload": 0,
            "downloadDir": "/media/downloads/sonarr", "labels": ["sonarr"],
        }
        stopped = RpcTorrent(fields=fields)
        active = RpcTorrent(fields=dict(fields, id=309, status=6))
        self.assertEqual(stopped.status, "stopped")
        self.cleanup.transmission.get_torrents.return_value = [stopped, active]
        with patch.object(self.cleanup, "_stale_torrent_has_arr_import", return_value=True):
            self.cleanup.remove_stale_torrents()
        self.cleanup.transmission.remove_torrent.assert_called_once_with(308, delete_data=False)

    def _rpc_torrent(self, torrent_id, status, *, hours_ago, percent_done, peers=0):
        return RpcTorrent(fields={
            "id": torrent_id, "name": f"Example.Show.S01E{torrent_id:02d}", "status": status,
            "addedDate": int((datetime.now(timezone.utc) - timedelta(hours=hours_ago)).timestamp()),
            "percentDone": percent_done, "rateDownload": 0, "peersConnected": peers,
            "downloadDir": "/media/downloads/sonarr", "labels": ["sonarr"],
        })

    def test_stale_cleanup_keeps_queued_and_active_rpc_torrents(self):
        """cleanarr#135: Status enum torrents with no peers must not be deleted."""
        cleanarr.CONFIG.update({"stale_torrent_require_import": False, "stale_torrent_hours": 8})
        torrents = [
            self._rpc_torrent(1, 6, hours_ago=1, percent_done=1.0),   # seeding
            self._rpc_torrent(2, 5, hours_ago=1, percent_done=1.0),   # seed pending
            self._rpc_torrent(3, 4, hours_ago=0, percent_done=0.0),   # downloading, no peers yet
            self._rpc_torrent(4, 3, hours_ago=0, percent_done=0.0),   # download pending
            self._rpc_torrent(5, 2, hours_ago=0, percent_done=0.3),   # checking
            self._rpc_torrent(6, 1, hours_ago=0, percent_done=0.3),   # check pending
        ]
        self.assertEqual(torrents[0].status, "seeding")
        self.cleanup.transmission.get_torrents.return_value = torrents
        self.cleanup.remove_stale_torrents()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_stale_cleanup_still_removes_stopped_and_stale_rpc_torrents(self):
        """Stopped no-peer torrents and old incomplete ones are still cleaned up."""
        cleanarr.CONFIG.update({"stale_torrent_require_import": False, "stale_torrent_hours": 8})
        stopped = self._rpc_torrent(10, 0, hours_ago=1, percent_done=1.0)
        stale_incomplete = self._rpc_torrent(11, 4, hours_ago=24, percent_done=0.5, peers=3)
        self.cleanup.transmission.get_torrents.return_value = [stopped, stale_incomplete]
        self.cleanup.remove_stale_torrents()
        self.assertEqual(
            self.cleanup.transmission.remove_torrent.call_args_list,
            [unittest.mock.call(10, delete_data=True), unittest.mock.call(11, delete_data=True)],
        )

    def test_stale_cleanup_keeps_torrent_with_unknown_status(self):
        cleanarr.CONFIG.update({"stale_torrent_require_import": False, "stale_torrent_hours": 8})
        odd = self._make_torrent(torrent_id=12, name="Odd", download_dir="/media/downloads/sonarr",
                                 status="paused-by-plugin", added_hours_ago=48, percent_done=0.1)
        self.cleanup.transmission.get_torrents.return_value = [odd]
        self.cleanup.remove_stale_torrents()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_torrent_status_name_normalizes_enum_int_and_string(self):
        from cleanarr.adapters.transmission import torrent_status_name
        cases = [
            (RpcStatus.SEEDING, "seeding"), (RpcStatus.DOWNLOAD_PENDING, "download pending"),
            (0, "stopped"), (6, "seeding"), ("Checking", "checking"),
            ("seed_pending", "seed pending"), (7, None), (True, None), (None, None),
            ("bogus", None),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(torrent_status_name(SimpleNamespace(status=raw)), expected)

    def test_import_verified_stale_cleanup_keeps_incomplete_torrent(self):
        cleanarr.CONFIG.update({
            "stale_torrent_require_import": True,
            "stale_torrent_hours": 24,
            "torrent_cleanup_required_labels": {"sonarr"},
            "torrent_cleanup_allowed_categories": {"sonarr"},
        })
        incomplete = self._make_torrent(
            torrent_id=307,
            name="Still.Downloading.Show.S01E01",
            download_dir="/media/downloads/sonarr",
            labels=["sonarr"],
            added_hours_ago=48,
            percent_done=0.8,
            status=0,
            peers_connected=0,
        )
        self.cleanup.transmission.get_torrents.return_value = [incomplete]

        with patch.object(self.cleanup, "_stale_torrent_has_arr_import") as imported:
            self.cleanup.remove_stale_torrents()

        imported.assert_not_called()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_arr_import_history_matches_only_import_events(self):
        history = {
            "totalRecords": 2,
            "records": [
                {"eventType": 3, "sourceTitle": "  Example.Show.S01E01.1080p  "},
                {"eventType": 1, "sourceTitle": "Grabbed.But.Not.Imported"},
                {"eventType": 7, "sourceTitle": "Ignored.Not.Imported"},
            ],
        }
        added_date = datetime.now(timezone.utc) - timedelta(hours=48)
        with patch.object(self.cleanup, "_sonarr_request", return_value=history) as request:
            imported = self.cleanup._arr_import_history_contains(
                "sonarr", "Example.Show.S01E01.1080p", added_date
            )

        self.assertTrue(imported)
        request.assert_called_once()
        self.assertIn("eventType=3", request.call_args.args[0])

    def test_arr_import_history_matches_hash_when_import_title_differs(self):
        added_date = datetime.now(timezone.utc) - timedelta(days=2)
        event = {"eventType": "downloadFolderImported", "sourceTitle": "Episode.File", "downloadId": "A" * 40}
        with patch.object(self.cleanup, "_sonarr_request", return_value={"records": [event], "totalRecords": 1}):
            self.assertTrue(self.cleanup._arr_import_history_contains("sonarr", "Season.Pack", added_date, "a" * 40))
            self.assertFalse(self.cleanup._arr_import_history_contains("sonarr", "Other.Pack", added_date, "b" * 40))

    def test_matching_hash_in_ignored_event_does_not_qualify(self):
        added_date = datetime.now(timezone.utc) - timedelta(days=2)
        event = {"eventType": "downloadIgnored", "sourceTitle": "Episode.File", "downloadId": "A" * 40}
        with patch.object(self.cleanup, "_radarr_request", return_value={"records": [event], "totalRecords": 1}):
            self.assertFalse(self.cleanup._arr_import_history_contains("radarr", "Movie.Release", added_date, "a" * 40))

    def test_lidarr_import_history_requests_one_exact_hash_and_accepts_recent_import(self):
        added = datetime(2026, 12, 1, tzinfo=timezone.utc)
        event = {"eventType": "trackFileImported", "downloadId": "a" * 40,
                 "date": "2026-12-02T00:00:00Z", "sourceTitle": "Different track title"}
        with patch.object(self.cleanup, "_lidarr_request",
                          side_effect=[{"records": []}, {"records": [event]}]) as request:
            self.assertTrue(self.cleanup._arr_import_history_contains("lidarr", "Pack", added, "a" * 40))
        self.assertEqual(request.call_count, 2)
        for call, hash_value in zip(request.call_args_list, ("A" * 40, "a" * 40)):
            self.assertIn("page=1&pageSize=1&downloadId=" + hash_value, call.args[0])
            self.assertIn("eventType=3", call.args[0])

    def test_lidarr_import_history_keeps_torrent_without_verified_current_hash(self):
        added = datetime(2026, 12, 1, tzinfo=timezone.utc)
        imported = {"eventType": 3, "downloadId": "A" * 40, "sourceTitle": "Pack",
                    "date": "2026-12-02T00:00:00Z"}
        for response in (
            None, {"records": []}, {"records": [{}]},
            {"records": [dict(imported, downloadId="b" * 40)]},
            {"records": [dict(imported, eventType="ignored")]},
            {"records": [dict(imported, date="2026-11-30T00:00:00Z")]},
            {"records": [dict(imported, date="2026-12-02T00:00:00")]},
            {"records": [imported, imported]},
        ):
            with self.subTest(response=response):
                with patch.object(self.cleanup, "_lidarr_request", return_value=response):
                    self.assertIsNot(self.cleanup._arr_import_history_contains(
                        "lidarr", "Pack", added, "a" * 40), True)

    def test_lidarr_import_history_never_falls_back_to_title_or_unfiltered_request(self):
        with patch.object(self.cleanup, "_lidarr_request") as request:
            self.assertIsNone(self.cleanup._arr_import_history_contains(
                "lidarr", "Pack", datetime.now(timezone.utc), "not-a-hash"))
        request.assert_not_called()

    def test_arr_import_history_failure_is_unknown_not_empty_success(self):
        added_date = datetime.now(timezone.utc) - timedelta(hours=48)
        with patch.object(self.cleanup, "_radarr_request", return_value=None):
            self.assertIsNone(
                self.cleanup._arr_import_history_contains("radarr", "Movie.Release", added_date)
            )

    def test_clean_failed_downloads_skips_unlabelled_when_labels_required(self):
        """Failed-download cleanup must skip torrents that lack the required label."""
        cleanarr.CONFIG["torrent_cleanup_required_labels"] = {"sonarr"}
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = set()

        mock_torrent = self._make_torrent(
            torrent_id=304, name="Adult Broken.mp4",
            download_dir="/media/downloads", labels=[],
            error=1, error_string="broken",
        )
        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]
        self.cleanup.clean_failed_downloads()
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_remove_torrent_by_file_path_skips_unlabelled_when_labels_required(self):
        """File-path torrent removal must skip torrents that lack the required label."""
        cleanarr.CONFIG["torrent_cleanup_required_labels"] = {"sonarr"}
        cleanarr.CONFIG["torrent_cleanup_allowed_categories"] = set()

        mock_torrent = self._make_torrent(
            torrent_id=305, name="Adult.mp4",
            download_dir="/media/downloads", labels=[],
            rate_download=0, status=6,
        )
        mock_torrent.get_files.return_value = [SimpleNamespace(name="Adult.mp4")]
        self.cleanup.transmission.get_torrents.return_value = [mock_torrent]

        result = self.cleanup.remove_torrent_by_file_path("/media/downloads/Adult.mp4")
        self.assertFalse(result)
        self.cleanup.transmission.remove_torrent.assert_not_called()

    def test_process_watched_episodes_does_not_delete_unwatched_episodes_just_because_later_episodes_exist(self):
        watched_episode = {
            "show_title": "The Beast in Me",
            "season": 1,
            "episode": 2,
            "title": "Just Don't Want to Be Lonely",
            "file": "/media/tv/The Beast in Me/Season 1/S01E02.mkv",
            "watched_by": {"owner-user": True},
            "watch_evidence": {"owner-user": "history"},
            "rating_key": "rk2",
        }
        sonarr_series = [{"id": 118, "title": "The Beast in Me", "tags": [1]}]
        sonarr_episodes = [
            {"id": 100 + ep, "seasonNumber": 1, "episodeNumber": ep, "episodeFileId": ep, "tags": []}
            for ep in range(1, 9)
        ]
        episode_match = {
            "series": sonarr_series[0],
            "episode": sonarr_episodes[1],
            "file_id": 2,
        }

        with patch.object(self.cleanup, "get_watched_episodes", return_value=[watched_episode]), \
             patch.object(self.cleanup, "get_sonarr_tags", return_value=[{"id": 1, "label": "1-owner-user"}]), \
             patch.object(self.cleanup, "get_sonarr_series", return_value=sonarr_series), \
             patch.object(self.cleanup, "_sonarr_request", return_value=sonarr_episodes), \
             patch.object(self.cleanup, "match_episode_to_sonarr", return_value=episode_match), \
             patch.object(self.cleanup, "delete_sonarr_episode_file", return_value=True) as mock_delete, \
             patch.object(self.cleanup, "unmonitor_sonarr_episode") as mock_unmonitor, \
             patch.object(self.cleanup, "remove_torrent_by_file_path"), \
             patch.object(self.cleanup, "remove_from_plex_watchlist"):
            self.cleanup.process_watched_episodes()

        mock_delete.assert_called_once_with(2)
        mock_unmonitor.assert_called_once_with(102)

    def test_process_watched_episodes_ignores_iswatched_fallback_for_watched_ahead(self):
        watched_episode = {
            "show_title": "The Beast in Me",
            "season": 1,
            "episode": 2,
            "title": "Just Don't Want to Be Lonely",
            "file": "/media/tv/The Beast in Me/Season 1/S01E02.mkv",
            "watched_by": {"owner-user": True},
            "watch_evidence": {"owner-user": "isWatched_fallback"},
            "rating_key": "rk2",
        }
        sonarr_series = [{"id": 118, "title": "The Beast in Me", "tags": [1]}]
        sonarr_episodes = [
            {"id": 200 + ep, "seasonNumber": 1, "episodeNumber": ep, "episodeFileId": ep, "tags": []}
            for ep in range(1, 9)
        ]
        episode_match = {
            "series": sonarr_series[0],
            "episode": sonarr_episodes[1],
            "file_id": 2,
        }

        with patch.object(self.cleanup, "get_watched_episodes", return_value=[watched_episode]), \
             patch.object(self.cleanup, "get_sonarr_tags", return_value=[{"id": 1, "label": "1-owner-user"}]), \
             patch.object(self.cleanup, "get_sonarr_series", return_value=sonarr_series), \
             patch.object(self.cleanup, "_sonarr_request", return_value=sonarr_episodes), \
             patch.object(self.cleanup, "match_episode_to_sonarr", return_value=episode_match), \
             patch.object(self.cleanup, "delete_sonarr_episode_file", return_value=True) as mock_delete, \
             patch.object(self.cleanup, "unmonitor_sonarr_episode"), \
             patch.object(self.cleanup, "remove_torrent_by_file_path"), \
             patch.object(self.cleanup, "remove_from_plex_watchlist"):
            self.cleanup.process_watched_episodes()

        mock_delete.assert_called_once_with(2)

    def test_process_watched_episodes_respects_owner_tags_after_actual_watch(self):
        watched_episode = {
            "show_title": "The Beast in Me",
            "season": 1,
            "episode": 2,
            "title": "Just Don't Want to Be Lonely",
            "file": "/media/tv/The Beast in Me/Season 1/S01E02.mkv",
            "watched_by": {"owner-user": True},
            "watch_evidence": {"owner-user": "history"},
            "rating_key": "rk2",
        }
        sonarr_match = {
            "series": {"id": 118, "title": "The Beast in Me", "tags": [1]},
            "episode": {"id": 202, "episodeFileId": 2, "tags": []},
            "file_id": 2,
        }

        with patch.object(self.cleanup, "get_watched_episodes", return_value=[watched_episode]), \
             patch.object(self.cleanup, "get_sonarr_tags", return_value=[{"id": 1, "label": "1-owner-user"}]), \
             patch.object(self.cleanup, "get_sonarr_series", return_value=[]), \
             patch.object(self.cleanup, "match_episode_to_sonarr", return_value=sonarr_match), \
             patch.object(self.cleanup, "delete_sonarr_episode_file", return_value=True) as mock_delete, \
             patch.object(self.cleanup, "unmonitor_sonarr_episode"), \
             patch.object(self.cleanup, "remove_torrent_by_file_path"), \
             patch.object(self.cleanup, "remove_from_plex_watchlist"):
            self.cleanup.process_watched_episodes()

        mock_delete.assert_called_once_with(2)

    def test_process_watched_episodes_skips_protected_series(self):
        watched_episode = {
            "show_title": "Bluey",
            "season": 1,
            "episode": 2,
            "title": "Hospital",
            "file": "/media/tv/Bluey/Season 1/S01E02.mkv",
            "watched_by": {"owner-user": True},
            "watch_evidence": {"owner-user": "history"},
            "rating_key": "rk-bluey",
        }
        sonarr_match = {
            "series": {"id": 1, "title": "Bluey", "tags": [2]},
            "episode": {"id": 12, "episodeFileId": 22, "tags": []},
            "file_id": 22,
        }

        with patch.object(self.cleanup, "get_watched_episodes", return_value=[watched_episode]), \
             patch.object(self.cleanup, "get_sonarr_tags", return_value=[{"id": 2, "label": "kids"}]), \
             patch.object(self.cleanup, "get_sonarr_series", return_value=[]), \
             patch.object(self.cleanup, "match_episode_to_sonarr", return_value=sonarr_match), \
             patch.object(self.cleanup, "delete_sonarr_episode_file") as mock_delete:
            self.cleanup.process_watched_episodes()

        mock_delete.assert_not_called()

    def test_run_success_outcome_when_no_errors(self):
        """Full success when all cleanup stages complete without errors."""
        with patch.object(self.cleanup, "process_watched_episodes"), \
             patch.object(self.cleanup, "process_watched_movies"), \
             patch.object(self.cleanup, "clean_repeated_io_error_torrents"), \
             patch.object(self.cleanup, "clean_failed_downloads"), \
             patch.object(self.cleanup, "remove_stale_torrents"), \
             patch.object(self.cleanup, "_flush_run_summary") as mock_flush:
            result = self.cleanup.run()

        mock_flush.assert_called_once()
        self.assertEqual(result.outcome, cleanarr.OUTCOME_SUCCESS)
        self.assertFalse(result.failed)
        self.assertEqual(result.exit_code(), 0)
        self.assertEqual(result.errors, [])

    def test_run_partial_failure_when_delete_errors_recorded(self):
        """Partial deletes that fail must mark the run failed (not success)."""
        def fail_one_episode():
            self.cleanup._record_summary(
                "errors",
                "Memory of a Killer S1E9 delete failed [standard watched]",
            )
            self.cleanup._record_summary(
                "tv_deletions",
                "Other Show S1E1 [standard watched]",
            )

        with patch.object(self.cleanup, "process_watched_episodes", side_effect=fail_one_episode), \
             patch.object(self.cleanup, "process_watched_movies"), \
             patch.object(self.cleanup, "clean_repeated_io_error_torrents"), \
             patch.object(self.cleanup, "clean_failed_downloads"), \
             patch.object(self.cleanup, "remove_stale_torrents"), \
             patch.object(self.cleanup, "_flush_run_summary") as mock_flush:
            result = self.cleanup.run()

        mock_flush.assert_called_once()
        self.assertEqual(result.outcome, cleanarr.OUTCOME_PARTIAL_FAILURE)
        self.assertTrue(result.failed)
        self.assertEqual(result.exit_code(), 1)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.tv_deletions, ["Other Show S1E1 [standard watched]"])

    def test_run_aborted_outcome_on_unhandled_exception(self):
        """Unhandled exceptions abort the run and still flush a failure summary."""
        with patch.object(
            self.cleanup,
            "process_watched_episodes",
            side_effect=RuntimeError("plex exploded"),
        ), \
             patch.object(self.cleanup, "process_watched_movies") as mock_movies, \
             patch.object(self.cleanup, "_flush_run_summary") as mock_flush:
            result = self.cleanup.run()

        mock_movies.assert_not_called()
        mock_flush.assert_called_once()
        self.assertEqual(result.outcome, cleanarr.OUTCOME_ABORTED)
        self.assertTrue(result.failed)
        self.assertEqual(result.exit_code(), 1)
        self.assertEqual(result.message, "plex exploded")
        self.assertTrue(any("aborted: plex exploded" in err for err in result.errors))

    def test_flush_run_summary_ntfy_reflects_partial_failure(self):
        """ntfy title/priority must show partial failure, not a success summary."""
        self.cleanup._record_summary("tv_deletions", "Show S1E1 [standard watched]")
        self.cleanup._record_summary("errors", "Show S1E2 delete failed [standard watched]")

        with patch.object(self.cleanup, "_send_ntfy_summary") as mock_ntfy, \
             patch.dict(cleanarr.CONFIG, {"dry_run": False}, clear=False):
            cleanarr.CONFIG.setdefault("ntfy", {})["topic"] = "test-topic"
            self.cleanup._flush_run_summary()

        mock_ntfy.assert_called_once()
        title, lines = mock_ntfy.call_args.args[0], mock_ntfy.call_args.args[1]
        self.assertIn("FAILED (partial)", title)
        self.assertTrue(any("Outcome: partial_failure" in line for line in lines))
        self.assertTrue(any("Errors" in line and "delete failed" in line for line in lines))
        self.assertEqual(mock_ntfy.call_args.kwargs.get("priority"), "high")

    def test_flush_run_summary_sends_on_errors_without_deletions(self):
        """Failures with zero successful deletions must still notify."""
        self.cleanup._record_summary("errors", "orphan delete failed: leftover.part")

        with patch.object(self.cleanup, "_send_ntfy_summary") as mock_ntfy:
            self.cleanup._flush_run_summary()

        mock_ntfy.assert_called_once()
        title = mock_ntfy.call_args.args[0]
        self.assertIn("FAILED (partial)", title)

    def test_delete_episode_failure_marks_partial_outcome(self):
        """Episode delete failure records error and sets partial_failure taxonomy."""
        with patch.object(self.cleanup, "delete_sonarr_episode_file", return_value=False):
            ok = self.cleanup._delete_episode_and_cleanup(
                "Show S1E1",
                "standard watched",
                1,
                2,
            )

        self.assertFalse(ok)
        self.assertEqual(self.cleanup.run_outcome, cleanarr.OUTCOME_PARTIAL_FAILURE)
        self.assertEqual(
            self.cleanup.run_summary["errors"],
            ["Show S1E1 delete failed [standard watched]"],
        )

    def test_orphan_delete_failure_records_error(self):
        """Failed orphan file deletes must surface in run_summary errors."""
        mock_session = MagicMock()
        mock_session.incomplete_dir_enabled = True
        mock_session.incomplete_dir = tempfile.mkdtemp()
        orphan_path = os.path.join(mock_session.incomplete_dir, "orphan.bin")
        with open(orphan_path, "wb") as handle:
            handle.write(b"x")

        self.cleanup.transmission.get_torrents.return_value = []
        self.cleanup.transmission.get_session.return_value = mock_session

        with patch.object(cleanarr.os, "remove", side_effect=OSError("permission denied")), \
             patch.dict(cleanarr.CONFIG, {
                 "remove_failed_downloads": False,
                 "remove_orphan_incomplete_downloads": True,
                 "disable_torrent_cleanup": False,
                 "dry_run": False,
             }, clear=False):
            self.cleanup.clean_failed_downloads()

        try:
            self.assertEqual(self.cleanup.run_outcome, cleanarr.OUTCOME_PARTIAL_FAILURE)
            self.assertTrue(
                any("orphan delete failed: orphan.bin" in err for err in self.cleanup.run_summary["errors"])
            )
        finally:
            try:
                os.remove(orphan_path)
            except OSError:
                pass
            os.rmdir(mock_session.incomplete_dir)


if __name__ == '__main__':
    unittest.main()
