"""Post-release live check: did the CronJob's next run succeed?

After a release is deployed, run::

    python -m cleanarr.scripts.cronjob_check --namespace media \\
        --cronjob cleanarr-job --expect-image-tag v0.2.78 --wait 22000

The check reads the CronJob and its Jobs through ``kubectl`` (read-only
``get`` calls). It looks at the first Job the CronJob created at or after
``--since`` (default: now), and, when ``--expect-image-tag`` is given, only at
Jobs whose container image carries that tag, so a run of the old image never
counts as confirmation of the new release.

Exit codes:
    0  the first qualifying Job completed successfully
    1  the first qualifying Job failed, or the CronJob is suspended
    2  no qualifying Job finished before ``--wait`` ran out
    3  kubectl could not be run or returned unusable output
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PENDING = 2
EXIT_ERROR = 3

STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_ACTIVE = "active"
STATE_NONE = "none"


class CheckError(Exception):
    """kubectl failed or returned data this check cannot interpret."""


def parse_timestamp(value: Any) -> datetime:
    """Parse a Kubernetes RFC 3339 / ISO-8601 timestamp into aware UTC."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def job_is_owned_by(job: Mapping[str, Any], cronjob: str) -> bool:
    owners = (job.get("metadata") or {}).get("ownerReferences") or []
    return any(
        isinstance(o, Mapping) and o.get("kind") == "CronJob" and o.get("name") == cronjob
        for o in owners
    )


def job_images(job: Mapping[str, Any]) -> list[str]:
    spec = ((job.get("spec") or {}).get("template") or {}).get("spec") or {}
    return [
        str(c.get("image") or "")
        for c in (spec.get("containers") or [])
        if isinstance(c, Mapping)
    ]


def image_has_tag(image: str, tag: str) -> bool:
    """True when ``image`` is ``repo:tag`` (digest suffix ignored)."""
    ref = image.split("@", 1)[0]
    name, sep, found = ref.rpartition(":")
    if not sep or "/" in found:
        return False
    return found == tag


def job_state(job: Mapping[str, Any]) -> str:
    status = job.get("status") or {}
    conditions = {
        c.get("type"): c.get("status")
        for c in (status.get("conditions") or [])
        if isinstance(c, Mapping)
    }
    if conditions.get("Complete") == "True" or int(status.get("succeeded") or 0) > 0:
        return STATE_SUCCEEDED
    if conditions.get("Failed") == "True":
        return STATE_FAILED
    # Failed pods alone do not fail a Job: it keeps retrying until the
    # controller sets the Failed condition (backoffLimit / deadline).
    return STATE_ACTIVE


def qualifying_jobs(
    jobs: Sequence[Mapping[str, Any]],
    cronjob: str,
    since: datetime,
    expect_image_tag: str | None = None,
) -> list[Mapping[str, Any]]:
    """Jobs owned by ``cronjob``, created at/after ``since``, oldest first."""
    picked = []
    for job in jobs:
        if not isinstance(job, Mapping) or not job_is_owned_by(job, cronjob):
            continue
        try:
            created = parse_timestamp((job.get("metadata") or {}).get("creationTimestamp"))
        except ValueError:
            continue
        if created < since:
            continue
        if expect_image_tag and not any(
            image_has_tag(img, expect_image_tag) for img in job_images(job)
        ):
            continue
        picked.append((created, job))
    picked.sort(key=lambda pair: pair[0])
    return [job for _, job in picked]


def evaluate(
    cronjob_obj: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    since: datetime,
    expect_image_tag: str | None = None,
) -> tuple[str, str]:
    """Return ``(state, message)`` for the first qualifying Job."""
    name = (cronjob_obj.get("metadata") or {}).get("name") or "cronjob"
    if (cronjob_obj.get("spec") or {}).get("suspend") is True:
        return STATE_FAILED, f"CronJob {name} is suspended; it will not run"
    found = qualifying_jobs(jobs, name, since, expect_image_tag)
    if not found:
        want = f" with image tag {expect_image_tag}" if expect_image_tag else ""
        return STATE_NONE, f"no Job{want} created since {since.isoformat()} yet"
    first = found[0]
    job_name = (first.get("metadata") or {}).get("name")
    state = job_state(first)
    return state, f"Job {job_name} {state}"


def run_kubectl_json(
    args: Sequence[str],
    runner: Callable[..., Any] = subprocess.run,
) -> Mapping[str, Any]:
    try:
        proc = runner(list(args), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckError(f"could not run kubectl: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CheckError(f"kubectl exited {proc.returncode}: {detail}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise CheckError(f"kubectl returned invalid JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise CheckError("kubectl returned unexpected JSON")
    return data


def kubectl_base(kubectl: str, namespace: str, context: str | None) -> list[str]:
    base = [kubectl]
    if context:
        base += ["--context", context]
    return base + ["-n", namespace]


def check_once(
    *,
    kubectl: str,
    namespace: str,
    cronjob: str,
    since: datetime,
    expect_image_tag: str | None,
    context: str | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str, str]:
    base = kubectl_base(kubectl, namespace, context)
    cron_obj = run_kubectl_json(base + ["get", "cronjob", cronjob, "-o", "json"], runner)
    jobs_obj = run_kubectl_json(base + ["get", "jobs", "-o", "json"], runner)
    items = jobs_obj.get("items")
    if not isinstance(items, list):
        raise CheckError("kubectl get jobs returned no items list")
    return evaluate(cron_obj, items, since, expect_image_tag)


def wait_for_result(
    check: Callable[[], tuple[str, str]],
    *,
    wait_seconds: float,
    poll_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
) -> tuple[int, str]:
    deadline = monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            state, message = check()
        except CheckError as exc:
            return EXIT_ERROR, str(exc)
        if state == STATE_SUCCEEDED:
            return EXIT_OK, message
        if state == STATE_FAILED:
            return EXIT_FAILED, message
        if monotonic() >= deadline:
            return EXIT_PENDING, f"timed out: {message}"
        log(f"waiting: {message}")
        sleep(max(0.1, min(poll_seconds, deadline - monotonic())))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--namespace", "-n", required=True)
    p.add_argument("--cronjob", required=True, help="CronJob name, e.g. cleanarr-job")
    p.add_argument("--since", help="ISO-8601 time; only Jobs created at/after it count (default: now)")
    p.add_argument("--expect-image-tag", help="only count Jobs whose image has this tag")
    p.add_argument("--wait", type=float, default=0.0, help="seconds to wait for a run (default 0)")
    p.add_argument("--poll", type=float, default=30.0, help="seconds between polls")
    p.add_argument("--kubectl", default="kubectl")
    p.add_argument("--context")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        since = parse_timestamp(args.since) if args.since else datetime.now(timezone.utc)
    except ValueError as exc:
        print(f"error: invalid --since: {exc}", file=sys.stderr)
        return EXIT_ERROR
    code, message = wait_for_result(
        lambda: check_once(
            kubectl=args.kubectl,
            namespace=args.namespace,
            cronjob=args.cronjob,
            since=since,
            expect_image_tag=args.expect_image_tag,
            context=args.context,
        ),
        wait_seconds=args.wait,
        poll_seconds=args.poll,
    )
    label = {EXIT_OK: "OK", EXIT_FAILED: "FAIL", EXIT_PENDING: "PENDING", EXIT_ERROR: "ERROR"}[code]
    print(f"{label}: {args.namespace}/{args.cronjob}: {message}")
    return code


if __name__ == "__main__":
    sys.exit(main())
