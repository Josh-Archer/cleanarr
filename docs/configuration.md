# Configuration

Required job variables:

- `CLEANARR_PLEX_BASEURL`
- `CLEANARR_PLEX_TOKEN`
- `CLEANARR_SONARR_BASEURL`
- `CLEANARR_SONARR_APIKEY`
- `CLEANARR_RADARR_BASEURL`
- `CLEANARR_RADARR_APIKEY`

Optional variables:

- `CLEANARR_TRANSMISSION_*` for torrent cleanup
- `CLEANARR_STALE_TORRENT_REQUIRE_IMPORT=true` to require exact Arr import-history evidence before stale torrent record cleanup. Configure the matching Sonarr/Radarr API URL and key; Lidarr additionally requires `CLEANARR_LIDARR_ENABLE=true` and its API URL/key; Readarr uses `CLEANARR_READARR_BASEURL` (default `http://readarr:8787/api/v1/`) and `CLEANARR_READARR_APIKEY`. Readarr downloads can be identified by their download-directory category even when Transmission labels are absent. The torrent must be complete, stopped, and older than `CLEANARR_STALE_TORRENT_HOURS`. API failures and missing import records fail closed. This mode removes the Transmission record with `delete_data=false`, preserving the downloaded files.
- `CLEANARR_REMOVE_SONARR_EXECUTABLE_DOWNLOADS=true` to remove completed Sonarr import warnings for executable-only torrents through Sonarr's blocklist API. This requires a unique matching Transmission info hash, the `sonarr` label, one fully downloaded `.exe` file, and the exact Sonarr download path. Multi-file torrents and other warning types are skipped. The job must call `MediaCleanup.clean_sonarr_executable_downloads()`; the setting is off by default.
- `CLEANARR_DRY_RUN` to disable destructive actions
- `CLEANARR_DRY_RUN_REPORT_DIR` directory for per-user dry-run report artifacts (`cleanarr-dry-run-report.json` and `.md`). Default: `/logs/dry-run-reports`. Written when `CLEANARR_DRY_RUN=true` for scheduled job, webhook, and SQS runs.
- `CLEANARR_GRACE_DAYS` (default `0`) to delay deletion after an item first meets the watched-item delete policy. Pending items remain available in Plex during the grace period. Plex removed events are also deferred through this state and are not deleted when `grace_days=0`. A shared, persistent `CLEANARR_LEAVING_SOON_STATE_FILE` (default `/logs/leaving-soon-state.json`) is required across job runs and webhook replicas so all paths use the same start time.
- `CLEANARR_LEAVING_SOON_COLLECTION` to opt into a Leaving Soon collection (unset disables collection creation/sync). On Plex, Cleanarr adds pending items and promotes the collection to Home and Recommended. On Jellyfin/Emby, Cleanarr maintains a collection (BoxSet) with the same name that mirrors the pending deletions, honoring the same grace period. Collection synchronization also runs during dry-run mode (reported, not mutated), for both Plex and Jellyfin/Emby.
- `CLEANARR_NTFY_*` / `NTFY_*` for run summaries and error alerts (`CLEANARR_NTFY_BASEURL`, `CLEANARR_NTFY_TOPIC`, `CLEANARR_NTFY_TOKEN`, `NTFY_ENABLE`)
- `WEBHOOK_SECRET` / `WEBHOOK_SECRET_PREVIOUS` to protect the Plex webhook endpoint (`/plex/webhook`) and the proxy ingress for Plex events
- `JELLYFIN_WEBHOOK_SECRET` / `JELLYFIN_WEBHOOK_SECRET_PREVIOUS` to protect the Jellyfin webhook endpoint (`/jellyfin/webhook`) and the proxy ingress for Jellyfin events
- `PLEX_WEBHOOK_ENABLE_DELETIONS` to let the webhook perform deletions
- `CLEANARR_WEBHOOK_QUEUE_MODE` (`direct` or `sqs`) for staged webhook buffering
- `CLEANARR_WEBHOOK_QUEUE_URL` and `CLEANARR_WEBHOOK_QUEUE_REGION` for SQS wiring
- `CLEANARR_WEBHOOK_QUEUE_ENQUEUING` to enable producer behavior in webhook runtime
- `CLEANARR_WEBHOOK_QUEUE_POLLING` to enable consumer behavior only in the SQS consumer runtime (`apps/lambda/main.py`)
- `CLEANARR_WEBHOOK_QUEUE_MAX_MESSAGES`, `CLEANARR_WEBHOOK_QUEUE_WAIT_SECONDS`, and `CLEANARR_WEBHOOK_QUEUE_VISIBILITY_TIMEOUT` for poll tuning
- `CLEANARR_WEBHOOK_FORWARD_URL` to keep the proxy harness compatible with the Lambda URL sink during rollout or fallback
- `CLEANARR_DECISION_REPORT_FILE` to persist machine-readable webhook and cleanup decisions as JSONL
- `TARGET_PLEX_*` for cross-instance Plex sync
- `CLEANARR_USER_ALIASES_JSON` for multi-platform username canonicalization. Supports legacy flat mapping or multi-platform objects:
  ```json
  {
    "josh": {"plex": "josharcher354", "jellyfin": "gawly"},
    "erin": {"plex": "erinarcher", "jellyfin": "erin"}
  }
  ```
