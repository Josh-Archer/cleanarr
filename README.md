<p align="center">
  <img src="assets/logo.png" alt="Cleanarr Logo" width="200">
</p>

# Cleanarr

`cleanarr` is a reusable Plex and Jellyfin cleanup runtime with two deployable harnesses:

- `job`: a scheduled cleanup worker for Plex, Sonarr, Radarr, and optional Transmission maintenance
- `webhook`: a Plex and Jellyfin webhook receiver that can sync watch state and optionally trigger deletion logic from events

This repository is public-safe by design. It contains the runtime, images, tests, and generic examples. Private cluster overlays, secrets, and rollout orchestration belong in a downstream repo.

## What It Does

Cleanarr is built for setups where Plex or Jellyfin is the source of truth for watched state, while Sonarr and Radarr remain the source of truth for media lifecycle.

At a high level it can:

- inspect Plex watch history for episodes and movies
- map Plex items back to Sonarr and Radarr records
- delete or unmonitor matching files when policy allows it
- apply a household multi-user delete policy so one user's watched state cannot remove content another household member still needs
- evaluate declarative cleanup rules (tags, watch policy, age, ratings, Seerr requests, and disk free space) and produce a per-rule dry-run report ([docs/rules.md](docs/rules.md))
- skip protected content with `safe` and `kids` tags
- perform watched-ahead logic for TV episodes using real user history (same multi-user policy)
- remove items from a Plex watchlist after cleanup
- perform optional Transmission maintenance for stale torrents, failed downloads, and repeated I/O errors
- receive Plex and Jellyfin webhook events and optionally act on them in near real time
- send run summaries and health notifications to `ntfy`

## Runtime Modes

There are two supported runtime shapes:

### `job`

The scheduled job runs the full cleanup pass:

- connect to Plex
- load watched episodes and movies
- match content in Sonarr and Radarr
- apply deletion policy
- optionally do Transmission maintenance
- emit a summary line and optional `ntfy` notification

This is the safest default deployment mode and the one most operators should start with.

### `webhook`

The webhook app exposes Plex and Jellyfin webhook endpoints and a health endpoint:

- `POST /plex/webhook`
- `POST /jellyfin/webhook`
- `GET /healthz`

It can:

- record incoming Plex and Jellyfin events
- process webhook events directly when you run the webhook app as the ingress endpoint
- enqueue actionable webhook events to SQS when staged queue mode is enabled
- process queued webhook events in the SQS consumer runtime, either by direct SQS event records from Lambda event source mappings or by explicit queue polling when polling is enabled
- let the in-cluster proxy publish directly to SQS when `CLEANARR_WEBHOOK_QUEUE_URL` is configured
- keep Lambda URL forwarding available as a compatibility fallback when `CLEANARR_WEBHOOK_FORWARD_URL` is set
- optionally trigger deletion handling for `media.scrobble`, `media.stop`, `PlaybackStopped`, and removal-style events
- optionally sync watch state to another Plex server
- expose dependency health for probes and monitoring

The webhook is intentionally opt-in for destructive behavior. Running the webhook does not imply deletions are enabled.

For issue #629 staged operation, set `CLEANARR_WEBHOOK_QUEUE_MODE=sqs` and enable:

- `CLEANARR_WEBHOOK_QUEUE_ENQUEUING=true` on the webhook runtime
- `CLEANARR_WEBHOOK_QUEUE_POLLING=true` on the SQS consumer runtime
- add an AWS Lambda SQS event source mapping to the consumer runtime if you want queue-driven invokes instead of periodic polling
- keep the SQS queue visibility timeout greater than or equal to the consumer Lambda timeout

Automatic fallback can revert queue mode to `direct` when budget guardrails trigger.

## Architecture

The repository is split into three layers:

- `cleanarr/`
  Shared library code, configuration loading, cleanup logic, and the webhook app implementation.
- `apps/job/`
  Thin entrypoint for the scheduled job image.
- `apps/webhook/`
  Thin entrypoint for the webhook image.

Downstream repos are expected to own:

- Kubernetes manifests and overlays
- secret injection
- ingress, Cloud Run, or service exposure
- image pinning and rollout strategy
- AWS IAM, queues, Lambda event wiring, and rollout orchestration for a given environment

