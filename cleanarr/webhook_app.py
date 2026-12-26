import os
import re
import json
import datetime
import threading
import logging
from loguru import logger
import time
import html
import sys
import requests
from urllib.parse import urlparse
from flask import Flask, request, jsonify
import contextvars
from cleanarr.policy import (
    PROTECTED_TAG_LABELS,
    decide_exact_item_delete,
    ids_include_any_label,
    protected_ids_from_tags,
    protected_labels_for_ids,
)
from cleanarr.reporting import (
    DEFAULT_DRY_RUN_REPORT_DIR,
    DecisionReporter,
    DryRunReportCollector,
    redact_sensitive_data,
)
from cleanarr.webhook.auth import verify_from_http
from cleanarr.webhook.paths import (
    IGNORED_PATH_PREFIXES_ENV,
    matching_prefix,
    parse_ignored_prefixes,
)
from cleanarr.emby_client import first_present

APP = Flask(__name__)

# Avoid leaking webhook tokens in access logs (Werkzeug logs full request URLs).


def _prepare_loki_handler(handler, cf_id, cf_secret):
    """Attach Cloudflare headers to every Loki session and swallow push errors.

    LokiEmitter.session is a lazy property. A failed push closes that session,
    and the next record builds a new one. Headers have to be applied in the
    session class, not on the first instance.
    """
    emitter = handler.emitter
    if cf_id and cf_secret:
        headers_to_inject = {
            "CF-Access-Client-Id": cf_id,
            "CF-Access-Client-Secret": cf_secret,
        }
        base_session = emitter.session_class

        class _HeaderSession(base_session):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.headers.update(headers_to_inject)

        emitter.session_class = _HeaderSession
        emitter.close()

    def _emit(record):
        # A failed push logs a warning, and that warning is forwarded back here.
        if getattr(handler, "_loki_in_emit", False):
            return
        handler._loki_in_emit = True
        try:
            try:
                emitter(record, handler.format(record))
            except ValueError as exc:
                status = _loki_failure_status(exc)
                if status is None:
                    handler.handleError(record)
                else:
                    logger.warning("Loki push failed with status {}", status)
            except Exception:
                handler.handleError(record)
        finally:
            handler._loki_in_emit = False

    handler.emit = _emit
    return handler


def _loki_failure_status(exc):
    prefix = "Unexpected Loki API response status code:"
    text = str(exc)
    if not text.startswith(prefix):
        return None
    status = text[len(prefix):].strip()
    return status or None


# Setup Loki logging if configured
LOKI_URL = os.environ.get('LOKI_URL')
if LOKI_URL:
    try:
        import logging
        import logging_loki

        cf_id = os.environ.get("CF_ACCESS_CLIENT_ID")
        cf_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")

        handler = logging_loki.LokiHandler(
            url=LOKI_URL,
            tags={"application": "cleanarr-webhook"},
            version="1",
        )

        _prepare_loki_handler(handler, cf_id, cf_secret)

        # Keep the loguru logger. Rebinding it to the stdlib root logger sent
        # webhook decisions to Loki only, and Lambda dropped those INFO records
        # before they reached CloudWatch.
        loki_logger = logging.getLogger("cleanarr.webhook.loki")
        loki_logger.setLevel(logging.INFO)
        loki_logger.propagate = False
        loki_logger.addHandler(handler)

        def _forward_to_loki(message):
            loki_logger.log(message.record["level"].no, message.record["message"])

        logger.add(
            _forward_to_loki,
            level="INFO",
            filter=lambda record: record["name"] == "cleanarr.webhook_app",
        )
        logger.info(f"Loki logging enabled to {LOKI_URL}")
    except ImportError:
        logger.warning("LOKI_URL set but python-logging-loki not installed; skipping Loki setup")
    except Exception:
        logging.exception("Failed to initialize Loki logging")


# Where to store incoming webhook events (one JSON object per line)
EVENTS_FILE = os.environ.get("CLEANARR_EVENTS_FILE", os.path.join("/logs", "plex_events.json"))
DECISION_REPORTER = DecisionReporter(component="webhook")
DRY_RUN_REPORT = DryRunReportCollector(component="webhook", mode="dry-run")
_DRY_RUN_LOCK = threading.Lock()
_CURRENT_DRY_RUN_COLLECTOR: contextvars.ContextVar[DryRunReportCollector | None] = contextvars.ContextVar(
    "_CURRENT_DRY_RUN_COLLECTOR", default=None
)


def _is_dry_run() -> bool:
    env_val = os.environ.get("CLEANARR_DRY_RUN", "").lower()
    if env_val in {"1", "true", "yes"}:
        return True
    if env_val in {"0", "false", "no"}:
        return False
    cfg = globals().get("CONFIG")
    if isinstance(cfg, dict):
        return bool(cfg.get("dry_run"))
    return False


def _get_dry_run_report_dir() -> str:
    env_val = os.environ.get("CLEANARR_DRY_RUN_REPORT_DIR")
    if env_val:
        return env_val
    cfg = globals().get("CONFIG")
    if isinstance(cfg, dict) and cfg.get("dry_run_report_dir"):
        return str(cfg["dry_run_report_dir"])
    return DEFAULT_DRY_RUN_REPORT_DIR


def _get_current_dry_run_collector() -> DryRunReportCollector:
    current = _CURRENT_DRY_RUN_COLLECTOR.get()
    if current is not None:
        return current
    return DRY_RUN_REPORT


def reset_dry_run_report(component: str = "webhook") -> DryRunReportCollector:
    global DRY_RUN_REPORT
    with _DRY_RUN_LOCK:
        DRY_RUN_REPORT = DryRunReportCollector(component=component, mode="dry-run")
        return DRY_RUN_REPORT


def _write_dry_run_report_artifacts(
    collector: DryRunReportCollector | None = None,
    report_dir: str | None = None,
) -> dict[str, str] | None:
    if not _is_dry_run():
        return None
    collector = collector or _get_current_dry_run_collector()
    target_dir = report_dir or _get_dry_run_report_dir()
    paths = collector.write_artifacts(report_dir=target_dir)
    if not paths:
        logger.warning("Dry-run report artifacts were not written")
        return None
    logger.info(
        "Wrote dry-run report artifacts: "
        f"json={paths.get('json')} markdown={paths.get('markdown')}"
    )
    return paths


def _event_media_type(meta):
    return (meta or {}).get("type") or "unknown"


def _event_media_title(meta):
    if not meta:
        return "webhook-event"
    return (
        meta.get("title")
        or meta.get("parentTitle")
        or meta.get("grandparentTitle")
        or "webhook-event"
    )


