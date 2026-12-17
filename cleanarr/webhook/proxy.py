import datetime
import hashlib
import hmac
import json
import html
import logging
import os
import re
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from cleanarr.webhook.auth import extract_token, verify_from_http

LOG = logging.getLogger("cleanarr-webhook-proxy")
logging.basicConfig(level=logging.INFO)

_TLS_CONTEXT = ssl.create_default_context()

AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
WEBHOOK_SECRET_PREVIOUS = os.environ.get("WEBHOOK_SECRET_PREVIOUS", "")

AWS_ROLE_ARN = os.environ.get("AWS_ROLE_ARN", "")
AWS_ROLE_SESSION_NAME = os.environ.get("AWS_ROLE_SESSION_NAME", "cleanarr-webhook-proxy")
STS_ENDPOINT = os.environ.get("AWS_STS_ENDPOINT") or f"https://sts.{AWS_REGION}.amazonaws.com"
OIDC_TOKEN_URL = os.environ.get("OIDC_TOKEN_URL", "")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_SCOPE = os.environ.get("OIDC_SCOPE", "openid")

_CREDENTIAL_CACHE = {
    "access_key": "",
    "secret_key": "",
    "session_token": "",
    "expires_at": datetime.datetime.min,
}
_CREDENTIAL_LOCK = threading.Lock()


JELLYFIN_WEBHOOK_SECRET = os.environ.get("JELLYFIN_WEBHOOK_SECRET", "")
JELLYFIN_WEBHOOK_SECRET_PREVIOUS = os.environ.get("JELLYFIN_WEBHOOK_SECRET_PREVIOUS", "")
EMBY_WEBHOOK_SECRET = os.environ.get("EMBY_WEBHOOK_SECRET", "")
EMBY_WEBHOOK_SECRET_PREVIOUS = os.environ.get("EMBY_WEBHOOK_SECRET_PREVIOUS", "")

# Maximum accepted webhook request body size (10 MiB). Large enough for
# Plex multipart/form-data webhooks with embedded thumbnails, while preventing
# unbounded memory reads from oversized Content-Length headers.
MAX_WEBHOOK_BODY_BYTES = 10 * 1024 * 1024


def _queue_url() -> str:
    return os.environ.get("CLEANARR_WEBHOOK_QUEUE_URL", "").strip()


def _queue_region() -> str:
    return (os.environ.get("CLEANARR_WEBHOOK_QUEUE_REGION") or AWS_REGION).strip() or AWS_REGION


def _forward_url() -> str:
    return os.environ.get("CLEANARR_WEBHOOK_FORWARD_URL", "").strip().rstrip("/")


def _ignored_libraries() -> set[str]:
    raw = os.environ.get("CLEANARR_WEBHOOK_IGNORED_LIBRARIES", "")
    return {item.strip().casefold() for item in raw.split(",") if item.strip()}


def _ignored_path_prefixes() -> tuple[str, ...]:
    raw = os.environ.get("CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES", "")
    prefixes = []
    for item in raw.split(","):
        normalized = item.strip().rstrip("/").casefold()
        if normalized:
            prefixes.append(normalized)
    return tuple(prefixes)


def _event_path(webhook_event: dict | None) -> str:
    if not isinstance(webhook_event, dict):
        return ""

    metadata = webhook_event.get("metadata")
    payload = webhook_event.get("payload")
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
            return candidate.strip().replace("\\", "/").casefold()
    return ""


def _ignored_path_for_event(webhook_event: dict | None) -> str:
    event_path = _event_path(webhook_event)
    if not event_path:
        return ""
    for prefix in _ignored_path_prefixes():
        if event_path == prefix or event_path.startswith(prefix + "/"):
            return prefix
    return ""


def _proxy_sink_mode() -> str:
    if _queue_url():
        return "sqs"
    if _forward_url():
        return "lambda"
    return "none"