The proxy harness code stays in this repository because it is part of the reusable webhook runtime contract. Environment-specific deployment decisions, including whether that proxy runs in-cluster and which queue or IAM role it targets, belong in the downstream repo.

### Flow

```text
Plex or Jellyfin watch state / webhook events
            |
            v
        cleanarr
            |
            +--> Sonarr episode matching and file removal
            +--> Radarr movie matching and file removal
            +--> Transmission maintenance
            +--> Plex watchlist cleanup
            +--> ntfy summaries / health notifications
```

Webhook ingress can be wired in either of these supported shapes:

- direct: Plex or Jellyfin -> `apps/webhook` runtime -> cleanup logic
- decoupled: Plex or Jellyfin -> in-cluster proxy -> SQS -> webhook consumer runtime

In the decoupled shape, the proxy can publish directly to SQS. Lambda URL forwarding is retained only as a compatibility fallback during rollout or recovery.

## Images

- `ghcr.io/<owner>/cleanarr-cronjob`
- `ghcr.io/<owner>/cleanarr-webhook-app`
- `ghcr.io/<owner>/cleanarr-lambda`

Release tags follow semver:

- `vMAJOR.MINOR.PATCH`
- `vMAJOR.MINOR`
- `sha-<commit>`

The Python package version in `pyproject.toml` is the release source of truth.

Every merge to `main` whose CI passes is released automatically by `.github/workflows/auto-release.yml`: it sets `pyproject.toml` to the next patch version (minor for a `type!:` / `BREAKING CHANGE` commit while the major version is 0), tags it and starts `release.yml`, which also creates the GitHub release. Merges that only touch docs, Markdown, `.github/` or `tests/` are not released (see `scripts/next-release-version.sh`). Tags pushed by hand still need the `ARCHITECTURE_REVIEW_TAG` and `SECURITY_REVIEW_TAG` repository variables; automatic releases skip that gate because the merged pull request was the review.

For AWS Lambda consumers, the release workflow also promotes the matching semver release into ECR during the same run:

- `<account>.dkr.ecr.<region>.amazonaws.com/cleanarr-webhook:vMAJOR.MINOR.PATCH`
- `<account>.dkr.ecr.<region>.amazonaws.com/cleanarr-job:vMAJOR.MINOR.PATCH`

Each release uploads a `release-metadata.json` artifact and writes GHCR/ECR digests into the workflow summary so downstream repos can pin and verify the promoted Lambda images without relying on `latest`.

## Quick Start

1. Copy `.env.example` to `.env`
2. Set the required Plex, Sonarr, and Radarr credentials
3. Start in safe mode with `CLEANARR_DRY_RUN=true`
4. Run the job locally:

```bash
python -m pip install -e .[dev]
python apps/job/main.py
```

5. Or run the webhook locally:

```bash
python -m pip install -e .[dev]
python apps/webhook/main.py
```

## Configuration Flags

The full configuration contract is documented in [docs/configuration.md](./docs/configuration.md). The sections below call out the flags operators usually care about first.

### Core Service Flags

| Variable | Required | Purpose |
| --- | --- | --- |
| `CLEANARR_PLEX_BASEURL` | Yes | Plex base URL used for watch state, item lookups, and watchlist cleanup |
| `CLEANARR_PLEX_TOKEN` | Yes | Plex auth token |
| `CLEANARR_SONARR_BASEURL` | Yes | Sonarr API base URL |
| `CLEANARR_SONARR_APIKEY` | Yes | Sonarr API key |
| `CLEANARR_RADARR_BASEURL` | Yes | Radarr API base URL |
| `CLEANARR_RADARR_APIKEY` | Yes | Radarr API key |
| `CLEANARR_READARR_BASEURL` | No | Readarr API base URL for import-verified torrent cleanup (default `http://readarr:8787/api/v1/`) |
| `CLEANARR_READARR_APIKEY` | When Readarr import checks are used | Readarr API key |
| `CLEANARR_LOG_FILE` | No | Log file path for the runtime |
| `CLEANARR_DEBUG` | No | Enables verbose logging |

### Safety and Cleanup Behavior

