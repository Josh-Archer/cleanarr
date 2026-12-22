import unittest
from unittest.mock import MagicMock

from cleanarr import emby_client
from cleanarr.cleanup import MediaCleanup


class JellyfinAuthHeaderTests(unittest.TestCase):
    def test_uses_mediabrowser_authorization(self):
        headers = emby_client.auth_headers(" tok ")
        self.assertEqual(headers["Authorization"], 'MediaBrowser Token="tok"')

    def test_empty_key_sends_nothing(self):
        self.assertEqual(emby_client.auth_headers(""), {})


class SeriesPathMatchTests(unittest.TestCase):
    SERIES = [
        {"id": 7, "title": "Pluribus Documentary", "path": "/tv/Pluribus Documentary"},
        {"id": 108, "title": "PLUR1BUS", "path": "/tv/Pluribus (2025)"},
    ]

    def _cleanup(self):
        mc = MediaCleanup.__new__(MediaCleanup)
        mc.get_sonarr_series = MagicMock(return_value=self.SERIES)
        mc.get_sonarr_episode = MagicMock(return_value={"id": 1, "episodeFileId": 55})
        return mc

    def test_matches_by_folder_despite_title_mismatch(self):
        mc = self._cleanup()
        ep = {"show_title": "Pluribus", "season": 1, "episode": 5,
              "file": "/data/media/tv/Pluribus (2025)/Season 01/Pluribus - S01E05.mkv"}
        match = mc.match_episode_to_sonarr(ep)
        self.assertEqual(match["series"]["id"], 108)
        mc.get_sonarr_episode.assert_called_with(108, 1, 5)

    def test_no_path_falls_back_to_title(self):
        mc = self._cleanup()
        ep = {"show_title": "PLUR1BUS", "season": 1, "episode": 5, "file": None}
        self.assertEqual(mc.match_episode_to_sonarr(ep)["series"]["id"], 108)

    def test_unrelated_path_returns_none(self):
        self.assertIsNone(MediaCleanup._match_series_by_path(self.SERIES, "/tv/Other/S01E01.mkv"))


class EpisodeMatcherFailsClosedTests(unittest.TestCase):
    """cleanarr#131: no substring fallback that maps episodes to the wrong series."""

    SERIES = [
        {"id": 1, "title": "Young Sheldon", "path": "/tv/Young Sheldon"},
        {"id": 2, "title": "Pluribus Documentary", "path": "/tv/Pluribus Documentary"},
        {"id": 3, "title": "The Office (US)", "path": "/tv/The Office (US)"},
        {"id": 4, "title": "The Office (UK)", "path": "/tv/The Office (UK)"},
        {"id": 5, "title": "Marvel's Agents of S.H.I.E.L.D.", "path": "/tv/Agents of SHIELD"},
    ]

    def _cleanup(self):
        mc = MediaCleanup.__new__(MediaCleanup)
        mc.get_sonarr_series = MagicMock(return_value=self.SERIES)
        mc.get_sonarr_episode = MagicMock(return_value={"id": 1, "episodeFileId": 55})
        return mc

    def _match(self, title, file=None):
        mc = self._cleanup()
        result = mc.match_episode_to_sonarr(
            {"show_title": title, "season": 1, "episode": 1, "file": file}
        )
        return mc, result

    def test_short_title_does_not_match_longer_series(self):
        mc, result = self._match("You")
        self.assertIsNone(result)
        mc.get_sonarr_episode.assert_not_called()

    def test_prefix_title_does_not_match_longer_series(self):
        mc, result = self._match("Pluribus")
        self.assertIsNone(result)
        mc.get_sonarr_episode.assert_not_called()

    def test_title_that_normalizes_empty_matches_nothing(self):
        for title in ("\u9032\u6483\u306e\u5de8\u4eba", "!!!", "(2024)"):
            with self.subTest(title=title):
                mc, result = self._match(title)
                self.assertIsNone(result)
                mc.get_sonarr_episode.assert_not_called()

    def test_ambiguous_normalized_title_is_skipped(self):
        mc, result = self._match("The Office")
        self.assertIsNone(result)
        mc.get_sonarr_episode.assert_not_called()

    def test_missing_show_title_without_path_is_skipped(self):
        mc, result = self._match(None)
        self.assertIsNone(result)
        mc.get_sonarr_episode.assert_not_called()

    def test_missing_show_title_still_matches_by_path(self):
        mc, result = self._match(None, "/media/tv/Young Sheldon/Season 01/S01E01.mkv")
        self.assertEqual(result["series"]["id"], 1)

    def test_unique_normalized_title_still_matches(self):
        mc, result = self._match("Marvels Agents of SHIELD")
        self.assertEqual(result["series"]["id"], 5)
        mc.get_sonarr_episode.assert_called_with(5, 1, 1)

    def test_exact_title_still_matches(self):
        mc, result = self._match("the office (uk)")
        self.assertEqual(result["series"]["id"], 4)


if __name__ == "__main__":
    unittest.main()