def _resolve_user_key(platform: str, identifier: str) -> str:
    """Resolve a platform-specific user identifier to a canonical Cleanarr user key."""
    if not identifier:
        return ""
    
    aliases_raw = os.environ.get("CLEANARR_USER_ALIASES_JSON", "")
    if not aliases_raw:
        return identifier.strip().lower()
        
    try:
        aliases = json.loads(aliases_raw)
        if not isinstance(aliases, dict):
            return identifier.strip().lower()
            
        # aliases: { "canonical_user": { "plex": "plex_user", "jellyfin": "jf_user" } }
        search_val = identifier.strip().lower()
        for canonical_key, platforms in aliases.items():
            if isinstance(platforms, dict):
                platform_val = str(platforms.get(platform) or "").strip().lower()
                if platform_val == search_val:
                    return canonical_key.lower()
            elif str(platforms).strip().lower() == search_val: # legacy fallback
                return canonical_key.lower()
                
    except Exception:
        pass
        
    return identifier.strip().lower()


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


def _compute_event_flags(
    event_name: str,
    action_name: str,
    platform: str = "plex",
    payload: dict | None = None,
) -> dict:
    evt = (event_name or "").lower()
    act = (action_name or "").lower()

    if platform == "jellyfin":
        is_finished = evt == "itemmarkplayed" or (
            evt in ("playbackstop", "playbackstopped") and _is_played_to_completion(payload)
        )
        is_removed = False # Jellyfin doesn't typically send library.remove via standard webhooks
        is_paused = evt == "playbackpaused"
        is_stopped = evt in ("playbackstop", "playbackstopped")
    else:
        is_finished = evt == "media.scrobble" or act == "mark_watched"
        is_removed = evt == "library.remove"
        is_paused = evt == "media.pause"
        is_stopped = evt == "media.stop"

    return {
        "finished": is_finished,
        "removed": is_removed,
        "paused": is_paused,
        "stopped": is_stopped,
        "actionable": bool(is_finished or is_removed or is_paused or is_stopped),
        "recorded": bool(is_finished or is_removed),
    }

