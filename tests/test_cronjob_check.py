import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from cleanarr.scripts import cronjob_check as cc

SINCE = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def make_job(name, created, image="ghcr.io/o/cleanarr-cronjob:v0.2.78",
             owner="cleanarr-job", conditions=None, **status):
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": created,
            "ownerReferences": [{"kind": "CronJob", "name": owner}],
        },
        "spec": {"template": {"spec": {"containers": [{"image": image}]}}},
        "status": dict(status, **({"conditions": conditions} if conditions else {})),
    }


COMPLETE = [{"type": "Complete", "status": "True"}]
FAILED = [{"type": "Failed", "status": "True"}]
CRON = {"metadata": {"name": "cleanarr-job"}, "spec": {"suspend": False}}


class ParseTests(unittest.TestCase):
    def test_timestamp_z_and_naive(self):
        self.assertEqual(cc.parse_timestamp("2026-12-11T12:00:00Z"), SINCE)
        self.assertEqual(cc.parse_timestamp("2026-12-11T07:00:00-05:00"), SINCE)
        self.assertEqual(cc.parse_timestamp("2026-12-11T12:00:00"), SINCE)
        with self.assertRaises(ValueError):
            cc.parse_timestamp("")
        with self.assertRaises(ValueError):
            cc.parse_timestamp("nope")

    def test_image_has_tag(self):
        self.assertTrue(cc.image_has_tag("ghcr.io/o/x:v1", "v1"))
        self.assertTrue(cc.image_has_tag("ghcr.io/o/x:v1@sha256:abc", "v1"))
        self.assertFalse(cc.image_has_tag("ghcr.io/o/x:v10", "v1"))
        self.assertFalse(cc.image_has_tag("registry:5000/x", "5000/x"))
        self.assertFalse(cc.image_has_tag("ghcr.io/o/x", "v1"))


class EvaluateTests(unittest.TestCase):
    def test_success(self):
        jobs = [make_job("a", "2026-12-11T18:00:00Z", conditions=COMPLETE, succeeded=1)]
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE)[0], cc.STATE_SUCCEEDED)

    def test_failure_condition(self):
        jobs = [make_job("a", "2026-12-11T18:00:00Z", conditions=FAILED, failed=1)]
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE)[0], cc.STATE_FAILED)

    def test_failed_pod_without_condition_still_active(self):
        jobs = [make_job("a", "2026-12-11T18:00:00Z", failed=1)]
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE)[0], cc.STATE_ACTIVE)

    def test_old_jobs_and_other_owners_ignored(self):
        jobs = [
            make_job("old", "2026-12-11T06:00:00Z", conditions=COMPLETE, succeeded=1),
            make_job("other", "2026-12-11T18:00:00Z", owner="x", conditions=COMPLETE, succeeded=1),
        ]
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE)[0], cc.STATE_NONE)

    def test_first_run_after_since_decides(self):
        jobs = [
            make_job("later-ok", "2026-12-11T20:00:00Z", conditions=COMPLETE, succeeded=1),
            make_job("first-bad", "2026-12-11T14:00:00Z", conditions=FAILED),
        ]
        state, msg = cc.evaluate(CRON, jobs, SINCE)
        self.assertEqual(state, cc.STATE_FAILED)
        self.assertIn("first-bad", msg)

    def test_image_tag_filter_skips_old_release(self):
        jobs = [make_job("old-image", "2026-12-11T18:00:00Z",
                         image="ghcr.io/o/cleanarr-cronjob:v0.2.77",
                         conditions=COMPLETE, succeeded=1)]
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE, "v0.2.78")[0], cc.STATE_NONE)
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE, "v0.2.77")[0], cc.STATE_SUCCEEDED)

    def test_suspended(self):
        cron = {"metadata": {"name": "cleanarr-job"}, "spec": {"suspend": True}}
        self.assertEqual(cc.evaluate(cron, [], SINCE)[0], cc.STATE_FAILED)

    def test_bad_timestamp_job_skipped(self):
        jobs = [make_job("a", "garbage", conditions=COMPLETE, succeeded=1)]
        self.assertEqual(cc.evaluate(CRON, jobs, SINCE)[0], cc.STATE_NONE)