| Variable | Default | What It Does |
| --- | --- | --- |
| `CLEANARR_DRY_RUN` | `false` | Disables destructive delete operations. Start here first. |
| `CLEANARR_DRY_RUN_REPORT_DIR` | `/logs/dry-run-reports` | When dry-run is enabled, scheduled job, webhook, and SQS runs write per-user JSON and Markdown report artifacts here (`cleanarr-dry-run-report.json` / `.md`). |
| `CLEANARR_GRACE_DAYS` | `0` | Days an eligible watched item remains available before deletion. `0` preserves immediate deletion for watched-item cleanup; Plex removed events are deferred and are not deleted when grace is zero. |
| `CLEANARR_LEAVING_SOON_COLLECTION` | unset | Optional Leaving Soon collection name. On Plex, eligible items are added and the collection is promoted to Home and Recommended; on Jellyfin/Emby, a collection (BoxSet) with the same name mirrors the pending deletions under the same grace period. Leaving unset disables collection sync. |
| `CLEANARR_LEAVING_SOON_STATE_FILE` | `/logs/leaving-soon-state.json` | JSON state file for first eligibility timestamps. Keep this path on storage shared by scheduled job and webhook runtimes and persistent across job runs. |
| `CLEANARR_DISABLE_TORRENT_CLEANUP` | `false` | Disables stale torrent and failed download cleanup. |
| `CLEANARR_REMOVE_FAILED_DOWNLOADS` | `false` | Removes failed Transmission downloads when enabled. |
| `CLEANARR_REMOVE_SONARR_EXECUTABLE_DOWNLOADS` | `false` | Blocklists and removes only completed Sonarr queue warnings whose matching, Sonarr-labeled Transmission torrent contains exactly one fully downloaded `.exe` under `/media/downloads/sonarr`. Requires Sonarr and Transmission access; honors dry run and torrent cleanup filters. |
| `CLEANARR_REMOVE_ORPHAN_INCOMPLETE_DOWNLOADS` | mirrors `CLEANARR_REMOVE_FAILED_DOWNLOADS` | Deletes orphaned entries from Transmission's incomplete directory when no active torrent still owns them. |
| `CLEANARR_REMOVE_STALE_TORRENTS` | `true` | Removes stale torrents based on age and activity checks. |
| `CLEANARR_STALE_TORRENT_HOURS` | `8` | Age threshold for stale torrent cleanup. |
| `CLEANARR_STALE_TORRENT_REQUIRE_IMPORT` | `false` | In opt-in mode, remove only complete, stopped, old torrents whose exact download hash or release title appears in the owning Arr app's import history. Requires that app's API URL/key; missing or unavailable history fails closed. Removes the Transmission record but preserves downloaded data. |
| `CLEANARR_TORRENT_CLEANUP_ALLOWED_CATEGORIES` | unset | Comma-separated Transmission download-dir category names allowed for torrent removal, such as `sonarr,radarr,readarr,lidarr`. When unset, Cleanarr keeps current behavior and may clean any category. |
| `CLEANARR_TRANSMISSION_IO_ERROR_CLEANUP_ENABLED` | `false` | Enables repeated Transmission I/O error cleanup logic. |
| `CLEANARR_TRANSMISSION_IO_ERROR_THRESHOLD` | `3` | Number of repeated I/O errors before action is taken. |
| `CLEANARR_TRANSMISSION_IO_ERROR_STATE_FILE` | `/logs/transmission-io-error-state.json` | Persistent state used by I/O error cleanup tracking. |
| `CLEANARR_MULTI_USER_DELETE_POLICY` | `require_all_users` | Household delete policy: `require_all_users` (safe default), `majority`, or `primary_user_only`. Prevents one watcher's progress from deleting media another household member still needs. |
| `CLEANARR_HOUSEHOLD_USERS` | unset | Optional comma-separated usernames that form the household constituency for multi-user decisions. |
| `CLEANARR_PRIMARY_USER` | unset | Required for `primary_user_only`; the single account whose watch state may authorize deletes. |
| `CLEANARR_EXCLUSION_TAGS` | `keep` | Comma-separated Sonarr/Radarr exclusion tag names (default: `keep`). Media carrying any of these tags is protected and skipped from deletion, explained in dry-run reports (`tag_exclusion: <tag>`). |
| `CLEANARR_SEERR_ENABLE` | `false` | Enables Seerr (Overseerr / Jellyseerr) request protection. Fails safe (aborts deletions that cannot be verified) if Seerr is unreachable. |
| `CLEANARR_SEERR_BASEURL` | `http://overseerr:5055/api/v1` | Overseerr / Jellyseerr API base URL. |
| `CLEANARR_SEERR_APIKEY` | unset | Overseerr / Jellyseerr API key (`X-Api-Key`). Redacted in logs and reports. |
| `CLEANARR_SEERR_WINDOW_DAYS` | `30` | Request protection window in days. Media requested within this window is protected from deletion. |
| `CLEANARR_SEERR_PROTECTED_USERS` | unset | Comma-separated Seerr usernames or display names whose requested media is protected indefinitely, even outside the window. |
| `CLEANARR_RULES_JSON` / `CLEANARR_RULES_FILE` | unset | Optional declarative cleanup rules for dry-run evaluation. When either is set, the scheduled cleanup job writes a rule dry-run report (`cleanarr-rule-dry-run-report.json` / `.md`) to `CLEANARR_DRY_RUN_REPORT_DIR` on every run, including live runs. Unset writes no rule report. See [docs/rules.md](docs/rules.md). Evaluation does not delete. |

