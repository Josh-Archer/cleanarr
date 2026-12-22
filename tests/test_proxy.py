import unittest
import os
import io
import json
import ssl
from unittest.mock import patch, MagicMock
from http.server import HTTPServer
from urllib.error import HTTPError, URLError

import apps.webhook.main as main_module
import cleanarr.webhook.proxy as proxy_module

class TestProxy(unittest.TestCase):
    def setUp(self):
        # Reset environment before each test
        if "CLEANARR_WEBHOOK_FORWARD_URL" in os.environ:
            del os.environ["CLEANARR_WEBHOOK_FORWARD_URL"]
        if "CLEANARR_WEBHOOK_QUEUE_URL" in os.environ:
            del os.environ["CLEANARR_WEBHOOK_QUEUE_URL"]
        if "CLEANARR_WEBHOOK_QUEUE_REGION" in os.environ:
            del os.environ["CLEANARR_WEBHOOK_QUEUE_REGION"]

    @patch("apps.webhook.main.run_proxy")
    @patch("apps.webhook.main._start_background_threads")
    @patch("apps.webhook.main.APP")
    def test_proxy_mode_enabled(self, mock_app, mock_threads, mock_run_proxy):
        with patch.dict(os.environ, {"CLEANARR_WEBHOOK_FORWARD_URL": "http://lambda"}):
            main_module.main()
            mock_run_proxy.assert_called_once()
            mock_app.run.assert_not_called()
            mock_threads.assert_not_called()

    @patch("apps.webhook.main.run_proxy")
    @patch("apps.webhook.main._start_background_threads")
    @patch("apps.webhook.main.APP")
    def test_proxy_mode_enabled_when_queue_url_is_set(self, mock_app, mock_threads, mock_run_proxy):
        with patch.dict(os.environ, {"CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.example/queue"}):
            main_module.main()
            mock_run_proxy.assert_called_once()
            mock_app.run.assert_not_called()
            mock_threads.assert_not_called()

    @patch("apps.webhook.main.run_proxy")
    @patch("apps.webhook.main._start_background_threads")
    @patch("apps.webhook.main.APP")
    def test_direct_mode_enabled(self, mock_app, mock_threads, mock_run_proxy):
        with patch.dict(os.environ, {"CLEANARR_WEBHOOK_FORWARD_URL": "", "CLEANARR_WEBHOOK_QUEUE_URL": ""}):
            main_module.main()
            mock_run_proxy.assert_not_called()
            mock_app.run.assert_called_once()
            mock_threads.assert_called_once()