- `CLEANARR_MULTI_USER_DELETE_POLICY` for household-safe deletion (see below)
- `CLEANARR_HOUSEHOLD_USERS` optional comma-separated Plex/Jellyfin usernames that form the household
- `CLEANARR_PRIMARY_USER` username used when policy is `primary_user_only`
- `CLEANARR_RULES_JSON` / `CLEANARR_RULES_FILE` optional declarative ruleset for dry-run evaluation (see [Rule-based cleanup policies](rules.md)). When either is set, the scheduled cleanup job writes `cleanarr-rule-dry-run-report.json` and `.md` to `CLEANARR_DRY_RUN_REPORT_DIR` on every run, including live runs. Unset writes no rule report. These variables do not change live deletes.

## Household multi-user delete policy (issue #20)

Shared libraries must not delete an episode or movie just because **one** household member finished it while another is still mid-season.

### Policy values

| Value | Behavior | Safety |
| --- | --- | --- |
| `require_all_users` | **Default.** Every household member must satisfy the delete precondition (exact-item watched, or watched-ahead past the episode). | Safest for multi-user homes |
| `majority` | Strict majority (`floor(n/2)+1`) of household members must be satisfied. | Balanced |
| `primary_user_only` | Only `CLEANARR_PRIMARY_USER` must be satisfied; other members are ignored. | Least safe for shared libraries; use only when one account is the intentional owner |

Aliases such as `require-all-users`, `all`, `primary-only` are accepted. Unknown values fall back to `require_all_users`. If `primary_user_only` is selected without `CLEANARR_PRIMARY_USER`, Cleanarr logs a warning and falls back to `require_all_users`.

### How household members are resolved

For each media item, the household constituency is chosen in this order:

1. **`CLEANARR_HOUSEHOLD_USERS`** when set (explicit shared-library roster)
2. Else **Sonarr/Radarr user tags** on the series/episode/movie (ownership tags; `safe` / `kids` remain protected and never count as users)
3. Else **every account present in Plex/Jellyfin watch status** for that item (owner + managed users)

Example: Alice watched S1E3, Bob has not. With the default policy and no user tags, Cleanarr **keeps** the file. Watched-ahead inference uses the same policy so Alice finishing S1E10 cannot delete S1E1–S1E8 while Bob is still catching up.

### Operator guidance

- Leave the default (`require_all_users`) for household libraries.
- Set `CLEANARR_HOUSEHOLD_USERS=alice,bob` when guest or unused Plex accounts would otherwise block cleanup forever.
- Use Sonarr/Radarr per-user tags when only a subset of the household "owns" a title.
- Prefer `primary_user_only` only for single-decision-maker setups, and always set `CLEANARR_PRIMARY_USER`.

## Rule-based cleanup policies (issue #76)

Operators can compose tags, household watch policy, age, ratings, Seerr request source, and disk free space in a versioned JSON ruleset. `cleanarr.rules` evaluates that document by calling `cleanarr.policy` and returns a dry-run report grouped per rule. Evaluation does not delete and does not replace the scheduled job or webhook delete path. The schema, the built-in default rules, and the report shape are in [rules.md](rules.md).

`default_ruleset()` expresses the current runtime behavior: keep `safe`, `kids`, and exclusion tags; optionally keep eligible Seerr requests; delete when the household watch policy passes; delete earlier episodes when watched-ahead viewers satisfy that same policy.