def _event_path(ev):
    if not isinstance(ev, dict):
        return ""

    metadata = ev.get("metadata")
    payload = ev.get("payload")
    candidates = []
    if isinstance(metadata, dict):
        candidates.extend(metadata.get(key) for key in ("path", "itemPath", "mediaPath"))
    if isinstance(payload, dict):
        candidates.extend(payload.get(key) for key in ("Path", "path", "ItemPath", "MediaPath"))
        for key in ("Item", "Metadata", "metadata"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                candidates.extend(nested.get(candidate) for candidate in ("Path", "path", "ItemPath", "MediaPath"))

    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().replace('\\', '/').casefold()
    return ""


def _ignored_path_for_event(ev):
    return matching_prefix(_event_path(ev), WEBHOOK_IGNORED_PATH_PREFIXES)

# Lazy MediaCleanup instance (created on first event processing)
_MC = None
_MC_LOCK = threading.Lock()



def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning(f"Invalid integer for {name}={raw!r}, using default={default}")
        return default


def _env_port(name: str, default: int) -> int:
    value = _env_int(name, default)
    if value < 1 or value > 65535:
        logger.warning(
            f"Out-of-range port for {name}={value} (must be between 1 and 65535), using default={default}"
        )
        return default
    return value


def _env_int_clamped(name: str, default: int, min_value: int, max_value: int) -> int:
    value = _env_int(name, default)
    if value < min_value:
        logger.warning(
            f"Out-of-range integer for {name}={value} (must be between {min_value} and {max_value}), clamping to {min_value}"
        )
        return min_value
    if value > max_value:
        logger.warning(
            f"Out-of-range integer for {name}={value} (must be between {min_value} and {max_value}), clamping to {max_value}"
        )
        return max_value
    return value


def _resolve_listen_port(default: int = 8000) -> int:
    for name in ('PORT', 'PLEX_WEBHOOK_PORT'):
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == '':
            continue
        try:
            port = int(str(raw).strip())
        except ValueError:
            logger.warning(
                f"Invalid port for {name}={raw!r}; expected integer in 1-65535, using default={default}"
            )
            return default
        if not (1 <= port <= 65535):
            logger.warning(
                f"Invalid port for {name}={raw!r}; expected integer in 1-65535, using default={default}"
            )
            return default
        return port
    return default

# If set to 'true', webhook will attempt to run the same deletion logic as cleanarr
# Use an opt-in environment variable to avoid surprising deletions.
ENABLE_WEBHOOK_DELETIONS = os.environ.get('PLEX_WEBHOOK_ENABLE_DELETIONS', 'false').lower() in ('1','true','yes')
WEBHOOK_QUEUE_MODE = (os.environ.get('CLEANARR_WEBHOOK_QUEUE_MODE', 'direct') or 'direct').strip().lower()
WEBHOOK_QUEUE_URL = (os.environ.get('CLEANARR_WEBHOOK_QUEUE_URL') or '').strip()
WEBHOOK_QUEUE_REGION = (os.environ.get('CLEANARR_WEBHOOK_QUEUE_REGION') or '').strip()
WEBHOOK_QUEUE_ENQUEUING = _env_bool('CLEANARR_WEBHOOK_QUEUE_ENQUEUING', default=(WEBHOOK_QUEUE_MODE == 'sqs'))
WEBHOOK_QUEUE_POLLING = _env_bool('CLEANARR_WEBHOOK_QUEUE_POLLING', default=False)
WEBHOOK_QUEUE_MAX_MESSAGES = max(1, _env_int('CLEANARR_WEBHOOK_QUEUE_MAX_MESSAGES', 50))
WEBHOOK_QUEUE_WAIT_SECONDS = _env_int_clamped('CLEANARR_WEBHOOK_QUEUE_WAIT_SECONDS', 1, 0, 20)
WEBHOOK_QUEUE_VISIBILITY_TIMEOUT = _env_int_clamped('CLEANARR_WEBHOOK_QUEUE_VISIBILITY_TIMEOUT', 0, 0, 43200)
WEBHOOK_IGNORED_PATH_PREFIXES = parse_ignored_prefixes(
    os.environ.get(IGNORED_PATH_PREFIXES_ENV, '')
)
_THREADS_STARTED = False
_HEALTH_LOCK = threading.Lock()
_HEALTH_STATUS = {
    # Overall health. True means "last check succeeded".
    "ok": True,
    "initialized": False,
    "last_checked_unix": None,
    "dependencies": {
        "plex": None,
        "sonarr": None,
        "radarr": None,
        "transmission": None,
    },
}

def _get_env(*keys, default=None):
    for key in keys:
        value = os.environ.get(key)
        if value:
            return value
    return default


def household_delete_allowed(user_tags, watched_by, config=None) -> bool:
    """Exact-item household decision shared with scheduled jobs.

    ``config`` is the cleanup CONFIG mapping. Service I/O stays in the caller.
    Webhook deletion still goes through ``MediaCleanup.should_delete_media``,
    which calls the same ``decide_exact_item_delete`` helper.
    """
    config = config or {}
    return decide_exact_item_delete(
        user_tags,
        watched_by,
        policy=config.get("multi_user_delete_policy", "require_all_users"),
        primary_user=config.get("primary_user") or "",
        household_users=config.get("household_users") or set(),
    ).allowed


def _sanitize_stale_torrent_hours(value: int, default: int = 8) -> int:
    max_hours = 999999999 * 24  # timedelta.max.days * 24
    if value < 0:
        logger.warning(
            f"Ignoring negative CLEANARR_STALE_TORRENT_HOURS={value}; using default {default}"
        )
        return default
    if value > max_hours:
        logger.warning(
            f"Capping oversized CLEANARR_STALE_TORRENT_HOURS={value} to {max_hours}"
        )
        return max_hours
    return value


# Mirror cleanarr.py default CONFIG values so the webhook has the same defaults when
# instantiating MediaCleanup (these are applied only if cleanarr.CONFIG doesn't already
# provide a value — envs will overwrite after).
CLEANARR_DEFAULTS = {
    'plex': {
        'baseurl': _get_env('CLEANARR_PLEX_BASEURL', 'PLEX_URL', default='http://plex:32400'),
        'token': _get_env('CLEANARR_PLEX_TOKEN', 'PLEX_TOKEN', 'token'),
    },
    'sonarr': {
        'baseurl': _get_env('CLEANARR_SONARR_BASEURL', default='http://sonarr:8989/api/v3/'),
        'apikey': _get_env('CLEANARR_SONARR_APIKEY'),
    },
    'radarr': {
        'baseurl': _get_env('CLEANARR_RADARR_BASEURL', default='http://radarr:7878/api/v3/'),
        'apikey': _get_env('CLEANARR_RADARR_APIKEY'),
    },
    'transmission': {
        'host': _get_env('CLEANARR_TRANSMISSION_HOST', default='transmission'),
        'port': _env_port('CLEANARR_TRANSMISSION_PORT', 9091),
        'username': _get_env('CLEANARR_TRANSMISSION_USERNAME'),
        'password': _get_env('CLEANARR_TRANSMISSION_PASSWORD'),
    },
    'log_file': _get_env('CLEANARR_LOG_FILE', default='/logs/plex-cleanup.log'),
    'debug': _get_env('CLEANARR_DEBUG', default='true').lower() in ('true', '1', 'yes'),
    'stale_torrent_hours': _sanitize_stale_torrent_hours(_env_int('CLEANARR_STALE_TORRENT_HOURS', 8), 8),
    'dry_run': _get_env('CLEANARR_DRY_RUN', default='false').lower() in ('true', '1', 'yes'),
    'dry_run_report_dir': _get_env('CLEANARR_DRY_RUN_REPORT_DIR', default=DEFAULT_DRY_RUN_REPORT_DIR),
}

# ntfy/health-check configuration
NTFY_ENABLE = os.environ.get('NTFY_ENABLE', 'false').lower() in ('1', 'true', 'yes')
NTFY_BASEURL = (os.environ.get('CLEANARR_NTFY_BASEURL') or os.environ.get('CLEANARR_NTFY_URL') or 'https://ntfy.sh').rstrip('/')
NTFY_TOPIC = os.environ.get('CLEANARR_NTFY_TOPIC') or os.environ.get('NTFY_TOPIC', '')
NTFY_URL = os.environ.get('NTFY_URL') or (f"{NTFY_BASEURL}/{NTFY_TOPIC}" if NTFY_TOPIC else NTFY_BASEURL)
NTFY_TOKEN = os.environ.get('CLEANARR_NTFY_TOKEN') or os.environ.get('NTFY_TOKEN')
NTFY_HEALTH_INTERVAL = _env_int('NTFY_HEALTH_INTERVAL', 60)
NTFY_COOLDOWN = _env_int('NTFY_COOLDOWN', 3600)

# Target Plex configuration for cross-instance sync
TARGET_PLEX_BASEURL = os.environ.get('TARGET_PLEX_BASEURL')
TARGET_PLEX_TOKEN = os.environ.get('TARGET_PLEX_TOKEN')
TARGET_PLEX_USER_TOKENS_JSON = os.environ.get('TARGET_PLEX_USER_TOKENS_JSON', '')
PLEX_SYNC_REQUIRE_USER_MATCH = os.environ.get('PLEX_SYNC_REQUIRE_USER_MATCH', 'true').lower() in ('1', 'true', 'yes')
STRICT_MONOTONIC_WATCH_SYNC = os.environ.get('PLEX_SYNC_STRICT_MONOTONIC', 'true').lower() in ('1', 'true', 'yes')
SYNC_PROGRESS_EVENTS = os.environ.get('PLEX_SYNC_PROGRESS_EVENTS', 'false').lower() in ('1', 'true', 'yes')
SYNC_PROGRESS_MIN_ADVANCE_MS = _env_int('PLEX_SYNC_PROGRESS_MIN_ADVANCE_MS', 15000)
WEBHOOK_SECRET = os.environ.get('WEBHOOK_SECRET')
WEBHOOK_SECRET_PREVIOUS = os.environ.get('WEBHOOK_SECRET_PREVIOUS')
JELLYFIN_WEBHOOK_SECRET = os.environ.get('JELLYFIN_WEBHOOK_SECRET')
JELLYFIN_WEBHOOK_SECRET_PREVIOUS = os.environ.get('JELLYFIN_WEBHOOK_SECRET_PREVIOUS')
EMBY_WEBHOOK_SECRET = os.environ.get('EMBY_WEBHOOK_SECRET')
EMBY_WEBHOOK_SECRET_PREVIOUS = os.environ.get('EMBY_WEBHOOK_SECRET_PREVIOUS')
_TARGET_PLEX = None
_TARGET_PLEX_BY_TOKEN = {}
_TARGET_PLEX_OWNER_KEYS_BY_TOKEN = {}
_TARGET_PLEX_LOCK = threading.Lock()


def _normalize_user_key(value: str) -> str:
    return (value or "").strip().lower()


def _normalize_url_key(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
        if port:
            return f"{host}:{port}"
        return host
    except Exception:
        return raw.strip().lower()


def _parse_user_token_overrides(raw: str):
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        logger.warning("Failed to parse TARGET_PLEX_USER_TOKENS_JSON; expected object JSON")
        return {}
    if not isinstance(parsed, dict):
        logger.warning("TARGET_PLEX_USER_TOKENS_JSON must be a JSON object of {username: token}")
        return {}
    normalized = {}
    for user, token in parsed.items():
        user_key = _normalize_user_key(user)
        token_val = (str(token).strip() if token is not None else "")
        if user_key and token_val:
            normalized[user_key] = token_val
    return normalized


TARGET_PLEX_USER_TOKENS = _parse_user_token_overrides(TARGET_PLEX_USER_TOKENS_JSON)

# Track per-service auth state and last notify to avoid spam
_AUTH_STATE = {
    'radarr': True,
    'sonarr': True,
    'transmission': True,
}
_AUTH_LAST_NOTIFY = {
    'radarr': 0.0,
    'sonarr': 0.0,
    'transmission': 0.0,
}

_SQS_CLIENT = None
_SQS_CLIENT_LOCK = threading.Lock()
_SQS_IMPORT_FAILED = False


def _send_ntfy(message: str, title: str = 'cleanarr-webhook', priority: str = 'default'):
    """Send an ntfy notification if configured."""
    if not NTFY_ENABLE:
        logger.debug('ntfy not enabled; skipping notification')
        return False
    if not NTFY_URL:
        logger.debug('ntfy URL not configured; skipping notification')
        return False
    try:
        logger.info(f'ntfy: sending notification: {title} - {message[:80]}...')
        headers = {
            "Title": title,
            "Priority": priority,
        }
        if NTFY_TOKEN:
            headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
        
        resp = requests.post(NTFY_URL, data=message.encode('utf-8'), headers=headers, timeout=10)
        if resp.status_code == 200:
            logger.info('ntfy: notification sent OK')
            return True
        else:
            logger.warning(f'ntfy: notification failed: {resp.status_code} {resp.text[:160]}')
            return False
    except Exception:
        logger.exception('Error sending ntfy notification')
        return False


def _get_media_cleanup():
    """Lazily import and instantiate MediaCleanup from cleanarr.py

    Returns None if instantiation fails.
    """
    global _MC
    if _MC is not None:
        return _MC
    with _MC_LOCK:
        if _MC is not None:
            return _MC
        try:
            from cleanarr.cleanup import MediaCleanup
            _MC = MediaCleanup()
            if hasattr(_MC.plex, "_session"):
                _MC.plex._session.verify = False
            return _MC
        except SystemExit as se:
            # MediaCleanup may call sys.exit() on fatal init errors; don't let that kill the webhook
            logger.exception("MediaCleanup attempted to exit during initialization (connection error); webhook will remain running but deletions disabled")
            _send_ntfy(f"Cleanarr initialization failed: connection error ({se})", title="Cleanarr: Initialization Failed", priority="high")
            return None
        except BaseException as be:
            logger.exception("Failed to initialize MediaCleanup for webhook-driven deletions")
            _send_ntfy(f"Cleanarr initialization failed: {be}", title="Cleanarr: Initialization Failed", priority="high")
            return None


def _health_monitor():
    """Background thread that checks dependencies and notifies on state change."""
    last_state_ok = True
    last_notify = 0
    logger.info(f"Health monitor started; interval={NTFY_HEALTH_INTERVAL}s cooldown={NTFY_COOLDOWN}s, deletions={'on' if ENABLE_WEBHOOK_DELETIONS else 'off'}")
    while True:
        try:
            ok = True
            plex_ok = None
            sonarr_ok = None
            radarr_ok = None
            transmission_ok = None
            # If deletions are enabled, check MediaCleanup can initialize and Plex is reachable
            if ENABLE_WEBHOOK_DELETIONS:
                mc = _get_media_cleanup()
                if not mc:
                    ok = False
                else:
                    try:
                        # Quick Plex call to ensure server responds
                        mc.plex.myPlexAccount()
                        plex_ok = True
                    except Exception:
                        logger.exception('Plex health check failed')
                        plex_ok = False
                        ok = False

                    # Auth checks for Sonarr/Radarr/Transmission; send ntfy on 401
                    try:
                        from cleanarr import cleanup as _carr
                        base_r = _carr.CONFIG.get('radarr', {}).get('baseurl')
                        key_r = _carr.CONFIG.get('radarr', {}).get('apikey')
                        base_s = _carr.CONFIG.get('sonarr', {}).get('baseurl')
                        key_s = _carr.CONFIG.get('sonarr', {}).get('apikey')
                        logger.info(f"Health: endpoints: radarr={bool(base_r)} sonarr={bool(base_s)}; key lens: r={len(key_r or '')} s={len(key_s or '')}")

                        # If these APIs are behind Cloudflare Access, include the service-token headers.
                        cf_id = os.environ.get("CF_ACCESS_CLIENT_ID")
                        cf_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
                        cf_headers = {}
                        if cf_id and cf_secret:
                            cf_headers = {
                                "CF-Access-Client-Id": cf_id,
                                "CF-Access-Client-Secret": cf_secret,
                            }

                        # Radarr
                        if base_r and key_r:
                            try:
                                headers = {"X-Api-Key": key_r}
                                headers.update(cf_headers)
                                r = requests.get(base_r.rstrip('/') + '/system/status', headers=headers, timeout=10)
                                ct = (r.headers.get('content-type') or '').lower()
                                auth_ok = (r.status_code == 200 and 'json' in ct)
                                if r.status_code == 401:
                                    logger.info('Health: Radarr returned 401 Unauthorized')
                                elif not auth_ok:
                                    logger.info(f'Health: Radarr unexpected response: status={r.status_code} content_type={ct}')
                                radarr_ok = auth_ok
                            except Exception:
                                # Don't alert on generic network errors here, but report it in /healthz.
                                auth_ok = True
                                radarr_ok = False
                            _maybe_notify_auth_change('radarr', auth_ok)

                        # Sonarr
                        if base_s and key_s:
                            try:
                                headers = {"X-Api-Key": key_s}
                                headers.update(cf_headers)
                                r = requests.get(base_s.rstrip('/') + '/system/status', headers=headers, timeout=10)
                                ct = (r.headers.get('content-type') or '').lower()
                                auth_ok = (r.status_code == 200 and 'json' in ct)
                                if r.status_code == 401:
                                    logger.info('Health: Sonarr returned 401 Unauthorized')
                                elif not auth_ok:
                                    logger.info(f'Health: Sonarr unexpected response: status={r.status_code} content_type={ct}')
                                sonarr_ok = auth_ok
                            except Exception:
                                auth_ok = True
                                sonarr_ok = False
                            _maybe_notify_auth_change('sonarr', auth_ok)

                        # Transmission
                        try:
                            # Transmission is optional (e.g., Cloud Run can't reach the cluster network).
                            if getattr(mc, "transmission", None) is None:
                                auth_ok = True
                            else:
                                mc.transmission.session_stats()
                                auth_ok = True
                        except Exception as te:
                            auth_ok = ('401' not in str(te))
                            if not auth_ok:
                                logger.info('Health: Transmission returned 401 Unauthorized')
                        transmission_ok = auth_ok
                        _maybe_notify_auth_change('transmission', auth_ok)
                    except Exception:
                        logger.debug('Auth check loop error', exc_info=True)

            with _HEALTH_LOCK:
                _HEALTH_STATUS["ok"] = bool(ok)
                _HEALTH_STATUS["initialized"] = True
                _HEALTH_STATUS["last_checked_unix"] = int(time.time())
                deps = _HEALTH_STATUS.setdefault("dependencies", {})
                deps["plex"] = plex_ok
                deps["sonarr"] = sonarr_ok
                deps["radarr"] = radarr_ok
                deps["transmission"] = transmission_ok

            # If state changed to unhealthy, notify (respect cooldown)
            now = time.time()
            if not ok and last_state_ok:
                if now - last_notify > NTFY_COOLDOWN:
                    _send_ntfy('cleanarr-webhook detected dependency failure or Plex inaccessible', 'cleanarr-webhook: UNHEALTHY')
                    last_notify = now
                last_state_ok = False
            elif ok and not last_state_ok:
                # recovered
                if now - last_notify > 10:
                    _send_ntfy('cleanarr-webhook recovered and dependencies are reachable', 'cleanarr-webhook: RECOVERED')
                    last_notify = now
                last_state_ok = True
        except Exception:
            logger.exception('Health monitor loop error')
        time.sleep(max(5, NTFY_HEALTH_INTERVAL))


# (Thread start moved to bottom after all function definitions to avoid race with forward refs)

# Ensure health monitor starts even if __main__ block runs before bottom-of-file code
try:
    if (NTFY_ENABLE or ENABLE_WEBHOOK_DELETIONS) and not globals().get('_THREADS_STARTED', False):
        threading.Thread(target=_health_monitor, daemon=True).start()
        _THREADS_STARTED = True
        logger.info('Health monitor thread started (early)')
except Exception:
    logger.exception('Failed to start early health monitor thread')


def _append_event(ev: dict):
    ev_to_store = redact_sensitive_data(ev)
    events_dir = os.path.dirname(EVENTS_FILE)
    if events_dir:
        os.makedirs(events_dir, exist_ok=True)
    # Store JSON array lines; append entries separated by newlines for easy streaming
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev_to_store, default=str, ensure_ascii=False) + "\n")


