"""The cleanup job writes a rule dry-run report and never deletes because of it."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(repo_root)

os.environ["CLEANARR_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "cleanarr_test.log")

from cleanarr import cleanup as cleanarr  # noqa: E402

GB = 1024 ** 3
RULES_ENV = ("CLEANARR_RULES_JSON", "CLEANARR_RULES_FILE")
REPORT_JSON = "cleanarr-rule-dry-run-report.json"
REPORT_MD = "cleanarr-rule-dry-run-report.md"


def _documented_tiers_json():
    with open(os.path.join(repo_root, "docs", "rules.md"), encoding="utf-8") as handle:
        text = handle.read()
    body = text.split("<!-- disk-tiers-ruleset:start -->", 1)[1].split("<!-- disk-tiers-ruleset:end -->", 1)[0]
    return body.split("```json", 1)[1].split("```", 1)[0]


def _days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _diskspace(free_percent):
    return [{"path": "/media", "freeSpace": free_percent * 10 * GB, "totalSpace": 1000 * GB}]


class RuleReportTestCase(unittest.TestCase):
    def setUp(self):
        self.report_dir = tempfile.mkdtemp(prefix="cleanarr-rule-report-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.report_dir, ignore_errors=True))
        patchers = [
            patch.dict(cleanarr.CONFIG, {
                "plex": {"baseurl": "http://mock-plex:32400", "token": "mock-token"},
                "sonarr": {"baseurl": "http://mock-sonarr:8989", "apikey": "mock-api"},
                "radarr": {"baseurl": "http://mock-radarr:7878", "apikey": "mock-api"},
                "dry_run": False,
                "dry_run_report_dir": self.report_dir,
                "grace_days": 0,
                "multi_user_delete_policy": "require_all_users",
                "primary_user": "",
                "household_users": set(),
                "seerr": {"enabled": False},
                "ntfy": {},
            }),
            patch("cleanarr.cleanup.PlexServer"),
            patch("cleanarr.cleanup.TransmissionClient"),
            patch("cleanarr.cleanup.requests"),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in RULES_ENV:
            os.environ.pop(name, None)

    def _runtime(self, *, diskspace=None, rules=None):
        if rules is not None:
            os.environ["CLEANARR_RULES_JSON"] = rules
        runtime = cleanarr.MediaCleanup()
        runtime.radarr_client = MagicMock()
        runtime.radarr_client.request.return_value = diskspace
        runtime.radarr_client.last_failure_unreachable = diskspace is None
        runtime.sonarr_client = MagicMock()
        runtime.sonarr_client.request.return_value = []
        return runtime

    def _run_movies(self, runtime, *, watched_by, tags=(1,), added_days=40):
        """Run movie processing plus the summary flush. Returns the delete mock."""
        movie = {
            "title": "Dune",
            "year": 2021,
            "file": "/media/movies/Dune (2021)/Dune.mkv",
            "watched_by": watched_by,
            "rating_key": "rk1",
        }
        radarr_movie = {
            "id": 7,
            "title": "Dune",
            "tags": list(tags),
            "path": "/media/movies/Dune (2021)",
            "rootFolderPath": "/media/movies",
            "added": _days_ago(400),
            "movieFile": {"id": 70, "dateAdded": _days_ago(added_days)},
            "ratings": {"imdb": {"value": 8.0}, "rottenTomatoes": {"value": 83}},
        }
        radarr_tags = [
            {"id": 1, "label": "alice"},
            {"id": 2, "label": "bob"},
            {"id": 3, "label": "keep"},
        ]
        with patch.object(runtime, "get_watched_movies", return_value=[movie]), \
             patch.object(runtime, "get_radarr_tags", return_value=radarr_tags), \
             patch.object(runtime, "_radarr_managed_movie_roots", return_value=[]), \
             patch.object(runtime, "match_movie_to_radarr", return_value={"movie": radarr_movie, "file_id": 70}), \
             patch.object(runtime, "delete_radarr_movie_file", return_value=True) as delete, \
             patch.object(runtime, "unmonitor_radarr_movie"), \
             patch.object(runtime, "remove_torrent_by_file_path"), \
             patch.object(runtime, "remove_from_plex_watchlist"), \
             patch.object(runtime, "_send_ntfy_summary") as ntfy:
            runtime.process_watched_movies()
            runtime._flush_run_summary()
        self.ntfy_lines = ntfy.call_args[0][1] if ntfy.call_args else []
        return delete

    def _report(self):
        with open(os.path.join(self.report_dir, REPORT_JSON), encoding="utf-8") as handle:
            return json.load(handle)


class TestRulesUnset(RuleReportTestCase):
    def test_no_ruleset_means_no_report_and_no_extra_requests(self):
        runtime = self._runtime(diskspace=_diskspace(4))
        delete = self._run_movies(runtime, watched_by={"alice": True})

        delete.assert_called_once_with(70)
        self.assertFalse(runtime._rule_dry_run_enabled)
        self.assertEqual(runtime._rule_facts, {})
        runtime.radarr_client.request.assert_not_called()
        runtime.sonarr_client.request.assert_not_called()
        self.assertEqual(os.listdir(self.report_dir), [])
        self.assertFalse(any("Rule dry-run" in line for line in self.ntfy_lines))

    def test_blank_values_do_not_enable_the_report(self):
        os.environ["CLEANARR_RULES_JSON"] = "   "
        os.environ["CLEANARR_RULES_FILE"] = ""
        self.assertFalse(cleanarr.MediaCleanup()._rule_dry_run_enabled)


class TestRulesConfigured(RuleReportTestCase):
    def test_report_is_written_in_live_mode_from_the_documented_tiers(self):
        runtime = self._runtime(diskspace=_diskspace(8), rules=_documented_tiers_json())
        delete = self._run_movies(runtime, watched_by={"alice": True})

        delete.assert_called_once_with(70)  # the live path is unchanged
        runtime.radarr_client.request.assert_called_once_with("diskspace")
        report = self._report()
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["component"], "cleanup")
        self.assertEqual(report["ruleset"]["name"], "disk-pressure-tiers")
        self.assertEqual(report["summary"]["items"], 1)
        item = report["items"][0]
        self.assertEqual(item["decision"], "would_delete")
        self.assertEqual(item["decisive_rule_id"], "delete-low-disk")
        self.assertTrue(os.path.exists(os.path.join(self.report_dir, REPORT_MD)))
        line = next(line for line in self.ntfy_lines if line.startswith("Rule dry-run report:"))
        self.assertIn("would_delete=1", line)
        self.assertIn(REPORT_JSON, line)

    def test_fact_carries_what_the_rules_read(self):
        runtime = self._runtime(diskspace=_diskspace(50), rules=_documented_tiers_json())
        self._run_movies(runtime, watched_by={"alice": True}, tags=(1, 3), added_days=40)

        (fact,) = runtime._rule_facts.values()
        self.assertEqual(fact["media_type"], "movie")
        self.assertEqual(fact["title"], "Dune (2021)")
        self.assertEqual(fact["media_id"], 7)
        self.assertEqual(sorted(fact["tags"]), ["alice", "keep"])
        self.assertEqual(fact["user_tags"], ["alice"])
        self.assertEqual(fact["watched_by"], {"alice": True})
        self.assertEqual(fact["ratings"], {"imdb": 8.0, "rt": 83})
        self.assertEqual(fact["arr_item"]["rootFolderPath"], "/media/movies")
        self.assertNotIn("disk", fact)  # attached at evaluation time, once per run
        # The file's import date wins over the date the movie was added to Radarr.
        age = datetime.now(timezone.utc) - datetime.strptime(
            fact["added_at"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=timezone.utc)
        self.assertEqual(age.days, 40)

    def test_would_delete_never_deletes_when_the_live_policy_blocks(self):
        # bob has not watched: the household policy keeps the movie. A rule
        # that would delete it must not change that.
        rules = json.dumps([{
            "id": "delete-everything-old",
            "action": "delete",
            "conditions": [{"type": "age", "field": "added", "op": "older_than", "days": 1}],
        }])
        runtime = self._runtime(rules=rules)
        delete = self._run_movies(runtime, watched_by={"alice": True, "bob": False}, tags=(1, 2))

        delete.assert_not_called()
        self.assertEqual(self._report()["items"][0]["decision"], "would_delete")
        runtime.radarr_client.request.assert_not_called()  # no disk condition, no fetch

    def test_keep_tagged_movie_is_reported_and_still_protected(self):
        runtime = self._runtime(diskspace=_diskspace(4), rules=_documented_tiers_json())
        delete = self._run_movies(runtime, watched_by={"alice": True}, tags=(1, 3))

        delete.assert_not_called()
        item = self._report()["items"][0]
        self.assertEqual(item["decision"], "would_keep")
        self.assertEqual(item["decisive_rule_id"], "protect-tags")

    def test_no_match_while_the_disk_has_room_leaves_the_live_delete_alone(self):
        runtime = self._runtime(diskspace=_diskspace(50), rules=_documented_tiers_json())
        delete = self._run_movies(runtime, watched_by={"alice": True})

        delete.assert_called_once_with(70)
        self.assertEqual(self._report()["items"][0]["decision"], "no_match")

    def test_leaving_soon_band_is_reported(self):
        runtime = self._runtime(diskspace=_diskspace(11), rules=_documented_tiers_json())
        self._run_movies(runtime, watched_by={"alice": True})

        report = self._report()
        self.assertEqual(report["items"][0]["decision"], "would_leave_soon")
        self.assertEqual(report["summary"]["would_leave_soon"], 1)

    def test_unreadable_disk_source_is_an_error_and_outcome_is_unchanged(self):
        runtime = self._runtime(diskspace=None, rules=_documented_tiers_json())
        delete = self._run_movies(runtime, watched_by={"alice": True, "bob": False}, tags=(1, 2))

        delete.assert_not_called()
        report = self._report()
        self.assertEqual(report["items"][0]["decision"], "error")
        self.assertEqual(report["summary"]["would_delete"], 0)
        self.assertEqual(runtime.run_outcome, cleanarr.OUTCOME_SUCCESS)
        self.assertEqual(runtime.run_summary.get("errors", []), [])

    def test_rules_file_is_read(self):
        path = os.path.join(self.report_dir, "rules-in.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(_documented_tiers_json())
        os.environ["CLEANARR_RULES_FILE"] = path
        runtime = self._runtime(diskspace=_diskspace(4))
        self._run_movies(runtime, watched_by={"alice": True})

        self.assertEqual(self._report()["items"][0]["decisive_rule_id"], "delete-critical-disk")


class TestRuleReportFailures(RuleReportTestCase):
    def test_invalid_ruleset_is_logged_and_the_run_continues(self):
        runtime = self._runtime(diskspace=_diskspace(4), rules='{"rules": [{"id": "x"}]}')
        delete = self._run_movies(runtime, watched_by={"alice": True})

        delete.assert_called_once_with(70)
        self.assertEqual(os.listdir(self.report_dir), [])
        self.assertEqual(runtime.run_outcome, cleanarr.OUTCOME_SUCCESS)
        self.assertEqual(runtime.run_summary.get("errors", []), [])
        self.assertTrue(any(line.startswith("Rule dry-run report skipped:") for line in self.ntfy_lines))
        runtime.radarr_client.request.assert_not_called()

    def test_fact_collection_error_cannot_reach_the_caller(self):
        runtime = self._runtime(rules=_documented_tiers_json())
        with patch.object(runtime, "get_user_tags", side_effect=RuntimeError("boom")):
            self.assertIsNone(
                runtime._collect_rule_fact("movie", "Dune", {}, {"id": 7}, [], [1])
            )
        self.assertEqual(runtime._rule_facts, {})

    def test_evaluation_error_does_not_fail_the_flush(self):
        runtime = self._runtime(rules=_documented_tiers_json())
        with patch("cleanarr.cleanup.evaluate_rules_dry_run", side_effect=RuntimeError("boom")):
            delete = self._run_movies(runtime, watched_by={"alice": True})

        delete.assert_called_once_with(70)
        self.assertEqual(runtime.run_outcome, cleanarr.OUTCOME_SUCCESS)
        self.assertEqual(os.listdir(self.report_dir), [])


class TestEpisodeFacts(RuleReportTestCase):
    def test_watched_ahead_and_exact_passes_share_one_fact(self):
        runtime = self._runtime(rules=_documented_tiers_json())
        series = {"id": 3, "title": "Show", "tags": [1], "path": "/media/tv/Show"}
        episode = {"id": 31, "airDateUtc": "2026-01-01T00:00:00Z", "episodeFile": {"dateAdded": "2026-01-02T00:00:00Z"}}
        tags = [{"id": 1, "label": "10 - alice"}]

        runtime._collect_rule_fact(
            "episode", "Show S1E1", None, series, tags, {1}, episode_item=episode, users_ahead={"alice"},
        )
        runtime._collect_rule_fact(
            "episode", "Show S1E1", {"watched_by": {"alice": True}}, series, tags, {1}, episode_item=episode,
        )

        (fact,) = runtime._rule_facts.values()
        self.assertEqual(fact["media_id"], 31)
        self.assertEqual(fact["tags"], ["alice"])
        self.assertEqual(fact["users_ahead"], ["alice"])
        self.assertEqual(fact["watched_by"], {"alice": True})
        self.assertEqual(fact["aired_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(fact["added_at"], "2026-01-02T00:00:00Z")
        self.assertIs(fact["episode_item"], episode)
        self.assertNotIn("ratings", fact)

    def test_seerr_requests_reuse_the_run_cache_and_never_mark_failure(self):
        runtime = self._runtime(rules=_documented_tiers_json())
        self.assertEqual(runtime._rule_seerr_facts(), {})
        with patch.dict(cleanarr.CONFIG, {"seerr": {"enabled": True}}):
            runtime._seerr_cache = [{"id": 1}]
            self.assertEqual(runtime._rule_seerr_facts(), {"requests": [{"id": 1}]})
            runtime._seerr_cache = None
            runtime._seerr_error = "down"
            self.assertEqual(runtime._rule_seerr_facts(), {"requests_unavailable": True})
            runtime._seerr_error = None
            runtime.seerr_client = MagicMock()
            runtime.seerr_client.get_all_requests.side_effect = RuntimeError("down")
            self.assertEqual(runtime._rule_seerr_facts(), {"requests_unavailable": True})
        self.assertEqual(runtime.run_outcome, cleanarr.OUTCOME_SUCCESS)


if __name__ == "__main__":
    unittest.main()