The webhook, scheduled job runtime, and SQS webhook consumer runtime use the same cleanup configuration surface so downstream operators only need one secret/config contract.

## Webhook authenticity (optional, fail-closed)

When any of the platform secrets above are set, Cleanarr **fails closed**: requests without a valid shared secret or HMAC signature receive `401 Unauthorized` and are not enqueued, forwarded, or processed. When secrets are unset, authenticity checks are disabled (protect the endpoint at ingress/network instead).

### Shared secret (header or query)

Send the secret with one of:

- Header `X-Cleanarr-Webhook-Token: <secret>`
- Header `X-Webhook-Token: <secret>`
- Query `?token=<secret>` (prefer headers; query tokens can appear in access logs)

`WEBHOOK_SECRET_PREVIOUS` / `JELLYFIN_WEBHOOK_SECRET_PREVIOUS` are accepted during rotation so callers can cut over without downtime.

### HMAC-SHA256 body signature

Alternatively (or in addition), sign the **raw request body** with the configured secret and send one of:

- `X-Cleanarr-Signature: sha256=<hex>`
- `X-Hub-Signature-256: sha256=<hex>`
- `X-Signature-256: sha256=<hex>` (bare hex also accepted)

Example (bash):

```bash
SECRET='your-shared-secret'
BODY='{"event":"media.scrobble"}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $2}')
curl -X POST "https://cleanarr.example/plex/webhook" \
  -H "Content-Type: application/json" \
  -H "X-Cleanarr-Signature: sha256=${SIG}" \
  --data-binary "$BODY"
```

### Ingress / proxy notes

- Apply the same secrets on the **webhook app** and the **webhook proxy** (`cleanarr.webhook.proxy`). The proxy verifies before SQS publish or Lambda forward.
- Prefer putting authenticity at Cleanarr **and** at the edge (Cloudflare Access, mTLS, private network). Edge auth does not replace app-level verification when the path is internet-reachable.
- Plex Media Server webhooks do not natively attach HMAC headers; use a reverse-proxy/middleware that injects `X-Cleanarr-Webhook-Token`, or a signed forwarder. Jellyfin webhook plugins can typically set custom headers for the shared secret or signature.
- Rotation: set `*_PREVIOUS` to the old value, deploy callers with the new secret, then clear `*_PREVIOUS`.

Issue #629 staged mode contract:

- Direct webhook mode: leave `CLEANARR_WEBHOOK_QUEUE_MODE=direct` and run the webhook app as the ingress endpoint
- Webhook runtime: `CLEANARR_WEBHOOK_QUEUE_MODE=sqs` with `CLEANARR_WEBHOOK_QUEUE_ENQUEUING=true`
- SQS consumer runtime: `CLEANARR_WEBHOOK_QUEUE_MODE=sqs` with `CLEANARR_WEBHOOK_QUEUE_POLLING=true` (consumer runtime only)
- Scheduled/job runtimes (`apps/job/main.py`, `apps/job/lambda_handler.py`) do not consume queue messages and should not set `CLEANARR_WEBHOOK_QUEUE_POLLING`
- The dual-mode Lambda image (`apps/lambda`) processes SQS records when present;
  otherwise non-HTTP invokes run full-library cleanup (EventBridge/manual). Use
  `CLEANARR_WEBHOOK_QUEUE_POLLING=false` when SQS is delivered only via event
  source mappings.
- Fallback mode: set `CLEANARR_WEBHOOK_QUEUE_MODE=direct` to bypass queueing and process immediately
- Proxy runtime: set `CLEANARR_WEBHOOK_QUEUE_URL` for direct SQS publishing; keep `CLEANARR_WEBHOOK_FORWARD_URL` only if you still need Lambda URL compatibility during rollout

## AWS Lambda SQS consumer contract

For Lambda consumers driven by SQS event source mappings:

- Use image `ghcr.io/<owner>/cleanarr-lambda` in CI/packaging and deploy from the `ecr_release_tag_ref` field in `release-metadata.json`.
- Set queue mode to `sqs`:
  - `CLEANARR_WEBHOOK_QUEUE_MODE=sqs`
  - `CLEANARR_WEBHOOK_QUEUE_POLLING=false`
  - `CLEANARR_WEBHOOK_QUEUE_ENQUEUING=false`
  - `CLEANARR_WEBHOOK_QUEUE_URL=<SQS queue URL>`