def _record_webhook_decision(
    *,
    reason_code,
    media_type,
    media_title,
    reason,
    details=None,
):
    details = dict(details or {})
    payload = DECISION_REPORTER.emit(
        reason_code=reason_code,
        media_type=media_type,
        media_title=media_title,
        reason=reason,
        details=details,
    )
    if _is_dry_run():
        collector = _get_current_dry_run_collector()
        with _DRY_RUN_LOCK:
            collector.add_decision(payload)
            _write_dry_run_report_artifacts(collector=collector)
    return payload


def _queue_mode_is_sqs() -> bool:
    return WEBHOOK_QUEUE_MODE == 'sqs'


def _queue_enqueuing_enabled() -> bool:
    return _queue_mode_is_sqs() and WEBHOOK_QUEUE_ENQUEUING and bool(WEBHOOK_QUEUE_URL)


def _queue_polling_enabled() -> bool:
    return _queue_mode_is_sqs() and WEBHOOK_QUEUE_POLLING and bool(WEBHOOK_QUEUE_URL)


def _get_sqs_client():
    global _SQS_CLIENT
    global _SQS_IMPORT_FAILED
    if _SQS_CLIENT is not None:
        return _SQS_CLIENT
    if _SQS_IMPORT_FAILED:
        return None

    with _SQS_CLIENT_LOCK:
        if _SQS_CLIENT is not None:
            return _SQS_CLIENT
        if _SQS_IMPORT_FAILED:
            return None

        try:
            import boto3
        except Exception:
            _SQS_IMPORT_FAILED = True
            logger.exception('SQS mode requested but boto3 is unavailable')
            return None

        try:
            kwargs = {}
            if WEBHOOK_QUEUE_REGION:
                kwargs['region_name'] = WEBHOOK_QUEUE_REGION
            _SQS_CLIENT = boto3.client('sqs', **kwargs)
            return _SQS_CLIENT
        except Exception:
            logger.exception('Failed to initialize SQS client')
            return None


def _enqueue_webhook_event(ev: dict) -> bool:
    client = _get_sqs_client()
    if client is None:
        logger.warning('SQS enqueue is enabled but SQS client is unavailable; using direct handling for this event')
        return False

    try:
        message_body = json.dumps(ev, default=str, ensure_ascii=False)
        client.send_message(
            QueueUrl=WEBHOOK_QUEUE_URL,
            MessageBody=message_body,
        )
        return True
    except Exception:
        logger.exception('Failed to enqueue webhook event to SQS; using direct handling for this event')
        return False


def _is_played_to_completion(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    playback = payload.get("PlaybackInfo") or payload.get("Playback")
    candidates = []
    if isinstance(playback, dict):
        candidates.append(playback.get("PlayedToCompletion"))
    candidates.append(payload.get("PlayedToCompletion"))
    nested = payload.get("payload")
    if isinstance(nested, dict):
        nested_playback = nested.get("PlaybackInfo") or nested.get("Playback")
        if isinstance(nested_playback, dict):
            candidates.append(nested_playback.get("PlayedToCompletion"))
        candidates.append(nested.get("PlayedToCompletion"))
    for val in candidates:
        if val is True:
            return True
        if isinstance(val, str) and val.strip().lower() in ("true", "1"):
            return True
        if val == 1 and not isinstance(val, bool):
            return True
    return False


def _compute_event_flags(ev: dict):
    evt = (ev.get('event') or '').lower() if ev.get('event') else ''
    act = (ev.get('action') or '').lower() if ev.get('action') else ''

    is_finished = False
    is_removed = False

    payload = ev.get('payload') if isinstance(ev.get('payload'), dict) else ev
    played_to_completion = _is_played_to_completion(payload)

    # Only treat explicit watched events as finished.
    # Do not infer watched state from media.play/media.stop to avoid accidental promotion.
    # Also support Tautulli 'mark_watched' action.
    if (
        evt in ('media.scrobble', 'itemmarkplayed', 'item.markplayed', 'item.markwatched', 'library.markplayed')
        or act == 'mark_watched'
    ):
        is_finished = True
    elif evt in ('playbackstop', 'playbackstopped', 'playback.stop', 'playback.stopped'):
        is_finished = played_to_completion
    elif evt == 'library.remove':
        is_removed = True

    is_paused = evt in ('media.pause', 'playbackpaused', 'playback.pause', 'playback.paused')
    is_stopped = evt in ('media.stop', 'playbackstop', 'playbackstopped', 'playback.stop', 'playback.stopped')

    ev['finished'] = bool(is_finished)
    ev['removed'] = bool(is_removed)
    ev['paused'] = is_paused
    ev['stopped'] = is_stopped

    return evt, act, is_finished, is_removed, is_paused, is_stopped


def _safe_webhook_log_value(value, fallback="unknown"):
    """Keep webhook log labels bounded and free of control characters."""
    normalized = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(value or fallback)).strip("_")
    return normalized[:80] or fallback


def _log_webhook_cleanup_outcome(ev, media_type, outcome, reason="operation_result"):
    logger.info(
        "Webhook cleanup outcome: "
        f"platform='{_safe_webhook_log_value(ev.get('platform'))}' "
        f"event='{_safe_webhook_log_value(ev.get('event'))}' "
        f"queue_message_id='{_safe_webhook_log_value(ev.get('queue_message_id'), 'direct')}' "
        f"media_type='{_safe_webhook_log_value(media_type)}' outcome='{outcome}' "
        f"reason='{_safe_webhook_log_value(reason)}'"
    )


def _process_webhook_event_actions(ev: dict, async_mode: bool = True, force_deletions: bool = False):
    ignored_path = _ignored_path_for_event(ev)
    if ignored_path:
        metadata = ev.get("metadata") or {}
        media_type = (metadata.get("type") or "unknown").lower()
        media_title = (
            metadata.get("title")
            or metadata.get("parentTitle")
            or metadata.get("grandparentTitle")
            or "webhook-event"
        )
        logger.info(f"Ignoring webhook event from protected path prefix {ignored_path}")
        _record_webhook_decision(
            reason_code="skip",
            media_type=media_type,
            media_title=media_title,
            reason="ignored_path",
            details={"path_prefix": ignored_path},
        )
        return {
            'actionable': False,
            'recorded': False,
            'ignored': True,
            'reason': 'ignored_path',
            'path_prefix': ignored_path,
        }

    evt, act, is_finished, is_removed, is_paused, is_stopped = _compute_event_flags(ev)
    platform = _safe_webhook_log_value(ev.get("platform"))
    event_name = _safe_webhook_log_value(evt)
    action_name = _safe_webhook_log_value(act, "none")
    queue_message_id = _safe_webhook_log_value(ev.get("queue_message_id"), "direct")

    logger.info(
        f"Webhook received: event='{event_name}', action='{action_name}', is_finished={is_finished}, is_removed={is_removed}, is_paused={is_paused}, is_stopped={is_stopped}, platform='{platform}', queue_message_id='{queue_message_id}'"
    )

    actionable = bool(is_finished or is_removed or is_paused or is_stopped)
    recorded = bool(is_finished or is_removed)
    metadata = ev.get("metadata") or {}
    media_type = (metadata.get("type") or "unknown").lower()
    media_title = (
        metadata.get("title")
        or metadata.get("parentTitle")
        or metadata.get("grandparentTitle")
        or "webhook-event"
    )

    if not actionable:
        _record_webhook_decision(
            reason_code="skip",
            media_type=media_type,
            media_title=media_title,
            reason="event_not_actionable",
            details={"event": evt, "action": act},
        )

    if recorded:
        _append_event(ev)

    deletions_enabled = ENABLE_WEBHOOK_DELETIONS or force_deletions
    cleanup_requested = bool(is_finished or is_removed)
    cleanup_context = (
        f"platform='{platform}' event='{event_name}' "
        f"queue_message_id='{queue_message_id}'"
    )

    if not cleanup_requested:
        reason = "playback_not_completed" if is_stopped else "event_not_cleanup_trigger"
        logger.info(
            f"Webhook cleanup decision: {cleanup_context} outcome='not_run' reason='{reason}'"
        )
    elif not deletions_enabled:
        logger.info(
            f"Webhook cleanup decision: {cleanup_context} outcome='not_run' reason='webhook_deletions_disabled'"
        )
    else:
        logger.info(
            f"Webhook cleanup decision: {cleanup_context} outcome='started' reason='finished_or_removed_event'"
        )

    if deletions_enabled and cleanup_requested:
        try:
            if async_mode:
                if is_finished:
                    threading.Thread(target=_background_process_finished, args=(ev,), daemon=True).start()
                elif is_removed:
                    threading.Thread(target=_background_process_removed, args=(ev,), daemon=True).start()
                processing_status = "dispatched"
            else:
                if is_finished:
                    _background_process_finished(ev)
                elif is_removed:
                    _background_process_removed(ev)
                processing_status = "completed"
            logger.info(
                f"Webhook cleanup processing: {cleanup_context} status='{processing_status}'"
            )
        except Exception:
            logger.exception("Failed to process webhook deletion action")
            logger.error(
                f"Webhook cleanup processing: {cleanup_context} status='failed'"
            )
            _record_webhook_decision(
                reason_code="error",
                media_type=media_type,
                media_title=media_title,
                reason="deletion_processing_error",
                details={"event": evt, "error": "failed_to_spawn_or_run_deletion"},
            )
            if not async_mode:
                raise

    # Sync watch/progress state to target Plex if configured.
    # Progress sync uses pause/stop events and is monotonic; watched sync uses scrobble only.
    if TARGET_PLEX_BASEURL and (is_finished or is_paused or is_stopped):
        try:
            if async_mode:
                threading.Thread(target=_background_sync_watch_state, args=(ev,), daemon=True).start()
            else:
                _background_sync_watch_state(ev)
        except Exception:
            logger.exception("Failed to process webhook sync action")

    return {
        'actionable': actionable,
        'recorded': recorded,
        'event': evt,
        'action': act,
        'finished': is_finished,
        'removed': is_removed,
        'paused': is_paused,
        'stopped': is_stopped,
    }


def process_sqs_queue_messages(max_messages: int | None = None, force_deletions: bool = False):
    """Poll and process queued webhook events.

    Returns a summary dictionary suitable for logging and diagnostics.
    """
    summary = {
        'enabled': False,
        'queue_mode': WEBHOOK_QUEUE_MODE,
        'received': 0,
        'processed': 0,
        'deleted': 0,
        'failed': 0,
        'reason': '',
    }

    if not _queue_polling_enabled():
        summary['reason'] = 'queue polling disabled'
        return summary

    client = _get_sqs_client()
    if client is None:
        summary['reason'] = 'sqs client unavailable'
        return summary

    summary['enabled'] = True

    budget = max_messages if max_messages is not None else WEBHOOK_QUEUE_MAX_MESSAGES
    budget = max(1, int(budget))

    sqs_collector = DryRunReportCollector(component="sqs", mode="dry-run")
    token = _CURRENT_DRY_RUN_COLLECTOR.set(sqs_collector)
    try:
        while (summary['processed'] + summary['failed']) < budget:
            remaining = budget - (summary['processed'] + summary['failed'])
            batch_size = min(10, remaining)

            receive_args = {
                'QueueUrl': WEBHOOK_QUEUE_URL,
                'MaxNumberOfMessages': batch_size,
                'WaitTimeSeconds': WEBHOOK_QUEUE_WAIT_SECONDS,
            }
            if WEBHOOK_QUEUE_VISIBILITY_TIMEOUT > 0:
                receive_args['VisibilityTimeout'] = WEBHOOK_QUEUE_VISIBILITY_TIMEOUT

            response = client.receive_message(**receive_args)
            messages = response.get('Messages') or []
            if not messages:
                break

            summary['received'] += len(messages)

            for message in messages:
                try:
                    _process_sqs_message(message, force_deletions=force_deletions)
                    summary['processed'] += 1
                    receipt_handle = message.get('ReceiptHandle')
                    if receipt_handle:
                        client.delete_message(QueueUrl=WEBHOOK_QUEUE_URL, ReceiptHandle=receipt_handle)
                        summary['deleted'] += 1
                except Exception:
                    summary['failed'] += 1
                    logger.exception('Failed to process queued webhook event')
    finally:
        if _is_dry_run():
            _write_dry_run_report_artifacts(collector=sqs_collector)
        _CURRENT_DRY_RUN_COLLECTOR.reset(token)

    return summary


def _process_sqs_message(message: dict, force_deletions: bool = False):
    body = message.get('Body') or message.get('body') or '{}'
    parsed = json.loads(body)
    if isinstance(parsed, dict) and isinstance(parsed.get('webhook_event'), dict):
        parsed = parsed['webhook_event']
    if not isinstance(parsed, dict):
        raise ValueError('SQS message body must be a JSON object')

    parsed.setdefault('queue_message_id', message.get('MessageId') or message.get('messageId'))
    _process_webhook_event_actions(parsed, async_mode=False, force_deletions=force_deletions)
    return parsed


