import tests  # noqa: F401  isort: skip

import ast
import io
import json
import logging
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api import simkl
from app.factory import create_app
from app.lib.log import (
    JsonFormatter,
    TextFormatter,
    correlation_id_var,
    describe_logging_policy,
    redact,
    setup_logging,
    user_id_var,
)
from app.services.http import PersistentAsyncClient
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

        @self.app.get("/<user_id>/catalog/row.json")
        async def catalog(user_id):
            return {"uid_prefix": user_id_var.get()[:4]}

        @self.app.get("/<user_id>/catalog/row-error.json")
        async def catalog_error(user_id):
            raise RuntimeError("test error")

    async def test_redacted_summary_and_sanitized_header(self):
        with patch.multiple(Config, LOG_ACCESS="on", LOG_SLOW_MS=60000), self.assertLogs("anisync.http") as logs:
            response = await self.app.test_client().get(
                "/testcredential/catalog/row.json",
                query_string={"search": "private text", "skip": "25", "api_key": "private"},
                headers={"X-Correlation-Id": "invalid/id", "X-Request-Id": " valid-test-request "},
            )
        self.assertEqual(response.headers["X-Correlation-Id"], "valid-test-request")
        self.assertEqual(await response.get_json(), {"uid_prefix": "test"})
        self.assertEqual(len(logs.records), 1)
        self.assertIn("/test…/catalog/row.json (search=… skip=25) → 200", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    async def test_500_masked_as_200_is_logged_even_when_access_off(self):
        with patch.multiple(Config, LOG_ACCESS="off", LOG_SLOW_MS=60000), self.assertLogs("anisync.http") as logs:
            response = await self.app.test_client().get("/testcredential/catalog/row-error.json")
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.headers["X-Correlation-Id"], r"^[0-9a-f]{6}$")
        summary = [record for record in logs.records if "(error)" in record.getMessage()]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0].levelno, logging.WARNING)

    async def test_teardown_clears_context(self):
        async with self.app.test_request_context("/testcredential/catalog/row.json"):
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


class TestOutboundLogs(unittest.IsolatedAsyncioTestCase):
    async def test_outbound_modes_and_image_exception(self):
        cases = [
            ("off", "graphql.anilist.co", 400, None),
            ("off", "graphql.anilist.co", 500, logging.WARNING),
            ("slow", "graphql.anilist.co", 200, None),
            ("slow", "graphql.anilist.co", 429, logging.WARNING),
            ("all", "graphql.anilist.co", 200, logging.INFO),
            ("all", "media.kitsu.app", 200, None),
            ("all", "media.kitsu.app", 404, logging.INFO),
        ]
        for mode, host, status, level in cases:
            with self.subTest(mode=mode, host=host, status=status):
                transport = httpx.MockTransport(lambda request, status=status: httpx.Response(status))
                client = PersistentAsyncClient(transport=transport)
                capture = self.assertLogs("anisync.http") if level is not None else self.assertNoLogs("anisync.http")
                try:
                    with patch.multiple(Config, LOG_HTTP_CALLS=mode, LOG_SLOW_MS=60000), capture as logs:
                        response = await client.get(f"https://{host}/secret-path?api_key=secret-query")
                    self.assertEqual(response.status_code, status)
                    if level is not None:
                        self.assertEqual(logs.records[0].levelno, level)
                        self.assertNotIn("secret", logs.output[0])
                finally:
                    await client._real_close()

    async def test_connect_error_in_off_mode_has_no_traceback_or_url(self):
        def fail(request):
            raise httpx.ConnectError(str(request.url), request=request)

        client = PersistentAsyncClient(transport=httpx.MockTransport(fail))
        try:
            with patch.object(Config, "LOG_HTTP_CALLS", "off"), self.assertLogs("anisync.http") as logs:
                with self.assertRaises(httpx.ConnectError):
                    await client.get("https://api.ratingposterdb.com/secret/isValid")
            self.assertIn("RPDB GET → ConnectError", logs.output[0])
            self.assertNotIn("secret", logs.output[0])
            self.assertIsNone(logs.records[0].exc_info)
        finally:
            await client._real_close()


ROOT_CALLS = {
    "basicConfig", "critical", "debug", "error", "exception", "fatal", "info", "log", "warn", "warning",
    "getLogger", "Logger", "RootLogger",
}
BOOTSTRAP_CALLS = {
    "get_logger": {"logging.getLogger(f'anisync.{area}')"},
    "setup_logging": {
        "logging.getLogger()", "logging.getLogger('pymongo.command')",
        "logging.getLogger(name)", "logging.getLogger('uvicorn.access')",
    },
}


