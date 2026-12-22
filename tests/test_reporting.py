import json
import re
import os
import tempfile
import unittest
from pathlib import Path

# Ensure we can import the local package
import sys
repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.append(repo_root)

from cleanarr import reporting


class TestDecisionReporting(unittest.TestCase):

    def test_emit_writes_jsonl_record(self):
        with tempfile.NamedTemporaryFile(delete=False) as fp:
            report_file = fp.name

        try:
            reporter = reporting.DecisionReporter(component="cleanup", report_file=report_file)
            record = reporter.emit(
                reason_code="delete",
                media_type="movie",
                media_title="Inception",
                reason="webhook_finished",
                details={"source": "unit-test"},
            )

            with open(report_file, "r", encoding="utf-8") as handle:
                line = handle.read().strip()

            payload = json.loads(line)
            self.assertEqual(payload["component"], "cleanup")
            self.assertEqual(payload["reason_code"], "delete")
            self.assertEqual(payload["media_type"], "movie")
            self.assertEqual(payload["media_title"], "Inception")
            self.assertEqual(payload["reason"], "webhook_finished")
            self.assertEqual(payload["details"], {"source": "unit-test"})
            self.assertEqual(record, payload)
        finally:
            os.remove(report_file)

    def test_redact_sensitive_values_and_keys(self):
        os.environ['CLEANARR_WEBHOOK_SECRET'] = 'super-secret'

        with tempfile.NamedTemporaryFile(delete=False) as fp:
            report_file = fp.name

        try:
            reporter = reporting.DecisionReporter(
                component="webhook",
                report_file=report_file,
            )
            reporter.emit(
                reason_code="error",
                media_type="episode",
                media_title="Sample Episode",
                reason="test_redaction",
                details={
                    "api_key": "token-value",
                    "authorization": "bearer",
                    "token": "another",
                    "nested": {
                        "secret": "hidden",
                        "value": "super-secret",
                        "items": [
                            "token-value",
                        ],
                    },
                },
            )

            with open(report_file, "r", encoding="utf-8") as handle:
                payload = json.loads(handle.read().strip())

            details = payload["details"]
            self.assertEqual(details["api_key"], "[REDACTED]")
            self.assertEqual(details["authorization"], "[REDACTED]")
            self.assertEqual(details["token"], "[REDACTED]")
            self.assertEqual(details["nested"]["secret"], "[REDACTED]")
            self.assertEqual(details["nested"]["items"][0], "[REDACTED]")
            self.assertEqual(details["nested"].get("value"), "[REDACTED]")
        finally:
            os.remove(report_file)