- Keep deletion behavior explicit:
  - `PLEX_WEBHOOK_ENABLE_DELETIONS=true` only when destructive actions are expected
  - `CLEANARR_DRY_RUN=false` only when the target environment is approved for deletions
- For staged/proxy ingress (not direct SQS mapping), keep a separate producer with `CLEANARR_WEBHOOK_QUEUE_ENQUEUING=true`.

Repository boundary:

- Keep webhook and proxy runtime code in `cleanarr`
- Keep cluster manifests, Terraform IAM, queue provisioning, and release promotion in the downstream environment repo

## Dry-run report artifacts

When `CLEANARR_DRY_RUN=true`, scheduled job, webhook, and SQS runs write structured report artifacts under `CLEANARR_DRY_RUN_REPORT_DIR`:

| File | Purpose |
| --- | --- |
| `cleanarr-dry-run-report.json` | Machine-readable per-user report (`schema_version: 1`) |
| `cleanarr-dry-run-report.md` | Human-readable Markdown summary of the same data |

Report contents:

- `summary.would_delete` / `summary.skipped` / `summary.skip_breakdown`
- `users.<profile>.would_delete[]` and `users.<profile>.skipped[]`
- Each skip includes `skip_category`: `safe`, `kids`, `policy`, `protected`, `unmatched`, or `error`
- Decisions without a known profile appear under `_unattributed`
- Sensitive values are redacted (same rules as decision JSONL)

When a report directory is omitted or left empty, Cleanarr defaults to `/logs/dry-run-reports`. If writing fails (for example, read-only filesystem or missing permissions), Cleanarr logs a warning and execution continues normally.

When `CLEANARR_DRY_RUN=false` (live delete mode), no dry-run report artifacts are written.

### Webhook and SQS reporting

Webhook and SQS consumer runtimes write per-user dry-run report artifacts under `CLEANARR_DRY_RUN_REPORT_DIR` whenever dry-run mode is active:

- Direct webhook runs update the dry-run JSON and Markdown report artifacts as webhook events are evaluated.
- SQS consumer runs collect batch decisions and write the dry-run report artifacts for the processed messages.
- Both runtimes also append individual decisions to `CLEANARR_DECISION_REPORT_FILE` (JSONL) when configured.


- `CLEANARR_LIDARR_ENABLE` to opt into Lidarr-managed music cleanup (**default `false` / off**)
- `CLEANARR_LIDARR_BASEURL` and `CLEANARR_LIDARR_APIKEY` when Lidarr music cleanup is enabled
- `CLEANARR_TRANSMISSION_*` for torrent cleanup
- `CLEANARR_DRY_RUN` to disable destructive actions
- `CLEANARR_NTFY_*` for run summaries
- `WEBHOOK_SECRET` to protect the Plex webhook endpoint; send it via `X-Cleanarr-Webhook-Token` or `X-Webhook-Token`
- `JELLYFIN_WEBHOOK_SECRET` to protect the Jellyfin webhook endpoint (/jellyfin/webhook)
- `PLEX_WEBHOOK_ENABLE_DELETIONS` to let the webhook perform deletions
- `CLEANARR_WEBHOOK_QUEUE_MODE` (`direct` or `sqs`) for staged webhook buffering
- `CLEANARR_WEBHOOK_QUEUE_URL` and `CLEANARR_WEBHOOK_QUEUE_REGION` for SQS wiring
- `CLEANARR_WEBHOOK_QUEUE_ENQUEUING` to enable producer behavior in webhook runtime
- `CLEANARR_WEBHOOK_QUEUE_POLLING` to enable consumer behavior only in the SQS consumer runtime (`apps/lambda/main.py`)
- `CLEANARR_WEBHOOK_QUEUE_MAX_MESSAGES`, `CLEANARR_WEBHOOK_QUEUE_WAIT_SECONDS`, and `CLEANARR_WEBHOOK_QUEUE_VISIBILITY_TIMEOUT` for poll tuning
- `CLEANARR_WEBHOOK_FORWARD_URL` to keep the proxy harness compatible with the Lambda URL sink during rollout or fallback
- `CLEANARR_DECISION_REPORT_FILE` to persist machine-readable webhook and cleanup decisions as JSONL
- `TARGET_PLEX_*` for cross-instance Plex sync
- `CLEANARR_USER_ALIASES_JSON` for multi-platform username canonicalization. Supports legacy flat mapping or multi-platform objects:
  ```json
  {
    "josh": {"plex": "josharcher354", "jellyfin": "gawly"},
    "erin": {"plex": "erinarcher", "jellyfin": "erin"}
  }
  ```