def logging_violations(tree, *, bootstrap=False):
    modules = {"logging"}
    direct_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "logging")
        elif isinstance(node, ast.ImportFrom) and node.module == "logging":
            direct_imports.update(alias.asname or alias.name for alias in node.names if alias.name in ROOT_CALLS)
            if any(alias.name == "*" for alias in node.names):
                yield node

    calls = {node.func for node in ast.walk(tree) if isinstance(node, ast.Call)}
    exemptions = set()
    if bootstrap:
        for function in tree.body:
            if isinstance(function, ast.FunctionDef) and function.name in BOOTSTRAP_CALLS:
                exemptions.update(
                    node.func for node in ast.walk(function)
                    if isinstance(node, ast.Call) and ast.unparse(node) in BOOTSTRAP_CALLS[function.name]
                )

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in direct_imports:
            yield node
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
            continue
        if node.value.id not in modules or node.attr not in ROOT_CALLS:
            continue
        if node in exemptions or (node.attr in {"Logger", "RootLogger"} and node not in calls):
            continue
        yield node


class TestApplicationLoggers(unittest.TestCase):
    def test_application_loggers_use_get_logger(self):
        app = Path(__file__).resolve().parents[2] / "app"
        violations = [
            f"{path.relative_to(app)}:{node.lineno}"
            for path in sorted(app.rglob("*.py"))
            for node in logging_violations(ast.parse(path.read_text()), bootstrap=path == app / "lib/log.py")
        ]
        self.assertEqual([], violations)

    def test_detector_catches_aliases_and_logger_references(self):
        tree = ast.parse(
            "import logging as logs\nfrom logging import getLogger as make, info as emit\n"
            "logs.warning('root')\nmake(__name__)\nemit('root')\nlogs.getLogger('anisync')\n"
            "get = logs.getLogger\nget('app')\n"
        )
        self.assertEqual([3, 4, 5, 6, 7], sorted(node.lineno for node in logging_violations(tree)))


class TestLogRedaction(unittest.TestCase):
    def test_prefixed_secrets_redacted_in_plain_json_and_urlencoded(self):
        names = (
            "mal_access_token",
            "simkl_access_token",
            "gemini_api_key",
            "deepseek_api_key",
            "rpdb_api_key",
            "profile_pin",
            "encrypted_password",
            "code_verifier",
            "anilist_token",
        )
        secret = "SuperSecretValue123"
        for name in names:
            with self.subTest(name=name):
                plain = redact(f"{name}={secret} ok=1")
                self.assertNotIn(secret, plain)
                self.assertIn("[redacted]", plain)

                as_json = redact(f'{{"{name}": "{secret}", "ok": true}}')
                self.assertNotIn(secret, as_json)
                self.assertIn("[redacted]", as_json)

                as_escaped_json = redact(f'{{\\"{name}\\": \\"{secret}\\"}}')
                self.assertNotIn(secret, as_escaped_json)

                as_url = redact(f"https://example.com/cb%3f{name}%3d{secret}")
                self.assertNotIn(secret, as_url)
                self.assertIn("[redacted]", as_url)

                as_url_json = redact(f"%22{name}%22%3a%22{secret}%22")
                self.assertNotIn(secret, as_url_json)

    def test_bare_key_redacted_only_in_query_string(self):
        secret = "ApiKeySecret99"
        for sample in (
            f"https://api.example.com/v1?key={secret}&page=1",
            f"https://api.example.com/v1?page=1&key={secret}",
            f"https://api.example.com/v1%3fkey%3d{secret}",
            f"https://api.example.com/v1%3fpage%3d1%26key%3d{secret}",
        ):
            with self.subTest(sample=sample):
                out = redact(sample)
                self.assertNotIn(secret, out)
                self.assertIn("[redacted]", out)

        policy = describe_logging_policy()
        self.assertIn("API keys in query strings", policy["redaction"])

    def test_non_secrets_stay_unchanged(self):
        for line in (
            "monkey=1",
            "keyword=isekai",
            "tokenizer ready",
            "pinned=true",
            "cache key=abc",
            '{"key": "abc"}',
        ):
            with self.subTest(line=line):
                self.assertEqual(redact(line), line)