def process_sqs_event_records(records, force_deletions: bool = False):
    """Process SQS event source mapping records delivered to Lambda."""
    summary = {
        'enabled': True,
        'queue_mode': WEBHOOK_QUEUE_MODE,
        'received': 0,
        'processed': 0,
        'deleted': 0,
        'failed': 0,
        'failed_message_ids': [],
        'reason': '',
    }

    sqs_collector = DryRunReportCollector(component="sqs", mode="dry-run")
    token = _CURRENT_DRY_RUN_COLLECTOR.set(sqs_collector)
    try:
        for record in records or []:
            summary['received'] += 1
            try:
                _process_sqs_message(record, force_deletions=force_deletions)
                summary['processed'] += 1
            except Exception:
                summary['failed'] += 1
                message_id = record.get('messageId') or record.get('MessageId')
                if message_id:
                    summary['failed_message_ids'].append(str(message_id))
                logger.exception('Failed to process event source mapping SQS record')
    finally:
        if _is_dry_run():
            _write_dry_run_report_artifacts(collector=sqs_collector)
        _CURRENT_DRY_RUN_COLLECTOR.reset(token)

    return summary


# Start background threads (health monitor) after all definitions to avoid NameError race
def _resolve_platform_user(platform: str, user_name: str) -> str:
    """Map a platform username to a canonical Cleanarr user via CLEANARR_USER_ALIASES_JSON."""
    if not user_name:
        return user_name
    aliases_raw = os.environ.get("CLEANARR_USER_ALIASES_JSON", "")
    if not aliases_raw:
        return user_name
    try:
        aliases = json.loads(aliases_raw)
        search_val = str(user_name).strip().lower()
        for ck, platforms in aliases.items():
            if isinstance(platforms, dict) and str(platforms.get(platform) or "").strip().lower() == search_val:
                return ck
            if not isinstance(platforms, dict) and str(platforms).strip().lower() == search_val:
                return ck
    except Exception:
        pass
    return user_name


def _request_json_object():
    """Parse the request body as JSON regardless of its Content-Type.

    The Jellyfin webhook plugin posts its JSON template as ``text/plain``
    unless a Content-Type header is configured on the destination, and
    ``request.get_json`` ignores bodies that are not labelled as JSON.
    Returns the parsed value, or None when the body is not valid JSON.
    """
    payload = request.get_json(silent=True)
    if payload is not None:
        return payload
    raw = request.get_data(cache=True, as_text=False) or b""
    if not raw.strip():
        return None
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None


@APP.route("/emby/webhook", methods=["POST"])

@APP.route("/emby/webhook", methods=["POST"])
def emby_webhook():
    """Receive Emby native or plugin-style notification webhooks.

    Event mapping (see cleanarr.emby_client.compute_emby_event_flags):
    - finished: item.markplayed / item.markwatched, plugin ItemMarkPlayed,
      UserDataSaved, and playback.stop when PlayedToCompletion is true
    - stopped: playback.stop / PlaybackStopped
    - paused: playback.pause / PlaybackPaused
    """
    if EMBY_WEBHOOK_SECRET or EMBY_WEBHOOK_SECRET_PREVIOUS:
        token_val = (
            request.headers.get("X-Cleanarr-Webhook-Token")
            or request.headers.get("X-Webhook-Token")
            or request.headers.get("X-Emby-Token")
            or request.args.get("token")
        )
        token_ok = (
            token_val == EMBY_WEBHOOK_SECRET
            or (
                EMBY_WEBHOOK_SECRET_PREVIOUS
                and token_val == EMBY_WEBHOOK_SECRET_PREVIOUS
            )
        )
        if not token_ok:
            logger.warning(
                f"Unauthorized Emby webhook attempt from {request.remote_addr}"
            )
            return jsonify({"status": "error", "message": "Unauthorized"}), 401

    logger.info(
        f"Received Emby request: {request.method} {request.path} from {request.remote_addr} content_type={request.content_type}"
    )

    _start_background_threads()
    payload = _request_json_object()
    if not isinstance(payload, dict):
        logger.warning(
            f"Rejected {request.path}: body is not a JSON object "
            f"(content_type={request.content_type}, bytes={request.content_length})"
        )
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    from cleanarr.emby_client import map_emby_webhook_payload

    raw_user = ""
    user_obj = payload.get("User")
    if isinstance(user_obj, dict):
        raw_user = user_obj.get("Name") or ""
    if not raw_user:
        raw_user = (
            payload.get("NotificationUsername")
            or payload.get("UserName")
            or payload.get("UserId")
            or ""
        )
    canonical_user = _resolve_platform_user("emby", raw_user)

    logger.info(f"Emby payload: {json.dumps(payload)}")
    ev = map_emby_webhook_payload(
        payload,
        remote_addr=request.remote_addr or "",
        method=request.method,
        canonical_user=canonical_user,
    )
    ev["received_at"] = datetime.datetime.utcnow().isoformat() + "Z"

    actionable = bool(ev.get("actionable"))
    recorded = bool(ev.get("recorded") or ev.get("finished"))

    if actionable and _queue_enqueuing_enabled():
        if _enqueue_webhook_event(ev):
            return jsonify({"status": "ok", "queued": True})

    _process_webhook_event_actions(ev, async_mode=True, force_deletions=False)
    return jsonify({"status": "ok", "recorded": recorded})

def _start_background_threads():
    try:
        global _THREADS_STARTED
        if _THREADS_STARTED:
            return
        if NTFY_ENABLE or ENABLE_WEBHOOK_DELETIONS:
            threading.Thread(target=_health_monitor, daemon=True).start()
            _THREADS_STARTED = True
    except Exception:
        logger.exception('Failed to start health monitor thread')

def _extract_source_server_keys(payload):
    keys = set()
    if not isinstance(payload, dict):
        return keys
    server = payload.get('Server') or payload.get('server') or {}
    if isinstance(server, dict):
        for k in ('uuid', 'machineIdentifier', 'identifier', 'title', 'name'):
            v = server.get(k)
            if v:
                keys.add(str(v).strip().lower())
    return keys


def _extract_target_server_keys(target_plex):
    keys = set()
    if target_plex is None:
        return keys
    for attr in ('machineIdentifier', 'identifier', 'uuid', 'friendlyName'):
        v = getattr(target_plex, attr, None)
        if v:
            keys.add(str(v).strip().lower())
    return keys


def _get_target_plex(token: str):
    """Lazily initialize and cache target Plex clients by token."""
    if not TARGET_PLEX_BASEURL or not token:
        return None
    if token in _TARGET_PLEX_BY_TOKEN:
        return _TARGET_PLEX_BY_TOKEN[token]
    with _TARGET_PLEX_LOCK:
        if token in _TARGET_PLEX_BY_TOKEN:
            return _TARGET_PLEX_BY_TOKEN[token]
        try:
            from plexapi.server import PlexServer
            session = requests.Session()
            session.verify = False
            client = PlexServer(TARGET_PLEX_BASEURL, token, session=session)
            _TARGET_PLEX_BY_TOKEN[token] = client

            account = client.myPlexAccount()
            owner_keys = set()
            if account is not None:
                owner_keys.add(_normalize_user_key(getattr(account, "username", None)))
                owner_keys.add(_normalize_user_key(getattr(account, "title", None)))
                owner_keys.add(_normalize_user_key(getattr(account, "email", None)))
            owner_keys.discard("")
            _TARGET_PLEX_OWNER_KEYS_BY_TOKEN[token] = owner_keys

            logger.info(f"Connected to target Plex server: {client.friendlyName}")
            return client
        except Exception:
            logger.exception("Failed to connect to target Plex server")
            return None


def _get_target_plex_for_user(event_user_title: str):
    """Get target Plex client/token only when it belongs to the same user."""
    event_user_key = _normalize_user_key(event_user_title)
    token = TARGET_PLEX_TOKEN
    if event_user_key and TARGET_PLEX_USER_TOKENS.get(event_user_key):
        token = TARGET_PLEX_USER_TOKENS[event_user_key]

    client = _get_target_plex(token)
    if not client:
        return None, None

    if not PLEX_SYNC_REQUIRE_USER_MATCH:
        return client, token

    if not event_user_key:
        logger.info("Skipping sync: webhook event did not include a user and same-user sync is required")
        return None, None

    owner_keys = _TARGET_PLEX_OWNER_KEYS_BY_TOKEN.get(token) or set()
    if event_user_key not in owner_keys:
        logger.info(
            f"Skipping sync for user '{event_user_title}': target token owner mismatch ({sorted(owner_keys)})"
        )
        return None, None

    return client, token

@APP.route("/healthz", methods=["GET"])
def healthz():
    # Don't require WEBHOOK_SECRET here; this is for probes/monitoring.
    _start_background_threads()
    with _HEALTH_LOCK:
        status = {
            "ok": bool(_HEALTH_STATUS.get("ok", True)),
            "initialized": bool(_HEALTH_STATUS.get("initialized", False)),
            "last_checked_unix": _HEALTH_STATUS.get("last_checked_unix"),
            "dependencies": dict(_HEALTH_STATUS.get("dependencies") or {}),
            "queue": {
                "mode": WEBHOOK_QUEUE_MODE,
                "enqueuing": bool(_queue_enqueuing_enabled()),
                "polling": bool(_queue_polling_enabled()),
                "configured": bool(WEBHOOK_QUEUE_URL),
            },
        }
    # If the monitor hasn't run yet, treat as OK so we don't flap on startup.
    http_status = 200 if status["ok"] or not status["initialized"] else 500
    return jsonify(status), http_status

@APP.route("/jellyfin/webhook", methods=["POST"])
def jellyfin_webhook():
    raw_body = request.get_data(cache=True, as_text=False) or b""
    accepted, auth_reason = verify_from_http(
        secrets=(JELLYFIN_WEBHOOK_SECRET, JELLYFIN_WEBHOOK_SECRET_PREVIOUS),
        headers=request.headers,
        query_token=request.args.get("token"),
        body=raw_body,
    )
    if not accepted:
        logger.warning(
            f"Unauthorized Jellyfin webhook attempt from {request.remote_addr} reason={auth_reason}"
        )
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    logger.info(
        f"Received Jellyfin request: {request.method} {request.path} from {request.remote_addr} content_type={request.content_type}"
    )
    
    _start_background_threads()
    payload = _request_json_object()
    if not isinstance(payload, dict):
        logger.warning(
            f"Rejected {request.path}: body is not a JSON object "
            f"(content_type={request.content_type}, bytes={request.content_length})"
        )
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    event_name = payload.get("NotificationType") or ""
    user_name = payload.get("NotificationUsername") or payload.get("UserId") or ""
    
    # Resolve canonical user
    canonical_user = user_name
    aliases_raw = os.environ.get("CLEANARR_USER_ALIASES_JSON", "")
    if aliases_raw:
        try:
            aliases = json.loads(aliases_raw)
            search_val = str(user_name).strip().lower()
            for ck, platforms in aliases.items():
                if isinstance(platforms, dict) and str(platforms.get("jellyfin") or "").strip().lower() == search_val:
                    canonical_user = ck
                    break
        except Exception:
            pass

    # Map to internal format without logging the raw payload, which may include
    # user identifiers, media titles, paths, and other private metadata.
    mtype = (payload.get("ItemType") or "").lower()
    provider_ids = {str(k).lower(): v for k, v in (payload.get("ProviderIds") or {}).items() if v}
    guid = None
    if provider_ids.get("imdb"):
        guid = f"imdb://{provider_ids['imdb']}"
    elif provider_ids.get("tmdb"):
        guid = f"tmdb://{provider_ids['tmdb']}"

    ev = {
        "received_at": datetime.datetime.utcnow().isoformat() + "Z",
        "remote_addr": request.remote_addr,
        "method": request.method,
        "platform": "jellyfin",
        "event": event_name,
        "payload": payload,
        "account": {
            "id": payload.get("UserId"),
            "title": canonical_user,
        },
        "metadata": {
            "guid": guid,
            "title": html.unescape(payload.get("ItemName") or payload.get("Name") or ""),
            "type": "episode" if mtype in ("episode", "series") else "movie" if mtype == "movie" else mtype,
            "index": first_present(payload.get("IndexNumber"), payload.get("EpisodeNumber")),
            "parentIndex": first_present(payload.get("ParentIndexNumber"), payload.get("SeasonNumber")),
            "year": first_present(payload.get("Year"), payload.get("ProductionYear")),
            "parentTitle": html.unescape(payload.get("SeriesName") or ""),
            "grandparentTitle": html.unescape(payload.get("SeriesName") or ""),
            "path": payload.get("Path") or payload.get("path") or payload.get("ItemPath") or payload.get("MediaPath") or "",
            "item_id": payload.get("ItemId"),
        }
    }

    # Compute flags for Jellyfin
    evt_lower = event_name.lower()
    is_finished = evt_lower == "itemmarkplayed" or (
        evt_lower in ("playbackstop", "playbackstopped") and _is_played_to_completion(payload)
    )
    is_paused = evt_lower == "playbackpaused"
    is_stopped = evt_lower in ("playbackstop", "playbackstopped")
    
    ev["finished"] = is_finished
    ev["removed"] = False
    ev["paused"] = is_paused
    ev["stopped"] = is_stopped

    ignored_path = _ignored_path_for_event(ev)
    if ignored_path:
        logger.info(f"Ignoring Jellyfin webhook event from protected path prefix {ignored_path}")
        _record_webhook_decision(
            reason_code="skip",
            media_type=ev["metadata"].get("type") or "unknown",
            media_title=ev["metadata"].get("title") or "webhook-event",
            reason="ignored_path",
            details={"path_prefix": ignored_path},
        )
        return jsonify({"status": "ignored", "reason": "ignored_path"}), 202
    
    actionable = is_finished or is_paused or is_stopped
    recorded = is_finished

    if actionable and _queue_enqueuing_enabled():
        if _enqueue_webhook_event(ev):
            return jsonify({"status": "ok", "queued": True})

    _process_webhook_event_actions(ev, async_mode=True, force_deletions=False)
    return jsonify({"status": "ok", "recorded": recorded})