class WaitTests(unittest.TestCase):
    def run_wait(self, results, wait=100, poll=10):
        clock = {"t": 0.0}
        seq = iter(results)

        def check():
            r = next(seq)
            if isinstance(r, Exception):
                raise r
            return r

        def sleep(s):
            clock["t"] += s

        return cc.wait_for_result(check, wait_seconds=wait, poll_seconds=poll,
                                  sleep=sleep, monotonic=lambda: clock["t"], log=lambda m: None)

    def test_polls_until_success(self):
        code, _ = self.run_wait([(cc.STATE_NONE, "x"), (cc.STATE_ACTIVE, "y"), (cc.STATE_SUCCEEDED, "z")])
        self.assertEqual(code, cc.EXIT_OK)

    def test_timeout_is_pending(self):
        code, msg = self.run_wait([(cc.STATE_NONE, "x")] * 50, wait=25, poll=10)
        self.assertEqual(code, cc.EXIT_PENDING)
        self.assertIn("timed out", msg)

    def test_no_wait_checks_once(self):
        code, _ = self.run_wait([(cc.STATE_NONE, "x")], wait=0)
        self.assertEqual(code, cc.EXIT_PENDING)

    def test_failure_stops(self):
        self.assertEqual(self.run_wait([(cc.STATE_FAILED, "x")])[0], cc.EXIT_FAILED)

    def test_error(self):
        self.assertEqual(self.run_wait([cc.CheckError("boom")])[0], cc.EXIT_ERROR)


class KubectlTests(unittest.TestCase):
    def test_nonzero_exit(self):
        runner = mock.Mock(return_value=SimpleNamespace(returncode=1, stdout="", stderr="forbidden"))
        with self.assertRaisesRegex(cc.CheckError, "forbidden"):
            cc.run_kubectl_json(["kubectl"], runner)

    def test_missing_binary(self):
        runner = mock.Mock(side_effect=FileNotFoundError("kubectl"))
        with self.assertRaises(cc.CheckError):
            cc.run_kubectl_json(["kubectl"], runner)

    def test_invalid_json(self):
        runner = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout="<html>", stderr=""))
        with self.assertRaises(cc.CheckError):
            cc.run_kubectl_json(["kubectl"], runner)

    def test_context_in_command(self):
        self.assertEqual(cc.kubectl_base("kubectl", "media", "prod"),
                         ["kubectl", "--context", "prod", "-n", "media"])


FAKE_KUBECTL = """#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
d = os.environ["FAKE_KUBECTL_DIR"]
kind = a[a.index("get") + 1]
name = "cronjob.json" if kind == "cronjob" else "jobs.json"
sys.stdout.write(open(os.path.join(d, name)).read())
"""


class EndToEndTests(unittest.TestCase):
    """Run the real CLI as a subprocess against a fake kubectl on disk."""

    def run_cli(self, jobs, *extra, cron=CRON):
        with tempfile.TemporaryDirectory() as tmp:
            kube = os.path.join(tmp, "kubectl")
            with open(kube, "w") as fh:
                fh.write(FAKE_KUBECTL.replace("#!/usr/bin/env python3", f"#!{sys.executable}"))
            os.chmod(kube, os.stat(kube).st_mode | stat.S_IXUSR)
            with open(os.path.join(tmp, "cronjob.json"), "w") as fh:
                json.dump(cron, fh)
            with open(os.path.join(tmp, "jobs.json"), "w") as fh:
                json.dump({"items": jobs}, fh)
            env = dict(os.environ, FAKE_KUBECTL_DIR=tmp)
            return subprocess.run(
                [sys.executable, "-m", "cleanarr.scripts.cronjob_check", "-n", "media",
                 "--cronjob", "cleanarr-job", "--kubectl", kube,
                 "--since", "2026-12-11T12:00:00Z", *extra],
                capture_output=True, text=True, env=env,
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            )

    def test_ok(self):
        r = self.run_cli([make_job("a", "2026-12-11T18:00:00Z", conditions=COMPLETE, succeeded=1)],
                         "--expect-image-tag", "v0.2.78")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK: media/cleanarr-job", r.stdout)

    def test_fail(self):
        r = self.run_cli([make_job("a", "2026-12-11T18:00:00Z", conditions=FAILED)])
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL", r.stdout)

    def test_pending(self):
        r = self.run_cli([])
        self.assertEqual(r.returncode, 2)
        self.assertIn("PENDING", r.stdout)

    def test_kubectl_missing(self):
        r = subprocess.run(
            [sys.executable, "-m", "cleanarr.scripts.cronjob_check", "-n", "m", "--cronjob", "c",
             "--kubectl", "/nonexistent/kubectl"],
            capture_output=True, text=True,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(r.returncode, 3)

    def test_bad_since(self):
        self.assertEqual(cc.main(["-n", "m", "--cronjob", "c", "--since", "xx"]), cc.EXIT_ERROR)


if __name__ == "__main__":
    unittest.main()