class TestProxyHandler(unittest.TestCase):
    def setUp(self):
        # We need to mock the socket and server to avoid actual network binding
        self.mock_request = MagicMock()
        self.mock_server = MagicMock()
        self.mock_server.server_address = ("0.0.0.0", 8000)

    @patch("cleanarr.webhook.proxy.urlopen")
    @patch("cleanarr.webhook.proxy.sign_headers")
    def test_do_POST_forwarding_logs_only_safe_summary(self, mock_sign, mock_urlopen):
        request_body = b'{"message":"fixture-request-body"}'
        response_body = b'{"message":"fixture-response-body"}'
        response_type = "application/json; fixture-response-type"
        response_headers = {"Content-Type": response_type, "Set-Cookie": "session=fixture-response-cookie"}
        request_token = "fixture-request-token"
        authorization = "fixture-authorization"
        upstream_url = "http://lambda/fixture-upstream-url"
        error_reason = "fixture-connection-error"
        mock_sign.return_value = {"Authorization": authorization, "Content-Type": "application/json"}

        for status in (200, 403, 502):
            with self.subTest(status=status):
                mock_sign.reset_mock()
                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = None
                expected_body = response_body
                expected_type = response_type
                if status == 200:
                    response = mock_urlopen.return_value.__enter__.return_value
                    response.read.return_value = response_body
                    response.status = status
                    response.headers = response_headers
                elif status == 403:
                    mock_urlopen.side_effect = HTTPError(
                        upstream_url, status, "Forbidden", response_headers, io.BytesIO(response_body)
                    )
                else:
                    mock_urlopen.side_effect = URLError(error_reason)
                    expected_body = b'{"error":"upstream_unreachable"}\n'
                    expected_type = "application/json"

                with patch.object(proxy_module.ProxyHandler, "setup"), \
                     patch.object(proxy_module.ProxyHandler, "handle"), \
                     patch.object(proxy_module.ProxyHandler, "finish"):
                    handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

                handler.path = f"/plex/webhook?token={request_token}"
                handler.headers = {"Content-Length": str(len(request_body)), "Content-Type": "application/json"}
                handler.rfile = io.BytesIO(request_body)
                handler.wfile = io.BytesIO()
                handler.send_response = MagicMock()
                handler.send_header = MagicMock()
                handler.end_headers = MagicMock()

                with patch.dict(os.environ, {"CLEANARR_WEBHOOK_FORWARD_URL": upstream_url}), \
                     patch.object(proxy_module, "WEBHOOK_SECRET", request_token), \
                     patch.object(proxy_module, "WEBHOOK_SECRET_PREVIOUS", ""), \
                     patch.object(proxy_module, "_queue_url", return_value=""), \
                     self.assertLogs(proxy_module.LOG, level="DEBUG") as logs:
                    handler.do_POST()

                self.assertEqual(handler.wfile.getvalue(), expected_body)
                handler.send_response.assert_called_once_with(status)
                handler.send_header.assert_called_once_with("Content-Type", expected_type)
                mock_sign.assert_called_once_with(
                    f"{upstream_url}/plex/webhook", request_body, "application/json", request_token
                )
                request = mock_urlopen.call_args.args[0]
                self.assertEqual(mock_urlopen.call_count, 1)
                self.assertEqual(request.data, request_body)
                self.assertEqual(request.get_header("Authorization"), authorization)
                context = mock_urlopen.call_args.kwargs["context"]
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(context.check_hostname)
                self.assertEqual(
                    [record.getMessage() for record in logs.records],
                    [f"Webhook forwarding result target=lambda status={status} response_bytes={len(expected_body)}"],
                )
                for value in (
                    "fixture-request-body", "fixture-response-body", "fixture-response-type", "fixture-response-cookie",
                    request_token, authorization, upstream_url, error_reason,
                ):
                    self.assertNotIn(value, "\n".join(logs.output))

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    @patch("cleanarr.webhook.proxy._parse_webhook_event")
    def test_do_POST_publishes_to_sqs_when_queue_configured(self, mock_parse, mock_publish, mock_forward):
        mock_parse.return_value = {
            "event": "media.scrobble",
            "recorded": True,
            "metadata": {"librarySectionTitle": "TV Shows"},
        }
        mock_publish.return_value = True

        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": "2", "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.dict(
            os.environ,
            {
                "CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/031332257715/cleanarr-webhook-events",
                "CLEANARR_WEBHOOK_QUEUE_REGION": "us-east-1",
            },
        ):
            handler.do_POST()

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["queued"])
        self.assertEqual(payload["sink"], "sqs")
        handler.send_response.assert_called_with(200)
        mock_publish.assert_called_once()
        mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    @patch("cleanarr.webhook.proxy._parse_webhook_event")
    def test_do_POST_falls_back_to_lambda_when_sqs_enqueue_fails(self, mock_parse, mock_publish, mock_forward):
        mock_parse.return_value = {"event": "media.scrobble", "recorded": True}
        mock_publish.return_value = False
        mock_forward.return_value = {
            "status": 200,
            "content_type": "application/json",
            "payload": b'{"status":"ok"}',
        }

        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": "2", "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.dict(
            os.environ,
            {
                "CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/031332257715/cleanarr-webhook-events",
                "CLEANARR_WEBHOOK_QUEUE_REGION": "us-east-1",
                "CLEANARR_WEBHOOK_FORWARD_URL": "http://lambda",
            },
        ):
            handler.do_POST()

        self.assertEqual(handler.wfile.getvalue(), b'{"status":"ok"}')
        handler.send_response.assert_called_with(200)
        mock_publish.assert_called_once()
        mock_forward.assert_called_once()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    @patch("cleanarr.webhook.proxy._parse_webhook_event")
    def test_do_POST_ignores_filtered_library_before_enqueue(self, mock_parse, mock_publish, mock_forward):
        mock_parse.return_value = {
            "event": "media.scrobble",
            "recorded": True,
            "metadata": {"librarySectionTitle": "zBroken"},
        }

        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": "2", "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.dict(
            os.environ,
            {
                "CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/031332257715/cleanarr-webhook-events",
                "CLEANARR_WEBHOOK_QUEUE_REGION": "us-east-1",
                "CLEANARR_WEBHOOK_IGNORED_LIBRARIES": "zBroken",
            },
        ):
            handler.do_POST()

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "ignored")
        self.assertEqual(payload["reason"], "ignored_library")
        self.assertEqual(payload["library"], "zBroken")
        handler.send_response.assert_called_with(202)
        mock_publish.assert_not_called()
        mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    @patch("cleanarr.webhook.proxy._parse_jellyfin_webhook_event")
    def test_do_POST_ignores_protected_path_before_enqueue(self, mock_parse, mock_publish, mock_forward):
        mock_parse.return_value = {
            "event": "itemmarkplayed",
            "recorded": True,
            "metadata": {"path": "/media/protected/Movie.mkv"},
        }

        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/jellyfin/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": "2", "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.dict(
            os.environ,
            {
                "CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/031332257715/cleanarr-webhook-events",
                "CLEANARR_WEBHOOK_QUEUE_REGION": "us-east-1",
                "CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES": "/media/protected",
            },
        ):
            handler.do_POST()

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "ignored")
        self.assertEqual(payload["reason"], "ignored_path")
        self.assertEqual(payload["path_prefix"], "/media/protected")
        handler.send_response.assert_called_with(202)
        mock_publish.assert_not_called()
        mock_forward.assert_not_called()

    def test_do_GET_healthz(self):
        with patch.object(proxy_module.ProxyHandler, 'setup'), \
             patch.object(proxy_module.ProxyHandler, 'handle'), \
             patch.object(proxy_module.ProxyHandler, 'finish'):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)
        
        handler.path = "/healthz"
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        handler.do_GET()

        self.assertIn(b'{"ok":true}', handler.wfile.getvalue())
        handler.send_response.assert_called_with(200)

    def test_do_GET_404(self):
        with patch.object(proxy_module.ProxyHandler, 'setup'), \
             patch.object(proxy_module.ProxyHandler, 'handle'), \
             patch.object(proxy_module.ProxyHandler, 'finish'):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)
        
        handler.path = "/unknown"
        handler.send_response = MagicMock()
        handler.end_headers = MagicMock()

        handler.do_GET()

        handler.send_response.assert_called_with(404)

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    def test_do_POST_rejects_missing_secret_when_enabled(self, mock_publish, mock_forward):
        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": "2", "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.object(proxy_module, "WEBHOOK_SECRET", "required-secret"), \
             patch.object(proxy_module, "WEBHOOK_SECRET_PREVIOUS", ""), \
             patch.dict(
                 os.environ,
                 {"CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.example/queue"},
             ):
            handler.do_POST()

        self.assertEqual(handler.send_response.call_args[0][0], 401)
        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "error")
        mock_publish.assert_not_called()
        mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    @patch("cleanarr.webhook.proxy._parse_webhook_event")
    def test_do_POST_accepts_valid_secret_when_enabled(self, mock_parse, mock_publish, mock_forward):
        mock_parse.return_value = {
            "event": "media.scrobble",
            "recorded": True,
            "metadata": {"librarySectionTitle": "TV Shows"},
        }
        mock_publish.return_value = True

        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {
            "Content-Length": "2",
            "Content-Type": "application/json",
            "X-Cleanarr-Webhook-Token": "required-secret",
        }
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.object(proxy_module, "WEBHOOK_SECRET", "required-secret"), \
             patch.object(proxy_module, "WEBHOOK_SECRET_PREVIOUS", ""), \
             patch.dict(
                 os.environ,
                 {"CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.example/queue"},
             ):
            handler.do_POST()

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "ok")
        handler.send_response.assert_called_with(200)
        mock_publish.assert_called_once()
        mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    def test_do_POST_rejects_invalid_hmac_when_enabled(self, mock_publish, mock_forward):
        body = b'{"event":"media.scrobble"}'
        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": "application/json",
            "X-Cleanarr-Signature": "sha256=deadbeef",
        }
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        with patch.object(proxy_module, "WEBHOOK_SECRET", "hmac-secret"), \
             patch.object(proxy_module, "WEBHOOK_SECRET_PREVIOUS", ""), \
             patch.dict(
                 os.environ,
                 {"CLEANARR_WEBHOOK_QUEUE_URL": "https://sqs.example/queue"},
             ):
            handler.do_POST()

        self.assertEqual(handler.send_response.call_args[0][0], 401)
        mock_publish.assert_not_called()
        mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    def test_do_POST_rejects_negative_content_length_without_reading(self, mock_publish, mock_forward):
        for raw_len in ("-1", "-42"):
            with self.subTest(content_length=raw_len):
                with patch.object(proxy_module.ProxyHandler, "setup"), \
                     patch.object(proxy_module.ProxyHandler, "handle"), \
                     patch.object(proxy_module.ProxyHandler, "finish"):
                    handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

                handler.path = "/plex/webhook"
                handler.command = "POST"
                handler.headers = {"Content-Length": raw_len, "Content-Type": "application/json"}
                handler.rfile = MagicMock()
                handler.wfile = io.BytesIO()
                handler.send_response = MagicMock()
                handler.send_header = MagicMock()
                handler.end_headers = MagicMock()
                handler.client_address = ("127.0.0.1", 12345)

                handler.do_POST()

                handler.send_response.assert_called_once_with(400)
                handler.rfile.read.assert_not_called()
                payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
                self.assertEqual(payload["status"], "error")
                mock_publish.assert_not_called()
                mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    def test_do_POST_rejects_non_numeric_content_length_without_reading(self, mock_publish, mock_forward):
        for raw_len in ("abc", "", "12.5"):
            with self.subTest(content_length=raw_len):
                with patch.object(proxy_module.ProxyHandler, "setup"), \
                     patch.object(proxy_module.ProxyHandler, "handle"), \
                     patch.object(proxy_module.ProxyHandler, "finish"):
                    handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

                handler.path = "/plex/webhook"
                handler.command = "POST"
                handler.headers = {"Content-Length": raw_len, "Content-Type": "application/json"}
                handler.rfile = MagicMock()
                handler.wfile = io.BytesIO()
                handler.send_response = MagicMock()
                handler.send_header = MagicMock()
                handler.end_headers = MagicMock()
                handler.client_address = ("127.0.0.1", 12345)

                handler.do_POST()

                handler.send_response.assert_called_once_with(400)
                handler.rfile.read.assert_not_called()
                payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
                self.assertEqual(payload["status"], "error")
                mock_publish.assert_not_called()
                mock_forward.assert_not_called()

    @patch("cleanarr.webhook.proxy._forward_webhook_request")
    @patch("cleanarr.webhook.proxy._publish_webhook_event_to_sqs")
    def test_do_POST_rejects_oversized_content_length_without_reading(self, mock_publish, mock_forward):
        oversized = str(proxy_module.MAX_WEBHOOK_BODY_BYTES + 1)
        with patch.object(proxy_module.ProxyHandler, "setup"), \
             patch.object(proxy_module.ProxyHandler, "handle"), \
             patch.object(proxy_module.ProxyHandler, "finish"):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        handler.path = "/plex/webhook"
        handler.command = "POST"
        handler.headers = {"Content-Length": oversized, "Content-Type": "application/json"}
        handler.rfile = MagicMock()
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.client_address = ("127.0.0.1", 12345)

        handler.do_POST()

        handler.send_response.assert_called_once_with(413)
        handler.rfile.read.assert_not_called()
        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        self.assertEqual(payload["status"], "error")
        mock_publish.assert_not_called()
        mock_forward.assert_not_called()