@APP.route("/plex/webhook", methods=["GET", "POST"])
def plex_webhook():
    raw_body = request.get_data(cache=True, as_text=False) or b""
    accepted, auth_reason = verify_from_http(
        secrets=(WEBHOOK_SECRET, WEBHOOK_SECRET_PREVIOUS),
        headers=request.headers,
        query_token=request.args.get("token"),
        body=raw_body,
    )
    if not accepted:
        logger.warning(
            f"Unauthorized Plex webhook attempt from {request.remote_addr} reason={auth_reason}"
        )
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    # Do not log raw request bodies. Plex sends multipart data and webhook secrets
    # should only arrive via headers, not query parameters that bleed into access logs.
    logger.info(
        f"Received request: {request.method} {request.path} from {request.remote_addr} content_type={request.content_type} content_length={request.content_length}"
    )
    # Ensure background monitor thread is running (probes will trigger this)
    _start_background_threads()
    # Plex posts either as form data with 'payload' or as JSON
    ev = {
        "received_at": datetime.datetime.utcnow().isoformat() + "Z",
        "remote_addr": request.remote_addr,
        "method": request.method,
    }

    # Try form 'payload' first (typical Plex webhook)
    payload = None
    event_name = None
    action_name = None
    try:
        if request.method == 'POST':
            event_name = request.form.get('event') or request.args.get('event')
            action_name = request.form.get('action') or request.args.get('action')
            payload_raw = request.form.get('payload')
            if payload_raw:
                payload = json.loads(payload_raw)
            else:
                # maybe JSON body
                payload = request.get_json(silent=True)
    except Exception:
        # best-effort parse
        payload = request.get_json(silent=True)

    if isinstance(payload, dict):
        if not event_name:
            event_name = payload.get('event')
        if not action_name:
            action_name = payload.get('action')

    ev['event'] = event_name
    ev['action'] = action_name
    ev['payload'] = payload

    # Normalize some fields for easier searching
    meta = None
    account = None
    try:
        if isinstance(payload, dict):
            account = payload.get('Account') or payload.get('account')
            meta = payload.get('Metadata') or payload.get('metadata')
            
            # Tautulli/custom scripts might put username/rating_key at top level
            if not meta and payload.get('rating_key'):
                meta = {'ratingKey': payload.get('rating_key')}
            if not account and payload.get('user'):
                account = {'title': payload.get('user')}
    except Exception:
        pass

    ev['account'] = {
        'id': account.get('id') if isinstance(account, dict) else None,
        'title': account.get('title') if isinstance(account, dict) else None,
    } if account else None
    logger.info(f"Webhook event user: {ev['account']}")

    ev['metadata'] = {
        'guid': meta.get('guid') if isinstance(meta, dict) else None,
        'ratingKey': meta.get('ratingKey') if isinstance(meta, dict) else None,
        'title': meta.get('title') if isinstance(meta, dict) else None,
        'type': meta.get('type') if isinstance(meta, dict) else None,
        'parentTitle': meta.get('parentTitle') if isinstance(meta, dict) else None,
    'index': meta.get('index') if isinstance(meta, dict) else None,
    'parentIndex': meta.get('parentIndex') if isinstance(meta, dict) else None,
    'grandparentTitle': meta.get('grandparentTitle') if isinstance(meta, dict) else None,
    } if meta else None

    evt, act, is_finished, is_removed, is_paused, is_stopped = _compute_event_flags(ev)
    actionable = bool(is_finished or is_removed or is_paused or is_stopped)
    recorded = bool(is_finished or is_removed)

    if actionable and _queue_enqueuing_enabled():
        logger.info(
            f"Queue mode active; enqueuing webhook event='{evt}' action='{act}' (mode={WEBHOOK_QUEUE_MODE})"
        )
        if _enqueue_webhook_event(ev):
            return jsonify({
                "status": "ok",
                "recorded": recorded,
                "queued": True,
                "queue_mode": WEBHOOK_QUEUE_MODE,
            })

        logger.warning(
            f"Queue enqueue failed for event='{evt}' action='{act}'; falling back to direct processing"
        )

    event_result = _process_webhook_event_actions(ev, async_mode=True, force_deletions=False)
    return jsonify({
        "status": "ok",
        "recorded": bool(event_result.get('recorded')),
        "queued": False,
        "queue_mode": WEBHOOK_QUEUE_MODE,
    })

def _background_sync_watch_state(ev: dict):
    """Sync watch status or progress to a secondary Plex server."""
    payload = ev.get('payload', {}) if isinstance(ev, dict) else {}
    event_user_title = (ev.get('account') or {}).get('title')
    target_plex, _target_token = _get_target_plex_for_user(event_user_title)
    if not target_plex:
        logger.debug("Target Plex not configured or unreachable; skipping sync")
        return

    source_url = _normalize_url_key(_get_env('CLEANARR_PLEX_BASEURL', 'PLEX_URL'))
    target_url = _normalize_url_key(TARGET_PLEX_BASEURL)
    if source_url and target_url and source_url == target_url:
        logger.info(f"Skipping sync: source and target Plex URLs are the same ({source_url})")
        return

    source_server_keys = _extract_source_server_keys(payload)
    target_server_keys = _extract_target_server_keys(target_plex)
    if source_server_keys and target_server_keys and source_server_keys.intersection(target_server_keys):
        logger.info(
            f"Skipping sync: event already originated from target Plex (source={sorted(source_server_keys)}, target={sorted(target_server_keys)})"
        )
        return

    meta = payload.get('Metadata', {})
    guid = meta.get('guid')
    if not guid:
        logger.warning("No GUID in webhook payload; cannot sync watch state")
        return

    event_type = ev.get('event')
    view_offset = meta.get('viewOffset')

    logger.info(f"Syncing {event_type} for GUID {guid} to target Plex")

    try:
        # Search for the item by GUID on the target server
        results = target_plex.library.search(guid=guid)
        if not results:
            logger.warning(f"Item with GUID {guid} not found on target Plex")
            return

        item = results[0]
        if event_type == 'media.scrobble':
            if STRICT_MONOTONIC_WATCH_SYNC and (getattr(item, 'isPlayed', False) or (getattr(item, 'viewCount', 0) or 0) > 0):
                logger.info(f"Skipping played sync for {item.title}; item already watched on target Plex")
                return
            logger.info(f"Marking {item.title} as played on target Plex")
            item.markPlayed()
        elif event_type in ('media.pause', 'media.stop') and view_offset is not None:
            if not SYNC_PROGRESS_EVENTS:
                logger.debug(f"Progress sync disabled; ignoring {event_type} event")
                return

            if STRICT_MONOTONIC_WATCH_SYNC and (getattr(item, 'isPlayed', False) or (getattr(item, 'viewCount', 0) or 0) > 0):
                logger.info(f"Skipping progress sync for {item.title}; item already watched on target Plex")
                return

            try:
                incoming_offset = int(view_offset)
            except (TypeError, ValueError):
                logger.debug(f"Invalid viewOffset '{view_offset}' for GUID {guid}; skipping progress sync")
                return

            target_offset = getattr(item, 'viewOffset', 0) or 0
            if STRICT_MONOTONIC_WATCH_SYNC and incoming_offset <= target_offset:
                logger.debug(
                    f"Skipping progress sync for {item.title}; incoming viewOffset={incoming_offset}ms is behind or equal to target={target_offset}ms"
                )
                return

            if incoming_offset <= (target_offset + SYNC_PROGRESS_MIN_ADVANCE_MS):
                logger.debug(
                    f"Skipping progress sync for {item.title}; incoming viewOffset={incoming_offset}ms is not ahead of target={target_offset}ms by {SYNC_PROGRESS_MIN_ADVANCE_MS}ms"
                )
                return

            logger.info(
                f"Updating progress for {item.title} from {target_offset}ms to {incoming_offset}ms on target Plex"
            )
            item.updateProgress(incoming_offset)
        else:
            logger.debug(f"Unhandled sync event type '{event_type}' or missing viewOffset")

    except Exception:
        logger.exception(f"Error syncing watch state to target Plex for GUID: {guid}")


def _maybe_notify_auth_change(service: str, auth_ok: bool):
    """Send a ntfy alert when a service transitions into 401 Unauthorized.

    Uses cooldown per service and includes key and lock emoji as requested.
    """
    now = time.time()
    prev_ok = _AUTH_STATE.get(service, True)
    last = _AUTH_LAST_NOTIFY.get(service, 0.0)
    if auth_ok is False and prev_ok is True:
        # Transitioned to unauthorized
        if now - last > NTFY_COOLDOWN:
            logger.info(f'Auth change: {service} -> 401, notifying via ntfy')
            _send_ntfy(f"{service.capitalize()} returned 401 Unauthorized 🔑🔒", title=f"cleanarr-webhook: {service} auth error")
            _AUTH_LAST_NOTIFY[service] = now
        _AUTH_STATE[service] = False
    elif auth_ok is True and prev_ok is False:
        # Recovered
        if now - last > 10:  # small anti-spam
            logger.info(f'Auth change: {service} recovered, notifying via ntfy')
            _send_ntfy(f"{service.capitalize()} auth recovered", title=f"cleanarr-webhook: {service} OK")
            _AUTH_LAST_NOTIFY[service] = now
        _AUTH_STATE[service] = True