### Transmission Flags

Transmission is optional unless you want torrent maintenance or torrent removal tied to cleanup.

| Variable | Required | Purpose |
| --- | --- | --- |
| `CLEANARR_TRANSMISSION_HOST` | No | Transmission host |
| `CLEANARR_TRANSMISSION_PORT` | No | Transmission RPC port |
| `CLEANARR_TRANSMISSION_USERNAME` | No | Transmission RPC username |
| `CLEANARR_TRANSMISSION_PASSWORD` | No | Transmission RPC password |
| `CLEANARR_TRANSMISSION_RPC_TIMEOUT_SECONDS` | No | Transmission RPC timeout in seconds. Defaults to `90`. |

### Webhook Flags

| Variable | Default | What It Does |
| --- | --- | --- |
| `PLEX_WEBHOOK_PORT` | `8000` | Port used by the webhook app locally or in container runtime |
| `PLEX_WEBHOOK_ENABLE_DELETIONS` | `false` | Allows webhook events to trigger deletion handling |
| `WEBHOOK_SECRET` | unset | When set, Plex webhook/proxy require this shared secret (header/query) or a matching HMAC-SHA256 body signature; fails closed if missing/invalid |
| `WEBHOOK_SECRET_PREVIOUS` | unset | Previous Plex secret accepted during token rotation |
| `JELLYFIN_WEBHOOK_SECRET` | unset | When set, Jellyfin webhook/proxy require this shared secret or HMAC signature; fails closed if missing/invalid |
| `JELLYFIN_WEBHOOK_SECRET_PREVIOUS` | unset | Previous Jellyfin secret accepted during token rotation |
| `CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES` | unset | Comma-separated media path prefixes whose webhook events are acknowledged but never queued or processed for cleanup. Matching is case-insensitive and by whole path segments; `\` and `/` are interchangeable (so `D:\Media\Kids` works), and `/` covers every absolute path |
| `CLEANARR_WEBHOOK_QUEUE_MODE` | `direct` | Event handling mode: `direct` (immediate) or `sqs` (staged enqueue + poll) |
| `CLEANARR_WEBHOOK_QUEUE_URL` | unset | SQS queue URL used in staged mode |
| `CLEANARR_WEBHOOK_QUEUE_REGION` | unset | AWS region for SQS client initialization |
| `CLEANARR_WEBHOOK_QUEUE_ENQUEUING` | `false` unless queue mode is `sqs` | Enables webhook-side enqueue behavior |
| `CLEANARR_WEBHOOK_QUEUE_POLLING` | `false` | Enables consumer-side queue polling for manual or scheduled runs; Lambda SQS event source mappings can deliver records directly without polling |
| `CLEANARR_WEBHOOK_QUEUE_MAX_MESSAGES` | `50` | Maximum SQS messages consumed in one poll cycle |
| `CLEANARR_WEBHOOK_QUEUE_WAIT_SECONDS` | `1` | Long-poll wait time for SQS receives |
| `CLEANARR_WEBHOOK_QUEUE_VISIBILITY_TIMEOUT` | `0` | Optional visibility timeout override for consumed messages |
| `CLEANARR_WEBHOOK_FORWARD_URL` | unset | Optional Lambda URL fallback for the proxy harness when direct SQS publishing is unavailable |

### Cross-Plex Sync Flags

These only matter for the webhook app when syncing watch state to a second Plex instance.

| Variable | Default | What It Does |
| --- | --- | --- |
| `TARGET_PLEX_BASEURL` | unset | Target Plex base URL for sync |
| `TARGET_PLEX_TOKEN` | unset | Default target Plex token |
| `TARGET_PLEX_USER_TOKENS_JSON` | empty | Per-user token overrides as JSON |
| `PLEX_SYNC_REQUIRE_USER_MATCH` | `true` | Prevents cross-user sync if the token owner does not match the webhook user |
| `PLEX_SYNC_STRICT_MONOTONIC` | `true` | Prevents older watch/progress state from overwriting newer state |
| `PLEX_SYNC_PROGRESS_EVENTS` | `false` | Enables progress-event sync, not just fully watched events |
| `PLEX_SYNC_PROGRESS_MIN_ADVANCE_MS` | `15000` | Minimum progress delta before a sync update is emitted |
| `CLEANARR_USER_ALIASES_JSON` | empty | JSON map used to normalize usernames across systems |

### Notification and Observability Flags

| Variable | Default | What It Does |
| --- | --- | --- |
| `CLEANARR_NTFY_BASEURL` / `CLEANARR_NTFY_URL` | `https://ntfy.sh` | ntfy endpoint used by the cleanup job |
| `CLEANARR_NTFY_TOPIC` | unset | ntfy topic for cleanup summaries |
| `CLEANARR_NTFY_TOKEN` | unset | Optional bearer token for ntfy |
| `CLEANARR_NTFY_TAGS` | `warning,clapper` | Tags attached to ntfy cleanup messages |
| `CLEANARR_NTFY_PRIORITY` | `default` | ntfy message priority |
| `NTFY_ENABLE` | `false` | Enables webhook-side health notifications |
| `NTFY_TOPIC` | unset | Webhook ntfy topic |
| `NTFY_URL` | derived | Webhook ntfy endpoint |
| `NTFY_TOKEN` | unset | Optional webhook ntfy token |
| `NTFY_HEALTH_INTERVAL` | `60` | Seconds between webhook dependency health checks |
| `NTFY_COOLDOWN` | `3600` | Minimum seconds between repeated health notifications |
| `LOKI_URL` | unset | Sends webhook logs to Loki when configured |
| `CF_ACCESS_CLIENT_ID` | unset | Optional Cloudflare Access header for Loki or upstream API access |
| `CF_ACCESS_CLIENT_SECRET` | unset | Optional Cloudflare Access secret |