class TestDryRunReportShape(unittest.TestCase):
    """Acceptance tests for per-user dry-run report artifacts (#18)."""

    def _sample_decisions(self):
        return [
            {
                "recorded_at": "2026-07-27T00:00:00+00:00",
                "component": "cleanup",
                "reason_code": "dry-run",
                "media_type": "episode",
                "media_title": "Show S01E01",
                "reason": "standard watched",
                "details": {
                    "watched_by": {"alice": True, "bob": True},
                    "user_tags": ["alice", "bob"],
                },
            },
            {
                "recorded_at": "2026-07-27T00:00:01+00:00",
                "component": "cleanup",
                "reason_code": "protected",
                "media_type": "movie",
                "media_title": "Kids Movie (2020)",
                "reason": "protected_series_or_movie_tags",
                "details": {
                    "protected_labels": ["kids"],
                    "watched_by": {"alice": True},
                },
            },
            {
                "recorded_at": "2026-07-27T00:00:02+00:00",
                "component": "cleanup",
                "reason_code": "protected",
                "media_type": "episode",
                "media_title": "Archive Show S02E03",
                "reason": "protected_series_or_episode_tags",
                "details": {
                    "protected_labels": ["safe"],
                    "watched_by": {"bob": True},
                },
            },
            {
                "recorded_at": "2026-07-27T00:00:03+00:00",
                "component": "cleanup",
                "reason_code": "skip",
                "media_type": "movie",
                "media_title": "Waiting (2019)",
                "reason": "tagged_users_not_all_watched",
                "details": {
                    "user_tags": ["alice", "bob"],
                    "watched_by": {"alice": True, "bob": False},
                    "skip_category": "policy",
                },
            },
            {
                "recorded_at": "2026-07-27T00:00:04+00:00",
                "component": "cleanup",
                "reason_code": "dry-run",
                "media_type": "movie",
                "media_title": "Orphan Title (2018)",
                "reason": "standard watched",
                "details": {},
            },
        ]

    def test_classify_skip_categories(self):
        self.assertIsNone(
            reporting.classify_skip_category("dry-run", "standard watched", {})
        )
        self.assertEqual(
            reporting.classify_skip_category(
                "protected",
                "protected_series_or_movie_tags",
                {"protected_labels": ["kids"]},
            ),
            "kids",
        )
        self.assertEqual(
            reporting.classify_skip_category(
                "protected",
                "protected_series_or_episode_tags",
                {"protected_labels": ["safe"]},
            ),
            "safe",
        )
        self.assertEqual(
            reporting.classify_skip_category(
                "skip",
                "tagged_users_not_all_watched",
                {},
            ),
            "policy",
        )
        self.assertEqual(
            reporting.classify_skip_category("unmatched", "no_sonarr_match", {}),
            "unmatched",
        )

    def test_build_dry_run_report_shape(self):
        collector = reporting.DryRunReportCollector(component="cleanup", mode="dry-run")
        for decision in self._sample_decisions():
            collector.add_decision(decision)

        report = collector.build()

        # Top-level schema
        self.assertEqual(report["schema_version"], reporting.DRY_RUN_REPORT_SCHEMA_VERSION)
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["component"], "cleanup")
        self.assertIn("generated_at", report)
        self.assertIn("summary", report)
        self.assertIn("users", report)
        self.assertIn("items", report)

        summary = report["summary"]
        self.assertEqual(summary["would_delete"], 2)
        self.assertEqual(summary["skipped"], 3)
        self.assertEqual(summary["users"], 3)  # alice, bob, _unattributed
        self.assertEqual(summary["skip_breakdown"]["kids"], 1)
        self.assertEqual(summary["skip_breakdown"]["safe"], 1)
        self.assertEqual(summary["skip_breakdown"]["policy"], 1)

        # Item shape
        for item in report["items"]:
            self.assertIn(item["action"], {"would_delete", "skip"})
            self.assertIn("reason_code", item)
            self.assertIn("media_type", item)
            self.assertIn("media_title", item)
            self.assertIn("reason", item)
            self.assertIn("related_users", item)
            if item["action"] == "skip":
                self.assertIn(item["skip_category"], reporting.SKIP_CATEGORIES)

        # Per-user buckets
        self.assertIn("alice", report["users"])
        self.assertIn("bob", report["users"])
        self.assertIn("_unattributed", report["users"])

        alice = report["users"]["alice"]
        self.assertTrue(any(i["media_title"] == "Show S01E01" for i in alice["would_delete"]))
        self.assertTrue(
            any(
                i["media_title"] == "Kids Movie (2020)" and i["skip_category"] == "kids"
                for i in alice["skipped"]
            )
        )
        self.assertTrue(
            any(
                i["media_title"] == "Waiting (2019)" and i["skip_category"] == "policy"
                for i in alice["skipped"]
            )
        )

        bob = report["users"]["bob"]
        self.assertTrue(
            any(
                i["media_title"] == "Archive Show S02E03" and i["skip_category"] == "safe"
                for i in bob["skipped"]
            )
        )

        unattributed = report["users"]["_unattributed"]
        self.assertTrue(
            any(i["media_title"] == "Orphan Title (2018)" for i in unattributed["would_delete"])
        )

    def test_write_json_and_markdown_artifacts(self):
        collector = reporting.DryRunReportCollector(component="cleanup", mode="dry-run")
        for decision in self._sample_decisions():
            collector.add_decision(decision)

        with tempfile.TemporaryDirectory() as tmpdir:
            paths = collector.write_artifacts(report_dir=tmpdir)
            self.assertIn("json", paths)
            self.assertIn("markdown", paths)
            self.assertTrue(os.path.isfile(paths["json"]))
            self.assertTrue(os.path.isfile(paths["markdown"]))

            with open(paths["json"], "r", encoding="utf-8") as handle:
                report = json.load(handle)
            self.assertEqual(report["schema_version"], 1)
            self.assertEqual(report["summary"]["would_delete"], 2)

            with open(paths["markdown"], "r", encoding="utf-8") as handle:
                markdown = handle.read()
            self.assertIn("# Cleanarr dry-run report", markdown)
            self.assertIn("### alice", markdown)
            self.assertIn("skip=`kids`", markdown)
            self.assertIn("skip=`safe`", markdown)
            self.assertIn("skip=`policy`", markdown)
            self.assertIn("Would delete", markdown)

    def test_extract_related_users(self):
        users = reporting.extract_related_users(
            {
                "user": "Alice",
                "watched_by": {"Alice": True, "bob": False, "Carol": True},
                "user_tags": ["bob"],
            }
        )
        # Alice once, Carol from watched_by True, bob from user_tags
        lowered = [u.lower() for u in users]
        self.assertIn("alice", lowered)
        self.assertIn("carol", lowered)
        self.assertIn("bob", lowered)

    def test_dry_run_report_collector_clear_and_components(self):
        collector = reporting.DryRunReportCollector(component="webhook", mode="dry-run")
        decision = {
            "recorded_at": "2026-10-16T00:00:00+00:00",
            "component": "webhook",
            "reason_code": "dry-run",
            "media_type": "movie",
            "media_title": "Webhook Movie",
            "reason": "webhook_finished",
            "details": {"user": "alice"},
        }
        collector.add_decision(decision)
        report = collector.build()
        self.assertEqual(report["component"], "webhook")
        self.assertEqual(len(collector.items), 1)

        collector.clear()
        self.assertEqual(len(collector.items), 0)
        report_empty = collector.build()
        self.assertEqual(report_empty["summary"]["would_delete"], 0)

        sqs_collector = reporting.DryRunReportCollector(component="sqs", mode="dry-run")
        sqs_collector.add_decision(decision)
        sqs_report = sqs_collector.build()
        self.assertEqual(sqs_report["component"], "sqs")


