import tests  # noqa: F401  isort: skip

import io
import json
import logging
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api import simkl
from app.factory import create_app
from app.lib.log import JsonFormatter, TextFormatter, correlation_id_var, setup_logging, user_id_var
from app.services.poster.rpdb import validate_rpdb_api_key
from config import Config


class TestSecretLogging(unittest.IsolatedAsyncioTestCase):
    async def test_rpdb_failure_never_logs_key(self):
        client = MagicMock(get=AsyncMock(side_effect=httpx.ReadTimeout("https://api.ratingposterdb.com/private/")))
        with patch("app.services.poster.rpdb.get_client", return_value=client), self.assertLogs() as logs:
            self.assertFalse(await validate_rpdb_api_key("private"))
        self.assertIn("ReadTimeout", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    async def test_simkl_uses_only_allowed_error_codes(self):
        request = httpx.Request("POST", "https://api.simkl.com/oauth/token")
        for content, expected in [
            (b'{"error":"invalid_grant","refresh_token":"private"}', "invalid_grant"),
            (b'{"error":["private"]}', "other"),
            (b"unexpected private body", "other"),
        ]:
            with self.subTest(expected=expected):
                response = httpx.Response(400, request=request, content=content)
                client = MagicMock(post=AsyncMock(return_value=response))
                with patch.object(simkl, "get_client", return_value=client), self.assertLogs("anisync") as logs:
                    with self.assertRaises(httpx.HTTPStatusError):
                        await simkl.get_access_token("private")
                self.assertIn(f"status=400 error={expected}", logs.output[0])
                self.assertNotIn("private", logs.output[0])


class TestFormatters(unittest.TestCase):
    def test_json_and_text_redact_tracebacks_and_encoded_secrets(self):
        message = (
            'Bearer bearersecret access_token=tokensecret "password": "password with spaces" '
            '"client_secret": "first\\"escapedsecret" '
            "manifest_token%3Dencodedsecret%2Bvalue "
            "%22code%22%3A%22encodedjsonsecret%22 "
            "https%3A%2F%2Fapi.ratingposterdb.com%2Fposterkey%2FisValid "
            "http%3A%2F%2Fencodeduser%3Aencodedpass%40proxy.invalid "
            "http://proxyuser:proxypass@proxy.invalid /credential123/background/test.jpg "
            "/about/help remains readable"
        )
        try:
            raise ValueError("https://example.invalid?code=tracebacksecret&skip=1")
        except ValueError:
            record = logging.LogRecord("anisync.http", logging.WARNING, "", 12, message, (), sys.exc_info())

        json_record = json.loads(JsonFormatter().format(record))
        for output in (TextFormatter().format(record), json_record["message"] + json_record["exception"]):
            for value in (
                "bearersecret",
                "tokensecret",
                "password with spaces",
                "escapedsecret",
                "encodedsecret",
                "encodedjsonsecret",
                "posterkey",
                "proxyuser",
                "proxypass",
                "encodeduser",
                "encodedpass",
                "credential123",
                "tracebacksecret",
            ):
                self.assertNotIn(value, output)
            self.assertIn("/cred…/background/test.jpg", output)
            self.assertIn("/about/help remains readable", output)
            self.assertIn("skip=1", output)

    def test_context_is_short_in_log_output(self):
        correlation = correlation_id_var.set("abcdefabcdef")
        user = user_id_var.set("12345678")
        try:
            record = logging.LogRecord("anisync.sync", logging.INFO, "", 0, "updated", (), None)
            self.assertIn("INFO SYNC  r:abcdef u:1234  updated", TextFormatter().format(record))
            self.assertEqual(json.loads(JsonFormatter().format(record))["correlation_id"], "abcdef")
        finally:
            correlation_id_var.reset(correlation)
            user_id_var.reset(user)

    def test_setup_takes_over_uvicorn_without_duplicate_records(self):
        loggers = [logging.getLogger(name) for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access")]
        previous = [(log.handlers[:], log.level, log.propagate, log.disabled) for log in loggers]
        stream = io.StringIO()
        try:
            with patch("sys.stderr", stream), patch.multiple(Config, DEBUG=False, LOG_FORMAT="json", LOG_LEVEL="INFO"):
                setup_logging()
                setup_logging()
                logging.getLogger("uvicorn.error").info("server started")
                logging.getLogger("uvicorn.access").info("raw access")
            self.assertEqual(
                [json.loads(line)["message"] for line in stream.getvalue().splitlines()], ["server started"]
            )
        finally:
            for log, (handlers, level, propagate, disabled) in zip(loggers, previous, strict=True):
                log.handlers[:] = handlers
                log.setLevel(level)
                log.propagate = propagate
                log.disabled = disabled


class TestRequestSummary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

        @self.app.get("/<user_id>/catalog/phase1.json")
        async def catalog(user_id):
            return {"uid_prefix": user_id_var.get()[:4]}

        @self.app.get("/<user_id>/catalog/phase1-error.json")
        async def catalog_error(user_id):
            raise RuntimeError("test error")

    async def test_redacted_summary_and_sanitized_header(self):
        with patch.multiple(Config, LOG_ACCESS="on", LOG_SLOW_MS=60000), self.assertLogs("anisync.http") as logs:
            response = await self.app.test_client().get(
                "/testcredential/catalog/phase1.json",
                query_string={"search": "private text", "skip": "25", "api_key": "private"},
                headers={"X-Correlation-Id": "invalid/id", "X-Request-Id": " valid-test-request "},
            )
        self.assertEqual(response.headers["X-Correlation-Id"], "valid-test-request")
        self.assertEqual(await response.get_json(), {"uid_prefix": "test"})
        self.assertEqual(len(logs.records), 1)
        self.assertIn("/test…/catalog/phase1.json (search=… skip=25) → 200", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    async def test_500_masked_as_200_is_logged_even_when_access_off(self):
        with patch.multiple(Config, LOG_ACCESS="off", LOG_SLOW_MS=60000), self.assertLogs("anisync.http") as logs:
            response = await self.app.test_client().get("/testcredential/catalog/phase1-error.json")
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.headers["X-Correlation-Id"], r"^[0-9a-f]{6}$")
        summary = [record for record in logs.records if "(error)" in record.getMessage()]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0].levelno, logging.WARNING)

    async def test_teardown_clears_context(self):
        async with self.app.test_request_context("/testcredential/catalog/phase1.json"):
            await self.app.preprocess_request()
            self.assertEqual(user_id_var.get(), "testcredential")
            self.assertIsNotNone(correlation_id_var.get())
        self.assertIsNone(user_id_var.get())
        self.assertIsNone(correlation_id_var.get())


class TestRedactionKeepsOrdinaryText(unittest.TestCase):
    def test_status_and_exit_codes_stay_readable(self):
        from app.lib.log import redact

        for text in ("HTTP status code: 404", "error code=500", "Exit code: 1"):
            self.assertEqual(redact(text), text)
        self.assertNotIn("SECRET", redact("cb?code=SECRET&state=x"))