def _iter_events():
    if not os.path.exists(EVENTS_FILE):
        return
    with open(EVENTS_FILE, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def count_views_by_guid(guid: str):
    """Count scrobble/play events per account for a specific GUID from the webhook log.

    Returns a dict: { account_id: { 'account_title': str, 'count': int, 'last_viewed': datetime } }
    """
    counts = {}
    for ev in _iter_events():
        m = ev.get('metadata') or {}
        if not m:
            continue
        g = m.get('guid')
        if not g:
            continue
        # Some GUIDs are stored with prefixes (plex://...), compare suffix or full match
        if guid in g or g in guid:
            acc = ev.get('account') or {}
            aid = acc.get('id') or 'unknown'
            title = acc.get('title') or ''
            rec = counts.setdefault(aid, {'account_title': title, 'count': 0, 'last_viewed': None})
            rec['count'] += 1
            viewed = ev.get('received_at')
            try:
                dt = datetime.datetime.fromisoformat(viewed.replace('Z',''))
            except Exception:
                dt = None
            if dt and (rec['last_viewed'] is None or dt > rec['last_viewed']):
                rec['last_viewed'] = dt

    # convert datetimes to iso strings for convenience
    for k in list(counts.keys()):
        if counts[k]['last_viewed']:
            counts[k]['last_viewed'] = counts[k]['last_viewed'].isoformat()
    return counts


def _normalize_watched_by(watched_by, platform="plex"):
    """Normalize watched_by dict using optional env-provided aliases."""
    if not watched_by:
        return watched_by

    aliases_raw = os.environ.get("CLEANARR_USER_ALIASES_JSON") or os.environ.get("PLEX_USER_ALIASES_JSON", "")
    if not aliases_raw:
        return watched_by

    try:
        aliases = json.loads(aliases_raw)
        if not isinstance(aliases, dict):
            return watched_by
    except Exception:
        logger.warning("Failed to parse CLEANARR_USER_ALIASES_JSON; expected object JSON")
        return watched_by

    normalized = {}
    for user, watched in watched_by.items():
        canonical_user = user
        search_val = str(user).strip().lower()
        
        # Try to find canonical user from platform-specific mapping
        found = False
        for canonical_key, platforms in aliases.items():
            if isinstance(platforms, dict):
                platform_val = str(platforms.get(platform) or "").strip().lower()
                if platform_val == search_val:
                    canonical_user = canonical_key
                    found = True
                    break
            elif str(platforms).strip().lower() == search_val: # legacy fallback
                canonical_user = canonical_key
                found = True
                break
        
        if canonical_user in normalized:
            normalized[canonical_user] = normalized[canonical_user] or watched
        else:
            normalized[canonical_user] = watched

    return normalized


def _watched_by_for_finished_item(mc, plex_item, ev: dict) -> dict:
    """Watch map for a finished webhook item.

    The scheduled scan asks Plex for every household account. Recording only
    the account that sent the webhook makes require_all_users wait for that
    scan even when the other accounts have already watched. The triggering
    account stays watched so a scrobble still counts before Plex history
    catches up.
    """
    watched_by = {}
    try:
        watched_by = dict(mc._get_watch_status(plex_item) or {})
    except Exception:
        logger.exception("Failed to read Plex watch status for finished webhook")
        watched_by = {}

    account = ev.get("account") if isinstance(ev.get("account"), dict) else {}
    account_title = str(account.get("title") or "").strip()
    if account_title:
        watched_by[account_title] = True

    normalized = _normalize_watched_by(watched_by)
    return normalized or watched_by


def _jellyfin_item_id(ev: dict) -> str | None:
    meta = ev.get("metadata") or {}
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    item = payload.get("Item") if isinstance(payload.get("Item"), dict) else {}
    for value in (meta.get("item_id"), payload.get("ItemId"), item.get("Id"), meta.get("ratingKey")):
        if value:
            return str(value)
    return None


def _jellyfin_watch_state(mc, ev: dict):
    """Look up a Jellyfin/Emby item and every user's played flag via the API.

    Returns ``(record, watched_by)`` or ``(None, {})`` when the item cannot be
    resolved. ``watched_by`` keys are canonical household names.
    """
    from cleanarr import emby_client

    platform = (ev.get("platform") or "jellyfin").lower()
    config = (getattr(mc, "CONFIG", None) or {}).get(platform) or {}
    baseurl = config.get("baseurl") or ""
    apikey = config.get("apikey") or ""
    item_id = _jellyfin_item_id(ev)
    if not baseurl or not apikey or not item_id:
        logger.warning(
            f"{platform} watch lookup unavailable (baseurl={'set' if baseurl else 'missing'}, "
            f"apikey={'set' if apikey else 'missing'}, item_id={'set' if item_id else 'missing'})"
        )
        return None, {}
    session = getattr(mc, f"{platform}_session", None)
    if session is None:
        session = requests.Session()
        cf_headers = getattr(mc, "cf_headers", None)
        if cf_headers:
            session.headers.update(cf_headers)
    try:
        item, raw_watched = emby_client.get_item_watch_state(
            session, baseurl, apikey, item_id, allowed_usernames=config.get("users") or None,
        )
    except Exception:
        logger.exception(f"Failed to read {platform} watch state for item {item_id}")
        return None, {}
    if not item:
        return None, {}
    watched_by = _map_watched_by_to_plex_users(raw_watched, platform=platform)
    logger.info(f"{platform} watch state mapped to Plex users: {watched_by}")
    return emby_client.item_record(item), dict(watched_by)


def _is_seerr_enabled(mc) -> bool:
    cfg = getattr(mc, "CONFIG", None)
    if isinstance(cfg, dict):
        seerr_cfg = cfg.get("seerr")
        if isinstance(seerr_cfg, dict):
            return bool(seerr_cfg.get("enabled", False))
    from cleanarr.cleanup import CONFIG as _CLEANUP_CONFIG
    return bool((_CLEANUP_CONFIG.get("seerr") or {}).get("enabled", False))


def _get_mc_exclusion_tags(mc) -> set:
    ex_tags = getattr(mc, "exclusion_tags", None)
    if isinstance(ex_tags, (set, list, tuple)):
        return set(ex_tags)
    from cleanarr.cleanup import CONFIG as _CLEANUP_CONFIG
    return set(_CLEANUP_CONFIG.get("exclusion_tags") or ())


def _jellyfin_plex_user_map(platform: str = "jellyfin") -> dict:
    """Configured media-server -> Plex user map (lowercased keys and values).

    Sources, later entries win:
    - ``CLEANARR_USER_ALIASES_JSON`` entries with both ``plex`` and ``<platform>``
      keys, e.g. ``{"josh": {"plex": "Josh", "jellyfin": "josh"}}``
    - ``CLEANARR_JELLYFIN_PLEX_USER_MAP_JSON``, e.g. ``{"josh": "Josh"}``
    """
    mapping: dict = {}
    raw = os.environ.get("CLEANARR_USER_ALIASES_JSON", "")
    if raw:
        try:
            aliases = json.loads(raw)
            for _, platforms in (aliases or {}).items():
                if isinstance(platforms, dict):
                    src = str(platforms.get(platform) or "").strip().lower()
                    dst = str(platforms.get("plex") or "").strip().lower()
                    if src and dst:
                        mapping[src] = dst
        except Exception:
            logger.warning("Failed to parse CLEANARR_USER_ALIASES_JSON; expected object JSON")
    raw = os.environ.get("CLEANARR_JELLYFIN_PLEX_USER_MAP_JSON", "")
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                for src, dst in extra.items():
                    src = str(src or "").strip().lower()
                    dst = str(dst or "").strip().lower()
                    if src and dst:
                        mapping[src] = dst
        except Exception:
            logger.warning("Failed to parse CLEANARR_JELLYFIN_PLEX_USER_MAP_JSON; expected object JSON")
    return mapping


def _map_watched_by_to_plex_users(raw_watched_by: dict, platform: str = "jellyfin") -> dict:
    """Re-key a Jellyfin/Emby watch map by Plex user name.

    A configured map wins; otherwise the user matches the Plex user of the
    same name (case-insensitive, exact). Users that match no Plex tag simply
    never satisfy the tag rules, so hidden/unmapped accounts cannot block.
    """
    mapping = _jellyfin_plex_user_map(platform)
    mapped: dict = {}
    for user, watched in (raw_watched_by or {}).items():
        name = str(user or "").strip().lower()
        if not name:
            continue
        plex_user = mapping.get(name, name)
        mapped[plex_user] = bool(mapped.get(plex_user)) or bool(watched)
    return mapped


def _jellyfin_deletions_enabled() -> bool:
    """Jellyfin/Emby-sourced deletes are opt-in (default off, dry-run only).

    Independent of PLEX_WEBHOOK_ENABLE_DELETIONS so enabling Plex deletes never
    turns on Jellyfin deletes. Only the exact lowercase string "true" enables
    them; "1", "yes", "TRUE", "" and anything else stay disabled.
    """
    return os.environ.get("CLEANARR_JELLYFIN_DELETIONS", "false") == "true"


class _JellyfinDryRunCleanup:
    """Wraps MediaCleanup so the full policy runs but nothing is mutated."""

    _MUTATORS = (
        "delete_sonarr_episode_file",
        "unmonitor_sonarr_episode",
        "delete_radarr_movie_file",
        "unmonitor_radarr_movie",
        "remove_torrent_by_file_path",
        "remove_from_plex_watchlist",
    )

    def __init__(self, mc, platform: str):
        self._mc = mc
        self._platform = platform
        self.CONFIG = {**(getattr(mc, "CONFIG", None) or {}), "dry_run": True}

    def leaving_soon_allows_delete(self, key, title, rating_key=None):
        logger.info(f"[{self._platform} dry-run] would check leaving-soon grace for {title}; not mutating")
        return True

    def __getattr__(self, name):
        if name in type(self)._MUTATORS:
            def _noop(*args, **kwargs):
                logger.info(
                    f"[{self._platform} dry-run] CLEANARR_JELLYFIN_DELETIONS is off; "
                    f"would call {name}{args}"
                )
                return True
            return _noop
        return getattr(self._mc, name)


def _process_jellyfin_finished(mc, ev: dict, _emit_result, _notify_episode_cleanup_success):
    """Jellyfin/Emby as a first-class delete source (issue #70).

    Reads each user's watched state from the server API, maps the item to
    Sonarr/Radarr and runs the same policy and delete path as Plex.
    """
    meta = ev.get("metadata") or {}
    platform = (ev.get("platform") or "jellyfin").lower()
    record, watched_by = _jellyfin_watch_state(mc, ev)
    if not record:
        logger.warning(f"Could not locate {platform} item for finished event; skipping deletion")
        _record_webhook_decision(
            reason_code="unmatched",
            media_type=_event_media_type(meta),
            media_title=_event_media_title(meta),
            reason="no_media_server_match",
            details={"platform": platform, "guid": meta.get("guid")},
        )
        return

    if not _jellyfin_deletions_enabled():
        mc = _JellyfinDryRunCleanup(mc, platform)
        _notify_episode_cleanup_success = lambda ep: None  # noqa: E731

        def _emit_result(success, media_type, media_title, detail=None):
            _record_webhook_decision(
                reason_code="dry-run" if success else "error",
                media_type=media_type,
                media_title=media_title,
                reason="jellyfin_deletions_disabled",
                details={**dict(detail or {}), "platform": platform},
            )

    mtype = record.get("type") or (meta.get("type") or "").lower()
    if mtype == "episode":
        ep = {
            "show_title": record.get("show_title") or meta.get("grandparentTitle") or meta.get("parentTitle"),
            "season": record.get("season") if record.get("season") is not None else meta.get("parentIndex"),
            "episode": record.get("episode") if record.get("episode") is not None else meta.get("index"),
            "title": record.get("title") or meta.get("title"),
            "file": record.get("file"),
            "watched_by": watched_by,
            "guid": record.get("guid") or meta.get("guid"),
            "rating_key": None,
            "item_id": record.get("item_id"),
            "is_watched_override": False,
            "source": platform,
            "tag_rules_only": True,
        }
        sonarr_match = mc.match_episode_to_sonarr(ep)
        if not sonarr_match:
            logger.info(f"No Sonarr match for {platform} episode; skipping deletion")
            _record_webhook_decision(
                reason_code="unmatched",
                media_type="episode",
                media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
                reason="no_sonarr_match",
                details={"guid": ep.get("guid"), "platform": platform},
            )
            return
        _apply_episode_delete_policy(mc, ev, ep, sonarr_match, _emit_result, _notify_episode_cleanup_success)
    elif mtype == "movie":
        mv = {
            "title": record.get("title") or meta.get("title"),
            "year": record.get("year") or meta.get("year"),
            "file": record.get("file"),
            "watched_by": watched_by,
            "guid": record.get("guid") or meta.get("guid"),
            "rating_key": None,
            "item_id": record.get("item_id"),
            "source": platform,
            "tag_rules_only": True,
        }
        radarr_match = mc.match_movie_to_radarr(mv)
        if not radarr_match:
            logger.info(f"No Radarr match for {platform} movie; skipping deletion")
            _record_webhook_decision(
                reason_code="unmatched",
                media_type="movie",
                media_title=f"{mv['title']} ({mv.get('year')})",
                reason="no_radarr_match",
                details={"guid": mv.get("guid"), "platform": platform},
            )
            return
        _apply_movie_delete_policy(mc, ev, mv, radarr_match, _emit_result)
    else:
        _record_webhook_decision(
            reason_code="unmatched",
            media_type=mtype or "unknown",
            media_title=_event_media_title(meta),
            reason="unsupported_media_type",
            details={"media_type": mtype, "platform": platform},
        )



def _apply_episode_delete_policy(mc, ev: dict, ep: dict, sonarr_match: dict, _emit_result, _notify_episode_cleanup_success):
    """Shared episode policy + delete path for Plex and Jellyfin/Emby webhooks.

    Applies safe/kids tags, the household policy (require_all_users by
    default) and the Leaving Soon grace period before deleting through Sonarr.
    """
    sonarr_tags = mc.get_sonarr_tags()
    if sonarr_tags is None:
        logger.error("Failed to fetch Sonarr tags; aborting deletion check")
        _record_webhook_decision(
            reason_code="error",
            media_type="episode",
            media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
            reason="tags_unavailable",
            details={"rating_key": ep.get("rating_key")},
        )
        return
    exclusion_tags = _get_mc_exclusion_tags(mc)
    protected_tag_ids = protected_ids_from_tags(sonarr_tags, extra_tags=exclusion_tags)
    series_tags = sonarr_match['series'].get('tags', [])
    episode_tags = sonarr_match['episode'].get('tags') or []
    series_tag_ids = set(series_tags or [])
    episode_tag_ids = set(episode_tags)
    if protected_tag_ids & (series_tag_ids | episode_tag_ids):
        protected_labels = protected_labels_for_ids(
            sonarr_tags, series_tag_ids | episode_tag_ids, extra_tags=exclusion_tags
        )
        matched_exclusions = [l for l in protected_labels if l in exclusion_tags]
        if matched_exclusions:
            tag_reason = f"tag_exclusion: {', '.join(sorted(matched_exclusions))}"
        else:
            tag_reason = "protected_series_or_episode_tags"
        logger.info(f"Skipping deletion for {ep['show_title']} S{ep['season']}E{ep['episode']} due to tag ({protected_labels})")
        _record_webhook_decision(
            reason_code="protected",
            media_type="episode",
            media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
            reason=tag_reason,
            details={
                "rating_key": ep.get("rating_key"),
                "protected_labels": protected_labels or ["protected"],
                "exclusion_tags": matched_exclusions,
                "watched_by": ep.get("watched_by"),
                "user": (ev.get("account") or {}).get("title"),
            },
        )
        return

    # Get user tags for the series and check if all tagged users have watched
    user_tags = mc.get_user_tags(sonarr_tags, series_tags)
    logger.info(f"Episode details: {ep}")
    logger.info(f"User tags: {user_tags}")
    logger.info(f"Watched by: {ep['watched_by']}")
    should_delete = mc.should_delete_media(ep, user_tags, ep['watched_by'])
    logger.info(f"Should delete: {should_delete}")

    if should_delete:
        if not mc.leaving_soon_allows_delete(mc.leaving_soon_key(ep), f"{ep['show_title']} S{ep['season']}E{ep['episode']}", ep.get('rating_key')):
            _record_webhook_decision(reason_code="skip", media_type="episode", media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}", reason="leaving_soon_grace_period", details={"rating_key": ep.get("rating_key")})
            return
        if _is_seerr_enabled(mc) and hasattr(mc, "check_seerr_protection"):
            is_seerr_prot, seerr_reason, seerr_details = mc.check_seerr_protection(
                "episode", sonarr_match['series'], sonarr_match['episode']
            )
            if is_seerr_prot:
                reason_code = "error" if "seerr_unreachable" in (seerr_reason or "") else "protected"
                _record_webhook_decision(
                    reason_code=reason_code,
                    media_type="episode",
                    media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
                    reason=seerr_reason,
                    details={
                        "rating_key": ep.get("rating_key"),
                        "watched_by": ep.get("watched_by"),
                        **(seerr_details or {}),
                    },
                )
                return
        logger.info(f"Webhook-triggered deletion: deleting {ep['show_title']} S{ep['season']}E{ep['episode']}")
        if mc.delete_sonarr_episode_file(sonarr_match.get('file_id')):
            if mc.unmonitor_sonarr_episode(sonarr_match['episode']['id']):
                _notify_episode_cleanup_success(ep)
            if ep['file']:
                mc.remove_torrent_by_file_path(ep['file'])
            if ep.get('rating_key'):
                mc.remove_from_plex_watchlist(ep.get('rating_key'))
            _emit_result(
                True,
                "episode",
                f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
                {
                    "rating_key": ep.get("rating_key"),
                    "file_id": sonarr_match.get('file_id'),
                    "watched_by": ep.get("watched_by"),
                    "user_tags": user_tags,
                },
            )
        else:
            _emit_result(
                False,
                "episode",
                f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
                {
                    "rating_key": ep.get("rating_key"),
                    "file_id": sonarr_match.get('file_id'),
                    "watched_by": ep.get("watched_by"),
                    "user_tags": user_tags,
                },
            )
    else:
        _record_webhook_decision(
            reason_code="skip",
            media_type="episode",
            media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
            reason="tagged_users_not_all_watched",
            details={
                "user_tags": user_tags,
                "watched_by": ep.get("watched_by"),
                "rating_key": ep.get("rating_key"),
                "user": (ev.get("account") or {}).get("title"),
            },
        )


def _apply_movie_delete_policy(mc, ev: dict, mv: dict, radarr_match: dict, _emit_result):
    """Shared movie policy + delete path for Plex and Jellyfin/Emby webhooks."""
    radarr_tags = mc.get_radarr_tags()
    if radarr_tags is None:
        logger.error("Failed to fetch Radarr tags; aborting deletion check")
        _record_webhook_decision(
            reason_code="error",
            media_type="movie",
            media_title=f"{mv['title']} ({mv.get('year')})",
            reason="tags_unavailable",
            details={"rating_key": mv.get('rating_key')},
        )
        return
    movie_tags = radarr_match['movie'].get('tags', [])
    exclusion_tags = _get_mc_exclusion_tags(mc)
    all_protected_labels = tuple(PROTECTED_TAG_LABELS | exclusion_tags)
    if ids_include_any_label(radarr_tags, movie_tags, all_protected_labels):
        protected_labels = protected_labels_for_ids(
            radarr_tags, movie_tags, extra_tags=exclusion_tags
        )
        matched_exclusions = [l for l in protected_labels if l in exclusion_tags]
        if matched_exclusions:
            tag_reason = f"tag_exclusion: {', '.join(sorted(matched_exclusions))}"
        else:
            tag_reason = "protected_series_or_movie_tags"
        logger.info(f"Skipping deletion for movie {mv['title']} due to tag ({protected_labels})")
        _record_webhook_decision(
            reason_code="protected",
            media_type="movie",
            media_title=f"{mv['title']} ({mv.get('year')})",
            reason=tag_reason,
            details={
                "rating_key": mv.get('rating_key'),
                "movie_tags": movie_tags,
                "protected_labels": protected_labels or ["protected"],
                "exclusion_tags": matched_exclusions,
                "watched_by": mv.get("watched_by"),
                "user": (ev.get("account") or {}).get("title"),
            },
        )
        return
    user_tags = mc.get_user_tags(radarr_tags, movie_tags)
    # Filter out force-delete tags since we're removing that logic
    user_tags = [tag for tag in user_tags if tag.lower() != 'force-delete']
    if mc.should_delete_media(mv, user_tags, mv['watched_by']):
        if not mc.leaving_soon_allows_delete(mc.leaving_soon_key(mv), f"{mv['title']} ({mv['year']})", mv.get('rating_key')):
            _record_webhook_decision(reason_code="skip", media_type="movie", media_title=f"{mv['title']} ({mv['year']})", reason="leaving_soon_grace_period", details={"rating_key": mv.get("rating_key")})
            return
        if _is_seerr_enabled(mc) and hasattr(mc, "check_seerr_protection"):
            is_seerr_prot, seerr_reason, seerr_details = mc.check_seerr_protection(
                "movie", radarr_match['movie']
            )
            if is_seerr_prot:
                reason_code = "error" if "seerr_unreachable" in (seerr_reason or "") else "protected"
                _record_webhook_decision(
                    reason_code=reason_code,
                    media_type="movie",
                    media_title=f"{mv['title']} ({mv.get('year')})",
                    reason=seerr_reason,
                    details={
                        "rating_key": mv.get('rating_key'),
                        "watched_by": mv.get("watched_by"),
                        **(seerr_details or {}),
                    },
                )
                return
        logger.info(f"Webhook-triggered deletion: deleting movie {mv['title']}")
        if mc.delete_radarr_movie_file(radarr_match.get('file_id')):
            mc.unmonitor_radarr_movie(radarr_match['movie']['id'])
            if mv['file']:
                mc.remove_torrent_by_file_path(mv['file'])
            if mv.get('rating_key'):
                mc.remove_from_plex_watchlist(mv.get('rating_key'))
            _emit_result(
                True,
                "movie",
                f"{mv['title']} ({mv.get('year')})",
                {
                    "rating_key": mv.get('rating_key'),
                    "file_id": radarr_match.get('file_id'),
                    "watched_by": mv.get("watched_by"),
                    "user_tags": user_tags,
                },
            )
        else:
            _emit_result(
                False,
                "movie",
                f"{mv['title']} ({mv.get('year')})",
                {
                    "rating_key": mv.get('rating_key'),
                    "file_id": radarr_match.get('file_id'),
                    "watched_by": mv.get("watched_by"),
                    "user_tags": user_tags,
                },
            )
    else:
        _record_webhook_decision(
            reason_code="skip",
            media_type="movie",
            media_title=f"{mv['title']} ({mv.get('year')})",
            reason="tagged_users_not_all_watched",
            details={
                "user_tags": user_tags,
                "watched_by": mv.get("watched_by"),
                "rating_key": mv.get('rating_key'),
                "user": (ev.get("account") or {}).get("title"),
            },
        )



def _background_process_finished(ev: dict):
    """Process a single finished/watch-complete event and run deletion logic similar to cleanarr.

    This runs in a background thread and is opt-in via PLEX_WEBHOOK_ENABLE_DELETIONS.
    """
    mc = _get_media_cleanup()
    if not mc:
        logger.warning("MediaCleanup not available; skipping deletion processing")
        raise RuntimeError("MediaCleanup not available; skipping deletion processing")

    meta = ev.get('metadata') or {}
    if not meta:
        logger.info("No metadata in event; skipping")
        _record_webhook_decision(
            reason_code="skip",
            media_type="unknown",
            media_title="webhook-event",
            reason="missing_metadata",
            details={"event": ev.get("event"), "action": ev.get("action")},
        )
        return

    mtype = (meta.get('type') or '').lower()
    rating_key = meta.get('ratingKey')
    logger.info(f"Processing finished event for rating key: {rating_key}")

    def _notify_episode_cleanup_success(ep: dict):
        _send_ntfy(
            f"Webhook: Cleaned up {ep['show_title']} S{ep['season']}E{ep['episode']} - {ep.get('title') or 'episode'}",
            title="Cleanarr Webhook: Episode Cleaned Up"
        )

    try:
        def _emit_result(success: bool, media_type: str, media_title: str, detail: dict | None = None):
            outcome = (
                "failed"
                if not success
                else "dry_run"
                if mc.CONFIG.get("dry_run")
                else "succeeded"
            )
            _log_webhook_cleanup_outcome(ev, media_type, outcome)
            details = dict(detail or {})
            if "user" not in details:
                event_user = (ev.get("account") or {}).get("title")
                if event_user:
                    details["user"] = event_user
            if success:
                _record_webhook_decision(
                    reason_code="dry-run" if mc.CONFIG["dry_run"] else "delete",
                    media_type=media_type,
                    media_title=media_title,
                    reason="webhook_finished",
                    details=details,
                )
            else:
                _record_webhook_decision(
                    reason_code="error",
                    media_type=media_type,
                    media_title=media_title,
                    reason="delete_failed",
                    details=details,
                )

        if (ev.get("platform") or "").lower() in ("jellyfin", "emby"):
            _process_jellyfin_finished(mc, ev, _emit_result, _notify_episode_cleanup_success)
            return

        # Try to fetch the Plex item by rating key if available
        plex_item = None
        if rating_key:
            try:
                plex_item = mc.plex.fetchItem(int(rating_key))  # Convert to int
            except Exception:
                # Fallback: attempt search by GUID
                plex_item = None

        if not plex_item and meta.get('guid'):
            try:
                # search by guid as text query (plexapi search doesn't accept guid kwarg)
                results = mc.plex.search(meta.get('guid'))
                if results:
                    plex_item = results[0]
            except Exception:
                logger.debug('GUID search failed', exc_info=True)

        # Fallback: use TV library sections for stronger show/episode lookup
        if (mtype == 'episode' or (meta.get('type') or '').lower() == 'episode') and not plex_item:
            show_title = meta.get('parentTitle') or meta.get('grandparentTitle') or meta.get('title')
            ep_index = meta.get('index')
            ep_title = meta.get('title')
            try:
                if show_title:
                    # Search through TV show library sections for exact show match
                    for section in mc.plex.library.sections():
                        if section.type != 'show':
                            continue
                        try:
                            # Try exact title lookup in this TV section
                            show = section.get(show_title)
                            if show:
                                logger.debug(f"Found show '{show_title}' in section '{section.title}'")
                                # Get episode by index/title
                                try:
                                    if ep_index is not None:
                                        episodes = [e for e in show.episodes() if getattr(e, 'index', None) == ep_index]
                                        if ep_title:
                                            episodes = [e for e in episodes if (getattr(e, 'title', '') or '').lower() == ep_title.lower()]
                                        if episodes:
                                            plex_item = episodes[0]
                                            logger.info(f"Fallback matched episode via library section: {show.title} E{getattr(plex_item,'index',None)} '{getattr(plex_item,'title',None)}' (ratingKey={getattr(plex_item,'ratingKey',None)})")
                                            break
                                except Exception:
                                    logger.debug('Error getting episode from show during fallback', exc_info=True)
                        except Exception:
                            # show.get() failed, try search within section
                            try:
                                shows = section.search(show_title, libtype='show')
                                for show in shows:
                                    if show.title.lower() == show_title.lower():
                                        episodes = [e for e in show.episodes() if (ep_index is None or getattr(e, 'index', None) == ep_index)]
                                        if ep_title:
                                            episodes = [e for e in episodes if (getattr(e, 'title', '') or '').lower() == ep_title.lower()]
                                        if episodes:
                                            plex_item = episodes[0]
                                            logger.info(f"Fallback matched episode via section search: {show.title} E{getattr(plex_item,'index',None)} '{getattr(plex_item,'title',None)}' (ratingKey={getattr(plex_item,'ratingKey',None)})")
                                            break
                                if plex_item:
                                    break
                            except Exception:
                                logger.debug('Error in section search fallback', exc_info=True)
                        if plex_item:
                            break
            except Exception:
                logger.debug('TV section fallback failed', exc_info=True)

        if not plex_item:
            # Issue #70: an item Plex cannot match has no per-user watch state.
            # It must never count as watched, so log it and skip; never delete
            # through a watched_by=[] fallback.
            logger.warning(
                "Could not locate Plex item for finished event; skipping deletion "
                f"(title={meta.get('title')!r}, type={mtype!r})"
            )
            _record_webhook_decision(
                reason_code="unmatched",
                media_type=mtype or "unknown",
                media_title=_event_media_title(meta),
                reason="no_media_server_match",
                details={"guid": meta.get('guid'), "rating_key": rating_key, "platform": ev.get("platform") or "plex"},
            )
            return

        if mtype == 'episode' or plex_item.type == 'episode':
            ep = {
                'show_title': getattr(plex_item, 'grandparentTitle', None) or getattr(plex_item, 'parentTitle', None) or plex_item.title,
                'season': getattr(plex_item, 'seasonNumber', None) or getattr(plex_item, 'parentIndex', None),
                'episode': getattr(plex_item, 'index', None),
                'title': getattr(plex_item, 'title', None),
                'file': (plex_item.locations[0] if getattr(plex_item, 'locations', None) else None),
                'watched_by': _watched_by_for_finished_item(mc, plex_item, ev),
                'guid': getattr(plex_item, 'guid', None),
                'rating_key': getattr(plex_item, 'ratingKey', None),
                'is_watched_override': False,
            }

            sonarr_match = mc.match_episode_to_sonarr(ep)
            if not sonarr_match:
                logger.info("No Sonarr match for episode; skipping deletion")
                _send_ntfy(
                    f"Webhook: No Sonarr match for episode {ep['show_title']} S{ep['season']}E{ep['episode']} (GUID: {ep.get('guid')})",
                    title="Cleanarr Webhook: No Sonarr Match"
                )
                _record_webhook_decision(
                    reason_code="unmatched",
                    media_type="episode",
                    media_title=f"{ep['show_title']} S{ep['season']}E{ep['episode']}",
                    reason="no_sonarr_match",
                    details={"guid": ep.get("guid"), "rating_key": ep.get("rating_key")},
                )
                return

            _apply_episode_delete_policy(mc, ev, ep, sonarr_match, _emit_result, _notify_episode_cleanup_success)

        elif mtype == 'movie' or plex_item.type == 'movie':
            logger.info("Giving Plex a moment to update watch status...")
            time.sleep(5)
            plex_item.reload()
            mv = {
                'title': getattr(plex_item, 'title', None),
                'year': getattr(plex_item, 'year', None),
                'file': (plex_item.locations[0] if getattr(plex_item, 'locations', None) else None),
                'watched_by': _normalize_watched_by(mc._get_watch_status(plex_item)),
                'guid': getattr(plex_item, 'guid', None),
                'rating_key': getattr(plex_item, 'ratingKey', None),
            }
            radarr_match = mc.match_movie_to_radarr(mv)
            if not radarr_match:
                logger.info("No Radarr match for movie; skipping deletion")
                _send_ntfy(
                    f"Webhook: No Radarr match for movie {mv['title']} ({mv.get('year')}) (GUID: {mv.get('guid')})",
                    title="Cleanarr Webhook: No Radarr Match"
                )
                _record_webhook_decision(
                    reason_code="unmatched",
                    media_type="movie",
                    media_title=f"{mv['title']} ({mv.get('year')})",
                    reason="no_radarr_match",
                    details={"guid": mv.get('guid'), "rating_key": mv.get('rating_key')},
                )
                return
            _apply_movie_delete_policy(mc, ev, mv, radarr_match, _emit_result)

        else:
            logger.info(f"Unhandled media type for deletion: {mtype}")
            _record_webhook_decision(
                reason_code="unmatched",
                media_type=mtype or "unknown",
                media_title=meta.get('title') or "webhook-event",
                reason="unsupported_media_type",
                details={"media_type": mtype, "event": ev.get('event')},
            )
    except Exception:
        logger.exception("Error processing finished webhook event for deletion")
        meta = ev.get('metadata') or {}
        _record_webhook_decision(
            reason_code="error",
            media_type="unknown",
            media_title=meta.get('title') or meta.get('parentTitle') or "webhook-event",
            reason="processing_failed",
            details={"event": ev.get('event'), "error": "exception"},
        )


def _background_process_removed(ev: dict):
    """Record one-shot removals for grace handling and safe scheduled cleanup.

    This runs in a background thread and is opt-in via PLEX_WEBHOOK_ENABLE_DELETIONS.
    Removed items stay tracked until Arr confirms their files are gone.
    """
    mc = _get_media_cleanup()
    if not mc:
        logger.warning("MediaCleanup not available; skipping deletion processing")
        raise RuntimeError("MediaCleanup not available; skipping deletion processing")

    meta = ev.get('metadata') or {}
    media_type = _event_media_type(meta)
    media_title = _event_media_title(meta)
    if not meta:
        logger.info("No metadata in event; skipping")
        _record_webhook_decision(
            reason_code="skip",
            media_type="unknown",
            media_title="webhook-event",
            reason="missing_metadata",
            details={"event": ev.get("event"), "action": ev.get("action")},
        )
        return

    mtype = media_type.lower()
    guid = meta.get('guid')
    title = media_title
    if mtype == "episode":
        title = meta.get("grandparentTitle") or meta.get("parentTitle") or media_title

    try:
        if mtype == 'episode' or mtype == 'show':
            # For episodes/shows, we need to find the series in Sonarr and delete it
            if not title:
                logger.warning("No title in metadata for episode/show removal")
                _record_webhook_decision(
                    reason_code="skip",
                    media_type="episode",
                    media_title=media_title,
                    reason="missing_title",
                    details={"media_type": mtype, "guid": guid},
                )
                return

            # Try to match by GUID first, then by title
            sonarr_series = None
            if guid:
                try:
                    # Search Sonarr by TVDB ID from GUID
                    if 'tvdb' in guid.lower():
                        tvdb_id = guid.split('tvdb://')[-1].split('?')[0].split('/')[0]
                        series_list = mc._sonarr_request("series")
                        if series_list:
                            for series in series_list:
                                if str(series.get('tvdbId', '')) == tvdb_id:
                                    sonarr_series = series
                                    break
                except Exception:
                    logger.debug('GUID search failed for series', exc_info=True)

            if not sonarr_series and title:
                # Fallback to title search
                series_list = mc.get_sonarr_series()
                sonarr_series = next((s for s in series_list if s["title"].lower() == title.lower()), None)

            if not sonarr_series:
                logger.warning(f"Could not find Sonarr series for removed item: {title} (GUID: {guid})")
                _send_ntfy(
                    f"Webhook: Could not find Sonarr series for removed item {title} (GUID: {guid})",
                    title="Cleanarr Webhook: Series Not Found"
                )
                _record_webhook_decision(
                    reason_code="unmatched",
                    media_type="episode",
                    media_title=media_title,
                    reason="no_sonarr_match",
                    details={"title": title, "guid": guid},
                )
                return

            # Check for safe/kids tags
            sonarr_tags = mc.get_sonarr_tags()
            if sonarr_tags is None:
                logger.error("Failed to fetch Sonarr tags; aborting removal deletion")
                _record_webhook_decision(
                    reason_code="error",
                    media_type="episode",
                    media_title=media_title,
                    reason="tags_unavailable",
                    details={"title": title, "guid": guid},
                )
                return
            series_tags = sonarr_series.get('tags', [])
            exclusion_tags = _get_mc_exclusion_tags(mc)
            all_protected_labels = tuple(PROTECTED_TAG_LABELS | exclusion_tags)
            if ids_include_any_label(sonarr_tags, series_tags, all_protected_labels):
                protected_labels = protected_labels_for_ids(
                    sonarr_tags, series_tags, extra_tags=exclusion_tags
                )
                matched_exclusions = [l for l in protected_labels if l in exclusion_tags]
                if matched_exclusions:
                    tag_reason = f"tag_exclusion: {', '.join(sorted(matched_exclusions))}"
                else:
                    tag_reason = "protected_series_or_movie_tags"
                logger.info(f"Skipping deletion for removed series {title} due to tag ({protected_labels})")
                _record_webhook_decision(
                    reason_code="protected",
                    media_type="episode",
                    media_title=media_title,
                    reason=tag_reason,
                    details={
                        "title": title,
                        "series_tags": series_tags,
                        "protected_labels": protected_labels or ["protected"],
                        "exclusion_tags": matched_exclusions,
                        "user": (ev.get("account") or {}).get("title"),
                    },
                )
                return

            rating_key = meta.get('ratingKey')
            removed_key = mc.leaving_soon_key({"rating_key": rating_key, "guid": guid})
            mc.record_removed_event(removed_key, title, "episode" if mtype == "episode" else "show",
                                    sonarr_series['id'], rating_key,
                                    season=meta.get("parentIndex"), episode=meta.get("index"))
            if not mc.leaving_soon_allows_delete(removed_key, title, rating_key):
                _record_webhook_decision(
                    reason_code="skip", media_type=mtype, media_title=media_title,
                    reason="leaving_soon_grace_period", details={"series_id": sonarr_series['id']},
                )
                return

            # Plex can emit library.remove while a mount is temporarily absent.
            # Episode events must never turn into a whole-series deletion.
            if mtype == "episode":
                logger.info(f"Deferring removed episode {title}; episode-specific cleanup is required")
                _record_webhook_decision(
                    reason_code="skip", media_type="episode", media_title=media_title,
                    reason="removed_episode_requires_file_verification",
                    details={"series_id": sonarr_series['id']},
                )
                return
            # A missing local path is not proof that a mounted volume is gone;
            # keep the Arr entry and its state for a later, healthy scan.
            logger.info(f"Deferring removed show {title}; scheduled cleanup must verify its files")
            _record_webhook_decision(
                reason_code="skip", media_type="show", media_title=media_title,
                reason="removed_show_requires_file_verification",
                details={"series_id": sonarr_series['id']},
            )
            return

        elif mtype == 'movie':
            # For movies, find and delete from Radarr
            if not title:
                logger.warning("No title in metadata for movie removal")
                _record_webhook_decision(
                    reason_code="skip",
                    media_type="movie",
                    media_title=media_title,
                    reason="missing_title",
                    details={"media_type": mtype, "guid": guid},
                )
                return

            # Try to match by GUID first, then by title/year
            radarr_movie = None
            if guid:
                try:
                    # Search Radarr by TMDB/IMDB ID from GUID
                    movie_list = mc._radarr_request("movie")
                    if movie_list:
                        for movie in movie_list:
                            if movie.get('imdbId') and f'imdb://{movie["imdbId"]}' in guid:
                                radarr_movie = movie
                                break
                            elif movie.get('tmdbId') and f'tmdb://{movie["tmdbId"]}' in guid:
                                radarr_movie = movie
                                break
                except Exception:
                    logger.debug('GUID search failed for movie', exc_info=True)

            if not radarr_movie:
                # Fallback to title search
                movie_list = mc.get_radarr_movies()
                year = meta.get('year')
                if year:
                    radarr_movie = next((m for m in movie_list if m["title"].lower() == title.lower() and m.get("year") == year), None)
                else:
                    radarr_movie = next((m for m in movie_list if m["title"].lower() == title.lower()), None)

            if not radarr_movie:
                logger.warning(f"Could not find Radarr movie for removed item: {title} (GUID: {guid})")
                _send_ntfy(
                    f"Webhook: Could not find Radarr movie for removed item {title} (GUID: {guid})",
                    title="Cleanarr Webhook: Movie Not Found"
                )
                _record_webhook_decision(
                    reason_code="unmatched",
                    media_type="movie",
                    media_title=media_title,
                    reason="no_radarr_match",
                    details={"title": title, "guid": guid},
                )
                return

            # Check for safe tag
            radarr_tags = mc.get_radarr_tags()
            if radarr_tags is None:
                logger.error("Failed to fetch Radarr tags; aborting removal deletion")
                _record_webhook_decision(
                    reason_code="error",
                    media_type="movie",
                    media_title=media_title,
                    reason="tags_unavailable",
                    details={"title": title, "movie_id": radarr_movie.get('id')},
                )
                return
            movie_tags = radarr_movie.get('tags', [])
            exclusion_tags = _get_mc_exclusion_tags(mc)
            all_protected_labels = tuple(PROTECTED_TAG_LABELS | exclusion_tags)
            if ids_include_any_label(radarr_tags, movie_tags, all_protected_labels):
                protected_labels = protected_labels_for_ids(
                    radarr_tags, movie_tags, extra_tags=exclusion_tags
                )
                matched_exclusions = [l for l in protected_labels if l in exclusion_tags]
                if matched_exclusions:
                    tag_reason = f"tag_exclusion: {', '.join(sorted(matched_exclusions))}"
                else:
                    tag_reason = "protected_series_or_movie_tags"
                logger.info(f"Skipping deletion for removed movie {title} due to tag ({protected_labels})")
                _record_webhook_decision(
                    reason_code="protected",
                    media_type="movie",
                    media_title=media_title,
                    reason=tag_reason,
                    details={
                        "title": title,
                        "movie_tags": movie_tags,
                        "protected_labels": protected_labels or ["protected"],
                        "exclusion_tags": matched_exclusions,
                        "user": (ev.get("account") or {}).get("title"),
                    },
                )
                return

            rating_key = meta.get('ratingKey')
            removed_key = mc.leaving_soon_key({"rating_key": rating_key, "guid": guid})
            mc.record_removed_event(removed_key, title, "movie", radarr_movie['id'], rating_key)
            if not mc.leaving_soon_allows_delete(removed_key, title, rating_key):
                _record_webhook_decision(
                    reason_code="skip", media_type="movie", media_title=media_title,
                    reason="leaving_soon_grace_period", details={"movie_id": radarr_movie['id']},
                )
                return

            movie_file = radarr_movie.get("movieFile") or {}
            if movie_file or radarr_movie.get("hasFile"):
                logger.info(f"Skipping removed movie {title}: Radarr still reports a movie file")
                _record_webhook_decision(
                    reason_code="skip", media_type="movie", media_title=media_title,
                    reason="removed_media_still_exists",
                    details={"file_id": movie_file.get("id")},
                )
                return
            logger.info(f"Deferring removed movie {title}; scheduled cleanup must verify its files")
            _record_webhook_decision(
                reason_code="skip", media_type="movie", media_title=media_title,
                reason="removed_movie_requires_file_verification",
                details={"movie_id": radarr_movie['id']},
            )

        else:
            logger.info(f"Unhandled media type for removal: {mtype}")
            _record_webhook_decision(
                reason_code="unmatched",
                media_type=media_type,
                media_title=media_title,
                reason="unsupported_media_type",
                details={"media_type": mtype, "event": ev.get('event')},
            )
    except Exception:
        logger.exception("Error processing removed webhook event for deletion")
        _record_webhook_decision(
            reason_code="error",
            media_type=media_type,
            media_title=media_title,
            reason="processing_failed",
            details={"event": ev.get('event'), "error": "exception"},
        )


if __name__ == '__main__':
    # Run dev server. Make sure this endpoint is reachable by your Plex server.
    # Cloud Run injects $PORT; prefer it if present.
    port = _resolve_listen_port()
    APP.run(host='0.0.0.0', port=port)



app = APP