## Recommended Rollout

For a new deployment:

1. Set `CLEANARR_DRY_RUN=true`
2. Set `CLEANARR_DISABLE_TORRENT_CLEANUP=true` unless you explicitly want Transmission maintenance on day one
3. Run the `job` image first and inspect the summary logs **and** dry-run report artifacts under `CLEANARR_DRY_RUN_REPORT_DIR` (JSON + Markdown, grouped per user/profile with `safe` / `kids` / `policy` skip reasons)
4. Verify protected items are being skipped as expected
5. Only then disable dry-run
6. Enable `PLEX_WEBHOOK_ENABLE_DELETIONS=true` only if you want event-driven cleanup in addition to the scheduled job

## Public / Private Boundary

Public repo:

- reusable runtime code
- job and webhook harnesses
- tests
- Dockerfiles
- CI and release workflows
- generic example manifests

Private downstream repo:

- environment-specific manifests and overlays
- private domains and service topology
- secrets and external secret wiring
- ingress, Cloud Run, or cluster exposure
- pinned image digests and rollout orchestration

## Repository Layout

```text
cleanarr/
  cleanarr/              shared runtime package
  apps/job/              cronjob entrypoint and Dockerfile
  apps/webhook/          webhook entrypoint and Dockerfile
  deploy/examples/       generic Kubernetes examples
  docs/                  release, security, architecture, config docs
  tests/                 unit and feature tests
```