## Optional Lidarr music cleanup (issue #17)


Lidarr music cleanup is **off by default**. When enabled, the scheduled job path can delete
Lidarr track files for music that Plex reports as played, using the same safety model as
Sonarr/Radarr (user tags, `safe`/`kids` protected tags, and `CLEANARR_DRY_RUN`).

| --- | --- | --- |
| `CLEANARR_LIDARR_ENABLE` | `false` | Master switch for the music cleanup path |
| `CLEANARR_LIDARR_BASEURL` | `http://lidarr:8686/api/v1/` | Lidarr API base URL |
| `CLEANARR_LIDARR_APIKEY` | unset | Lidarr API key (required when enabled) |
| `CLEANARR_DRY_RUN` | `false` | When `true`, log intended Lidarr deletes without calling DELETE |

  `viewCount > 0` on music tracks).
- **Lidarr** is the source of truth for *owned / managed* music lifecycle: whether a track has
  an imported file (`trackFileId`), artist/album/track tags, and monitoring state.


1. Lidarr cleanup is enabled and credentials are present
2. Plex reports the track as played (or tagged users have all played it)
3. The track matches a Lidarr record (MusicBrainz id preferred, else artist + album + title)
4. Lidarr owns a track file for that record
5. No `safe` / `kids` tags protect the artist, album, or track
6. Shared user-tag policy passes (`should_delete_media`)


Unmatched or unowned tracks are skipped (never force-deleted from disk outside Lidarr).

| --- | --- | --- |
| `CLEANARR_MEDIA_SOURCE` | `plex` | `plex`, `emby`, or `jellyfin`. Selects which library provides watched state for the scheduled job. |


### Emby


Required when `CLEANARR_MEDIA_SOURCE=emby`:

| --- | --- | --- |
| `CLEANARR_EMBY_BASEURL` | `EMBY_URL` | Emby Server base URL (default `http://emby:8096`) |
| `CLEANARR_EMBY_APIKEY` | `CLEANARR_EMBY_TOKEN`, `EMBY_APIKEY`, `EMBY_TOKEN` | Emby API key (`X-Emby-Token`) |
| `CLEANARR_EMBY_USERS` | — | Optional comma-separated usernames. Empty = all non-disabled users. |


Job mode calls Emby REST (read-only, header `X-Emby-Token`):

- `GET /Users` — non-disabled users. `CLEANARR_EMBY_USERS`, when set, limits this list to those usernames.
- `GET /Users/{userId}/Items?IsPlayed=true&Recursive=true&IncludeItemTypes=Movie&Fields=Path,ProviderIds,MediaSources,UserData,SeriesName,ParentIndexNumber,IndexNumber,ProductionYear,Overview&EnableTotalRecordCount=false`
- `GET /Users/{userId}/Items?IsPlayed=true&Recursive=true&IncludeItemTypes=Episode` with the same `IsPlayed`, `Recursive`, `Fields`, and `EnableTotalRecordCount` query as the movie call.

Paths are relative to `CLEANARR_EMBY_BASEURL`. Optional Lidarr cleanup does not use these calls. Played music tracks are still read from Plex artist libraries, the same as before Jellyfin job mode. An Emby job does not connect to Plex, so that lookup finds no tracks unless a Plex client is already attached.


Per-user played flags are merged into the same `watched_by` / `watch_evidence` shape used for Plex (`watch_evidence` value `emby_isplayed`). Matching and delete policy then use Sonarr/Radarr tags as usual.


### Jellyfin


Required when `CLEANARR_MEDIA_SOURCE=jellyfin`:

| --- | --- | --- |
| `CLEANARR_JELLYFIN_BASEURL` | `JELLYFIN_URL` | Jellyfin Server base URL (default `http://jellyfin:8096`) |
| `CLEANARR_JELLYFIN_APIKEY` | `CLEANARR_JELLYFIN_TOKEN`, `JELLYFIN_APIKEY`, `JELLYFIN_TOKEN` | Jellyfin API key (`Authorization: MediaBrowser Token=...`, plus legacy `X-Emby-Token`) |
| `CLEANARR_JELLYFIN_USERS` | — | Optional comma-separated usernames. Empty = all non-disabled users. |