def _hmac(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()

def _signing_key(secret_key: str, date_stamp: str, region: str, service: str) -> bytes:
    k_date = _hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    return _hmac(k_service, "aws4_request")

def _canonical_query(query: str) -> str:
    if not query:
        return ""
    parts = parse_qsl(query, keep_blank_values=True)
    parts.sort()
    return "&".join(
        f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in parts
    )

def _form_fields(body: bytes, content_type: str) -> dict[str, str]:
    content_type_lower = (content_type or "").lower()
    if "application/x-www-form-urlencoded" in content_type_lower:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        return {key: (values[0] if values else "") for key, values in parsed.items()}
    if "multipart/form-data" not in content_type_lower:
        return {}

    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    message = BytesParser(policy=email_policy).parsebytes(header + body)
    fields: dict[str, str] = {}
    parts = message.iter_parts() if message.is_multipart() else (message,)
    for part in parts:
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            content = part.get_content()
            fields[name] = content if isinstance(content, str) else ""
            continue
        charset = part.get_content_charset() or "utf-8"
        fields[name] = payload.decode(charset, errors="replace")
    return fields


def _fetch_oidc_access_token() -> str:
    body = urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": OIDC_CLIENT_ID,
            "client_secret": OIDC_CLIENT_SECRET,
            "scope": OIDC_SCOPE,
        }
    ).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(1, 6):
        req = Request(
            OIDC_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=5, context=_TLS_CONTEXT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            LOG.warning("OIDC token fetch failed (attempt %s/5): %s", attempt, exc)
            time.sleep(0.4 * (2 ** (attempt - 1)))
            continue

        token = (payload.get("access_token") or "").strip()
        if token:
            return token
        last_error = RuntimeError("OIDC token endpoint returned no access_token")
        LOG.warning("OIDC token fetch returned empty access_token (attempt %s/5)", attempt)
        time.sleep(0.4 * (2 ** (attempt - 1)))

    raise RuntimeError("OIDC token fetch failed after 5 attempts") from last_error


def _assume_role_with_web_identity() -> dict:
    token = _fetch_oidc_access_token()

    query = urlencode(
        {
            "Action": "AssumeRoleWithWebIdentity",
            "Version": "2011-06-15",
            "RoleArn": AWS_ROLE_ARN,
            "RoleSessionName": AWS_ROLE_SESSION_NAME,
            "WebIdentityToken": token,
        }
    )
    req = Request(f"{STS_ENDPOINT}/?{query}", method="GET")
    with urlopen(req, timeout=15, context=_TLS_CONTEXT) as resp:
        payload = resp.read().decode("utf-8")

    root = ET.fromstring(payload)
    creds = root.find(".//{*}Credentials")
    if creds is None:
        raise RuntimeError("STS AssumeRoleWithWebIdentity response missing Credentials")

    access_key = creds.findtext("{*}AccessKeyId", "").strip()
    secret_key = creds.findtext("{*}SecretAccessKey", "").strip()
    session_token = creds.findtext("{*}SessionToken", "").strip()
    expiration_raw = creds.findtext("{*}Expiration", "").strip()
    if not access_key or not secret_key:
        raise RuntimeError("STS AssumeRoleWithWebIdentity returned empty credentials")
    if not expiration_raw:
        raise RuntimeError("STS AssumeRoleWithWebIdentity returned empty expiration")

    expires_at = datetime.datetime.strptime(expiration_raw, "%Y-%m-%dT%H:%M:%SZ")
    return {
        "access_key": access_key,
        "secret_key": secret_key,
        "session_token": session_token,
        "expires_at": expires_at,
    }

def _get_signing_credentials() -> dict:
    with _CREDENTIAL_LOCK:
        now = datetime.datetime.utcnow()
        if (
            _CREDENTIAL_CACHE["access_key"]
            and now < (_CREDENTIAL_CACHE["expires_at"] - datetime.timedelta(minutes=2))
        ):
            return _CREDENTIAL_CACHE.copy()

        refreshed = _assume_role_with_web_identity()
        _CREDENTIAL_CACHE.update(refreshed)
        return _CREDENTIAL_CACHE.copy()


def _get_queue_client():
    try:
        import boto3
    except Exception:
        LOG.exception("SQS sink requested but boto3 is unavailable")
        return None

    try:
        credentials = _get_signing_credentials()
        return boto3.client(
            "sqs",
            region_name=_queue_region(),
            aws_access_key_id=credentials["access_key"],
            aws_secret_access_key=credentials["secret_key"],
            aws_session_token=credentials["session_token"],
        )
    except Exception:
        LOG.exception("Failed to initialize SQS client")
        return None

def sign_headers(url: str, body: bytes, content_type: str, token: str = "") -> dict:
    credentials = _get_signing_credentials()
    parsed = urlsplit(url)
    host = parsed.netloc
    canonical_uri = parsed.path or "/"
    canonical_query = _canonical_query(parsed.query)

    timestamp = datetime.datetime.utcnow()
    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = timestamp.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()

    canonical_headers_map = {
        "content-type": content_type,
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    effective_token = token or WEBHOOK_SECRET
    if effective_token:
        canonical_headers_map["x-cleanarr-webhook-token"] = effective_token
    if credentials["session_token"]:
        canonical_headers_map["x-amz-security-token"] = credentials["session_token"]

    ordered_header_names = sorted(canonical_headers_map.keys())
    canonical_headers = "".join(
        f"{name}:{' '.join(str(canonical_headers_map[name]).strip().split())}\n"
        for name in ordered_header_names
    )
    signed_headers = ";".join(ordered_header_names)

    canonical_request = "\n".join(
        [
            "POST",
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f"{date_stamp}/{AWS_REGION}/lambda/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    signing_key = _signing_key(credentials["secret_key"], date_stamp, AWS_REGION, "lambda")
    signature = hmac.new(
        signing_key,
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    headers = {
        "Content-Type": content_type,
        "Host": host,
        "X-Amz-Content-Sha256": payload_hash,
        "X-Amz-Date": amz_date,
        "Authorization": (
            "AWS4-HMAC-SHA256 "
            f"Credential={credentials['access_key']}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, "
            f"Signature={signature}"
        ),
    }
    if effective_token:
        headers["X-Cleanarr-Webhook-Token"] = effective_token
    if credentials["session_token"]:
        headers["X-Amz-Security-Token"] = credentials["session_token"]
    return headers


def _parse_jellyfin_webhook_event(body: bytes, remote_addr: str, method: str) -> dict:
    payload = None
    try:
        payload = json.loads(body.decode("utf-8")) if body else None
    except Exception:
        LOG.exception("Failed to parse Jellyfin webhook JSON")

    if not isinstance(payload, dict):
        return {
            "received_at": datetime.datetime.utcnow().isoformat() + "Z",
            "remote_addr": remote_addr,
            "method": method,
            "platform": "jellyfin",
            "error": "invalid_payload"
        }

    event_name = payload.get("NotificationType") or ""
    
    # Extract user
    user_name = payload.get("NotificationUsername") or payload.get("UserId") or ""
    canonical_user = _resolve_user_key("jellyfin", user_name)
    
    # Extract metadata
    title = payload.get("ItemName") or payload.get("Name")
    mtype = (payload.get("ItemType") or "").lower()
    
    # Extract external IDs if available (TMDB/IMDB)
    provider_ids = payload.get("ProviderIds") or {}
    guid = None
    if provider_ids.get("Imdb"):
        guid = f"imdb://{provider_ids['Imdb']}"
    elif provider_ids.get("Tmdb"):
        guid = f"tmdb://{provider_ids['Tmdb']}"

    return {
        "received_at": datetime.datetime.utcnow().isoformat() + "Z",
        "remote_addr": remote_addr,
        "method": method,
        "platform": "jellyfin",
        "event": event_name,
        "action": "",
        **_compute_event_flags(event_name, "", platform="jellyfin", payload=payload),
        "payload": payload,
        "account": {
            "id": payload.get("UserId"),
            "title": canonical_user,
        },
        "metadata": {
            "guid": guid,
            "ratingKey": None,
            "title": html.unescape(payload.get("ItemName") or payload.get("Name") or ""),
            "type": "episode" if mtype in ("episode", "series") else "movie" if mtype == "movie" else mtype,
            "librarySectionTitle": None,
            "sectionTitle": None,
            "parentTitle": html.unescape(payload.get("SeriesName") or ""),
            "index": payload.get("IndexNumber") or payload.get("EpisodeNumber"),
            "parentIndex": payload.get("ParentIndexNumber") or payload.get("SeasonNumber"),
            "year": payload.get("Year") or payload.get("ProductionYear"),
            "grandparentTitle": html.unescape(payload.get("SeriesName") or ""),
            "path": payload.get("Path") or payload.get("path") or payload.get("ItemPath") or payload.get("MediaPath") or "",
        }
    }


def _parse_webhook_event(body: bytes, content_type: str, query_string: str, remote_addr: str, method: str) -> dict:
    payload = None
    event_name = None
    action_name = None
    parsed_query = dict(parse_qsl(query_string, keep_blank_values=True))

    if method == "POST":
        content_type_lower = (content_type or "").lower()
        if "application/json" in content_type_lower:
            payload = json.loads(body.decode("utf-8")) if body else None
        elif "multipart/form-data" in content_type_lower or "application/x-www-form-urlencoded" in content_type_lower:
            form = _form_fields(body, content_type)
            event_name = form.get("event") or parsed_query.get("event")
            action_name = form.get("action") or parsed_query.get("action")
            payload_raw = form.get("payload")
            if payload_raw:
                payload = json.loads(payload_raw)
        else:
            try:
                payload = json.loads(body.decode("utf-8")) if body else None
            except json.JSONDecodeError:
                payload = None

    if isinstance(payload, dict):
        event_name = event_name or payload.get("event")
        action_name = action_name or payload.get("action")
        account = payload.get("Account") or payload.get("account")
        meta = payload.get("Metadata") or payload.get("metadata")
    else:
        account = None
        meta = None

    if not account and isinstance(payload, dict) and payload.get("user"):
        account = {"title": payload.get("user")}
    if not meta and isinstance(payload, dict) and payload.get("rating_key"):
        meta = {"ratingKey": payload.get("rating_key")}

    # Resolve Plex user
    raw_user = account.get("title") if isinstance(account, dict) else None
    canonical_user = _resolve_user_key("plex", raw_user)

    return {
        "received_at": datetime.datetime.utcnow().isoformat() + "Z",
        "remote_addr": remote_addr,
        "method": method,
        "platform": "plex",
        "event": event_name,
        "action": action_name,
        **_compute_event_flags(event_name, action_name, platform="plex"),
        "payload": payload,
        "account": {
            "id": account.get("id") if isinstance(account, dict) else None,
            "title": canonical_user,
        }
        if account
        else None,
        "metadata": {
            "guid": meta.get("guid") if isinstance(meta, dict) else None,
            "ratingKey": meta.get("ratingKey") if isinstance(meta, dict) else None,
            "title": meta.get("title") if isinstance(meta, dict) else None,
            "type": meta.get("type") if isinstance(meta, dict) else None,
            "librarySectionTitle": meta.get("librarySectionTitle") if isinstance(meta, dict) else None,
            "sectionTitle": meta.get("sectionTitle") if isinstance(meta, dict) else None,
            "parentTitle": meta.get("parentTitle") if isinstance(meta, dict) else None,
            "index": meta.get("index") if isinstance(meta, dict) else None,
            "parentIndex": meta.get("parentIndex") if isinstance(meta, dict) else None,
            "grandparentTitle": meta.get("grandparentTitle") if isinstance(meta, dict) else None,
        }
        if meta
        else None,
    }


def _publish_webhook_event_to_sqs(ev: dict) -> bool:
    queue_url = _queue_url()
    if not queue_url:
        return False

    client = _get_queue_client()
    if client is None:
        return False

    try:
        client.send_message(
            QueueUrl=queue_url,
            MessageBody=json.dumps(ev, default=str, ensure_ascii=False),
        )
        return True
    except Exception:
        LOG.exception("Failed to publish webhook event to SQS")
        return False


def _library_name_from_event(webhook_event: dict | None) -> str:
    if not isinstance(webhook_event, dict):
        return ""

    metadata = webhook_event.get("metadata")
    if isinstance(metadata, dict):
        for key in ("librarySectionTitle", "sectionTitle", "library"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    payload = webhook_event.get("payload")
    if isinstance(payload, dict):
        meta = payload.get("Metadata") or payload.get("metadata")
        if isinstance(meta, dict):
            for key in ("librarySectionTitle", "sectionTitle", "library"):
                value = meta.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()

    return ""


def _should_ignore_event(webhook_event: dict | None) -> bool:
    if _ignored_path_for_event(webhook_event):
        return True

    ignored = _ignored_libraries()
    if not ignored:
        return False

    library_name = _library_name_from_event(webhook_event)
    if not library_name:
        return False

    return library_name.casefold() in ignored


def _forward_webhook_request(body: bytes, content_type: str, token: str):
    lambda_url = _forward_url()
    if not lambda_url:
        return None

    target = f"{lambda_url}/plex/webhook"
    headers = sign_headers(target, body, content_type, token)
    req = Request(target, data=body, headers=headers, method="POST")

    log_level = logging.INFO
    try:
        with urlopen(req, timeout=30, context=_TLS_CONTEXT) as resp:
            payload = resp.read()
            status = resp.status
            response_content_type = resp.headers.get("Content-Type", "application/json")
    except HTTPError as exc:
        status = exc.code
        response_content_type = exc.headers.get("Content-Type", "application/json")
        payload = exc.read()
    except URLError:
        log_level = logging.WARNING
        status = 502
        response_content_type = "application/json"
        payload = b'{"error":"upstream_unreachable"}\n'

    LOG.log(log_level, "Webhook forwarding result target=lambda status=%d response_bytes=%d", status, len(payload))
    return {
        "status": status,
        "content_type": response_content_type,
        "payload": payload,
    }

def _parse_emby_webhook_event(body: bytes, remote_addr: str, method: str) -> dict:
    payload = None
    try:
        payload = json.loads(body.decode("utf-8")) if body else None
    except Exception:
        LOG.exception("Failed to parse Emby webhook JSON")

    if not isinstance(payload, dict):
        return {
            "received_at": datetime.datetime.utcnow().isoformat() + "Z",
            "remote_addr": remote_addr,
            "method": method,
            "platform": "emby",
            "error": "invalid_payload",
        }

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
    canonical_user = _resolve_user_key("emby", raw_user)
    event = map_emby_webhook_payload(
        payload,
        remote_addr=remote_addr,
        method=method,
        canonical_user=canonical_user,
    )
    event["received_at"] = datetime.datetime.utcnow().isoformat() + "Z"
    return event


SENSITIVE_PARAM_PATTERN = re.compile(
    r"([?&][a-zA-Z0-9_-]*(?:token|apikey|api[_-]key|secret|auth|password|key|sig(?:nature)?)[a-zA-Z0-9_-]*=)[^&\s\"]*",
    re.IGNORECASE,
)


def redact_query_string(message: str) -> str:
    """Redact sensitive query parameters (token, apikey, secret, etc.) from access logs."""
    return SENSITIVE_PARAM_PATTERN.sub(r"\g<1>[REDACTED]", message)


class ProxyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/healthz":
            self.send_response(404)
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}\n')

    def do_POST(self):
        parsed_url = urlsplit(self.path)
        is_plex = parsed_url.path == "/plex/webhook"
        is_jellyfin = parsed_url.path in ("/jellyfin/webhook", "/emby/webhook")
        
        if not is_plex and not is_jellyfin:
            self.send_response(404)
            self.end_headers()
            return

        raw_content_length = self.headers.get("Content-Length")
        if raw_content_length is None:
            content_len = 0
        else:
            try:
                content_len = int(raw_content_length.strip())
            except ValueError:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"error","message":"Invalid Content-Length"}\n')
                return
            if content_len < 0:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"error","message":"Invalid Content-Length"}\n')
                return
            if content_len > MAX_WEBHOOK_BODY_BYTES:
                self.send_response(413)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"error","message":"Payload Too Large"}\n')
                return
        body = self.rfile.read(content_len) if content_len > 0 else b""
        content_type = self.headers.get("Content-Type", "application/json")
        query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))

        secrets = (
            (WEBHOOK_SECRET, WEBHOOK_SECRET_PREVIOUS)
            if is_plex
            else (JELLYFIN_WEBHOOK_SECRET, JELLYFIN_WEBHOOK_SECRET_PREVIOUS)
        )
        accepted, auth_reason = verify_from_http(
            secrets=secrets,
            headers=self.headers,
            query_token=query.get("token"),
            body=body,
        )
        if not accepted:
            LOG.warning(
                "Unauthorized %s webhook attempt from %s reason=%s",
                "plex" if is_plex else "jellyfin",
                self.client_address[0] if self.client_address else "unknown",
                auth_reason,
            )
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"error","message":"Unauthorized"}\n')
            return

        # Prefer the caller-provided token when forwarding; fall back to the
        # configured secret so upstream can re-verify without re-deriving HMAC.
        token = extract_token(self.headers, query_token=query.get("token")) or (
            WEBHOOK_SECRET if is_plex else JELLYFIN_WEBHOOK_SECRET
        )

        if _queue_url():
            try:
                if is_plex:
                    webhook_event = _parse_webhook_event(
                        body,
                        content_type,
                        parsed_url.query,
                        self.client_address[0] if self.client_address else "",
                        self.command,
                    )
                else:
                    webhook_event = _parse_jellyfin_webhook_event(
                        body,
                        self.client_address[0] if self.client_address else "",
                        self.command,
                    )
            except Exception:
                LOG.exception("Failed to normalize webhook event for SQS sink")
                webhook_event = None

            if _should_ignore_event(webhook_event):
                library_name = _library_name_from_event(webhook_event)
                ignored_path = _ignored_path_for_event(webhook_event)
                LOG.info("Ignoring webhook event from filtered library '%s' or protected path", library_name)
                response = json.dumps(
                    {
                        "status": "ignored",
                        "reason": "ignored_path" if ignored_path else "ignored_library",
                        "library": library_name,
                        "path_prefix": ignored_path,
                        "sink": _proxy_sink_mode(),
                    }
                ).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(response + b"\n")
                return

            publish_failed = False
            if webhook_event is not None and _publish_webhook_event_to_sqs(webhook_event):
                response = json.dumps(
                    {
                        "status": "ok",
                        "queued": True,
                        "sink": _proxy_sink_mode(),
                        "recorded": bool(webhook_event.get("recorded")),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(response + b"\n")
                return
            publish_failed = True

            if _forward_url():
                LOG.info("Falling back to Lambda forwarding after SQS sink failure")
            elif publish_failed:
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"sqs_publish_failed"}\n')
                return

        forwarded = _forward_webhook_request(body, content_type, token)
        if forwarded is None:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"CLEANARR_WEBHOOK_FORWARD_URL not set"}\n')
            return

        self.send_response(forwarded["status"])
        self.send_header("Content-Type", forwarded["content_type"])
        self.end_headers()
        self.wfile.write(forwarded["payload"])

    def log_message(self, format, *args):
        message = format % args
        LOG.info("%s - %s", self.address_string(), redact_query_string(message))

def run_proxy(port: int):
    LOG.info("Starting cleanarr webhook proxy on :%s (sink=%s)", port, _proxy_sink_mode())
    HTTPServer(("0.0.0.0", port), ProxyHandler).serve_forever()