## More Documentation

- [Configuration](./docs/configuration.md)
- [Architecture](./docs/architecture.md)
- [Release Process](./docs/release.md)
- [Architecture Review Gate](./docs/architecture-review.md)
- [Security Review Gate](./docs/security-review.md)


- `job`: a scheduled cleanup worker for Plex, Sonarr, Radarr, optional Lidarr music cleanup, and optional Transmission maintenance
- `webhook`: a Plex and Jellyfin webhook receiver that can sync watch state and optionally trigger deletion logic from events


Cleanarr is built for setups where Plex or Jellyfin is the source of truth for watched (or played) state, while Sonarr, Radarr, and optionally Lidarr remain the source of truth for media lifecycle.

- map Plex items back to Sonarr and Radarr records
- optionally map played Plex music tracks to Lidarr-managed track files (default off)
- delete or unmonitor matching files when policy allows it
- skip protected content with `safe` and `kids` tags
- perform watched-ahead logic for TV episodes using real user history
- remove items from a Plex watchlist after cleanup
- perform optional Transmission maintenance for stale torrents, failed downloads, and repeated I/O errors
- receive Plex and Jellyfin webhook events and optionally act on them in near real time
- send run summaries and health notifications to `ntfy`

- match content in Sonarr and Radarr
- when `CLEANARR_LIDARR_ENABLE=true`, load played music tracks and match them in Lidarr
- apply deletion policy
- optionally do Transmission maintenance
- emit a summary line and optional `ntfy` notification

            +--> Radarr movie matching and file removal
            +--> Lidarr track matching and file removal (optional, default off)
            +--> Transmission maintenance
            +--> Plex watchlist cleanup
            +--> ntfy summaries / health notifications