if __name__ == '__main__':
    unittest.main()


class TestEmbeddedSecretRedaction(unittest.TestCase):
    """Secrets inside longer strings and URLs are redacted (#139)."""

    ENV = {
        "CLEANARR_PLEX_TOKEN": "plextoken-xyz123456",
        "CLEANARR_LIDARR_APIKEY": "lidarrkey0123456789",
        "CLEANARR_TRANSMISSION_PASSWORD": "transpass-abcdef",
        "CF_ACCESS_CLIENT_SECRET": "cf-access-secret-0001",
        "JELLYFIN_WEBHOOK_SECRET_PREVIOUS": "jf-prev-secret-0002",
        "TARGET_PLEX_USER_TOKENS_JSON": '{"alice": "alice-plex-token-77"}',
    }

    def setUp(self):
        self._saved = {name: os.environ.get(name) for name in self.ENV}
        os.environ.update(self.ENV)

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_env_secret_inside_longer_string_is_redacted(self):
        out = reporting.redact_sensitive_data(
            {
                "error": "auth failed for password transpass-abcdef on transmission:9091",
                "nested": ["lidarr said lidarrkey0123456789 is invalid"],
                "cf": "cf-access-secret-0001",
                "prev": "header jf-prev-secret-0002",
                "alice": "switching to alice-plex-token-77",
            }
        )
        dumped = json.dumps(out)
        for secret in self.ENV.values():
            self.assertNotIn(secret, dumped)
        self.assertNotIn("alice-plex-token-77", dumped)
        self.assertEqual(out["alice"], "switching to [REDACTED]")
        self.assertEqual(
            out["error"], "auth failed for password [REDACTED] on transmission:9091"
        )
        self.assertEqual(out["cf"], "[REDACTED]")

    def test_credential_query_params_are_masked(self):
        out = reporting.redact_sensitive_data(
            {
                "plex": "GET http://plex:32400/library?X-Plex-Token=plextoken-xyz123456 failed",
                "sonarr": "http://sonarr/api/v3/series?apikey=abcdefabcdef1234&id=5",
                "other": "https://x/cb?access_token=zz9&client_secret=q#frag",
                "safe": "http://radarr/api/v3/movie?id=7&monitored=true",
            }
        )
        self.assertEqual(
            out["plex"], "GET http://plex:32400/library?X-Plex-Token=[REDACTED] failed"
        )
        self.assertEqual(
            out["sonarr"], "http://sonarr/api/v3/series?apikey=[REDACTED]&id=5"
        )
        self.assertEqual(
            out["other"], "https://x/cb?access_token=[REDACTED]&client_secret=[REDACTED]#frag"
        )
        self.assertEqual(out["safe"], "http://radarr/api/v3/movie?id=7&monitored=true")

    def test_short_secret_values_only_redacted_on_exact_match(self):
        out = reporting.redact_sensitive_data(
            {"authorization": "bearer", "note": "bearer tokens are rotated", "v": "bearer"}
        )
        self.assertEqual(out["authorization"], "[REDACTED]")
        self.assertEqual(out["v"], "[REDACTED]")
        self.assertEqual(out["note"], "bearer tokens are rotated")

    def test_payload_key_secret_redacted_inside_other_strings(self):
        out = reporting.redact_sensitive_data(
            {"api_key": "payload-key-123456", "msg": "used payload-key-123456 here"}
        )
        self.assertEqual(out["msg"], "used [REDACTED] here")


class TestSensitiveEnvVarList(unittest.TestCase):
    """Every credential env var the code reads must be in SENSITIVE_ENV_VARS (#139)."""

    _NAME_RE = re.compile(r'["\']([A-Z][A-Z0-9_]*)["\']')
    _CREDENTIAL_RE = re.compile(r"(APIKEY|API_KEY|TOKEN|SECRET|PASSWORD)")
    _NOT_CREDENTIAL_RE = re.compile(r"_(URL|FILE|ID|USERNAME|USER)$")

    def _credential_env_names_in_source(self):
        root = Path(reporting.__file__).resolve().parent
        names = set()
        for path in list(root.rglob("*.py")) + list((root.parent / "apps").rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for call in re.finditer(
                r"(?:_get_env|os\.environ\.get|os\.getenv|environ\[)\s*\(?([^)\]]*)",
                text,
            ):
                for name in self._NAME_RE.findall(call.group(1)):
                    if self._CREDENTIAL_RE.search(name) and not self._NOT_CREDENTIAL_RE.search(name):
                        names.add(name)
        return names

    def test_source_credential_env_vars_are_redacted(self):
        found = self._credential_env_names_in_source()
        self.assertIn("CLEANARR_TRANSMISSION_PASSWORD", found)  # scanner sanity
        missing = sorted(found - set(reporting.SENSITIVE_ENV_VARS))
        self.assertEqual(missing, [], f"add to reporting.SENSITIVE_ENV_VARS: {missing}")