Job mode calls Jellyfin REST (read-only, header `X-Emby-Token`, the same client as Emby):

- `GET /Users` — non-disabled users. `CLEANARR_JELLYFIN_USERS`, when set, limits this list to those usernames.
- `GET /Users/{userId}/Items?IsPlayed=true&Recursive=true&IncludeItemTypes=Movie&Fields=Path,ProviderIds,MediaSources,UserData,SeriesName,ParentIndexNumber,IndexNumber,ProductionYear,Overview&EnableTotalRecordCount=false`
- `GET /Users/{userId}/Items?IsPlayed=true&Recursive=true&IncludeItemTypes=Episode` with the same `IsPlayed`, `Recursive`, `Fields`, and `EnableTotalRecordCount` query as the movie call.

Paths are relative to `CLEANARR_JELLYFIN_BASEURL`. These calls do not load music. Jellyfin job mode skips the Plex played-track lookup, so optional Lidarr cleanup finds no tracks when `CLEANARR_MEDIA_SOURCE=jellyfin`.


Per-user played flags are merged into the same `watched_by` / `watch_evidence` shape used for Plex. Matching and delete policy then use Sonarr/Radarr tags as usual.

- `JELLYFIN_WEBHOOK_SECRET` to protect the Jellyfin webhook endpoint (`/jellyfin/webhook`)
- `EMBY_WEBHOOK_SECRET` / `EMBY_WEBHOOK_SECRET_PREVIOUS` to protect the Emby webhook endpoint (`/emby/webhook`); accepted headers: `X-Cleanarr-Webhook-Token`, `X-Webhook-Token`, or `X-Emby-Token`
- `PLEX_WEBHOOK_ENABLE_DELETIONS` to let the webhook perform deletions
- `CLEANARR_WEBHOOK_QUEUE_MODE` (`direct` or `sqs`) for staged webhook buffering
- `CLEANARR_WEBHOOK_QUEUE_URL` and `CLEANARR_WEBHOOK_QUEUE_REGION` for SQS wiring
- `CLEANARR_WEBHOOK_QUEUE_ENQUEUING` to enable producer behavior in webhook runtime
- `CLEANARR_WEBHOOK_QUEUE_POLLING` to enable consumer behavior only in the SQS consumer runtime (`apps/lambda/main.py`)
- `CLEANARR_WEBHOOK_QUEUE_MAX_MESSAGES`, `CLEANARR_WEBHOOK_QUEUE_WAIT_SECONDS`, and `CLEANARR_WEBHOOK_QUEUE_VISIBILITY_TIMEOUT` for poll tuning
- `CLEANARR_WEBHOOK_FORWARD_URL` to keep the proxy harness compatible with the Lambda URL sink during rollout or fallback
- `CLEANARR_DECISION_REPORT_FILE` to persist machine-readable webhook and cleanup decisions as JSONL
- `TARGET_PLEX_*` for cross-instance Plex sync
- `CLEANARR_USER_ALIASES_JSON` for multi-platform username canonicalization. Supports legacy flat mapping or multi-platform objects:
  ```json
  {
    "josh": {"plex": "josharcher354", "jellyfin": "gawly", "emby": "josh"},
    "erin": {"plex": "erinarcher", "jellyfin": "erin", "emby": "erin"}
  }
  ```


## Emby webhook event mapping


Point Emby Notifications (or a webhook plugin) at `POST /emby/webhook` (or the proxy path of the same name).


| Emby event / plugin type | Cleanarr flags | Notes |
| --- | --- | --- |
| `item.markplayed`, `item.markwatched` | `finished` + `recorded` | Native mark-as-played |
| `ItemMarkPlayed` | `finished` + `recorded` | Plugin / Jellyfin-compatible templates |
| `playback.stop` / `playback.stopped` | `stopped`; `finished` only if `PlaybackInfo.PlayedToCompletion` (or top-level `PlayedToCompletion`) is true | Avoids deleting on mid-play stops |
| `PlaybackStopped` | `finished` + `stopped` | Plugin convention (treated as completion) |
| `playback.pause` / `PlaybackPaused` | `paused` | Non-destructive |


Native Emby payloads use nested `Event`, `User`, and `Item` objects. Plugin-style flat `NotificationType` / `ItemType` / `NotificationUsername` bodies are also accepted. The proxy sink path (`/emby/webhook`) uses the same mapping when publishing to SQS.