```

| `CLEANARR_RADARR_APIKEY` | Yes | Radarr API key |
| `CLEANARR_LIDARR_ENABLE` | No (`false`) | Opt-in Lidarr music cleanup path |
| `CLEANARR_LIDARR_BASEURL` | No | Lidarr API base URL (used when music cleanup is enabled) |
| `CLEANARR_LIDARR_APIKEY` | No | Lidarr API key (required when music cleanup is enabled) |
| `CLEANARR_LOG_FILE` | No | Log file path for the runtime |
| `CLEANARR_DEBUG` | No | Enables verbose logging |

| `CLEANARR_DRY_RUN` | `false` | Disables destructive delete operations. Start here first. |
| `CLEANARR_LIDARR_ENABLE` | `false` | Enables optional Lidarr music cleanup. Leave off unless you intentionally want played tracks deleted via Lidarr. |
| `CLEANARR_DISABLE_TORRENT_CLEANUP` | `false` | Disables stale torrent and failed download cleanup. |
| `CLEANARR_REMOVE_FAILED_DOWNLOADS` | `false` | Removes failed Transmission downloads when enabled. |
| `CLEANARR_REMOVE_SONARR_EXECUTABLE_DOWNLOADS` | `false` | Blocklists and removes only completed Sonarr queue warnings whose matching, Sonarr-labeled Transmission torrent contains exactly one fully downloaded `.exe` under `/media/downloads/sonarr`. Requires Sonarr and Transmission access; honors dry run and torrent cleanup filters. |
| `CLEANARR_REMOVE_ORPHAN_INCOMPLETE_DOWNLOADS` | mirrors `CLEANARR_REMOVE_FAILED_DOWNLOADS` | Deletes orphaned entries from Transmission's incomplete directory when no active torrent still owns them. |
| `CLEANARR_REMOVE_STALE_TORRENTS` | `true` | Removes stale torrents based on age and activity checks. |
| `CLEANARR_STALE_TORRENT_HOURS` | `8` | Age threshold for stale torrent cleanup. |
| `CLEANARR_STALE_TORRENT_REQUIRE_IMPORT` | `false` | In opt-in mode, remove only complete, stopped, old torrents whose exact download hash or release title appears in the owning Arr app's import history. Requires that app's API URL/key; missing or unavailable history fails closed. Removes the Transmission record but preserves downloaded data. |
| `CLEANARR_TORRENT_CLEANUP_ALLOWED_CATEGORIES` | unset | Comma-separated Transmission download-dir category names allowed for torrent removal, such as `sonarr,radarr,readarr,lidarr`. When unset, Cleanarr keeps current behavior and may clean any category. |
| `CLEANARR_TRANSMISSION_IO_ERROR_CLEANUP_ENABLED` | `false` | Enables repeated Transmission I/O error cleanup logic. |
| `CLEANARR_TRANSMISSION_IO_ERROR_THRESHOLD` | `3` | Number of repeated I/O errors before action is taken. |
| `CLEANARR_TRANSMISSION_IO_ERROR_STATE_FILE` | `/logs/transmission-io-error-state.json` | Persistent state used by I/O error cleanup tracking. |


`cleanarr` is a reusable Plex, Emby, and Jellyfin cleanup runtime with two deployable harnesses:


- `job`: a scheduled cleanup worker for Plex or Emby watched state, Sonarr, Radarr, and optional Transmission maintenance
- `webhook`: a Plex, Emby, and Jellyfin webhook receiver that can sync watch state and optionally trigger deletion logic from events


Cleanarr is built for setups where Plex, Emby, or Jellyfin is the source of truth for watched state, while Sonarr and Radarr remain the source of truth for media lifecycle.


- inspect Plex watch history (or Emby played state) for episodes and movies
- map library items back to Sonarr and Radarr records
- delete or unmonitor matching files when policy allows it
- skip protected content with `safe` and `kids` tags
- perform watched-ahead logic for TV episodes using real user history (Plex history path)
- remove items from a Plex watchlist after cleanup (Plex source)
- perform optional Transmission maintenance for stale torrents, failed downloads, and repeated I/O errors
- receive Plex, Emby, and Jellyfin webhook events and optionally act on them in near real time
- send run summaries and health notifications to `ntfy`


- connect to Plex, Emby, or Jellyfin (`CLEANARR_MEDIA_SOURCE`)
- load watched episodes and movies
- match content in Sonarr and Radarr
- apply deletion policy
- optionally do Transmission maintenance
- emit a summary line and optional `ntfy` notification


The webhook app exposes Plex, Emby, and Jellyfin webhook endpoints and a health endpoint:

- `POST /plex/webhook`
- `POST /emby/webhook`
- `POST /jellyfin/webhook`
- `GET /healthz`


- record incoming Plex, Emby, and Jellyfin events
- process webhook events directly when you run the webhook app as the ingress endpoint
- enqueue actionable webhook events to SQS when staged queue mode is enabled
- process queued webhook events in the SQS consumer runtime, either by direct SQS event records from Lambda event source mappings or by explicit queue polling when polling is enabled
- let the in-cluster proxy publish directly to SQS when `CLEANARR_WEBHOOK_QUEUE_URL` is configured
- keep Lambda URL forwarding available as a compatibility fallback when `CLEANARR_WEBHOOK_FORWARD_URL` is set
- optionally trigger deletion handling for `media.scrobble`, `media.stop`, Emby `item.markplayed` / completed `playback.stop`, Jellyfin `PlaybackStopped`, and removal-style events
- optionally sync watch state to another Plex server
- expose dependency health for probes and monitoring

```text
Plex / Emby / Jellyfin watch state / webhook events
            |
            v
        cleanarr
            |
            +--> Sonarr episode matching and file removal
            +--> Radarr movie matching and file removal
            +--> Transmission maintenance
            +--> Plex watchlist cleanup
            +--> ntfy summaries / health notifications