class TestOidcRetryAndFormParse(unittest.TestCase):
    @patch("cleanarr.webhook.proxy.time.sleep", return_value=None)
    @patch("cleanarr.webhook.proxy.urlopen")
    def test_fetch_oidc_retries_connection_refused(self, mock_urlopen, _sleep):
        success = MagicMock()
        success.read.return_value = b'{"access_token":"tok-1"}'
        mock_urlopen.side_effect = [
            URLError(ConnectionRefusedError("Connection refused")),
            URLError(ConnectionRefusedError("Connection refused")),
            MagicMock(__enter__=lambda inner: success, __exit__=MagicMock(return_value=False)),
        ]

        with patch.object(proxy_module, "OIDC_TOKEN_URL", "http://pocket-id/api/oidc/token"), \
             patch.object(proxy_module, "OIDC_CLIENT_ID", "client"), \
             patch.object(proxy_module, "OIDC_CLIENT_SECRET", "secret"):
            token = proxy_module._fetch_oidc_access_token()

        self.assertEqual(token, "tok-1")
        self.assertEqual(mock_urlopen.call_count, 3)
        for call in mock_urlopen.call_args_list:
            context = call.kwargs["context"]
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)

    @patch("cleanarr.webhook.proxy.urlopen")
    @patch("cleanarr.webhook.proxy._fetch_oidc_access_token", return_value="tok-1")
    def test_assume_role_verifies_tls(self, _fetch_token, mock_urlopen):
        response = mock_urlopen.return_value.__enter__.return_value
        response.read.return_value = b"""
            <AssumeRoleWithWebIdentityResponse>
                <Credentials>
                    <AccessKeyId>test-key</AccessKeyId>
                    <SecretAccessKey>test-secret</SecretAccessKey>
                    <SessionToken>test-token</SessionToken>
                    <Expiration>2030-01-01T00:00:00Z</Expiration>
                </Credentials>
            </AssumeRoleWithWebIdentityResponse>
        """

        self.assertEqual(proxy_module._assume_role_with_web_identity()["access_key"], "test-key")
        context = mock_urlopen.call_args.kwargs["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_form_fields_urlencoded(self):
        body = b"event=media.scrobble&payload=%7B%22ok%22%3Atrue%7D"
        fields = proxy_module._form_fields(body, "application/x-www-form-urlencoded")
        self.assertEqual(fields["event"], "media.scrobble")
        self.assertEqual(fields["payload"], '{"ok":true}')

    def test_form_fields_multipart(self):
        body = (
            b"--abc\r\n"
            b'Content-Disposition: form-data; name="event"\r\n\r\n'
            b"media.play\r\n"
            b"--abc\r\n"
            b'Content-Disposition: form-data; name="payload"\r\n\r\n'
            b'{"librarySectionTitle":"TV"}\r\n'
            b"--abc--\r\n"
        )
        fields = proxy_module._form_fields(body, "multipart/form-data; boundary=abc")
        self.assertEqual(fields.get("event"), "media.play")
        self.assertEqual(fields.get("payload"), '{"librarySectionTitle":"TV"}')


class TestJellyfinProxyParse(unittest.TestCase):
    def test_parse_jellyfin_playback_stopped_mid_playback(self):
        body = b"""{
            "NotificationType": "PlaybackStopped",
            "NotificationUsername": "alice",
            "ItemName": "Movie",
            "ItemType": "Movie",
            "PlayedToCompletion": false
        }"""
        event = proxy_module._parse_jellyfin_webhook_event(body, "127.0.0.1", "POST")
        self.assertEqual(event["platform"], "jellyfin")
        self.assertFalse(event["finished"])
        self.assertTrue(event["stopped"])
        self.assertFalse(event["recorded"])
        self.assertTrue(event["actionable"])

    def test_parse_jellyfin_playback_stopped_with_completion(self):
        body = b"""{
            "NotificationType": "PlaybackStopped",
            "NotificationUsername": "alice",
            "ItemName": "Movie",
            "ItemType": "Movie",
            "PlayedToCompletion": true
        }"""
        event = proxy_module._parse_jellyfin_webhook_event(body, "127.0.0.1", "POST")
        self.assertEqual(event["platform"], "jellyfin")
        self.assertTrue(event["finished"])
        self.assertTrue(event["stopped"])
        self.assertTrue(event["recorded"])
        self.assertTrue(event["actionable"])

    def test_parse_jellyfin_playback_stopped_with_playbackinfo_completion(self):
        body = b"""{
            "NotificationType": "PlaybackStopped",
            "NotificationUsername": "alice",
            "ItemName": "Movie",
            "ItemType": "Movie",
            "PlaybackInfo": {"PlayedToCompletion": true}
        }"""
        event = proxy_module._parse_jellyfin_webhook_event(body, "127.0.0.1", "POST")
        self.assertEqual(event["platform"], "jellyfin")
        self.assertTrue(event["finished"])
        self.assertTrue(event["stopped"])

    def test_parse_jellyfin_item_mark_played(self):
        body = b"""{
            "NotificationType": "ItemMarkPlayed",
            "NotificationUsername": "alice",
            "ItemName": "Movie",
            "ItemType": "Movie"
        }"""
        event = proxy_module._parse_jellyfin_webhook_event(body, "127.0.0.1", "POST")
        self.assertEqual(event["platform"], "jellyfin")
        self.assertTrue(event["finished"])
        self.assertFalse(event["stopped"])
        self.assertTrue(event["recorded"])


class TestProxyLogging(unittest.TestCase):
    def setUp(self):
        self.mock_request = MagicMock()
        self.mock_server = MagicMock()
        self.mock_server.server_address = ("0.0.0.0", 8000)

    def test_redact_query_string_unit(self):
        redact = proxy_module.redact_query_string
        self.assertEqual(
            redact('POST /plex/webhook?token=secret123 HTTP/1.1'),
            'POST /plex/webhook?token=[REDACTED] HTTP/1.1',
        )
        self.assertEqual(
            redact('POST /plex/webhook?token=secret123&action=play HTTP/1.1'),
            'POST /plex/webhook?token=[REDACTED]&action=play HTTP/1.1',
        )
        self.assertEqual(
            redact('POST /plex/webhook?action=play&token=secret123 HTTP/1.1'),
            'POST /plex/webhook?action=play&token=[REDACTED] HTTP/1.1',
        )
        self.assertEqual(
            redact('POST /plex/webhook?api_key=mykey&token=mytoken&safe=1 HTTP/1.1'),
            'POST /plex/webhook?api_key=[REDACTED]&token=[REDACTED]&safe=1 HTTP/1.1',
        )
        self.assertEqual(
            redact('POST /plex/webhook?apikey=k1&access_token=k2&secret=k3&auth=k4&X-Plex-Token=k5 HTTP/1.1'),
            'POST /plex/webhook?apikey=[REDACTED]&access_token=[REDACTED]&secret=[REDACTED]&auth=[REDACTED]&X-Plex-Token=[REDACTED] HTTP/1.1',
        )
        self.assertEqual(
            redact('POST /plex/webhook?TOKEN=secret123&ApiKey=mykey HTTP/1.1'),
            'POST /plex/webhook?TOKEN=[REDACTED]&ApiKey=[REDACTED] HTTP/1.1',
        )
        self.assertEqual(
            redact('GET /healthz HTTP/1.1'),
            'GET /healthz HTTP/1.1',
        )
        self.assertEqual(
            redact('POST /plex/webhook HTTP/1.1'),
            'POST /plex/webhook HTTP/1.1',
        )

    def test_log_message_redacts_token_from_access_log(self):
        with patch.object(proxy_module.ProxyHandler, 'setup'), \
             patch.object(proxy_module.ProxyHandler, 'handle'), \
             patch.object(proxy_module.ProxyHandler, 'finish'):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        secret_token = "ultra-secret-token-xyz-987"
        with self.assertLogs("cleanarr-webhook-proxy", level="INFO") as cm:
            handler.log_message('"%s" %s %s', f"POST /plex/webhook?token={secret_token} HTTP/1.1", "200", "-")

        self.assertEqual(len(cm.output), 1)
        logged_line = cm.output[0]
        self.assertNotIn(secret_token, logged_line)
        self.assertIn("POST /plex/webhook?token=[REDACTED] HTTP/1.1", logged_line)
        self.assertIn("200", logged_line)

    def test_log_message_redacts_all_apikey_like_params(self):
        with patch.object(proxy_module.ProxyHandler, 'setup'), \
             patch.object(proxy_module.ProxyHandler, 'handle'), \
             patch.object(proxy_module.ProxyHandler, 'finish'):
            handler = proxy_module.ProxyHandler(self.mock_request, ("127.0.0.1", 12345), self.mock_server)

        secrets = ["tok-1", "key-2", "sec-3", "auth-4", "sig-5", "plex-6"]
        request_line = (
            f"POST /plex/webhook?token={secrets[0]}&api_key={secrets[1]}&secret={secrets[2]}"
            f"&auth={secrets[3]}&signature={secrets[4]}&X-Plex-Token={secrets[5]}&safe_param=hello HTTP/1.1"
        )
        with self.assertLogs("cleanarr-webhook-proxy", level="INFO") as cm:
            handler.log_message('"%s" %s %s', request_line, "200", "-")

        self.assertEqual(len(cm.output), 1)
        logged_line = cm.output[0]
        for s in secrets:
            self.assertNotIn(s, logged_line)
        self.assertIn("safe_param=hello", logged_line)
        self.assertIn("token=[REDACTED]", logged_line)
        self.assertIn("api_key=[REDACTED]", logged_line)
        self.assertIn("secret=[REDACTED]", logged_line)


if __name__ == "__main__":
    unittest.main()