```


- direct: Plex / Emby / Jellyfin -> `apps/webhook` runtime -> cleanup logic
- decoupled: Plex / Emby / Jellyfin -> in-cluster proxy -> SQS -> webhook consumer runtime

| --- | --- | --- |
| `CLEANARR_MEDIA_SOURCE` | No | Job watched-state source: `plex` (default), `emby`, or `jellyfin` |
| `CLEANARR_PLEX_BASEURL` | When source is plex | Plex base URL used for watch state, item lookups, and watchlist cleanup |
| `CLEANARR_PLEX_TOKEN` | When source is plex | Plex auth token |
| `CLEANARR_EMBY_BASEURL` | When source is emby | Emby Server base URL |
| `CLEANARR_EMBY_APIKEY` | When source is emby | Emby API key (`X-Emby-Token`) |
| `CLEANARR_EMBY_USERS` | No | Optional comma-separated Emby usernames for job watched state |
| `CLEANARR_JELLYFIN_BASEURL` | When source is jellyfin | Jellyfin Server base URL |
| `CLEANARR_JELLYFIN_APIKEY` | When source is jellyfin | Jellyfin API key (`Authorization: MediaBrowser Token=...`, plus legacy `X-Emby-Token`) |
| `CLEANARR_JELLYFIN_USERS` | No | Optional comma-separated Jellyfin usernames for job watched state |
| `CLEANARR_SONARR_BASEURL` | Yes | Sonarr API base URL |
| `CLEANARR_SONARR_APIKEY` | Yes | Sonarr API key |
| `CLEANARR_RADARR_BASEURL` | Yes | Radarr API base URL |
| `CLEANARR_RADARR_APIKEY` | Yes | Radarr API key |
| `CLEANARR_LOG_FILE` | No | Log file path for the runtime |
| `CLEANARR_DEBUG` | No | Enables verbose logging |
| `NTFY_ENABLE` | No | Enables ntfy notifications on summary and initialization failure |
| `CLEANARR_NTFY_BASEURL` / `CLEANARR_NTFY_URL` | No | Base URL for ntfy (default `https://ntfy.sh`) |
| `CLEANARR_NTFY_TOPIC` / `NTFY_TOPIC` | When ntfy enabled | ntfy topic name |
| `CLEANARR_NTFY_TOKEN` / `NTFY_TOKEN` | No | Optional Bearer token for protected ntfy topics |

| `JELLYFIN_WEBHOOK_SECRET_PREVIOUS` | unset | Previous Jellyfin secret accepted during token rotation |
| `EMBY_WEBHOOK_SECRET` | unset | Shared secret for Emby (`/emby/webhook`) |
| `EMBY_WEBHOOK_SECRET_PREVIOUS` | unset | Previous Emby secret accepted during token rotation |
| `CLEANARR_WEBHOOK_QUEUE_MODE` | `direct` | Event handling mode: `direct` (immediate) or `sqs` (staged enqueue + poll) |
| `CLEANARR_WEBHOOK_QUEUE_URL` | unset | SQS queue URL used in staged mode |
| `CLEANARR_WEBHOOK_QUEUE_REGION` | unset | AWS region for SQS client initialization |
| `CLEANARR_WEBHOOK_QUEUE_ENQUEUING` | `false` unless queue mode is `sqs` | Enables webhook-side enqueue behavior |
| `CLEANARR_WEBHOOK_QUEUE_POLLING` | `false` | Enables consumer-side queue polling for manual or scheduled runs; Lambda SQS event source mappings can deliver records directly without polling |
| `CLEANARR_WEBHOOK_QUEUE_MAX_MESSAGES` | `50` | Maximum SQS messages consumed in one poll cycle |
| `CLEANARR_WEBHOOK_QUEUE_WAIT_SECONDS` | `1` | Long-poll wait time for SQS receives |
| `CLEANARR_WEBHOOK_QUEUE_VISIBILITY_TIMEOUT` | `0` | Optional visibility timeout override for consumed messages |
| `CLEANARR_WEBHOOK_FORWARD_URL` | unset | Optional Lambda URL fallback for the proxy harness when direct SQS publishing is unavailable |

### Webhook Error Handling & Queue Retry

When running in SQS consumer mode (`CLEANARR_WEBHOOK_QUEUE_MODE=sqs`), if downstream media services (Plex, Sonarr, Radarr) are unreachable or reject authentication (such as Cloudflare Access service token expiration):

1. **Immediate High-Priority Alert**: Dispatches an alert to the configured `ntfy` topic on initialization failure so operators are alerted immediately.
2. **SQS Retry Preservation**: Raises a `RuntimeError` during synchronous record processing, populating `batchItemFailures` in the Lambda return payload. SQS holds and retries the message until downstream services recover, preventing silent data loss.
